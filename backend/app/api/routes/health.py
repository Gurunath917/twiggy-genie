import asyncio
import contextlib

from fastapi import APIRouter, Request
from sqlalchemy import text

from app.core.config import get_settings
from app.core.errors import AppError
from app.db.errors import is_db_connectivity_error
from app.db.session import get_db, get_session_factory

router = APIRouter(tags=["health"])


@router.get("/health")
async def health() -> dict[str, str]:
    """Liveness check that does not access the database."""
    return {"status": "ok"}


@router.get("/health/db")
async def health_db(request: Request) -> dict[str, str]:
    """Readiness check executing a bounded read-only SELECT 1."""
    settings = get_settings()
    override = request.app.dependency_overrides.get(get_db)

    async def _probe() -> None:
        if override is not None:
            gen = override()
            async with contextlib.aclosing(gen):
                session = await gen.__anext__()
                await session.execute(text("SELECT 1"))
        else:
            session_factory = get_session_factory()
            async with session_factory() as session:
                await session.execute(text("SELECT 1"))

    try:
        await asyncio.wait_for(_probe(), timeout=settings.db_health_timeout_seconds)
    except Exception as exc:
        if is_db_connectivity_error(exc):
            raise AppError(
                status_code=503,
                code="DATABASE_UNAVAILABLE",
                message="Database connectivity check failed.",
                details={},
            ) from exc
        raise

    return {"status": "ok"}
