import uuid
from datetime import datetime
from decimal import Decimal
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Integer, case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import generate_api_key, require_admin_key
from app.db.models import ApiKey, ProviderConfig, RequestLog, Team
from app.db.session import get_db_session

router = APIRouter(
    prefix="/v1/admin",
    tags=["admin"],
    dependencies=[Depends(require_admin_key)],
)


# ---------------------------------------------------------------------------
# Pydantic Schemas
# ---------------------------------------------------------------------------
class TeamCreate(BaseModel):
    name: str = Field(..., min_length=2, max_length=128)
    monthly_budget_usd: Decimal = Field(default=Decimal("100.00"), ge=Decimal("0"))
    rpm_limit: int = Field(default=60, ge=1)
    tpm_limit: int = Field(default=100000, ge=1)


class TeamUpdate(BaseModel):
    monthly_budget_usd: Optional[Decimal] = Field(default=None, ge=Decimal("0"))
    rpm_limit: Optional[int] = Field(default=None, ge=1)
    tpm_limit: Optional[int] = Field(default=None, ge=1)
    is_active: Optional[bool] = None


class TeamOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    monthly_budget_usd: Decimal
    current_month_spend_usd: Decimal
    spend_month: str
    rpm_limit: int
    tpm_limit: int
    is_active: bool
    created_at: datetime


class ApiKeyCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=128)
    expires_at: Optional[datetime] = None


class ApiKeyOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    team_id: uuid.UUID
    name: str
    key_prefix: str
    is_active: bool
    expires_at: Optional[datetime]
    last_used_at: Optional[datetime]
    created_at: datetime


class ApiKeyCreatedOut(ApiKeyOut):
    api_key: str  # Returned only once upon creation


class UsageSummaryRow(BaseModel):
    team_id: Optional[uuid.UUID]
    team_name: Optional[str]
    provider: str
    total_requests: int
    cache_hits: int
    fallbacks: int
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    total_cost_usd: Decimal
    avg_latency_ms: float


# ---------------------------------------------------------------------------
# Team Endpoints
# ---------------------------------------------------------------------------
@router.post("/teams", response_model=TeamOut, status_code=status.HTTP_201_CREATED)
async def create_team(
    payload: TeamCreate,
    db: AsyncSession = Depends(get_db_session),
) -> Team:
    existing = (
        await db.execute(select(Team).where(Team.name == payload.name))
    ).scalar_one_or_none()
    if existing is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Team '{payload.name}' already exists.",
        )

    team = Team(
        name=payload.name,
        monthly_budget_usd=payload.monthly_budget_usd,
        rpm_limit=payload.rpm_limit,
        tpm_limit=payload.tpm_limit,
    )
    db.add(team)
    await db.flush()
    await db.refresh(team)
    return team


@router.get("/teams", response_model=list[TeamOut])
async def list_teams(db: AsyncSession = Depends(get_db_session)) -> list[Team]:
    result = await db.execute(select(Team).order_by(Team.created_at.desc()))
    return list(result.scalars().all())


@router.patch("/teams/{team_id}", response_model=TeamOut)
async def update_team(
    team_id: uuid.UUID,
    payload: TeamUpdate,
    db: AsyncSession = Depends(get_db_session),
) -> Team:
    team = (await db.execute(select(Team).where(Team.id == team_id))).scalar_one_or_none()
    if team is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Team not found")

    for field_name, value in payload.model_dump(exclude_unset=True).items():
        setattr(team, field_name, value)
    await db.flush()
    await db.refresh(team)
    return team


# ---------------------------------------------------------------------------
# API Key Endpoints
# ---------------------------------------------------------------------------
@router.post(
    "/teams/{team_id}/keys",
    response_model=ApiKeyCreatedOut,
    status_code=status.HTTP_201_CREATED,
)
async def create_api_key(
    team_id: uuid.UUID,
    payload: ApiKeyCreate,
    db: AsyncSession = Depends(get_db_session),
) -> dict:
    team = (await db.execute(select(Team).where(Team.id == team_id))).scalar_one_or_none()
    if team is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Team not found")

    raw_key, key_prefix, key_hash = generate_api_key()
    api_key = ApiKey(
        team_id=team.id,
        name=payload.name,
        key_prefix=key_prefix,
        key_hash=key_hash,
        expires_at=payload.expires_at,
        is_active=True,
    )
    db.add(api_key)
    await db.flush()
    await db.refresh(api_key)

    return {
        **ApiKeyOut.model_validate(api_key).model_dump(),
        "api_key": raw_key,
    }


