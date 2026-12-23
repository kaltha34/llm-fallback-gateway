import asyncio
import enum
import logging
import random
import time
from dataclasses import dataclass, field
from typing import Any, Optional

from app.core.telemetry import (
    CIRCUIT_BREAKER_STATE,
    FALLBACKS_TOTAL,
    get_tracer,
)
from app.services.providers.base import (
    BaseProviderAdapter,
    ChatCompletionRequest,
    ChatCompletionResponse,
    ProviderBadRequestError,
    ProviderError,
)

logger = logging.getLogger(__name__)


class CircuitState(enum.Enum):
    CLOSED = 0
    OPEN = 1
    HALF_OPEN = 2


@dataclass
class CircuitBreaker:
    """Per-provider circuit breaker with optional Redis-backed distributed state.

    When `redis_client` is provided, state (`state`, `failure_count`, `opened_at`)
    is synchronized through Redis so multiple gateway replicas share breaker state.
    Falls back cleanly to in-memory state if Redis is unavailable or omitted.
    """

    provider_name: str
    failure_threshold: int = 5
    recovery_seconds: float = 30.0
    redis_client: Any = None
    key_prefix: str = "llm_gateway:cb"
    state: CircuitState = CircuitState.CLOSED
    failure_count: int = 0
    opened_at: float = 0.0

    def _redis_key(self) -> str:
        return f"{self.key_prefix}:{self.provider_name}"

    async def _sync_from_redis(self) -> None:
        if self.redis_client is None:
            return
        try:
            data = await self.redis_client.hgetall(self._redis_key())
            if not data:
                return
            state_val = int(data.get("state", 0))
            self.state = CircuitState(state_val)
            self.failure_count = int(data.get("failure_count", 0))
            self.opened_at = float(data.get("opened_at", 0.0))
            self._emit_metric()
        except Exception as exc:
            logger.debug("CircuitBreaker Redis sync read skipped: %s", exc)

    async def _sync_to_redis(self) -> None:
        if self.redis_client is None:
            return
        try:
            key = self._redis_key()
            ttl = max(120, int(self.recovery_seconds * 4))
            await self.redis_client.hset(
                key,
                mapping={
                    "state": str(self.state.value),
                    "failure_count": str(self.failure_count),
                    "opened_at": str(self.opened_at),
                },
            )
            await self.redis_client.expire(key, ttl)
        except Exception as exc:
            logger.debug("CircuitBreaker Redis sync write skipped: %s", exc)

    def _now(self) -> float:
        return time.time() if self.redis_client is not None else time.monotonic()

    def allow_request(self) -> bool:
        if self.state == CircuitState.CLOSED:
            return True
        if self.state == CircuitState.OPEN:
            if (self._now() - self.opened_at) >= self.recovery_seconds:
                self.state = CircuitState.HALF_OPEN
                self._emit_metric()
                return True
            return False
        # HALF_OPEN: allow probe request
        return True

    async def allow_request_async(self) -> bool:
        await self._sync_from_redis()
        prev_state = self.state
        allowed = self.allow_request()
        if self.state != prev_state:
            await self._sync_to_redis()
        return allowed

    def record_success(self) -> None:
        self.failure_count = 0
        self.state = CircuitState.CLOSED
        self.opened_at = 0.0
        self._emit_metric()

    async def record_success_async(self) -> None:
        self.record_success()
        await self._sync_to_redis()

    def record_failure(self) -> None:
        self.failure_count += 1
        if (
            self.state == CircuitState.HALF_OPEN
            or self.failure_count >= self.failure_threshold
        ):
            self.state = CircuitState.OPEN
            self.opened_at = self._now()
        self._emit_metric()

    async def record_failure_async(self) -> None:
        await self._sync_from_redis()
        self.record_failure()
        await self._sync_to_redis()

    def _emit_metric(self) -> None:
        CIRCUIT_BREAKER_STATE.labels(provider=self.provider_name).set(self.state.value)

    def to_dict(self) -> dict:
        return {
            "provider": self.provider_name,
            "state": self.state.name.lower(),
            "failure_count": self.failure_count,
            "failure_threshold": self.failure_threshold,
            "recovery_seconds": self.recovery_seconds,
            "distributed": self.redis_client is not None,
        }


@dataclass
class RouteCandidate:
    provider: str
    model: str


@dataclass
class RoutingResult:
    response: ChatCompletionResponse
    provider_used: str
    model_used: str
    fallback_used: bool
    attempts: int
    errors: list[str] = field(default_factory=list)


class AllProvidersFailedError(Exception):
    """Raised when every provider in the fallback chain failed."""

    def __init__(self, errors: list[str], status_code: int = 502) -> None:
        super().__init__("; ".join(errors) if errors else "All upstream providers failed")
        self.errors = errors
        self.status_code = status_code


