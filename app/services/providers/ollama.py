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
    ProviderBadRequestError,
    ProviderConnectionError,
    ProviderError,
    ProviderRateLimitError,
    ProviderServerError,
    ProviderTimeoutError,
    UsageInfo,
)


class OllamaProviderAdapter(BaseProviderAdapter):
    """Adapter for local Ollama /api/chat endpoint returning OpenAI format."""

    name = "ollama"
    default_model = "llama3.2"

    def __init__(
        self,
        client: httpx.AsyncClient,
        base_url: str = "http://ollama:11434",
        default_model: str = "llama3.2",
        default_timeout: float = 60.0,
    ) -> None:
        self.client = client
        self.base_url = base_url.rstrip("/")
        self.default_model = default_model
        self.default_timeout = default_timeout

    def is_configured(self) -> bool:
        return bool(self.base_url)

    async def chat_completion(
        self,
        request: ChatCompletionRequest,
        model: str,
        timeout: Optional[float] = None,
    ) -> ChatCompletionResponse:
        options: dict = {}
        if request.temperature is not None:
            options["temperature"] = request.temperature
        if request.top_p is not None:
            options["top_p"] = request.top_p
        if request.max_tokens is not None:
            options["num_predict"] = request.max_tokens
        if request.stop is not None:
            options["stop"] = (
                [request.stop] if isinstance(request.stop, str) else list(request.stop)
            )

        payload: dict = {
            "model": model,
            "messages": [
                {"role": m.role, "content": m.content} for m in request.messages
            ],
            "stream": False,
        }
        if options:
            payload["options"] = options

        try:
            response = await self.client.post(
                f"{self.base_url}/api/chat",
                json=payload,
                timeout=timeout or self.default_timeout,
            )
        except httpx.TimeoutException as exc:
            raise ProviderTimeoutError(self.name, f"Ollama timeout: {exc}") from exc
        except httpx.RequestError as exc:
            raise ProviderConnectionError(self.name, f"Ollama connection error: {exc}") from exc

        self._raise_for_status(response)
        data = response.json()

        msg = data.get("message") or {}
        content = msg.get("content", "")
        prompt_tokens = int(data.get("prompt_eval_count", 0))
        completion_tokens = int(data.get("eval_count", 0))

        return ChatCompletionResponse(
            id=f"chatcmpl-ollama-{uuid.uuid4().hex[:20]}",
            object="chat.completion",
            created=int(time.time()),
            model=data.get("model", model),
            choices=[
                ChatCompletionChoice(
                    index=0,
                    message=ChatMessage(
                        role=msg.get("role", "assistant"),
                        content=content,
                    ),
                    finish_reason=data.get("done_reason", "stop"),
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
            raise ProviderRateLimitError(self.name, f"Ollama 429: {body}")
        if code == 400:
            raise ProviderBadRequestError(self.name, f"Ollama 400: {body}")
        if code >= 500:
            raise ProviderServerError(self.name, code, f"Ollama {code}: {body}")
        raise ProviderError(
            self.name,
            f"Ollama HTTP {code}: {body}",
            status_code=code,
            retryable=(code == 404),  # Model missing locally -> allow failover
        )
