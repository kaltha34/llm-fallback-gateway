import logging
import time
import uuid
from decimal import Decimal
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import AuthContext, authenticate_api_key
from app.core.telemetry import (
    BUDGET_REJECTIONS_TOTAL,
    COST_USD_TOTAL,
    RATE_LIMIT_REJECTIONS_TOTAL,
    REQUEST_DURATION_SECONDS,
    REQUESTS_TOTAL,
    TOKENS_TOTAL,
)
from app.db.models import RequestLog
from app.db.session import get_db_session
from app.services.budget_guard import BudgetGuard
from app.services.cache import ResponseCache
from app.services.pricing import calculate_cost_usd
from app.services.providers.base import (
    ChatCompletionRequest,
    ChatCompletionResponse,
    ProviderBadRequestError,
)
from app.services.rate_limiter import TokenBucketRateLimiter, estimate_request_tokens
from app.services.router import AllProvidersFailedError, FallbackRouter

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/v1", tags=["chat"])


def get_rate_limiter(request: Request) -> TokenBucketRateLimiter:
    return request.app.state.rate_limiter


def get_budget_guard(request: Request) -> BudgetGuard:
    return request.app.state.budget_guard


def get_response_cache(request: Request) -> ResponseCache:
    return request.app.state.cache


def get_fallback_router(request: Request) -> FallbackRouter:
    return request.app.state.fallback_router


