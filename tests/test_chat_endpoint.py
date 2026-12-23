from decimal import Decimal

import httpx
import pytest
import respx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import RequestLog, Team


def _openai_ok_payload(content: str = "Hello world!") -> dict:
    return {
        "id": "chatcmpl-test123",
        "object": "chat.completion",
        "created": 1700000000,
        "model": "gpt-4o-mini",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }
        ],
        "usage": {
            "prompt_tokens": 100,
            "completion_tokens": 50,
            "total_tokens": 150,
        },
    }


@pytest.mark.asyncio
async def test_chat_requires_valid_api_key(async_client: httpx.AsyncClient):
    resp = await async_client.post(
        "/v1/chat/completions",
        json={
            "model": "gpt-4o-mini",
            "messages": [{"role": "user", "content": "Hello"}],
        },
    )
    assert resp.status_code == 401


@pytest.mark.asyncio
@respx.mock
async def test_chat_success_audit_log_and_exact_cache_hit(
    async_client: httpx.AsyncClient,
    test_team_and_key: tuple[Team, str],
    db_session: AsyncSession,
):
    team, raw_key = test_team_and_key
    openai_mock = respx.post("https://api.openai.com/v1/chat/completions").mock(
        return_value=httpx.Response(200, json=_openai_ok_payload("Cached answer"))
    )

    headers = {"Authorization": f"Bearer {raw_key}"}
    body = {
        "model": "gpt-4o-mini",
        "messages": [{"role": "user", "content": "What is 2 + 2?"}],
        "temperature": 0.0,
    }

    # First call: MISS -> hits OpenAI
    r1 = await async_client.post("/v1/chat/completions", json=body, headers=headers)
    assert r1.status_code == 200
    assert r1.headers["X-Gateway-Provider"] == "openai"
    assert r1.headers["X-Gateway-Cache"] == "MISS"
    assert r1.headers["X-Gateway-Fallback"] == "false"
    assert r1.json()["choices"][0]["message"]["content"] == "Cached answer"
    assert openai_mock.call_count == 1

    # Second call with normalized whitespace/casing -> HIT-EXACT (no upstream call)
    body_variant = {
        "model": "gpt-4o-mini",
        "messages": [{"role": "user", "content": "  what is 2 + 2?  "}],
        "temperature": 0.0,
    }
    r2 = await async_client.post("/v1/chat/completions", json=body_variant, headers=headers)
    assert r2.status_code == 200
    assert r2.headers["X-Gateway-Cache"] == "HIT-EXACT"
    assert openai_mock.call_count == 1

    # Verify audit logs were written
    logs = (await db_session.execute(select(RequestLog))).scalars().all()
    assert len(logs) == 2
    assert logs[0].cache_hit is False
    assert logs[1].cache_hit is True


@pytest.mark.asyncio
@respx.mock
async def test_chat_failover_sets_fallback_header(
    async_client: httpx.AsyncClient,
    test_team_and_key: tuple[Team, str],
):
    _, raw_key = test_team_and_key
    respx.post("https://api.openai.com/v1/chat/completions").mock(
        return_value=httpx.Response(429, json={"error": {"message": "quota"}})
    )
    respx.post("https://api.anthropic.com/v1/messages").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": "msg_fb1",
                "model": "claude-3-5-haiku-latest",
                "stop_reason": "end_turn",
                "content": [{"type": "text", "text": "Fallback response"}],
                "usage": {"input_tokens": 20, "output_tokens": 10},
            },
        )
    )

    resp = await async_client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {raw_key}"},
        json={
            "model": "gpt-4o-mini",
            "messages": [{"role": "user", "content": "Trigger fallback"}],
        },
    )
    assert resp.status_code == 200
    assert resp.headers["X-Gateway-Provider"] == "anthropic"
    assert resp.headers["X-Gateway-Fallback"] == "true"
    assert resp.json()["choices"][0]["message"]["content"] == "Fallback response"


@pytest.mark.asyncio
async def test_chat_rejects_when_monthly_budget_exceeded(
    async_client: httpx.AsyncClient,
    test_team_and_key: tuple[Team, str],
    db_session: AsyncSession,
):
    team, raw_key = test_team_and_key
    team.current_month_spend_usd = Decimal("10.000000")
    await db_session.commit()

    resp = await async_client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {raw_key}"},
        json={
            "model": "gpt-4o-mini",
            "messages": [{"role": "user", "content": "Over budget"}],
        },
    )
    assert resp.status_code == 402
    assert resp.json()["detail"]["error"]["type"] == "budget_exceeded_error"


@pytest.mark.asyncio
@respx.mock
async def test_chat_enforces_rate_limit_returns_429(
    async_client: httpx.AsyncClient,
    test_team_and_key: tuple[Team, str],
    db_session: AsyncSession,
):
    team, raw_key = test_team_and_key
    team.rpm_limit = 2
    await db_session.commit()

    respx.post("https://api.openai.com/v1/chat/completions").mock(
        return_value=httpx.Response(200, json=_openai_ok_payload("OK"))
    )

    headers = {"Authorization": f"Bearer {raw_key}", "X-Cache-Bypass": "true"}
    payload = {
        "model": "gpt-4o-mini",
        "messages": [{"role": "user", "content": "Rate limit test"}],
    }

    r1 = await async_client.post("/v1/chat/completions", json=payload, headers=headers)
    r2 = await async_client.post("/v1/chat/completions", json=payload, headers=headers)
    r3 = await async_client.post("/v1/chat/completions", json=payload, headers=headers)

    assert r1.status_code == 200
    assert r2.status_code == 200
    assert r3.status_code == 429
    assert "Retry-After" in r3.headers


