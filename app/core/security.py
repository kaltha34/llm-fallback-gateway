import hashlib
import hmac
import secrets
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

from fastapi import Depends, Header, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.config import Settings, get_settings
from app.db.models import ApiKey, Team
from app.db.session import get_db_session


def hash_api_key(raw_key: str) -> str:
    """Compute SHA-256 hex digest of an API key."""
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def generate_api_key(prefix: str = "lgw_live_") -> tuple[str, str, str]:
    """Generate a new API key and return (raw_key, key_prefix, key_hash)."""
    token = secrets.token_urlsafe(32)
    raw_key = f"{prefix}{token}"
    key_prefix = raw_key[:16]
    key_hash = hash_api_key(raw_key)
    return raw_key, key_prefix, key_hash


@dataclass
class AuthContext:
    team: Team
    api_key: ApiKey


def _extract_bearer_token(
    authorization: Optional[str], x_api_key: Optional[str]
) -> Optional[str]:
    if authorization:
        parts = authorization.strip().split(" ", 1)
        if len(parts) == 2 and parts[0].lower() == "bearer":
            return parts[1].strip()
    if x_api_key:
        return x_api_key.strip()
    return None


async def authenticate_api_key(
    authorization: Optional[str] = Header(default=None, alias="Authorization"),
    x_api_key: Optional[str] = Header(default=None, alias="X-API-Key"),
    db: AsyncSession = Depends(get_db_session),
) -> AuthContext:
    """Validate API key from Authorization Bearer or X-API-Key header."""
    raw_key = _extract_bearer_token(authorization, x_api_key)
    if not raw_key:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={
                "error": {
                    "message": "Missing API key. Provide 'Authorization: Bearer <key>' or 'X-API-Key'.",
                    "type": "authentication_error",
                }
            },
        )

    key_hash = hash_api_key(raw_key)
    stmt = (
        select(ApiKey)
        .options(selectinload(ApiKey.team))
        .where(ApiKey.key_hash == key_hash)
    )
    result = await db.execute(stmt)
    api_key = result.scalar_one_or_none()

    if api_key is None or not api_key.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={
                "error": {
                    "message": "Invalid or revoked API key.",
                    "type": "authentication_error",
                }
            },
        )

    now = datetime.now(timezone.utc)
    if api_key.expires_at is not None:
        expires_at = api_key.expires_at
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
        if expires_at <= now:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail={
                    "error": {
                        "message": "API key has expired.",
                        "type": "authentication_error",
                    }
                },
            )

    if api_key.team is None or not api_key.team.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "error": {
                    "message": "Associated team is inactive.",
                    "type": "permission_error",
                }
            },
        )

    api_key.last_used_at = now
    await db.flush()
    return AuthContext(team=api_key.team, api_key=api_key)


async def require_admin_key(
    x_admin_key: Optional[str] = Header(default=None, alias="X-Admin-Key"),
    authorization: Optional[str] = Header(default=None, alias="Authorization"),
    settings: Settings = Depends(get_settings),
) -> str:
    """Validate admin API key for management endpoints."""
    candidate = x_admin_key or _extract_bearer_token(authorization, None)
    if not candidate or not hmac.compare_digest(candidate, settings.admin_api_key):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={
                "error": {
                    "message": "Invalid or missing admin API key.",
                    "type": "authentication_error",
                }
            },
        )
    return candidate
