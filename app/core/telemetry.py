import logging
from typing import Optional

from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, ConsoleSpanExporter
from prometheus_client import Counter, Gauge, Histogram

from app.core.config import Settings

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Prometheus Metrics
# ---------------------------------------------------------------------------
REQUESTS_TOTAL = Counter(
    "llm_gateway_requests_total",
    "Total chat completion requests processed by the gateway",
    ["team", "provider", "model", "status", "cache_hit", "fallback_used"],
)

REQUEST_DURATION_SECONDS = Histogram(
    "llm_gateway_request_duration_seconds",
    "End-to-end latency of chat completion requests in seconds",
    ["provider", "model", "cache_hit"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0),
)

TOKENS_TOTAL = Counter(
    "llm_gateway_tokens_total",
    "Total LLM tokens consumed",
    ["team", "provider", "model", "token_type"],
)

COST_USD_TOTAL = Counter(
    "llm_gateway_cost_usd_total",
    "Total estimated USD spend across teams and providers",
    ["team", "provider", "model"],
)

RATE_LIMIT_REJECTIONS_TOTAL = Counter(
    "llm_gateway_rate_limit_rejections_total",
    "Total requests rejected by token-bucket rate limiter",
    ["team"],
)

BUDGET_REJECTIONS_TOTAL = Counter(
    "llm_gateway_budget_rejections_total",
    "Total requests rejected due to monthly USD budget cap",
    ["team"],
)

FALLBACKS_TOTAL = Counter(
    "llm_gateway_fallbacks_total",
    "Total provider failover events",
    ["from_provider", "to_provider", "reason"],
)

CIRCUIT_BREAKER_STATE = Gauge(
    "llm_gateway_circuit_breaker_state",
    "Circuit breaker state per provider (0=closed, 1=open, 2=half_open)",
    ["provider"],
)

CACHE_OPERATIONS_TOTAL = Counter(
    "llm_gateway_cache_operations_total",
    "Total response cache operations",
    ["result"],
)

_telemetry_initialized = False


def setup_telemetry(settings: Settings, app=None) -> trace.Tracer:
    """Configure OpenTelemetry tracing (and optional OTLP export)."""
    global _telemetry_initialized
    if not _telemetry_initialized:
        resource = Resource.create(
            {
                "service.name": settings.otel_service_name,
                "deployment.environment": settings.app_env,
            }
        )
        provider = TracerProvider(resource=resource)

        if settings.otel_exporter_otlp_endpoint:
            try:
                from opentelemetry.exporter.otlp.proto.http.trace_exporter import (
                    OTLPSpanExporter,
                )

                exporter = OTLPSpanExporter(endpoint=settings.otel_exporter_otlp_endpoint)
                provider.add_span_processor(BatchSpanProcessor(exporter))
                logger.info(
                    "OpenTelemetry OTLP exporter configured: %s",
                    settings.otel_exporter_otlp_endpoint,
                )
            except Exception as exc:
                logger.warning("Failed to configure OTLP exporter: %s", exc)
        elif settings.debug:
            provider.add_span_processor(BatchSpanProcessor(ConsoleSpanExporter()))

        trace.set_tracer_provider(provider)
        _telemetry_initialized = True

    if app is not None:
        try:
            from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

            FastAPIInstrumentor.instrument_app(app)
        except Exception:
            pass

    return trace.get_tracer(settings.otel_service_name)


def get_tracer(name: Optional[str] = None) -> trace.Tracer:
    return trace.get_tracer(name or "llm-gateway")
