import hashlib
import json
import logging
import math
import re
from collections import Counter
from dataclasses import dataclass
from typing import Optional

from redis.asyncio import Redis

from app.core.telemetry import CACHE_OPERATIONS_TOTAL
from app.services.providers.base import ChatCompletionRequest, ChatCompletionResponse

logger = logging.getLogger(__name__)

_WHITESPACE_RE = re.compile(r"\s+")
_TOKEN_RE = re.compile(r"[a-z0-9]+")


def normalize_text(text: str) -> str:
    return _WHITESPACE_RE.sub(" ", text.strip().lower())


def build_prompt_text(request: ChatCompletionRequest) -> str:
    parts = [f"{m.role}:{normalize_text(m.content)}" for m in request.messages]
    return "\n".join(parts)


def resolve_user_scope(request: ChatCompletionRequest) -> str:
    """Derive a privacy-preserving per-user cache namespace from OpenAI's `user` field."""
    if request.user and request.user.strip():
        digest = hashlib.sha256(request.user.strip().encode("utf-8")).hexdigest()[:16]
        return f"user_{digest}"
    return "shared"


def is_cacheable_request(request: ChatCompletionRequest) -> bool:
    """Skip caching for streaming requests or conversations containing dynamic tool outputs."""
    if request.stream:
        return False
    if any(m.role == "tool" for m in request.messages):
        return False
    return True


def compute_exact_cache_key(team_id: str, request: ChatCompletionRequest) -> str:
    """Compute deterministic SHA-256 cache key scoped by team_id and optional user."""
    user_scope = resolve_user_scope(request)
    canonical = {
        "user_scope": user_scope,
        "model": request.model.strip().lower(),
        "messages": [
            {"role": m.role, "content": normalize_text(m.content)}
            for m in request.messages
        ],
        "temperature": request.temperature,
        "top_p": request.top_p,
        "max_tokens": request.max_tokens,
        "stop": request.stop,
    }
    digest = hashlib.sha256(
        json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return f"llm_gateway:cache:exact:{team_id}:{user_scope}:{digest}"


def compute_text_vector(text: str) -> dict[str, float]:
    """Compute a lightweight normalized word + bigram TF vector for semantic similarity."""
    tokens = _TOKEN_RE.findall(text.lower())
    if not tokens:
        return {}
    features = list(tokens)
    features.extend(f"{tokens[i]}_{tokens[i + 1]}" for i in range(len(tokens) - 1))
    counts = Counter(features)
    norm = math.sqrt(sum(v * v for v in counts.values()))
    if norm == 0:
        return {}
    return {k: v / norm for k, v in counts.items()}


def cosine_similarity(vec_a: dict[str, float], vec_b: dict[str, float]) -> float:
    if not vec_a or not vec_b:
        return 0.0
    if len(vec_a) > len(vec_b):
        vec_a, vec_b = vec_b, vec_a
    return sum(val * vec_b.get(key, 0.0) for key, val in vec_a.items())


@dataclass
class CacheLookupResult:
    response: ChatCompletionResponse
    cache_type: str  # "exact" | "semantic"
    provider_used: str
    model_used: str
    similarity: float = 1.0


class ResponseCache:
    """Redis-backed exact + lightweight semantic response cache with TTL."""

    def __init__(
        self,
        redis_client: Redis,
        enabled: bool = True,
        ttl_seconds: int = 300,
        semantic_enabled: bool = True,
        semantic_threshold: float = 0.92,
        semantic_max_entries: int = 50,
    ) -> None:
        self.redis = redis_client
        self.enabled = enabled
        self.ttl_seconds = ttl_seconds
        self.semantic_enabled = semantic_enabled
        self.semantic_threshold = semantic_threshold
        self.semantic_max_entries = semantic_max_entries

    def _semantic_index_key(self, team_id: str, user_scope: str, model: str) -> str:
        return f"llm_gateway:cache:semantic:{team_id}:{user_scope}:{model.strip().lower()}"

    async def get(
        self, team_id: str, request: ChatCompletionRequest
    ) -> Optional[CacheLookupResult]:
        if not self.enabled or not is_cacheable_request(request):
            return None

        user_scope = resolve_user_scope(request)
        exact_key = compute_exact_cache_key(team_id, request)
        try:
            raw = await self.redis.get(exact_key)
            if raw:
                payload = json.loads(raw)
                CACHE_OPERATIONS_TOTAL.labels(result="exact_hit").inc()
                return CacheLookupResult(
                    response=ChatCompletionResponse.model_validate(payload["response"]),
                    cache_type="exact",
                    provider_used=payload.get("provider_used", "cache"),
                    model_used=payload.get("model_used", request.model),
                    similarity=1.0,
                )

            # Semantic cache lookup only for low-temperature deterministic prompts
            if self.semantic_enabled and (request.temperature is None or request.temperature <= 0.2):
                query_vec = compute_text_vector(build_prompt_text(request))
                if query_vec:
                    index_key = self._semantic_index_key(team_id, user_scope, request.model)
                    entries = await self.redis.lrange(index_key, 0, self.semantic_max_entries - 1)
                    best_score = 0.0
                    best_entry: Optional[dict] = None
                    for item in entries:
                        try:
                            parsed = json.loads(item)
                            score = cosine_similarity(query_vec, parsed.get("vector", {}))
                            if score > best_score:
                                best_score = score
                                best_entry = parsed
                        except Exception:
                            continue

                    if best_entry is not None and best_score >= self.semantic_threshold:
                        CACHE_OPERATIONS_TOTAL.labels(result="semantic_hit").inc()
                        return CacheLookupResult(
                            response=ChatCompletionResponse.model_validate(
                                best_entry["response"]
                            ),
                            cache_type="semantic",
                            provider_used=best_entry.get("provider_used", "cache"),
                            model_used=best_entry.get("model_used", request.model),
                            similarity=round(best_score, 4),
                        )

            CACHE_OPERATIONS_TOTAL.labels(result="miss").inc()
            return None
        except Exception as exc:
            logger.warning("Cache lookup failed (continuing without cache): %s", exc)
            return None

    async def set(
        self,
        team_id: str,
        request: ChatCompletionRequest,
        response: ChatCompletionResponse,
        provider_used: str,
        model_used: str,
    ) -> None:
        if not self.enabled or not is_cacheable_request(request):
            return

        user_scope = resolve_user_scope(request)
        exact_key = compute_exact_cache_key(team_id, request)
        record = {
            "response": response.model_dump(),
            "provider_used": provider_used,
            "model_used": model_used,
        }
        try:
            await self.redis.set(exact_key, json.dumps(record), ex=self.ttl_seconds)

            if self.semantic_enabled and (request.temperature is None or request.temperature <= 0.2):
                vec = compute_text_vector(build_prompt_text(request))
                if vec:
                    index_key = self._semantic_index_key(team_id, user_scope, request.model)
                    semantic_record = {**record, "vector": vec}
                    pipe = self.redis.pipeline()
                    pipe.lpush(index_key, json.dumps(semantic_record))
                    pipe.ltrim(index_key, 0, self.semantic_max_entries - 1)
                    pipe.expire(index_key, self.ttl_seconds)
                    await pipe.execute()

            CACHE_OPERATIONS_TOTAL.labels(result="store").inc()
        except Exception as exc:
            logger.warning("Cache store failed: %s", exc)
