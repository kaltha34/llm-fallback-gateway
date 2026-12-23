# LLM Gateway with Smart Fallbacks

[![CI](https://github.com/kaltha34/llm-fallback-gateway/actions/workflows/ci.yml/badge.svg)](https://github.com/kaltha34/llm-fallback-gateway/actions/workflows/ci.yml)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/downloads/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.115%2B-009688.svg)](https://fastapi.tiangolo.com/)
[![Docker Compose](https://img.shields.io/badge/Docker-Compose-2496ED.svg)](https://docs.docker.com/compose/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

A production-ready, OpenAI-compatible multi-provider LLM proxy (`POST /v1/chat/completions`) built with **FastAPI**, **PostgreSQL 16 (SQLAlchemy 2.0 async + Alembic)**, **Redis 7**, **OpenTelemetry**, **Prometheus**, and **Grafana**.

## Key Features

- **Single OpenAI-Compatible API** (`POST /v1/chat/completions`) routing across **OpenAI / Groq**, **Anthropic** (Messages API transparently translated to OpenAI format), **Google Gemini**, and local **Ollama**.
- **Per-Team Authentication**: SHA-256 hashed API keys (`Authorization: Bearer <key>` or `X-API-Key`), expiration checks, revocation, and admin CRUD endpoints.
- **Atomic RPM & TPM Rate Limiting**: Redis Lua token-bucket scripts enforcing both per-team requests-per-minute (`rpm_limit`) and tokens-per-minute (`tpm_limit`) with `Retry-After`, `X-RateLimit-*`, and `X-RateLimit-TPM-*` headers.
- **Monthly USD Budget Guard**: Per-team spend caps with automatic `YYYY-MM` month rollover and atomic SQL spend updates.
- **Multi-Tenant Exact & Semantic Response Caching**: Redis-backed normalized prompt SHA-256 exact cache + cosine-similarity n-gram semantic cache for low-temperature prompts, scoped by `team_id` + hashed `user` ID to prevent cross-user leakage. Automatically skips caching for `role: "tool"` messages and supports `Cache-Control: no-cache` / `X-Cache-Bypass: true`.
- **Smart Failover & Distributed Circuit Breakers**: Automatic retries with exponential backoff + jitter and provider failover on `429`, `5xx`, timeouts, and connection errors, backed by Redis-synchronized `CLOSED / OPEN / HALF_OPEN` circuit breakers for stateless horizontal scaling.
- **Full Audit Logging & Observability**: Every request logged to PostgreSQL (`request_logs`), OpenTelemetry tracing, Prometheus `/metrics`, and an auto-provisioned Grafana dashboard.

---

## Architecture & System Design

### High-Level System Architecture
![High-Level System Architecture](docs/diagrams/system_architecture.jpg)

### Chat Completion Request Lifecycle
![Chat Completion Request Lifecycle](docs/diagrams/request_lifecycle.jpg)

### Circuit Breaker & Failover State Machine
![Circuit Breaker & Failover State Machine](docs/diagrams/circuit_breaker.jpg)

### Database Schema (ERD)
![Database Schema ERD](docs/diagrams/database_erd.jpg)

### Docker Compose Deployment & Observability Topology
![Docker Compose Deployment & Observability Topology](docs/diagrams/deployment_topology.jpg)

---

## Live Observability & Benchmark Results

### Grafana Observability Dashboard (72.5% Cache Hit Ratio, Multi-Team Spend & Circuit Breakers)
![Grafana Observability Dashboard](docs/screenshots/grafana_dashboard.png)

### Redis Exact Cache Speedup (`799.59 ms` → `11.5 ms`, ~69× Faster at \$0 Cost)
![Exact Cache Speedup](docs/screenshots/cache_speedup.png)

### Atomic Redis Lua Token-Bucket Rate Limiting (`200 OK` → `429 Too Many Requests`)
![Token Bucket Rate Limiter](docs/screenshots/rate_limit_429.png)

---

## Quick Start (Docker Compose)

1. **Copy environment template** and set your upstream API keys:
   ```bash
   cp .env.example .env
   ```

2. **Start the full stack** (Gateway, PostgreSQL, Redis, Ollama, Prometheus, Grafana):
   ```bash
   docker compose up --build -d
   # or
   make up
   ```

3. **Seed demo teams, API keys, budgets, and provider configs**:
   ```bash
   make seed
   ```

4. **Send an OpenAI-compatible chat completion request**:
   ```bash
   curl -X POST http://localhost:8000/v1/chat/completions \
     -H "Authorization: Bearer lgw_live_platform_demo_key_001" \
     -H "Content-Type: application/json" \
     -d '{
       "model": "gpt-4o-mini",
       "messages": [
         {"role": "system", "content": "You are a concise assistant."},
         {"role": "user", "content": "Explain circuit breakers in one sentence."}
       ],
       "temperature": 0.1
     }'
   ```

---

## Service Endpoints

| Service | URL | Notes |
| --- | --- | --- |
| Gateway API & Swagger Docs | `http://localhost:8000/docs` | OpenAPI interactive UI |
| Health / Readiness | `http://localhost:8000/health`, `/ready` | Liveness & DB/Redis readiness |
| Prometheus Metrics | `http://localhost:8000/metrics` | Scraped every 15s |
| Prometheus UI | `http://localhost:9090` | Targets & PromQL |
| Grafana Dashboard | `http://localhost:3000` | Login: `admin` / `admin` |
| Ollama | `http://localhost:11434` | Pull a model: `docker compose exec ollama ollama pull llama3.2` |

---

## Admin API Examples

All `/v1/admin/*` endpoints require `X-Admin-Key: <ADMIN_API_KEY>`.

```bash
# Create a team
curl -X POST http://localhost:8000/v1/admin/teams \
  -H "X-Admin-Key: lgw_admin_dev_secret_change_me" \
  -H "Content-Type: application/json" \
  -d '{"name": "ml-ops", "monthly_budget_usd": "50.00", "rpm_limit": 30}'

# Mint an API key for a team
curl -X POST http://localhost:8000/v1/admin/teams/<TEAM_ID>/keys \
  -H "X-Admin-Key: lgw_admin_dev_secret_change_me" \
  -H "Content-Type: application/json" \
  -d '{"name": "prod-service-key"}'

# Aggregated usage & spend summary
curl -H "X-Admin-Key: lgw_admin_dev_secret_change_me" \
  http://localhost:8000/v1/admin/usage

# Provider configs & live circuit breaker states
curl -H "X-Admin-Key: lgw_admin_dev_secret_change_me" \
  http://localhost:8000/v1/admin/providers
```

---

## Gateway Response Headers & Error Codes

Every response from `POST /v1/chat/completions` includes operational headers for debugging and tracing:

| Header | Description |
| --- | --- |
| `X-Request-ID` | Unique correlation ID logged in PostgreSQL (`request_logs`) |
| `X-Gateway-Provider` | Upstream provider that served the request (`openai`, `anthropic`, `gemini`, `ollama`) |
| `X-Gateway-Model` | Concrete model returned by the provider |
| `X-Gateway-Cache` | `MISS`, `HIT-EXACT`, or `HIT-SEMANTIC` |
| `X-Gateway-Fallback` | `true` if automatic failover occurred, otherwise `false` |
| `X-Gateway-Cost-USD` | Estimated USD cost calculated from token usage (`0.00000000` on cache hit) |
| `X-RateLimit-Limit` / `Remaining` | Team RPM limit and remaining burst tokens |
| `X-RateLimit-TPM-Limit` / `Remaining` | Team TPM limit and remaining token-per-minute budget |
| `X-Process-Time-Ms` | End-to-end gateway latency in milliseconds |

| Status Code | Meaning |
| --- | --- |
| `401 Unauthorized` | Missing, invalid, revoked, or expired API key |
| `402 Payment Required` | Team monthly USD budget cap reached |
| `429 Too Many Requests` | Team token-bucket rate limit exceeded (`Retry-After` header included) |
| `502 Bad Gateway` | All configured upstream providers failed |

---

## Running Tests & Load Benchmarks

```bash
pip install -r requirements.txt
pytest -v

# Run async load benchmark against a running gateway
python loadtest/benchmark.py --requests 60 --concurrency 15 \
  --api-key lgw_live_platform_demo_key_001 \
  --model openai:openai/gpt-oss-20b
```

---

## Project Documentation & Governance

- [CHANGELOG.md](CHANGELOG.md) — Version history and release notes
- [CONTRIBUTING.md](CONTRIBUTING.md) — Local development setup, testing, and PR guidelines
- [SECURITY.md](SECURITY.md) — API key hygiene and vulnerability reporting
- [LICENSE](LICENSE) — MIT License
