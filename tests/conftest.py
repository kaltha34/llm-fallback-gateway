import math
import time
from decimal import Decimal
from typing import Any

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.health import router as health_router
from app.api.v1.admin import router as admin_router
from app.api.v1.chat import router as chat_router
from app.core.security import hash_api_key
from app.db.models import ApiKey, Base, Team
from app.db.session import get_db_session
from app.services.budget_guard import BudgetGuard
from app.services.cache import ResponseCache
from app.services.providers.anthropic import AnthropicProviderAdapter
from app.services.providers.ollama import OllamaProviderAdapter
from app.services.providers.openai import OpenAIProviderAdapter
from app.services.rate_limiter import TokenBucketRateLimiter
from app.services.router import FallbackRouter


class InMemoryRedis:
    """Lightweight async Redis double supporting strings, lists, pipelines, and the
    TokenBucket Lua script so tests run hermetically on every OS without Redis/lupa."""

    def __init__(self) -> None:
        self._kv: dict[str, tuple[str, float | None]] = {}
        self._lists: dict[str, list[str]] = {}
        self._hashes: dict[str, dict[str, str]] = {}
        self._buckets: dict[str, tuple[float, float]] = {}

    async def ping(self) -> bool:
        return True

    async def get(self, key: str) -> str | None:
        entry = self._kv.get(key)
        if entry is None:
            return None
        value, expires_at = entry
        if expires_at is not None and time.time() >= expires_at:
            del self._kv[key]
            return None
        return value

    async def set(self, key: str, value: str, ex: int | None = None) -> bool:
        expires_at = (time.time() + ex) if ex is not None else None
        self._kv[key] = (value, expires_at)
        return True

    async def lrange(self, key: str, start: int, end: int) -> list[str]:
        items = self._lists.get(key, [])
        if end == -1:
            return items[start:]
        return items[start : end + 1]

    async def hgetall(self, key: str) -> dict[str, str]:
        return dict(self._hashes.get(key, {}))

    async def hset(self, key: str, mapping: dict[str, str]) -> int:
        target = self._hashes.setdefault(key, {})
        target.update({str(k): str(v) for k, v in mapping.items()})
        return len(mapping)

    async def expire(self, key: str, ttl: int) -> bool:
        return True

    def pipeline(self) -> "_InMemoryPipeline":
        return _InMemoryPipeline(self)

    def register_script(self, script: str):
        async def _run(keys: list[str], args: list[Any]):
            key = keys[0]
            capacity = float(args[0])
            refill_rate = float(args[1])
            now_ms = float(args[2])
            requested = float(args[3])

            if key not in self._buckets:
                tokens = capacity
                last_refill_ms = now_ms
            else:
                tokens, last_refill_ms = self._buckets[key]
                elapsed_sec = max(0.0, (now_ms - last_refill_ms) / 1000.0)
                tokens = min(capacity, tokens + elapsed_sec * refill_rate)
                last_refill_ms = now_ms

            if tokens >= requested:
                tokens -= requested
                allowed = 1
                retry_after_ms = 0
            else:
                allowed = 0
                deficit = requested - tokens
                retry_after_ms = (
                    int(math.ceil((deficit / refill_rate) * 1000.0))
                    if refill_rate > 0
                    else 60000
                )

            self._buckets[key] = (tokens, last_refill_ms)
            return [allowed, str(tokens), retry_after_ms]

        return _run

    async def aclose(self) -> None:
        pass


class _InMemoryPipeline:
    def __init__(self, redis: InMemoryRedis) -> None:
        self._redis = redis
        self._ops: list[tuple] = []

    def lpush(self, key: str, value: str):
        self._ops.append(("lpush", key, value))
        return self

    def ltrim(self, key: str, start: int, end: int):
        self._ops.append(("ltrim", key, start, end))
        return self

    def expire(self, key: str, ttl: int):
        self._ops.append(("expire", key, ttl))
        return self

    async def execute(self):
        for op in self._ops:
            if op[0] == "lpush":
                self._redis._lists.setdefault(op[1], []).insert(0, op[2])
            elif op[0] == "ltrim":
                items = self._redis._lists.get(op[1], [])
                self._redis._lists[op[1]] = items[op[2] : op[3] + 1]
        self._ops.clear()
        return True


@pytest_asyncio.fixture
async def db_session():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(
        bind=engine, class_=AsyncSession, expire_on_commit=False, autoflush=False
    )
    async with session_factory() as session:
        yield session

    await engine.dispose()


@pytest.fixture
def fake_redis() -> InMemoryRedis:
    return InMemoryRedis()


@pytest_asyncio.fixture
async def test_team_and_key(db_session: AsyncSession) -> tuple[Team, str]:
    raw_key = "lgw_test_secret_key_1234567890"
    team = Team(
        name="test-team",
        monthly_budget_usd=Decimal("10.00"),
        rpm_limit=10,
        tpm_limit=50000,
    )
    db_session.add(team)
    await db_session.flush()

    api_key = ApiKey(
        team_id=team.id,
        name="unit-test-key",
        key_prefix=raw_key[:16],
        key_hash=hash_api_key(raw_key),
        is_active=True,
    )
    db_session.add(api_key)
    await db_session.commit()
    await db_session.refresh(team)
    return team, raw_key


@pytest_asyncio.fixture
async def test_app(db_session: AsyncSession, fake_redis: InMemoryRedis):
    app = FastAPI()
    app.include_router(health_router)
    app.include_router(chat_router)
    app.include_router(admin_router)

    http_client = httpx.AsyncClient()
    providers = {
        "openai": OpenAIProviderAdapter(
            client=http_client,
            api_key="sk-test-openai",
            base_url="https://api.openai.com/v1",
        ),
        "anthropic": AnthropicProviderAdapter(
            client=http_client,
            api_key="sk-ant-test",
            base_url="https://api.anthropic.com",
        ),
        "ollama": OllamaProviderAdapter(
            client=http_client,
            base_url="http://ollama:11434",
            default_model="llama3.2",
        ),
    }

    app.state.redis = fake_redis
    app.state.http_client = http_client
    app.state.rate_limiter = TokenBucketRateLimiter(
        redis_client=fake_redis,
        burst_multiplier=1.0,
        fail_open=False,
    )
    app.state.budget_guard = BudgetGuard()
    app.state.cache = ResponseCache(
        redis_client=fake_redis,
        enabled=True,
        ttl_seconds=300,
        semantic_enabled=True,
        semantic_threshold=0.90,
    )
    app.state.fallback_router = FallbackRouter(
        providers=providers,
        default_chain=[
            "openai:gpt-4o-mini",
            "anthropic:claude-3-5-haiku-latest",
            "ollama:llama3.2",
        ],
        max_retries_per_provider=0,
        retry_base_delay_seconds=0.01,
        failure_threshold=3,
        recovery_seconds=30.0,
    )

    async def _override_db():
        yield db_session
        await db_session.commit()

    app.dependency_overrides[get_db_session] = _override_db

    yield app
    await http_client.aclose()


@pytest_asyncio.fixture
async def async_client(test_app: FastAPI):
    transport = ASGITransport(app=test_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        yield client
