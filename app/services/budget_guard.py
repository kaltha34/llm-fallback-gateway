import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Optional

from sqlalchemy import case, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Team


def get_current_month(now: Optional[datetime] = None) -> str:
    dt = now or datetime.now(timezone.utc)
    return dt.strftime("%Y-%m")


@dataclass(frozen=True)
class BudgetStatus:
    allowed: bool
    monthly_budget_usd: Decimal
    current_spend_usd: Decimal
    remaining_usd: Decimal
    spend_month: str


class BudgetGuard:
    """Enforces monthly USD spend caps and performs atomic spend updates."""

    async def check_budget(
        self,
        session: AsyncSession,
        team_id: uuid.UUID,
        estimated_cost_usd: Decimal = Decimal("0"),
        now: Optional[datetime] = None,
    ) -> BudgetStatus:
        """Check whether the team has remaining monthly USD budget."""
        month = get_current_month(now)
        result = await session.execute(select(Team).where(Team.id == team_id))
        team = result.scalar_one_or_none()
        if team is None:
            return BudgetStatus(
                allowed=False,
                monthly_budget_usd=Decimal("0"),
                current_spend_usd=Decimal("0"),
                remaining_usd=Decimal("0"),
                spend_month=month,
            )

        current_spend = (
            Decimal(team.current_month_spend_usd)
            if team.spend_month == month
            else Decimal("0")
        )
        budget = Decimal(team.monthly_budget_usd)
        remaining = max(Decimal("0"), budget - current_spend)

        # Allow if current spend is strictly below budget and estimated cost fits
        allowed = (current_spend < budget) and (
            (current_spend + estimated_cost_usd) <= budget
        )
        return BudgetStatus(
            allowed=allowed,
            monthly_budget_usd=budget,
            current_spend_usd=current_spend,
            remaining_usd=remaining,
            spend_month=month,
        )

    async def record_spend(
        self,
        session: AsyncSession,
        team_id: uuid.UUID,
        cost_usd: Decimal,
        now: Optional[datetime] = None,
    ) -> Decimal:
        """Atomically increment the team's monthly spend, resetting on month rollover."""
        month = get_current_month(now)
        cost = max(Decimal("0"), Decimal(cost_usd))

        stmt = (
            update(Team)
            .where(Team.id == team_id)
            .values(
                current_month_spend_usd=case(
                    (Team.spend_month == month, Team.current_month_spend_usd + cost),
                    else_=cost,
                ),
                spend_month=month,
            )
        )
        await session.execute(stmt)
        await session.flush()

        # Fetch updated spend cleanly across PostgreSQL and SQLite
        row = await session.execute(
            select(Team.current_month_spend_usd).where(Team.id == team_id)
        )
        updated = row.scalar_one_or_none()
        return Decimal(updated) if updated is not None else Decimal("0")
