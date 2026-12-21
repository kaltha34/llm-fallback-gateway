# Security Policy

## API Key & Credential Hygiene

- **Team API Keys:** Stored exclusively as **SHA-256 hex digests** in PostgreSQL (`api_keys.key_hash`). Plaintext keys are returned only once at creation time and cannot be recovered from the database.
- **Admin API Key:** Validated using constant-time comparison (`hmac.compare_digest`). Always override `ADMIN_API_KEY` from the default value in `.env` before deploying.
- **Upstream Provider Keys:** Loaded strictly from environment variables (`.env` is excluded via `.gitignore`). Never commit `.env` files or paste live keys into source code or pull requests.

## Reporting a Vulnerability

If you discover a security vulnerability, please **do not** open a public GitHub issue. Instead, report it privately via GitHub Security Advisories on the repository so it can be investigated and patched before public disclosure.
