# Contributing to LLM Gateway

Thank you for your interest in contributing! This guide explains how to set up your local environment, run tests, and submit pull requests.

## Local Development Setup

1. **Fork and clone the repository:**
   ```bash
   git clone https://github.com/kaltha34/llm-fallback-gateway.git
   cd llm-fallback-gateway
   ```

2. **Create a virtual environment and install dependencies:**
   ```bash
   python -m venv .venv
   # Linux/macOS: source .venv/bin/activate
   # Windows PowerShell: .\.venv\Scripts\Activate.ps1
   pip install -r requirements.txt
   ```

3. **Copy environment template:**
   ```bash
   cp .env.example .env
   ```
   Never commit your `.env` file or real provider API keys.

## Running Tests & Checks

All tests run hermetically against an in-memory async SQLite database, an in-memory Redis double, and `respx`-mocked upstream HTTP providers:

```bash
pytest -v
python -m compileall -q app tests
```

## Branch & Commit Conventions

- Create a feature or documentation branch from `main`:
  - `feat/<short-name>`
  - `fix/<short-name>`
  - `docs/<short-name>`
  - `test/<short-name>`
- Use [Conventional Commits](https://www.conventionalcommits.org/) (`feat:`, `fix:`, `docs:`, `test:`, `chore:`).
- Ensure `pytest -v` passes and GitHub Actions CI is green before requesting review.
