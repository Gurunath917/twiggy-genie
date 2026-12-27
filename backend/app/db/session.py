from collections.abc import AsyncIterator

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.core.config import get_settings
from app.db.connect import prepare_asyncpg_url_and_connect_args

_engine: AsyncEngine | None = None
_session_factory: async_sessionmaker[AsyncSession] | None = None


def get_engine() -> AsyncEngine:
    """Lazily create and return the async SQLAlchemy engine."""
    global _engine
    if _engine is None:
        settings = get_settings()
        db_url, connect_args = prepare_asyncpg_url_and_connect_args(
            settings.database_url.get_secret_value(),
            db_ssl_mode=settings.db_ssl_mode,
            db_ssl_root_cert=settings.db_ssl_root_cert,
        )
        _engine = create_async_engine(
            db_url,
            connect_args=connect_args,
            pool_pre_ping=True,
            pool_size=settings.db_pool_size,
            max_overflow=settings.db_max_overflow,
            echo=settings.sql_echo,
        )
    return _engine


def get_session_factory() -> async_sessionmaker[AsyncSession]:
    """Lazily create and return the async session factory."""
    global _session_factory
    if _session_factory is None:
        _session_factory = async_sessionmaker(
            bind=get_engine(),
            class_=AsyncSession,
            expire_on_commit=False,
        )
    return _session_factory


async def get_db() -> AsyncIterator[AsyncSession]:
    """Yield an async database session for request-scoped service calls."""
    session_factory = get_session_factory()
    async with session_factory() as session:
        yield session


async def dispose_engine() -> None:
    """Dispose the lazy async engine and reset session factory state."""
    global _engine, _session_factory
    if _engine is not None:
        await _engine.dispose()
    _engine = None
    _session_factory = None


def reset_db_state() -> None:
    """Clear cached settings when no active engine exists; refuse to abandon an undisposed engine."""
    global _session_factory
    if _engine is not None:
        raise RuntimeError(
            "Cannot reset_db_state() while an AsyncEngine is active; call dispose_engine() first."
        )
    _session_factory = None
    get_settings.cache_clear()


async def reset_db_state_async() -> None:
    """Dispose any active engine first, then clear cached settings."""
    await dispose_engine()
    reset_db_state()
