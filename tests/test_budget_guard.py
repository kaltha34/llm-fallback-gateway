from datetime import datetime, timezone
from decimal import Decimal

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Team
from app.services.budget_guard import BudgetGuard


@pytest.mark.asyncio
async def test_budget_guard_tracks_spend_and_blocks_at_cap(db_session: AsyncSession):
    guard = BudgetGuard()
    now = datetime(2026, 6, 15, tzinfo=timezone.utc)

    team = Team(
        name="budget-team",
        monthly_budget_usd=Decimal("1.000000"),
        current_month_spend_usd=Decimal("0.000000"),
        spend_month="2026-06",
    )
    db_session.add(team)
    await db_session.commit()

    status_initial = await guard.check_budget(db_session, team.id, now=now)
    assert status_initial.allowed is True
    assert status_initial.remaining_usd == Decimal("1.000000")

    # Record $0.60 spend
    updated = await guard.record_spend(db_session, team.id, Decimal("0.60"), now=now)
    assert updated == Decimal("0.600000")

    status_mid = await guard.check_budget(db_session, team.id, now=now)
    assert status_mid.allowed is True
    assert status_mid.remaining_usd == Decimal("0.400000")

    # Record another $0.45 -> exceeds $1.00 cap
    updated_over = await guard.record_spend(db_session, team.id, Decimal("0.45"), now=now)
    assert updated_over == Decimal("1.050000")

    status_exceeded = await guard.check_budget(db_session, team.id, now=now)
    assert status_exceeded.allowed is False
    assert status_exceeded.remaining_usd == Decimal("0")


@pytest.mark.asyncio
async def test_budget_guard_resets_automatically_on_new_month(db_session: AsyncSession):
    guard = BudgetGuard()
    june = datetime(2026, 6, 30, tzinfo=timezone.utc)
    july = datetime(2026, 7, 1, tzinfo=timezone.utc)

    team = Team(
        name="rollover-team",
        monthly_budget_usd=Decimal("5.000000"),
        current_month_spend_usd=Decimal("5.000000"),
        spend_month="2026-06",
    )
    db_session.add(team)
    await db_session.commit()

    assert (await guard.check_budget(db_session, team.id, now=june)).allowed is False

    # In July, budget resets to $0 spent
    july_status = await guard.check_budget(db_session, team.id, now=july)
    assert july_status.allowed is True
    assert july_status.current_spend_usd == Decimal("0")
    assert july_status.spend_month == "2026-07"

    # Recording spend in July overwrites previous month spend
    new_spend = await guard.record_spend(db_session, team.id, Decimal("0.25"), now=july)
    assert new_spend == Decimal("0.250000")
