# LLM Gateway with Smart Fallbacks

A production-ready, OpenAI-compatible multi-provider LLM proxy (`POST /v1/chat/completions`) built with **FastAPI**, **PostgreSQL 16 (SQLAlchemy 2.0 async + Alembic)**, **Redis 7**, **OpenTelemetry**, **Prometheus**, and **Grafana**.

## Key Features

- **Single OpenAI-Compatible API** (`POST /v1/chat/completions`) routing across **OpenAI**, **Anthropic** (Messages API transparently translated to OpenAI format), and local **Ollama**.
- **Per-Team Authentication**: SHA-256 hashed API keys (`Authorization: Bearer <key>` or `X-API-Key`), expiration checks, revocation, and admin CRUD endpoints.
- **Atomic Token-Bucket Rate Limiting**: Redis Lua script enforcing per-team RPM + burst capacity with standard `Retry-After`, `X-RateLimit-Limit`, and `X-RateLimit-Remaining` headers.
- **Monthly USD Budget Guard**: Per-team spend caps with automatic `YYYY-MM` month rollover and atomic SQL spend updates.
- **Exact & Semantic Response Caching**: Redis-backed normalized prompt SHA-256 exact cache + cosine-similarity n-gram semantic cache for low-temperature prompts (`Cache-Control: no-cache` or `X-Cache-Bypass: true` to bypass).
- **Smart Failover & Circuit Breakers**: Automatic retries with exponential backoff + jitter and provider failover on `429`, `5xx`, timeouts, and connection errors, protected by per-provider `CLOSED / OPEN / HALF_OPEN` circuit breakers.
- **Full Audit Logging & Observability**: Every request logged to PostgreSQL (`request_logs`), OpenTelemetry tracing, Prometheus `/metrics`, and an auto-provisioned Grafana dashboard.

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

## Running Tests Locally

```bash
pip install -r requirements.txt
pytest -v
```
