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

_FINISH_REASON_MAP = {
    "STOP": "stop",
    "MAX_TOKENS": "length",
    "SAFETY": "content_filter",
    "RECITATION": "content_filter",
}

AI_STUDIO_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
VERTEX_EXPRESS_BASE_URL = "https://aiplatform.googleapis.com/v1/publishers/google"


class GeminiProviderAdapter(BaseProviderAdapter):
    """Adapter translating OpenAI Chat Completions <-> Google Gemini generateContent API.

    Supports both Google AI Studio keys (`AIza...`) and Vertex AI Express keys (`AQ....`).
    """

    name = "gemini"
    default_model = "gemini-2.5-flash"

    def __init__(
        self,
        client: httpx.AsyncClient,
        api_key: str,
        base_url: str = "",
        default_model: str = "gemini-2.5-flash",
        default_timeout: float = 30.0,
    ) -> None:
        self.client = client
        self.api_key = api_key
        self.base_url = base_url.rstrip("/") if base_url else ""
        self.default_model = default_model
        self.default_timeout = default_timeout

    def is_configured(self) -> bool:
        return bool(self.api_key)

    def _resolve_base_url(self) -> str:
        if self.base_url:
            return self.base_url
        if self.api_key.startswith("AQ."):
            return VERTEX_EXPRESS_BASE_URL
        return AI_STUDIO_BASE_URL

    async def chat_completion(
        self,
        request: ChatCompletionRequest,
        model: str,
        timeout: Optional[float] = None,
    ) -> ChatCompletionResponse:
        if not self.api_key:
            raise ProviderAuthError(self.name, 401, "Gemini API key is not configured")

        system_parts: list[str] = []
        contents: list[dict] = []
        for msg in request.messages:
            if msg.role == "system":
                system_parts.append(msg.content)
            else:
                role = "model" if msg.role == "assistant" else "user"
                contents.append({"role": role, "parts": [{"text": msg.content}]})

        if not contents:
            contents.append({"role": "user", "parts": [{"text": ""}]})

        generation_config: dict = {}
        if request.temperature is not None:
            generation_config["temperature"] = request.temperature
        if request.top_p is not None:
            generation_config["topP"] = request.top_p
        if request.max_tokens is not None:
            generation_config["maxOutputTokens"] = request.max_tokens
        if request.stop is not None:
            generation_config["stopSequences"] = (
                [request.stop] if isinstance(request.stop, str) else list(request.stop)
            )

        payload: dict = {"contents": contents}
        if system_parts:
            payload["systemInstruction"] = {
                "parts": [{"text": "\n\n".join(system_parts)}]
            }
        if generation_config:
            payload["generationConfig"] = generation_config

        url = f"{self._resolve_base_url()}/models/{model}:generateContent"
        headers = {"Content-Type": "application/json"}
        params = {"key": self.api_key}

        try:
            response = await self.client.post(
                url,
                params=params,
                json=payload,
                headers=headers,
                timeout=timeout or self.default_timeout,
            )
        except httpx.TimeoutException as exc:
            raise ProviderTimeoutError(self.name, f"Gemini timeout: {exc}") from exc
        except httpx.RequestError as exc:
            raise ProviderConnectionError(self.name, f"Gemini connection error: {exc}") from exc

        self._raise_for_status(response)
        data = response.json()

        candidates = data.get("candidates") or []
        content_text = ""
        finish_reason = "stop"
        if candidates:
            first = candidates[0]
            parts = (first.get("content") or {}).get("parts") or []
            content_text = "".join(p.get("text", "") for p in parts if isinstance(p, dict))
            finish_reason = _FINISH_REASON_MAP.get(
                first.get("finishReason", "STOP"), "stop"
            )

        usage_raw = data.get("usageMetadata") or {}
        prompt_tokens = int(usage_raw.get("promptTokenCount", 0))
        completion_tokens = int(usage_raw.get("candidatesTokenCount", 0))
        total_tokens = int(
            usage_raw.get("totalTokenCount", prompt_tokens + completion_tokens)
        )

        return ChatCompletionResponse(
            id=f"chatcmpl-gemini-{uuid.uuid4().hex[:20]}",
            object="chat.completion",
            created=int(time.time()),
            model=data.get("modelVersion", model),
            choices=[
                ChatCompletionChoice(
                    index=0,
                    message=ChatMessage(role="assistant", content=content_text),
                    finish_reason=finish_reason,
                )
            ],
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
            raise ProviderRateLimitError(self.name, f"Gemini 429: {body}")
        if code in (401, 403):
            raise ProviderAuthError(self.name, code, f"Gemini auth error ({code}): {body}")
        if code == 400:
            raise ProviderBadRequestError(self.name, f"Gemini 400: {body}")
        if code >= 500:
            raise ProviderServerError(self.name, code, f"Gemini {code}: {body}")
        raise ProviderError(self.name, f"Gemini HTTP {code}: {body}", status_code=code)
