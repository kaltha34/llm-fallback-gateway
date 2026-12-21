import logging

from fastapi import APIRouter, Request, status
from fastapi.responses import JSONResponse
from sqlalchemy import text

from app.db.session import get_session_factory

logger = logging.getLogger(__name__)
router = APIRouter(tags=["health"])


@router.get("/health")
async def health() -> dict:
    """Liveness probe."""
    return {"status": "ok"}


@router.get("/ready")
async def ready(request: Request) -> JSONResponse:
    """Readiness probe verifying PostgreSQL and Redis connectivity."""
    checks: dict[str, str] = {"database": "ok", "redis": "ok"}
    is_ready = True

    # Check PostgreSQL
    try:
        session_factory = get_session_factory()
        async with session_factory() as session:
            await session.execute(text("SELECT 1"))
    except Exception as exc:
        logger.error("Readiness DB check failed: %s", exc)
        checks["database"] = f"error: {exc.__class__.__name__}"
        is_ready = False

    # Check Redis
    redis_client = getattr(request.app.state, "redis", None)
    if redis_client is None:
        checks["redis"] = "error: not_initialized"
        is_ready = False
    else:
        try:
            await redis_client.ping()
        except Exception as exc:
            logger.error("Readiness Redis check failed: %s", exc)
            checks["redis"] = f"error: {exc.__class__.__name__}"
            is_ready = False

    http_status = status.HTTP_200_OK if is_ready else status.HTTP_503_SERVICE_UNAVAILABLE
    return JSONResponse(
        status_code=http_status,
        content={"status": "ready" if is_ready else "degraded", "checks": checks},
    )
