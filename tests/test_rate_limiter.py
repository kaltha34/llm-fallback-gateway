import pytest

from app.services.rate_limiter import TokenBucketRateLimiter


@pytest.mark.asyncio
async def test_token_bucket_allows_up_to_burst_and_rejects(fake_redis):
    limiter = TokenBucketRateLimiter(
        redis_client=fake_redis,
        burst_multiplier=1.0,
        fail_open=False,
    )

    now_ms = 1_700_000_000_000
    # rpm_limit = 3 with burst_multiplier = 1.0 -> capacity = 3 tokens
    for expected_remaining in (2, 1, 0):
        res = await limiter.check_rate_limit("team-1", rpm_limit=3, now_ms=now_ms)
        assert res.allowed is True
        assert res.limit == 3
        assert res.remaining == expected_remaining
        assert res.retry_after_seconds == 0.0

    # 4th immediate request should be rejected with retry_after ~ 20s (60s / 3 rpm)
    rejected = await limiter.check_rate_limit("team-1", rpm_limit=3, now_ms=now_ms)
    assert rejected.allowed is False
    assert rejected.remaining == 0
    assert rejected.retry_after_seconds == pytest.approx(20.0, abs=0.1)


@pytest.mark.asyncio
async def test_token_bucket_refills_over_time(fake_redis):
    limiter = TokenBucketRateLimiter(
        redis_client=fake_redis,
        burst_multiplier=1.0,
        fail_open=False,
    )

    t0 = 1_700_000_000_000
    # Exhaust 2-token bucket (rpm=2 -> 1 token every 30s)
    assert (await limiter.check_rate_limit("team-refill", rpm_limit=2, now_ms=t0)).allowed
    assert (await limiter.check_rate_limit("team-refill", rpm_limit=2, now_ms=t0)).allowed
    assert not (await limiter.check_rate_limit("team-refill", rpm_limit=2, now_ms=t0)).allowed

    # Advance 31 seconds -> 1 token refilled
    t1 = t0 + 31_000
    allowed_after_refill = await limiter.check_rate_limit("team-refill", rpm_limit=2, now_ms=t1)
    assert allowed_after_refill.allowed is True


@pytest.mark.asyncio
async def test_token_bucket_isolates_different_teams(fake_redis):
    limiter = TokenBucketRateLimiter(redis_client=fake_redis, burst_multiplier=1.0)
    t0 = 1_700_000_000_000

    assert (await limiter.check_rate_limit("team-a", rpm_limit=1, now_ms=t0)).allowed is True
    assert (await limiter.check_rate_limit("team-a", rpm_limit=1, now_ms=t0)).allowed is False
    assert (await limiter.check_rate_limit("team-b", rpm_limit=1, now_ms=t0)).allowed is True


@pytest.mark.asyncio
async def test_tpm_rate_limiter_enforces_token_budget(fake_redis):
    limiter = TokenBucketRateLimiter(redis_client=fake_redis, burst_multiplier=1.0)
    t0 = 1_700_000_000_000

    # Team has 1000 TPM budget; first request consumes 700 tokens -> allowed (300 left)
    r1 = await limiter.check_tpm_limit("team-tpm", tpm_limit=1000, estimated_tokens=700, now_ms=t0)
    assert r1.allowed is True
    assert r1.remaining == 300

    # Second request needs 500 tokens -> rejected with retry_after
    r2 = await limiter.check_tpm_limit("team-tpm", tpm_limit=1000, estimated_tokens=500, now_ms=t0)
    assert r2.allowed is False
    assert r2.retry_after_seconds > 0
