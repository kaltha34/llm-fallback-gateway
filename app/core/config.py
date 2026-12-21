from functools import lru_cache
import json
from typing import Annotated, List

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings loaded from environment variables or .env file."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # Application
    app_name: str = "llm-gateway"
    app_env: str = "development"
    debug: bool = False
    log_level: str = "INFO"

    # Security
    admin_api_key: str = "lgw_admin_dev_secret_change_me"

    # Database & Redis
    database_url: str = "postgresql+asyncpg://postgres:postgres@postgres:5432/llm_gateway"
    redis_url: str = "redis://redis:6379/0"
    db_pool_size: int = 10
    db_max_overflow: int = 20

    # Upstream LLM Providers
    openai_api_key: str = ""
    openai_base_url: str = "https://api.openai.com/v1"

    anthropic_api_key: str = ""
    anthropic_base_url: str = "https://api.anthropic.com"
    anthropic_version: str = "2023-06-01"

    gemini_api_key: str = ""
    gemini_base_url: str = ""
    gemini_default_model: str = "gemini-2.5-flash"

    ollama_base_url: str = "http://ollama:11434"
    ollama_default_model: str = "llama3.2"

    # Routing, Retries & Circuit Breaker
    default_fallback_chain: Annotated[List[str], NoDecode] = Field(
        default_factory=lambda: [
            "openai:gpt-4o-mini",
            "anthropic:claude-3-5-haiku-latest",
            "ollama:llama3.2",
        ]
    )
    provider_timeout_seconds: float = 30.0
    max_retries_per_provider: int = 1
    retry_base_delay_seconds: float = 0.25
    circuit_breaker_failure_threshold: int = 5
    circuit_breaker_recovery_seconds: int = 30

    # Rate Limiting
    default_rpm_limit: int = 60
    rate_limit_burst_multiplier: float = 1.5
    rate_limit_fail_open: bool = True

    # Caching
    cache_enabled: bool = True
    cache_ttl_seconds: int = 300
    semantic_cache_enabled: bool = True
    semantic_cache_threshold: float = 0.92
    semantic_cache_max_entries: int = 50

    # Observability
    otel_service_name: str = "llm-gateway"
    otel_exporter_otlp_endpoint: str = ""

    @field_validator("default_fallback_chain", mode="before")
    @classmethod
    def parse_fallback_chain(cls, v):
        if isinstance(v, str):
            stripped = v.strip()
            if stripped.startswith("["):
                return json.loads(stripped)
            return [item.strip() for item in stripped.split(",") if item.strip()]
        return v


@lru_cache
def get_settings() -> Settings:
    return Settings()
