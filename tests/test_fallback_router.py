import httpx
import pytest
import respx

from app.services.providers.anthropic import AnthropicProviderAdapter
from app.services.providers.base import (
    ChatCompletionRequest,
    ChatMessage,
    ProviderBadRequestError,
)
from app.services.providers.gemini import GeminiProviderAdapter
from app.services.providers.ollama import OllamaProviderAdapter
from app.services.providers.openai import OpenAIProviderAdapter
from app.services.router import AllProvidersFailedError, CircuitState, FallbackRouter


def _build_router(client: httpx.AsyncClient, failure_threshold: int = 2) -> FallbackRouter:
    providers = {
        "openai": OpenAIProviderAdapter(
            client=client,
            api_key="sk-test",
            base_url="https://api.openai.com/v1",
        ),
        "anthropic": AnthropicProviderAdapter(
            client=client,
            api_key="sk-ant-test",
            base_url="https://api.anthropic.com",
        ),
        "ollama": OllamaProviderAdapter(
            client=client,
            base_url="http://ollama:11434",
            default_model="llama3.2",
        ),
    }
    return FallbackRouter(
        providers=providers,
        default_chain=[
            "openai:gpt-4o-mini",
            "anthropic:claude-3-5-haiku-latest",
            "ollama:llama3.2",
        ],
        max_retries_per_provider=0,
        retry_base_delay_seconds=0.01,
        failure_threshold=failure_threshold,
        recovery_seconds=60.0,
    )


@pytest.mark.asyncio
@respx.mock
async def test_failover_from_openai_429_to_anthropic():
    respx.post("https://api.openai.com/v1/chat/completions").mock(
        return_value=httpx.Response(429, json={"error": {"message": "rate limited"}})
    )
    respx.post("https://api.anthropic.com/v1/messages").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": "msg_01abc",
                "model": "claude-3-5-haiku-latest",
                "stop_reason": "end_turn",
                "content": [{"type": "text", "text": "Hello from Anthropic fallback!"}],
                "usage": {"input_tokens": 12, "output_tokens": 8},
            },
        )
    )

    async with httpx.AsyncClient() as client:
        router = _build_router(client)
        req = ChatCompletionRequest(
            model="gpt-4o-mini",
            messages=[ChatMessage(role="user", content="Hi")],
        )
        result = await router.route(req)

    assert result.provider_used == "anthropic"
    assert result.fallback_used is True
    assert result.attempts == 2
    assert result.response.choices[0].message.content == "Hello from Anthropic fallback!"
    assert result.response.usage.total_tokens == 20


@pytest.mark.asyncio
@respx.mock
async def test_failover_through_openai_500_and_anthropic_timeout_to_ollama():
    respx.post("https://api.openai.com/v1/chat/completions").mock(
        return_value=httpx.Response(503, text="Service Unavailable")
    )
    respx.post("https://api.anthropic.com/v1/messages").mock(
        side_effect=httpx.ReadTimeout("Anthropic timed out")
    )
    respx.post("http://ollama:11434/api/chat").mock(
        return_value=httpx.Response(
            200,
            json={
                "model": "llama3.2",
                "message": {"role": "assistant", "content": "Local Ollama saved the day"},
                "done_reason": "stop",
                "prompt_eval_count": 10,
                "eval_count": 6,
            },
        )
    )

    async with httpx.AsyncClient() as client:
        router = _build_router(client)
        req = ChatCompletionRequest(
            model="gpt-4o-mini",
            messages=[ChatMessage(role="user", content="Help")],
        )
        result = await router.route(req)

    assert result.provider_used == "ollama"
    assert result.fallback_used is True
    assert result.attempts == 3
    assert result.response.choices[0].message.content == "Local Ollama saved the day"


@pytest.mark.asyncio
@respx.mock
async def test_circuit_breaker_opens_after_threshold_and_skips_provider():
    openai_route = respx.post("https://api.openai.com/v1/chat/completions").mock(
        return_value=httpx.Response(500, text="Internal Server Error")
    )
    respx.post("https://api.anthropic.com/v1/messages").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": "msg_ok",
                "model": "claude-3-5-haiku-latest",
                "stop_reason": "end_turn",
                "content": [{"type": "text", "text": "Anthropic OK"}],
                "usage": {"input_tokens": 5, "output_tokens": 5},
            },
        )
    )

    async with httpx.AsyncClient() as client:
        router = _build_router(client, failure_threshold=2)
        req = ChatCompletionRequest(
            model="gpt-4o-mini",
            messages=[ChatMessage(role="user", content="Ping")],
        )
        # 1st & 2nd requests hit OpenAI (fails) -> trip circuit breaker
        await router.route(req)
        await router.route(req)
        assert router.circuit_breakers["openai"].state == CircuitState.OPEN
        assert openai_route.call_count == 2

        # 3rd request skips OpenAI completely
        res3 = await router.route(req)
        assert res3.provider_used == "anthropic"
        assert openai_route.call_count == 2


