# Security Policy

## API Key & Credential Hygiene

- **Team API Keys:** Stored exclusively as **SHA-256 hex digests** in PostgreSQL (`api_keys.key_hash`). Plaintext keys are returned only once at creation time and cannot be recovered from the database.
- **Admin API Key:** Validated using constant-time comparison (`hmac.compare_digest`). Always override `ADMIN_API_KEY` from the default value in `.env` before deploying.
- **Upstream Provider Keys:** Loaded strictly from environment variables (`.env` is excluded via `.gitignore`). Never commit `.env` files or paste live keys into source code or pull requests.

## Multi-Tenant Cache Isolation

- **Per-Team & Per-User Scoping:** Both exact and semantic Redis cache keys are namespaced by `team_id` and a truncated SHA-256 hash of the OpenAI `user` field (`user_<hash>`, or `shared` when omitted), preventing cross-user data leakage without storing raw PII in Redis key names.
- **Dynamic & PII Route Protection:** Requests containing `role: "tool"` messages automatically bypass caching, and clients should pass `Cache-Control: no-cache` or `X-Cache-Bypass: true` for sensitive or live-state endpoints.

## Reporting a Vulnerability

If you discover a security vulnerability, please **do not** open a public GitHub issue. Instead, report it privately via GitHub Security Advisories on the repository so it can be investigated and patched before public disclosure.
