# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- Full visual architecture, request lifecycle, circuit breaker, database ERD, and deployment topology diagrams in `docs/diagrams/`.
- Live Grafana observability, Redis cache speedup, and token-bucket rate-limiter screenshots in `docs/screenshots/`.
- GitHub Actions CI workflow (`.github/workflows/ci.yml`), `LICENSE`, `CONTRIBUTING.md`, `SECURITY.md`, and `CHANGELOG.md`.
- Regression tests for per-user cache isolation within the same team and tool-message cache bypass (18 total tests).
- **Redis-backed distributed circuit breakers** so multiple gateway replicas share provider health state.
- **Tokens-Per-Minute (TPM) rate limiting** alongside RPM via atomic Redis Lua buckets (`X-RateLimit-TPM-Limit` / `Remaining`).
- **Structured JSON logging** (`app/core/logging.py`) with `request_id`, `provider`, `cache`, and `latency_ms` correlation fields.
- **Async load-testing & benchmark script** (`loadtest/benchmark.py`) reporting RPS, p50/p95/p99 latency, and cache hit ratio (22 total passing tests).

### Security & Fixed
- Scoped both exact and semantic Redis cache keys by `team_id` + a SHA-256 hash of OpenAI's `user` field (`user_<hash>`) to prevent cross-user cache leakage without storing raw PII in Redis key names.
- Automatically bypassed response caching when conversations include dynamic `role: "tool"` messages.

## [1.0.0] - 2026-12-21

### Added
- OpenAI-compatible `POST /v1/chat/completions` proxy endpoint with FastAPI and Uvicorn.
- Multi-provider adapters for **OpenAI / Groq**, **Anthropic Messages API**, **Google Gemini**, and local **Ollama**.
- Smart fallback orchestrator with exponential backoff retries and per-provider `CLOSED / OPEN / HALF_OPEN` circuit breakers.
- Per-team SHA-256 hashed API key authentication and `/v1/admin/*` team, key, usage, and provider management endpoints.
- Atomic Redis Lua token-bucket rate limiter (`429 Too Many Requests` + `Retry-After` headers).
- Monthly USD spend cap guard with automatic `YYYY-MM` rollover and atomic SQL spend updates (`402 Payment Required`).
- Exact (normalized SHA-256) and lightweight semantic (n-gram cosine similarity) Redis response caching.
- PostgreSQL 16 async SQLAlchemy 2.0 schema, Alembic initial migration, and idempotent seed CLI (`python -m app.db.seed`).
- OpenTelemetry tracing, Prometheus `/metrics`, and auto-provisioned Grafana observability dashboard via Docker Compose.
- Automated `pytest` + `pytest-asyncio` + `respx` test suite (16 tests).
