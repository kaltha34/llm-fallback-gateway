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


class OpenAIProviderAdapter(BaseProviderAdapter):
    """Adapter for OpenAI's Chat Completions API."""

    name = "openai"
    default_model = "gpt-4o-mini"

    def __init__(
        self,
        client: httpx.AsyncClient,
        api_key: str,
        base_url: str = "https://api.openai.com/v1",
        default_timeout: float = 30.0,
    ) -> None:
        self.client = client
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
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
            raise ProviderAuthError(self.name, 401, "OpenAI API key is not configured")

        payload: dict = {
            "model": model,
            "messages": [
                m.model_dump(exclude_none=True) for m in request.messages
            ],
            "stream": False,
        }
        if request.temperature is not None:
            payload["temperature"] = request.temperature
        if request.top_p is not None:
            payload["top_p"] = request.top_p
        if request.max_tokens is not None:
            payload["max_tokens"] = request.max_tokens
        if request.stop is not None:
            payload["stop"] = request.stop
        if request.user is not None:
            payload["user"] = request.user

        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }

        try:
            response = await self.client.post(
                f"{self.base_url}/chat/completions",
                json=payload,
                headers=headers,
                timeout=timeout or self.default_timeout,
            )
        except httpx.TimeoutException as exc:
            raise ProviderTimeoutError(self.name, f"OpenAI timeout: {exc}") from exc
        except httpx.RequestError as exc:
            raise ProviderConnectionError(self.name, f"OpenAI connection error: {exc}") from exc

        self._raise_for_status(response)
        data = response.json()

        choices = []
        for idx, ch in enumerate(data.get("choices", [])):
            msg = ch.get("message", {})
            choices.append(
                ChatCompletionChoice(
                    index=ch.get("index", idx),
                    message=ChatMessage(
                        role=msg.get("role", "assistant"),
                        content=msg.get("content") or "",
                    ),
                    finish_reason=ch.get("finish_reason", "stop"),
                )
            )

        usage_raw = data.get("usage") or {}
        prompt_tokens = int(usage_raw.get("prompt_tokens", 0))
        completion_tokens = int(usage_raw.get("completion_tokens", 0))
        total_tokens = int(usage_raw.get("total_tokens", prompt_tokens + completion_tokens))

        return ChatCompletionResponse(
            id=data.get("id", f"chatcmpl-{uuid.uuid4().hex[:24]}"),
            object="chat.completion",
            created=int(data.get("created", time.time())),
            model=data.get("model", model),
            choices=choices,
            usage=UsageInfo(
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                total_tokens=total_tokens,
            ),
        )

    def _raise_for_status(self, response: httpx.Response) -> None:
        code = response.status_code
        if 200 <= code < 300:
            return
        body = response.text[:500]
        if code == 429:
            raise ProviderRateLimitError(self.name, f"OpenAI 429: {body}")
        if code in (401, 403):
            raise ProviderAuthError(self.name, code, f"OpenAI auth error ({code}): {body}")
        if code == 400:
            raise ProviderBadRequestError(self.name, f"OpenAI 400: {body}")
        if code >= 500:
            raise ProviderServerError(self.name, code, f"OpenAI {code}: {body}")
        raise ProviderError(self.name, f"OpenAI HTTP {code}: {body}", status_code=code)