class FallbackRouter:
    """Orchestrates provider routing, retries with backoff, circuit breaking, and failover."""

    def __init__(
        self,
        providers: dict[str, BaseProviderAdapter],
        default_chain: list[str],
        max_retries_per_provider: int = 1,
        retry_base_delay_seconds: float = 0.25,
        failure_threshold: int = 5,
        recovery_seconds: float = 30.0,
        timeout_seconds: float = 30.0,
        redis_client: Any = None,
    ) -> None:
        self.providers = providers
        self.default_chain = default_chain
        self.max_retries_per_provider = max_retries_per_provider
        self.retry_base_delay_seconds = retry_base_delay_seconds
        self.timeout_seconds = timeout_seconds
        self.redis_client = redis_client
        self.circuit_breakers: dict[str, CircuitBreaker] = {
            name: CircuitBreaker(
                provider_name=name,
                failure_threshold=failure_threshold,
                recovery_seconds=recovery_seconds,
                redis_client=redis_client,
            )
            for name in providers
        }
        for cb in self.circuit_breakers.values():
            cb._emit_metric()

    def resolve_route_chain(self, requested_model: str) -> list[RouteCandidate]:
        """Build ordered list of (provider, model) candidates for a requested model."""
        candidates: list[RouteCandidate] = []
        seen_providers: set[str] = set()

        primary = self._infer_primary_candidate(requested_model)
        if primary and primary.provider in self.providers:
            candidates.append(primary)
            seen_providers.add(primary.provider)

        for entry in self.default_chain:
            if ":" in entry:
                prov, model = entry.split(":", 1)
            else:
                prov = entry
                adapter = self.providers.get(prov)
                model = adapter.default_model if adapter else requested_model
            if prov in self.providers and prov not in seen_providers:
                candidates.append(RouteCandidate(provider=prov, model=model))
                seen_providers.add(prov)

        return candidates

    def _infer_primary_candidate(self, requested_model: str) -> Optional[RouteCandidate]:
        if ":" in requested_model:
            prov, model = requested_model.split(":", 1)
            if prov in self.providers:
                return RouteCandidate(provider=prov, model=model)

        lower = requested_model.lower()
        if lower.startswith(("gpt-", "o1", "o3", "o4", "chatgpt-")):
            return RouteCandidate(provider="openai", model=requested_model)
        if lower.startswith("claude-"):
            return RouteCandidate(provider="anthropic", model=requested_model)
        if lower.startswith("gemini-"):
            return RouteCandidate(provider="gemini", model=requested_model)
        if lower.startswith(("ollama/", "llama", "mistral", "qwen", "phi", "gemma", "deepseek")):
            clean_model = requested_model.split("/", 1)[1] if lower.startswith("ollama/") else requested_model
            return RouteCandidate(provider="ollama", model=clean_model)
        return None

    async def route(self, request: ChatCompletionRequest) -> RoutingResult:
        candidates = self.resolve_route_chain(request.model)
        if not candidates:
            raise AllProvidersFailedError(["No providers configured for routing"], status_code=503)

        tracer = get_tracer("llm-gateway.router")
        errors: list[str] = []
        attempts = 0
        primary_provider = candidates[0].provider
        last_failed_provider: Optional[str] = None
        last_failure_reason: str = "error"

        with tracer.start_as_current_span("router.execute") as root_span:
            root_span.set_attribute("llm.requested_model", request.model)
            root_span.set_attribute("llm.candidate_count", len(candidates))

            for idx, candidate in enumerate(candidates):
                adapter = self.providers[candidate.provider]
                breaker = self.circuit_breakers[candidate.provider]

                if not adapter.is_configured():
                    reason = "not_configured"
                    errors.append(f"{candidate.provider}: not configured")
                    last_failed_provider = candidate.provider
                    last_failure_reason = reason
                    continue

                if not await breaker.allow_request_async():
                    reason = "circuit_open"
                    errors.append(f"{candidate.provider}: circuit breaker open")
                    logger.warning("Skipping %s because circuit breaker is OPEN", candidate.provider)
                    last_failed_provider = candidate.provider
                    last_failure_reason = reason
                    continue

                if last_failed_provider is not None:
                    FALLBACKS_TOTAL.labels(
                        from_provider=last_failed_provider,
                        to_provider=candidate.provider,
                        reason=last_failure_reason,
                    ).inc()

                for retry in range(self.max_retries_per_provider + 1):
                    attempts += 1
                    with tracer.start_as_current_span(
                        f"provider.{candidate.provider}"
                    ) as span:
                        span.set_attribute("llm.provider", candidate.provider)
                        span.set_attribute("llm.model", candidate.model)
                        span.set_attribute("llm.retry", retry)
                        try:
                            response = await adapter.chat_completion(
                                request=request,
                                model=candidate.model,
                                timeout=self.timeout_seconds,
                            )
                            await breaker.record_success_async()
                            fallback_used = candidate.provider != primary_provider or idx > 0
                            root_span.set_attribute("llm.provider_used", candidate.provider)
                            root_span.set_attribute("llm.fallback_used", fallback_used)
                            return RoutingResult(
                                response=response,
                                provider_used=candidate.provider,
                                model_used=response.model or candidate.model,
                                fallback_used=fallback_used,
                                attempts=attempts,
                                errors=errors,
                            )
                        except ProviderBadRequestError:
                            # Client error (400) should not trip circuit breaker or fail over
                            raise
                        except ProviderError as exc:
                            errors.append(f"{candidate.provider} ({exc.reason}): {exc.message}")
                            last_failed_provider = candidate.provider
                            last_failure_reason = exc.reason
                            logger.warning(
                                "Provider %s attempt %d failed (%s): %s",
                                candidate.provider,
                                retry + 1,
                                exc.reason,
                                exc.message,
                            )
                            await breaker.record_failure_async()
                            if not exc.retryable:
                                break
                            if retry < self.max_retries_per_provider:
                                delay = self.retry_base_delay_seconds * (2**retry)
                                delay += random.uniform(0, delay * 0.25)
                                await asyncio.sleep(delay)

        raise AllProvidersFailedError(errors, status_code=502)

    def get_circuit_breaker_states(self) -> list[dict]:
        return [cb.to_dict() for cb in self.circuit_breakers.values()]
