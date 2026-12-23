import logging
import time
import uuid
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Request, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from redis.asyncio import Redis

from app.api.health import router as health_router
from app.api.v1.admin import router as admin_router
from app.api.v1.chat import router as chat_router
from app.core.config import get_settings
from app.core.logging import configure_logging
from app.core.telemetry import setup_telemetry
from app.db.session import dispose_engine, get_engine
from app.services.budget_guard import BudgetGuard
from app.services.cache import ResponseCache
from app.services.providers.anthropic import AnthropicProviderAdapter
from app.services.providers.gemini import GeminiProviderAdapter
from app.services.providers.ollama import OllamaProviderAdapter
from app.services.providers.openai import OpenAIProviderAdapter
from app.services.rate_limiter import TokenBucketRateLimiter
from app.services.router import FallbackRouter

settings = get_settings()
configure_logging(
    level=settings.log_level,
    json_logs=(settings.app_env != "local_text"),
)
logger = logging.getLogger("llm-gateway")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Initialize shared async clients, providers, Redis, and telemetry."""
    cfg = get_settings()
    get_engine()

    redis_client = Redis.from_url(
        cfg.redis_url,
        encoding="utf-8",
        decode_responses=True,
    )
    http_client = httpx.AsyncClient(
        limits=httpx.Limits(max_connections=100, max_keepalive_connections=20),
        timeout=httpx.Timeout(cfg.provider_timeout_seconds),
    )

    providers = {
        "openai": OpenAIProviderAdapter(
            client=http_client,
            api_key=cfg.openai_api_key,
            base_url=cfg.openai_base_url,
            default_timeout=cfg.provider_timeout_seconds,
        ),
        "anthropic": AnthropicProviderAdapter(
            client=http_client,
            api_key=cfg.anthropic_api_key,
            base_url=cfg.anthropic_base_url,
            anthropic_version=cfg.anthropic_version,
            default_timeout=cfg.provider_timeout_seconds,
        ),
        "gemini": GeminiProviderAdapter(
            client=http_client,
            api_key=cfg.gemini_api_key,
            base_url=cfg.gemini_base_url,
            default_model=cfg.gemini_default_model,
            default_timeout=cfg.provider_timeout_seconds,
        ),
        "ollama": OllamaProviderAdapter(
            client=http_client,
            base_url=cfg.ollama_base_url,
            default_model=cfg.ollama_default_model,
            default_timeout=cfg.provider_timeout_seconds,
        ),
    }

    app.state.redis = redis_client
    app.state.http_client = http_client
    app.state.rate_limiter = TokenBucketRateLimiter(
        redis_client=redis_client,
        burst_multiplier=cfg.rate_limit_burst_multiplier,
        fail_open=cfg.rate_limit_fail_open,
    )
    app.state.budget_guard = BudgetGuard()
    app.state.cache = ResponseCache(
        redis_client=redis_client,
        enabled=cfg.cache_enabled,
        ttl_seconds=cfg.cache_ttl_seconds,
        semantic_enabled=cfg.semantic_cache_enabled,
        semantic_threshold=cfg.semantic_cache_threshold,
        semantic_max_entries=cfg.semantic_cache_max_entries,
    )
    app.state.fallback_router = FallbackRouter(
        providers=providers,
        default_chain=cfg.default_fallback_chain,
        max_retries_per_provider=cfg.max_retries_per_provider,
        retry_base_delay_seconds=cfg.retry_base_delay_seconds,
        failure_threshold=cfg.circuit_breaker_failure_threshold,
        recovery_seconds=cfg.circuit_breaker_recovery_seconds,
        timeout_seconds=cfg.provider_timeout_seconds,
        redis_client=redis_client,
    )

    logger.info("LLM Gateway started (env=%s)", cfg.app_env)
    try:
        yield
    finally:
        await http_client.aclose()
        await redis_client.aclose()
        await dispose_engine()
        logger.info("LLM Gateway shut down cleanly.")


def create_app() -> FastAPI:
    cfg = get_settings()
    app = FastAPI(
        title="LLM Gateway with Smart Fallbacks",
        description=(
            "OpenAI-compatible multi-provider LLM proxy with per-team auth, "
            "token-bucket rate limiting, monthly USD budgets, exact/semantic caching, "
            "circuit-breaker fallbacks, and OpenTelemetry/Prometheus observability."
        ),
        version="1.0.0",
        lifespan=lifespan,
    )

    setup_telemetry(cfg, app=app)

    @app.middleware("http")
    async def request_context_middleware(request: Request, call_next):
        request_id = request.headers.get("X-Request-ID") or f"req-{uuid.uuid4().hex[:16]}"
        request.state.request_id = request_id
        start = time.perf_counter()
        response = await call_next(request)
        elapsed_ms = round((time.perf_counter() - start) * 1000, 2)
        response.headers.setdefault("X-Request-ID", request_id)
        response.headers["X-Process-Time-Ms"] = str(elapsed_ms)
        logger.info(
            "http_request",
            extra={
                "request_id": request_id,
                "method": request.method,
                "path": request.url.path,
                "status_code": response.status_code,
                "latency_ms": elapsed_ms,
                "provider": response.headers.get("X-Gateway-Provider"),
                "cache": response.headers.get("X-Gateway-Cache"),
            },
        )
        return response

    @app.get("/metrics", include_in_schema=False)
    async def metrics() -> Response:
        return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)

    app.include_router(health_router)
    app.include_router(chat_router)
    app.include_router(admin_router)
    return app


app = create_app()
