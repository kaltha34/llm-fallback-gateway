"""CLI script to seed demo teams, API keys, budgets, and provider configs.

Usage:
    python -m app.db.seed
"""

import asyncio
from decimal import Decimal

from sqlalchemy import select

from app.core.config import get_settings
from app.core.security import generate_api_key, hash_api_key
from app.db.models import ApiKey, ProviderConfig, Team
from app.db.session import dispose_engine, get_session_factory

DEMO_TEAMS = [
    {
        "name": "platform-engineering",
        "monthly_budget_usd": Decimal("250.00"),
        "rpm_limit": 120,
        "tpm_limit": 250000,
        "demo_key": "lgw_live_platform_demo_key_001",
    },
    {
        "name": "data-science",
        "monthly_budget_usd": Decimal("100.00"),
        "rpm_limit": 60,
        "tpm_limit": 100000,
        "demo_key": "lgw_live_datascience_demo_key_002",
    },
    {
        "name": "sandbox-low-budget",
        "monthly_budget_usd": Decimal("1.00"),
        "rpm_limit": 10,
        "tpm_limit": 20000,
        "demo_key": "lgw_live_sandbox_demo_key_003",
    },
]


async def seed() -> None:
    settings = get_settings()
    session_factory = get_session_factory()

    providers = [
        {
            "name": "openai",
            "base_url": settings.openai_base_url,
            "default_model": "gpt-4o-mini",
            "priority": 10,
            "is_enabled": True,
            "timeout_seconds": settings.provider_timeout_seconds,
            "max_retries": settings.max_retries_per_provider,
        },
        {
            "name": "anthropic",
            "base_url": settings.anthropic_base_url,
            "default_model": "claude-3-5-haiku-latest",
            "priority": 20,
            "is_enabled": True,
            "timeout_seconds": settings.provider_timeout_seconds,
            "max_retries": settings.max_retries_per_provider,
        },
        {
            "name": "gemini",
            "base_url": settings.gemini_base_url or "https://aiplatform.googleapis.com/v1/publishers/google",
            "default_model": settings.gemini_default_model,
            "priority": 25,
            "is_enabled": True,
            "timeout_seconds": settings.provider_timeout_seconds,
            "max_retries": settings.max_retries_per_provider,
        },
        {
            "name": "ollama",
            "base_url": settings.ollama_base_url,
            "default_model": settings.ollama_default_model,
            "priority": 30,
            "is_enabled": True,
            "timeout_seconds": settings.provider_timeout_seconds,
            "max_retries": settings.max_retries_per_provider,
        },
    ]

    async with session_factory() as session:
        print("=== Seeding Provider Configurations ===")
        for p in providers:
            existing = (
                await session.execute(
                    select(ProviderConfig).where(ProviderConfig.name == p["name"])
                )
            ).scalar_one_or_none()
            if existing is None:
                session.add(ProviderConfig(**p))
                print(f"  + Created provider config: {p['name']} (priority={p['priority']})")
            else:
                print(f"  = Provider config already exists: {p['name']}")

        print("\n=== Seeding Demo Teams & API Keys ===")
        for t in DEMO_TEAMS:
            team = (
                await session.execute(select(Team).where(Team.name == t["name"]))
            ).scalar_one_or_none()
            if team is None:
                team = Team(
                    name=t["name"],
                    monthly_budget_usd=t["monthly_budget_usd"],
                    rpm_limit=t["rpm_limit"],
                    tpm_limit=t["tpm_limit"],
                )
                session.add(team)
                await session.flush()
                print(
                    f"  + Created team: {team.name} "
                    f"(budget=${team.monthly_budget_usd}/mo, rpm={team.rpm_limit})"
                )
            else:
                print(f"  = Team already exists: {team.name}")

            raw_key = t["demo_key"]
            key_hash = hash_api_key(raw_key)
            existing_key = (
                await session.execute(select(ApiKey).where(ApiKey.key_hash == key_hash))
            ).scalar_one_or_none()
            if existing_key is None:
                session.add(
                    ApiKey(
                        team_id=team.id,
                        name="default-demo-key",
                        key_prefix=raw_key[:16],
                        key_hash=key_hash,
                        is_active=True,
                    )
                )
                print(f"    -> API Key: {raw_key}")
            else:
                print(f"    -> API Key already seeded (prefix={existing_key.key_prefix}...)")

        await session.commit()

    await dispose_engine()
    print("\nSeeding complete.")


if __name__ == "__main__":
    asyncio.run(seed())