@pytest.mark.asyncio
@respx.mock
async def test_bad_request_400_does_not_failover():
    respx.post("https://api.openai.com/v1/chat/completions").mock(
        return_value=httpx.Response(400, json={"error": {"message": "bad payload"}})
    )

    async with httpx.AsyncClient() as client:
        router = _build_router(client)
        req = ChatCompletionRequest(
            model="gpt-4o-mini",
            messages=[ChatMessage(role="user", content="Bad")],
        )
        with pytest.raises(ProviderBadRequestError):
            await router.route(req)


@pytest.mark.asyncio
@respx.mock
async def test_all_providers_failing_raises_all_providers_failed_error():
    respx.post("https://api.openai.com/v1/chat/completions").mock(
        return_value=httpx.Response(500, text="err")
    )
    respx.post("https://api.anthropic.com/v1/messages").mock(
        return_value=httpx.Response(502, text="err")
    )
    respx.post("http://ollama:11434/api/chat").mock(
        return_value=httpx.Response(503, text="err")
    )

    async with httpx.AsyncClient() as client:
        router = _build_router(client)
        req = ChatCompletionRequest(
            model="gpt-4o-mini",
            messages=[ChatMessage(role="user", content="Fail all")],
        )
        with pytest.raises(AllProvidersFailedError) as exc_info:
            await router.route(req)

    assert len(exc_info.value.errors) == 3


@pytest.mark.asyncio
@respx.mock
async def test_gemini_adapter_vertex_express_key_translation():
    respx.post(
        "https://aiplatform.googleapis.com/v1/publishers/google/models/gemini-2.5-flash:generateContent"
    ).mock(
        return_value=httpx.Response(
            200,
            json={
                "modelVersion": "gemini-2.5-flash",
                "candidates": [
                    {
                        "content": {
                            "role": "model",
                            "parts": [{"text": "Hello from Gemini!"}],
                        },
                        "finishReason": "STOP",
                    }
                ],
                "usageMetadata": {
                    "promptTokenCount": 14,
                    "candidatesTokenCount": 6,
                    "totalTokenCount": 20,
                },
            },
        )
    )

    async with httpx.AsyncClient() as client:
        adapter = GeminiProviderAdapter(client=client, api_key="AQ.test_vertex_key")
        req = ChatCompletionRequest(
            model="gemini-2.5-flash",
            messages=[
                ChatMessage(role="system", content="Be concise."),
                ChatMessage(role="user", content="Say hi"),
            ],
        )
        resp = await adapter.chat_completion(req, model="gemini-2.5-flash")

    assert resp.model == "gemini-2.5-flash"
    assert resp.choices[0].message.content == "Hello from Gemini!"
    assert resp.choices[0].finish_reason == "stop"
    assert resp.usage.prompt_tokens == 14
    assert resp.usage.completion_tokens == 6
    assert resp.usage.total_tokens == 20


@pytest.mark.asyncio
@respx.mock
async def test_distributed_circuit_breaker_shares_state_across_replicas(fake_redis):
    openai_route = respx.post("https://api.openai.com/v1/chat/completions").mock(
        return_value=httpx.Response(500, text="Server Error")
    )
    respx.post("https://api.anthropic.com/v1/messages").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": "msg_replica",
                "model": "claude-3-5-haiku-latest",
                "stop_reason": "end_turn",
                "content": [{"type": "text", "text": "Anthropic healthy"}],
                "usage": {"input_tokens": 5, "output_tokens": 5},
            },
        )
    )

    async with httpx.AsyncClient() as client:
        providers = {
            "openai": OpenAIProviderAdapter(client=client, api_key="sk-test"),
            "anthropic": AnthropicProviderAdapter(client=client, api_key="sk-ant-test"),
        }
        replica_a = FallbackRouter(
            providers=providers,
            default_chain=["openai:gpt-4o-mini", "anthropic:claude-3-5-haiku-latest"],
            max_retries_per_provider=0,
            failure_threshold=2,
            recovery_seconds=60.0,
            redis_client=fake_redis,
        )
        replica_b = FallbackRouter(
            providers=providers,
            default_chain=["openai:gpt-4o-mini", "anthropic:claude-3-5-haiku-latest"],
            max_retries_per_provider=0,
            failure_threshold=2,
            recovery_seconds=60.0,
            redis_client=fake_redis,
        )

        req = ChatCompletionRequest(
            model="gpt-4o-mini",
            messages=[ChatMessage(role="user", content="Hello")],
        )

        # Replica A trips OpenAI breaker after 2 failures
        await replica_a.route(req)
        await replica_a.route(req)
        assert replica_a.circuit_breakers["openai"].state == CircuitState.OPEN
        assert openai_route.call_count == 2

        # Replica B immediately sees OPEN state from shared Redis and skips OpenAI
        res_b = await replica_b.route(req)
        assert res_b.provider_used == "anthropic"
        assert replica_b.circuit_breakers["openai"].state == CircuitState.OPEN
        assert openai_route.call_count == 2