@router.post("/chat/completions", response_model=ChatCompletionResponse)
async def create_chat_completion(
    payload: ChatCompletionRequest,
    request: Request,
    response: Response,
    auth: AuthContext = Depends(authenticate_api_key),
    db: AsyncSession = Depends(get_db_session),
    rate_limiter: TokenBucketRateLimiter = Depends(get_rate_limiter),
    budget_guard: BudgetGuard = Depends(get_budget_guard),
    cache: ResponseCache = Depends(get_response_cache),
    fallback_router: FallbackRouter = Depends(get_fallback_router),
    cache_control: Optional[str] = Header(default=None, alias="Cache-Control"),
    x_cache_bypass: Optional[str] = Header(default=None, alias="X-Cache-Bypass"),
) -> ChatCompletionResponse:
    """OpenAI-compatible Chat Completions endpoint with rate limiting, budget guard,
    exact/semantic caching, smart provider fallbacks, and full audit logging.
    """
    start_time = time.perf_counter()
    request_id = getattr(request.state, "request_id", f"req-{uuid.uuid4().hex[:16]}")
    team = auth.team

    if payload.stream:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "error": {
                    "message": "Streaming (stream=true) is not supported on this gateway endpoint.",
                    "type": "invalid_request_error",
                }
            },
        )

    # 1. Token-bucket rate limiting (per team)
    rl_result = await rate_limiter.check_rate_limit(
        subject_id=str(team.id),
        rpm_limit=team.rpm_limit,
    )
    response.headers["X-Request-ID"] = request_id
    response.headers["X-RateLimit-Limit"] = str(rl_result.limit)
    response.headers["X-RateLimit-Remaining"] = str(rl_result.remaining)

    if not rl_result.allowed:
        RATE_LIMIT_REJECTIONS_TOTAL.labels(team=team.name).inc()
        REQUESTS_TOTAL.labels(
            team=team.name,
            provider="none",
            model=payload.model,
            status="429",
            cache_hit="false",
            fallback_used="false",
        ).inc()
        db.add(
            RequestLog(
                request_id=request_id,
                team_id=team.id,
                api_key_id=auth.api_key.id,
                requested_model=payload.model,
                provider_used="none",
                model_used=payload.model,
                status_code=429,
                latency_ms=round((time.perf_counter() - start_time) * 1000, 2),
                error_message="Rate limit exceeded",
            )
        )
        await db.commit()
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            headers={
                "Retry-After": str(max(1, int(rl_result.retry_after_seconds + 0.999))),
                "X-RateLimit-Limit": str(rl_result.limit),
                "X-RateLimit-Remaining": "0",
                "X-Request-ID": request_id,
            },
            detail={
                "error": {
                    "message": "Rate limit exceeded. Please retry later.",
                    "type": "rate_limit_error",
                    "retry_after_seconds": rl_result.retry_after_seconds,
                }
            },
        )

    # 1b. Token-per-minute (TPM) rate limiting
    estimated_tokens = estimate_request_tokens(payload.messages, payload.max_tokens)
    tpm_result = await rate_limiter.check_tpm_limit(
        subject_id=str(team.id),
        tpm_limit=team.tpm_limit,
        estimated_tokens=estimated_tokens,
    )
    response.headers["X-RateLimit-TPM-Limit"] = str(tpm_result.limit)
    response.headers["X-RateLimit-TPM-Remaining"] = str(tpm_result.remaining)

    if not tpm_result.allowed:
        RATE_LIMIT_REJECTIONS_TOTAL.labels(team=team.name).inc()
        REQUESTS_TOTAL.labels(
            team=team.name,
            provider="none",
            model=payload.model,
            status="429",
            cache_hit="false",
            fallback_used="false",
        ).inc()
        db.add(
            RequestLog(
                request_id=request_id,
                team_id=team.id,
                api_key_id=auth.api_key.id,
                requested_model=payload.model,
                provider_used="none",
                model_used=payload.model,
                status_code=429,
                latency_ms=round((time.perf_counter() - start_time) * 1000, 2),
                error_message="Token-per-minute (TPM) rate limit exceeded",
            )
        )
        await db.commit()
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            headers={
                "Retry-After": str(max(1, int(tpm_result.retry_after_seconds + 0.999))),
                "X-RateLimit-TPM-Limit": str(tpm_result.limit),
                "X-RateLimit-TPM-Remaining": "0",
                "X-Request-ID": request_id,
            },
            detail={
                "error": {
                    "message": "Token-per-minute (TPM) rate limit exceeded. Please retry later.",
                    "type": "tpm_rate_limit_error",
                    "estimated_tokens": estimated_tokens,
                    "retry_after_seconds": tpm_result.retry_after_seconds,
                }
            },
        )

    # 2. Monthly USD budget cap check
    budget_status = await budget_guard.check_budget(db, team.id)
    if not budget_status.allowed:
        BUDGET_REJECTIONS_TOTAL.labels(team=team.name).inc()
        REQUESTS_TOTAL.labels(
            team=team.name,
            provider="none",
            model=payload.model,
            status="402",
            cache_hit="false",
            fallback_used="false",
        ).inc()
        db.add(
            RequestLog(
                request_id=request_id,
                team_id=team.id,
                api_key_id=auth.api_key.id,
                requested_model=payload.model,
                provider_used="none",
                model_used=payload.model,
                status_code=402,
                latency_ms=round((time.perf_counter() - start_time) * 1000, 2),
                error_message="Monthly USD budget exceeded",
            )
        )
        await db.commit()
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            headers={"X-Request-ID": request_id},
            detail={
                "error": {
                    "message": (
                        f"Monthly budget cap (${budget_status.monthly_budget_usd:.2f}) exceeded "
                        f"for team '{team.name}' (spent ${budget_status.current_spend_usd:.6f} "
                        f"in {budget_status.spend_month})."
                    ),
                    "type": "budget_exceeded_error",
                }
            },
        )

    # 3. Exact / Semantic Response Cache lookup
    bypass_cache = (
        (cache_control is not None and "no-cache" in cache_control.lower())
        or (x_cache_bypass is not None and x_cache_bypass.lower() in ("1", "true", "yes"))
    )
    if not bypass_cache:
        cache_hit = await cache.get(str(team.id), payload)
        if cache_hit is not None:
            latency_sec = time.perf_counter() - start_time
            latency_ms = round(latency_sec * 1000, 2)

            REQUESTS_TOTAL.labels(
                team=team.name,
                provider=cache_hit.provider_used,
                model=cache_hit.model_used,
                status="200",
                cache_hit="true",
                fallback_used="false",
            ).inc()
            REQUEST_DURATION_SECONDS.labels(
                provider=cache_hit.provider_used,
                model=cache_hit.model_used,
                cache_hit="true",
            ).observe(latency_sec)

            db.add(
                RequestLog(
                    request_id=request_id,
                    team_id=team.id,
                    api_key_id=auth.api_key.id,
                    requested_model=payload.model,
                    provider_used=cache_hit.provider_used,
                    model_used=cache_hit.model_used,
                    status_code=200,
                    cache_hit=True,
                    cache_type=cache_hit.cache_type,
                    fallback_used=False,
                    attempts=0,
                    prompt_tokens=0,
                    completion_tokens=0,
                    total_tokens=0,
                    cost_usd=Decimal("0"),
                    latency_ms=latency_ms,
                )
            )
            await db.flush()
            response.headers["X-Gateway-Provider"] = cache_hit.provider_used
            response.headers["X-Gateway-Model"] = cache_hit.model_used
            response.headers["X-Gateway-Cache"] = f"HIT-{cache_hit.cache_type.upper()}"
            response.headers["X-Gateway-Fallback"] = "false"
            response.headers["X-Gateway-Cost-USD"] = "0.00000000"
            return cache_hit.response

    # 4. Route through FallbackRouter (retries + circuit breaker + failover)
    try:
        routing_result = await fallback_router.route(payload)
    except ProviderBadRequestError as exc:
        latency_ms = round((time.perf_counter() - start_time) * 1000, 2)
        REQUESTS_TOTAL.labels(
            team=team.name,
            provider=exc.provider,
            model=payload.model,
            status="400",
            cache_hit="false",
            fallback_used="false",
        ).inc()
        db.add(
            RequestLog(
                request_id=request_id,
                team_id=team.id,
                api_key_id=auth.api_key.id,
                requested_model=payload.model,
                provider_used=exc.provider,
                model_used=payload.model,
                status_code=400,
                latency_ms=latency_ms,
                error_message=exc.message,
            )
        )
        await db.commit()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"error": {"message": exc.message, "type": "invalid_request_error"}},
        )
    except AllProvidersFailedError as exc:
        latency_ms = round((time.perf_counter() - start_time) * 1000, 2)
        REQUESTS_TOTAL.labels(
            team=team.name,
            provider="all_failed",
            model=payload.model,
            status=str(exc.status_code),
            cache_hit="false",
            fallback_used="true",
        ).inc()
        db.add(
            RequestLog(
                request_id=request_id,
                team_id=team.id,
                api_key_id=auth.api_key.id,
                requested_model=payload.model,
                provider_used="all_failed",
                model_used=payload.model,
                status_code=exc.status_code,
                fallback_used=True,
                latency_ms=latency_ms,
                error_message="; ".join(exc.errors)[:2000],
            )
        )
        await db.commit()
        raise HTTPException(
            status_code=exc.status_code,
            detail={
                "error": {
                    "message": "All upstream LLM providers failed.",
                    "type": "upstream_error",
                    "details": exc.errors,
                }
            },
        )

    # 5. Pricing, atomic budget spend update, cache store, audit log & metrics
    completion = routing_result.response
    usage = completion.usage
    cost_usd = calculate_cost_usd(
        provider=routing_result.provider_used,
        model=routing_result.model_used,
        prompt_tokens=usage.prompt_tokens,
        completion_tokens=usage.completion_tokens,
    )
    if cost_usd > 0:
        await budget_guard.record_spend(db, team.id, cost_usd)

    if not bypass_cache:
        await cache.set(
            team_id=str(team.id),
            request=payload,
            response=completion,
            provider_used=routing_result.provider_used,
            model_used=routing_result.model_used,
        )

    latency_sec = time.perf_counter() - start_time
    latency_ms = round(latency_sec * 1000, 2)

    REQUESTS_TOTAL.labels(
        team=team.name,
        provider=routing_result.provider_used,
        model=routing_result.model_used,
        status="200",
        cache_hit="false",
        fallback_used=str(routing_result.fallback_used).lower(),
    ).inc()
    REQUEST_DURATION_SECONDS.labels(
        provider=routing_result.provider_used,
        model=routing_result.model_used,
        cache_hit="false",
    ).observe(latency_sec)
    TOKENS_TOTAL.labels(
        team=team.name,
        provider=routing_result.provider_used,
        model=routing_result.model_used,
        token_type="prompt",
    ).inc(usage.prompt_tokens)
    TOKENS_TOTAL.labels(
        team=team.name,
        provider=routing_result.provider_used,
        model=routing_result.model_used,
        token_type="completion",
    ).inc(usage.completion_tokens)
    if cost_usd > 0:
        COST_USD_TOTAL.labels(
            team=team.name,
            provider=routing_result.provider_used,
            model=routing_result.model_used,
        ).inc(float(cost_usd))

    db.add(
        RequestLog(
            request_id=request_id,
            team_id=team.id,
            api_key_id=auth.api_key.id,
            requested_model=payload.model,
            provider_used=routing_result.provider_used,
            model_used=routing_result.model_used,
            status_code=200,
            cache_hit=False,
            cache_type="none",
            fallback_used=routing_result.fallback_used,
            attempts=routing_result.attempts,
            prompt_tokens=usage.prompt_tokens,
            completion_tokens=usage.completion_tokens,
            total_tokens=usage.total_tokens,
            cost_usd=cost_usd,
            latency_ms=latency_ms,
        )
    )
    await db.flush()

    response.headers["X-Gateway-Provider"] = routing_result.provider_used
    response.headers["X-Gateway-Model"] = routing_result.model_used
    response.headers["X-Gateway-Cache"] = "MISS"
    response.headers["X-Gateway-Fallback"] = str(routing_result.fallback_used).lower()
    response.headers["X-Gateway-Cost-USD"] = f"{cost_usd:.8f}"
    return completion
