import logging
import math
import time
from dataclasses import dataclass
from typing import Any

from redis.asyncio import Redis

logger = logging.getLogger(__name__)

# Atomic Token Bucket Lua Script
# KEYS[1]: bucket key
# ARGV[1]: capacity (max burst tokens)
# ARGV[2]: refill_rate (tokens per second)
# ARGV[3]: now_ms (current timestamp in milliseconds)
# ARGV[4]: requested_tokens (usually 1)
# ARGV[5]: ttl_seconds (key expiration)
#
# Returns: {allowed (0|1), remaining_tokens_str, retry_after_ms}
TOKEN_BUCKET_LUA = """
local key = KEYS[1]
local capacity = tonumber(ARGV[1])
local refill_rate = tonumber(ARGV[2])
local now_ms = tonumber(ARGV[3])
local requested = tonumber(ARGV[4])
local ttl_sec = tonumber(ARGV[5])

local data = redis.call('HMGET', key, 'tokens', 'last_refill_ms')
local tokens = tonumber(data[1])
local last_refill_ms = tonumber(data[2])

if tokens == nil or last_refill_ms == nil then
    tokens = capacity
    last_refill_ms = now_ms
else
    local elapsed_sec = math.max(0, (now_ms - last_refill_ms) / 1000.0)
    tokens = math.min(capacity, tokens + (elapsed_sec * refill_rate))
    last_refill_ms = now_ms
end

local allowed = 0
local retry_after_ms = 0

if tokens >= requested then
    tokens = tokens - requested
    allowed = 1
else
    allowed = 0
    local deficit = requested - tokens
    if refill_rate > 0 then
        retry_after_ms = math.ceil((deficit / refill_rate) * 1000.0)
    else
        retry_after_ms = 60000
    end
end

redis.call('HMSET', key, 'tokens', tostring(tokens), 'last_refill_ms', tostring(last_refill_ms))
redis.call('EXPIRE', key, ttl_sec)

return {allowed, tostring(tokens), retry_after_ms}
"""


@dataclass(frozen=True)
class RateLimitResult:
    allowed: bool
    limit: int
    remaining: int
    retry_after_seconds: float
    reset_after_seconds: float


class TokenBucketRateLimiter:
    """Atomic Redis Lua token-bucket rate limiter per team."""

    def __init__(
        self,
        redis_client: Redis,
        burst_multiplier: float = 1.5,
        fail_open: bool = True,
        key_prefix: str = "llm_gateway:ratelimit",
    ) -> None:
        self.redis = redis_client
        self.burst_multiplier = max(1.0, burst_multiplier)
        self.fail_open = fail_open
        self.key_prefix = key_prefix
        self._script = self.redis.register_script(TOKEN_BUCKET_LUA)

    async def check_rate_limit(
        self,
        subject_id: str,
        rpm_limit: int,
        cost: int = 1,
        now_ms: int | None = None,
    ) -> RateLimitResult:
        """Consume `cost` tokens from subject's bucket or reject with retry-after."""
        if rpm_limit <= 0:
            return RateLimitResult(
                allowed=False,
                limit=0,
                remaining=0,
                retry_after_seconds=60.0,
                reset_after_seconds=60.0,
            )

        capacity = max(1, int(math.ceil(rpm_limit * self.burst_multiplier)))
        refill_rate = rpm_limit / 60.0
        current_ms = now_ms if now_ms is not None else int(time.time() * 1000)
        ttl_seconds = max(120, int(math.ceil(capacity / refill_rate)) * 2)
        key = f"{self.key_prefix}:{subject_id}"

        try:
            raw = await self._script(
                keys=[key],
                args=[capacity, refill_rate, current_ms, cost, ttl_seconds],
            )
            allowed = int(raw[0]) == 1
            remaining_float = float(raw[1])
            retry_after_ms = int(raw[2])
            deficit_to_full = max(0.0, capacity - remaining_float)
            reset_after = deficit_to_full / refill_rate if refill_rate > 0 else 60.0

            return RateLimitResult(
                allowed=allowed,
                limit=rpm_limit,
                remaining=max(0, int(math.floor(remaining_float))),
                retry_after_seconds=round(retry_after_ms / 1000.0, 3),
                reset_after_seconds=round(reset_after, 3),
            )
        except Exception as exc:
            logger.error("Redis rate limiter error (fail_open=%s): %s", self.fail_open, exc)
            if self.fail_open:
                return RateLimitResult(
                    allowed=True,
                    limit=rpm_limit,
                    remaining=rpm_limit,
                    retry_after_seconds=0.0,
                    reset_after_seconds=0.0,
                )
            return RateLimitResult(
                allowed=False,
                limit=rpm_limit,
                remaining=0,
                retry_after_seconds=5.0,
                reset_after_seconds=5.0,
            )

    async def check_tpm_limit(
        self,
        subject_id: str,
        tpm_limit: int,
        estimated_tokens: int,
        now_ms: int | None = None,
    ) -> RateLimitResult:
        """Enforce Tokens-Per-Minute (TPM) budget using the same atomic Lua token bucket."""
        cost = max(1, int(estimated_tokens))
        return await self.check_rate_limit(
            subject_id=f"tpm:{subject_id}",
            rpm_limit=tpm_limit,
            cost=cost,
            now_ms=now_ms,
        )


def estimate_request_tokens(messages: list[Any], max_tokens: int | None = None) -> int:
    """Fast heuristic token estimator (~4 chars/token + message framing overhead)."""
    prompt_chars = sum(len(getattr(m, "content", "") or "") for m in messages)
    prompt_est = max(1, (prompt_chars // 4) + (4 * len(messages)))
    completion_est = min(max_tokens, 512) if max_tokens else 64
    return prompt_est + completion_est