@router.get("/teams/{team_id}/keys", response_model=list[ApiKeyOut])
async def list_team_keys(
    team_id: uuid.UUID,
    db: AsyncSession = Depends(get_db_session),
) -> list[ApiKey]:
    result = await db.execute(
        select(ApiKey)
        .where(ApiKey.team_id == team_id)
        .order_by(ApiKey.created_at.desc())
    )
    return list(result.scalars().all())


@router.delete("/keys/{key_id}", status_code=status.HTTP_200_OK)
async def revoke_api_key(
    key_id: uuid.UUID,
    db: AsyncSession = Depends(get_db_session),
) -> dict:
    api_key = (
        await db.execute(select(ApiKey).where(ApiKey.id == key_id))
    ).scalar_one_or_none()
    if api_key is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="API key not found")

    api_key.is_active = False
    await db.flush()
    return {"id": str(key_id), "status": "revoked"}


# ---------------------------------------------------------------------------
# Usage & Provider Status Endpoints
# ---------------------------------------------------------------------------
@router.get("/usage", response_model=list[UsageSummaryRow])
async def get_usage_summary(
    team_id: Optional[uuid.UUID] = None,
    db: AsyncSession = Depends(get_db_session),
) -> list[UsageSummaryRow]:
    stmt = (
        select(
            RequestLog.team_id,
            Team.name.label("team_name"),
            RequestLog.provider_used.label("provider"),
            func.count(RequestLog.id).label("total_requests"),
            func.sum(case((RequestLog.cache_hit.is_(True), 1), else_=0)).label("cache_hits"),
            func.sum(case((RequestLog.fallback_used.is_(True), 1), else_=0)).label("fallbacks"),
            func.coalesce(func.sum(RequestLog.prompt_tokens), 0).label("prompt_tokens"),
            func.coalesce(func.sum(RequestLog.completion_tokens), 0).label("completion_tokens"),
            func.coalesce(func.sum(RequestLog.total_tokens), 0).label("total_tokens"),
            func.coalesce(func.sum(RequestLog.cost_usd), 0).label("total_cost_usd"),
            func.coalesce(func.avg(RequestLog.latency_ms), 0.0).label("avg_latency_ms"),
        )
        .outerjoin(Team, RequestLog.team_id == Team.id)
        .group_by(RequestLog.team_id, Team.name, RequestLog.provider_used)
    )
    if team_id is not None:
        stmt = stmt.where(RequestLog.team_id == team_id)

    rows = (await db.execute(stmt)).all()
    return [
        UsageSummaryRow(
            team_id=row.team_id,
            team_name=row.team_name,
            provider=row.provider,
            total_requests=int(row.total_requests or 0),
            cache_hits=int(row.cache_hits or 0),
            fallbacks=int(row.fallbacks or 0),
            prompt_tokens=int(row.prompt_tokens or 0),
            completion_tokens=int(row.completion_tokens or 0),
            total_tokens=int(row.total_tokens or 0),
            total_cost_usd=Decimal(row.total_cost_usd or 0),
            avg_latency_ms=round(float(row.avg_latency_ms or 0.0), 2),
        )
        for row in rows
    ]


@router.get("/providers")
async def get_providers_status(
    request: Request,
    db: AsyncSession = Depends(get_db_session),
) -> dict:
    configs = (
        await db.execute(select(ProviderConfig).order_by(ProviderConfig.priority.asc()))
    ).scalars().all()
    fallback_router = getattr(request.app.state, "fallback_router", None)
    breakers = fallback_router.get_circuit_breaker_states() if fallback_router else []
    return {
        "configured_providers": [
            {
                "name": c.name,
                "base_url": c.base_url,
                "default_model": c.default_model,
                "priority": c.priority,
                "is_enabled": c.is_enabled,
                "timeout_seconds": c.timeout_seconds,
                "max_retries": c.max_retries,
            }
            for c in configs
        ],
        "circuit_breakers": breakers,
    }