@pytest.mark.asyncio
@respx.mock
async def test_chat_cache_isolates_different_users_within_same_team(
    async_client: httpx.AsyncClient,
    test_team_and_key: tuple[Team, str],
):
    _, raw_key = test_team_and_key
    openai_mock = respx.post("https://api.openai.com/v1/chat/completions").mock(
        side_effect=[
            httpx.Response(200, json=_openai_ok_payload("Alice's balance is $500")),
            httpx.Response(200, json=_openai_ok_payload("Bob's balance is $1,200")),
        ]
    )

    headers = {"Authorization": f"Bearer {raw_key}"}
    prompt = [{"role": "user", "content": "What is my account balance?"}]

    # Alice's first request -> MISS
    r_alice_1 = await async_client.post(
        "/v1/chat/completions",
        headers=headers,
        json={"model": "gpt-4o-mini", "messages": prompt, "temperature": 0.0, "user": "alice"},
    )
    assert r_alice_1.status_code == 200
    assert r_alice_1.headers["X-Gateway-Cache"] == "MISS"
    assert r_alice_1.json()["choices"][0]["message"]["content"] == "Alice's balance is $500"

    # Bob sends the exact same prompt on the same team key -> MUST NOT get Alice's cached answer
    r_bob_1 = await async_client.post(
        "/v1/chat/completions",
        headers=headers,
        json={"model": "gpt-4o-mini", "messages": prompt, "temperature": 0.0, "user": "bob"},
    )
    assert r_bob_1.status_code == 200
    assert r_bob_1.headers["X-Gateway-Cache"] == "MISS"
    assert r_bob_1.json()["choices"][0]["message"]["content"] == "Bob's balance is $1,200"
    assert openai_mock.call_count == 2

    # Alice repeats her request -> HIT-EXACT with Alice's own cached response
    r_alice_2 = await async_client.post(
        "/v1/chat/completions",
        headers=headers,
        json={"model": "gpt-4o-mini", "messages": prompt, "temperature": 0.0, "user": "alice"},
    )
    assert r_alice_2.status_code == 200
    assert r_alice_2.headers["X-Gateway-Cache"] == "HIT-EXACT"
    assert r_alice_2.json()["choices"][0]["message"]["content"] == "Alice's balance is $500"
    assert openai_mock.call_count == 2


@pytest.mark.asyncio
@respx.mock
async def test_chat_skips_cache_for_tool_messages(
    async_client: httpx.AsyncClient,
    test_team_and_key: tuple[Team, str],
):
    _, raw_key = test_team_and_key
    openai_mock = respx.post("https://api.openai.com/v1/chat/completions").mock(
        side_effect=[
            httpx.Response(200, json=_openai_ok_payload("Balance: $500")),
            httpx.Response(200, json=_openai_ok_payload("Balance: $450")),
        ]
    )

    headers = {"Authorization": f"Bearer {raw_key}"}
    payload = {
        "model": "gpt-4o-mini",
        "messages": [
            {"role": "user", "content": "What is my balance?"},
            {"role": "tool", "content": '{"balance": 500}'},
        ],
        "temperature": 0.0,
        "user": "alice",
    }

    r1 = await async_client.post("/v1/chat/completions", headers=headers, json=payload)
    r2 = await async_client.post("/v1/chat/completions", headers=headers, json=payload)

    assert r1.status_code == 200 and r1.headers["X-Gateway-Cache"] == "MISS"
    assert r2.status_code == 200 and r2.headers["X-Gateway-Cache"] == "MISS"
    assert openai_mock.call_count == 2


@pytest.mark.asyncio
async def test_chat_enforces_tpm_limit_returns_429(
    async_client: httpx.AsyncClient,
    test_team_and_key: tuple[Team, str],
    db_session: AsyncSession,
):
    team, raw_key = test_team_and_key
    team.rpm_limit = 100
    team.tpm_limit = 50  # Very low TPM cap
    await db_session.commit()

    resp = await async_client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {raw_key}"},
        json={
            "model": "gpt-4o-mini",
            "messages": [{"role": "user", "content": "word " * 100}],
        },
    )
    assert resp.status_code == 429
    assert resp.json()["detail"]["error"]["type"] == "tpm_rate_limit_error"
    assert "X-RateLimit-TPM-Limit" in resp.headers


def test_json_log_formatter_emits_structured_json():
    import json
    import logging

    from app.core.logging import JsonLogFormatter

    formatter = JsonLogFormatter()
    record = logging.LogRecord(
        name="llm-gateway",
        level=logging.INFO,
        pathname="main.py",
        lineno=10,
        msg="http_request",
        args=(),
        exc_info=None,
    )
    record.request_id = "req-abc123"
    record.latency_ms = 12.5
    parsed = json.loads(formatter.format(record))
    assert parsed["message"] == "http_request"
    assert parsed["request_id"] == "req-abc123"
    assert parsed["latency_ms"] == 12.5
    assert parsed["level"] == "INFO"
