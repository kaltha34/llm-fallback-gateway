import abc
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field


# ---------------------------------------------------------------------------
# OpenAI-Compatible Schemas
# ---------------------------------------------------------------------------
class ChatMessage(BaseModel):
    role: Literal["system", "user", "assistant", "tool"]
    content: str
    name: Optional[str] = None


class ChatCompletionRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    model: str = Field(..., min_length=1, description="Target model or provider:model")
    messages: list[ChatMessage] = Field(..., min_length=1)
    temperature: Optional[float] = Field(default=0.7, ge=0.0, le=2.0)
    top_p: Optional[float] = Field(default=1.0, ge=0.0, le=1.0)
    max_tokens: Optional[int] = Field(default=None, ge=1)
    stop: Optional[str | list[str]] = None
    stream: bool = False
    user: Optional[str] = None


class ChatCompletionChoice(BaseModel):
    index: int = 0
    message: ChatMessage
    finish_reason: Optional[str] = "stop"


class UsageInfo(BaseModel):
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0


class ChatCompletionResponse(BaseModel):
    id: str
    object: str = "chat.completion"
    created: int
    model: str
    choices: list[ChatCompletionChoice]
    usage: UsageInfo


# ---------------------------------------------------------------------------
# Provider Exception Hierarchy
# ---------------------------------------------------------------------------
class ProviderError(Exception):
    """Base error raised by upstream LLM provider adapters."""

    def __init__(
        self,
        provider: str,
        message: str,
        status_code: Optional[int] = None,
        retryable: bool = False,
        reason: str = "provider_error",
    ) -> None:
        super().__init__(message)
        self.provider = provider
        self.message = message
        self.status_code = status_code
        self.retryable = retryable
        self.reason = reason


class ProviderRateLimitError(ProviderError):
    def __init__(self, provider: str, message: str = "Rate limit exceeded") -> None:
        super().__init__(
            provider=provider,
            message=message,
            status_code=429,
            retryable=True,
            reason="rate_limit_429",
        )


class ProviderServerError(ProviderError):
    def __init__(
        self, provider: str, status_code: int = 500, message: str = "Upstream 5xx error"
    ) -> None:
        super().__init__(
            provider=provider,
            message=message,
            status_code=status_code,
            retryable=True,
            reason=f"server_error_{status_code}",
        )


class ProviderTimeoutError(ProviderError):
    def __init__(self, provider: str, message: str = "Upstream request timed out") -> None:
        super().__init__(
            provider=provider,
            message=message,
            status_code=504,
            retryable=True,
            reason="timeout",
        )


class ProviderConnectionError(ProviderError):
    def __init__(self, provider: str, message: str = "Failed to connect to provider") -> None:
        super().__init__(
            provider=provider,
            message=message,
            status_code=503,
            retryable=True,
            reason="connection_error",
        )


class ProviderAuthError(ProviderError):
    def __init__(
        self, provider: str, status_code: int = 401, message: str = "Upstream auth failed"
    ) -> None:
        super().__init__(
            provider=provider,
            message=message,
            status_code=status_code,
            retryable=True,  # Fail over to another provider if one key is invalid/missing
            reason="auth_error",
        )


class ProviderBadRequestError(ProviderError):
    def __init__(self, provider: str, message: str = "Invalid request payload") -> None:
        super().__init__(
            provider=provider,
            message=message,
            status_code=400,
            retryable=False,
            reason="bad_request_400",
        )


# ---------------------------------------------------------------------------
# Abstract Provider Adapter
# ---------------------------------------------------------------------------
class BaseProviderAdapter(abc.ABC):
    """Abstract interface implemented by all LLM provider adapters."""

    name: str
    default_model: str

    @abc.abstractmethod
    async def chat_completion(
        self,
        request: ChatCompletionRequest,
        model: str,
        timeout: Optional[float] = None,
    ) -> ChatCompletionResponse:
        """Execute a chat completion and return an OpenAI-compatible response."""

    def is_configured(self) -> bool:
        """Return True if the provider has the minimum configuration to be called."""
        return True

    def extra_metadata(self) -> dict[str, Any]:
        return {"provider": self.name, "default_model": self.default_model}
