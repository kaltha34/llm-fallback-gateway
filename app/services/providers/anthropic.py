import time
import uuid
from typing import Optional

import httpx

from app.services.providers.base import (
    BaseProviderAdapter,
    ChatCompletionChoice,
    ChatCompletionRequest,
    ChatCompletionResponse,
    ChatMessage,
    ProviderAuthError,
    ProviderBadRequestError,
    ProviderConnectionError,
    ProviderError,
    ProviderRateLimitError,
    ProviderServerError,
    ProviderTimeoutError,
    UsageInfo,
)

_STOP_REASON_MAP = {
    "end_turn": "stop",
    "max_tokens": "length",
    "stop_sequence": "stop",
    "tool_use": "tool_calls",
}


class AnthropicProviderAdapter(BaseProviderAdapter):
    """Adapter translating OpenAI Chat Completions <-> Anthropic Messages API."""

    name = "anthropic"
    default_model = "claude-3-5-haiku-latest"

    def __init__(
        self,
        client: httpx.AsyncClient,
        api_key: str,
        base_url: str = "https://api.anthropic.com",
        anthropic_version: str = "2023-06-01",
        default_timeout: float = 30.0,
    ) -> None:
        self.client = client
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.anthropic_version = anthropic_version
        self.default_timeout = default_timeout

    def is_configured(self) -> bool:
        return bool(self.api_key)

    async def chat_completion(
        self,
        request: ChatCompletionRequest,
        model: str,
        timeout: Optional[float] = None,
    ) -> ChatCompletionResponse:
        if not self.api_key:
            raise ProviderAuthError(self.name, 401, "Anthropic API key is not configured")

        system_parts: list[str] = []
        messages: list[dict[str, str]] = []
        for msg in request.messages:
            if msg.role == "system":
                system_parts.append(msg.content)
            else:
                role = "assistant" if msg.role == "assistant" else "user"
                messages.append({"role": role, "content": msg.content})

        if not messages:
            messages.append({"role": "user", "content": ""})

        payload: dict = {
            "model": model,
            "messages": messages,
            "max_tokens": request.max_tokens or 1024,
        }
        if system_parts:
            payload["system"] = "\n\n".join(system_parts)
        if request.temperature is not None:
            payload["temperature"] = min(request.temperature, 1.0)
        if request.top_p is not None:
            payload["top_p"] = request.top_p
        if request.stop is not None:
            payload["stop_sequences"] = (
                [request.stop] if isinstance(request.stop, str) else list(request.stop)
            )

        headers = {
            "x-api-key": self.api_key,
            "anthropic-version": self.anthropic_version,
            "Content-Type": "application/json",
        }

        try:
            response = await self.client.post(
                f"{self.base_url}/v1/messages",
                json=payload,
                headers=headers,
                timeout=timeout or self.default_timeout,
            )
        except httpx.TimeoutException as exc:
            raise ProviderTimeoutError(self.name, f"Anthropic timeout: {exc}") from exc
        except httpx.RequestError as exc:
            raise ProviderConnectionError(self.name, f"Anthropic connection error: {exc}") from exc

        self._raise_for_status(response)
        data = response.json()

        text_blocks = [
            block.get("text", "")
            for block in data.get("content", [])
            if block.get("type") == "text"
        ]
        content = "".join(text_blocks)
        stop_reason = _STOP_REASON_MAP.get(data.get("stop_reason", "end_turn"), "stop")

        usage_raw = data.get("usage") or {}
        prompt_tokens = int(usage_raw.get("input_tokens", 0))
        completion_tokens = int(usage_raw.get("output_tokens", 0))

        return ChatCompletionResponse(
            id=f"chatcmpl-{data.get('id', uuid.uuid4().hex[:24])}",
            object="chat.completion",
            created=int(time.time()),
            model=data.get("model", model),
            choices=[
                ChatCompletionChoice(
                    index=0,
                    message=ChatMessage(role="assistant", content=content),
                    finish_reason=stop_reason,
                )
            ],
            usage=UsageInfo(
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                total_tokens=prompt_tokens + completion_tokens,
            ),
        )

    def _raise_for_status(self, response: httpx.Response) -> None:
        code = response.status_code
        if 200 <= code < 300:
            return
        body = response.text[:500]
        if code == 429:
            raise ProviderRateLimitError(self.name, f"Anthropic 429: {body}")
        if code in (401, 403):
            raise ProviderAuthError(self.name, code, f"Anthropic auth error ({code}): {body}")
        if code == 400:
            raise ProviderBadRequestError(self.name, f"Anthropic 400: {body}")
        if code >= 500 or code == 529:
            raise ProviderServerError(self.name, code, f"Anthropic {code}: {body}")
        raise ProviderError(self.name, f"Anthropic HTTP {code}: {body}", status_code=code)
