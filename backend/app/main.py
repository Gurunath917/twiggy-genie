from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.router import api_router
from app.core.config import get_settings
from app.core.errors import register_exception_handlers
from app.core.logging import configure_logging
from app.db.session import dispose_engine


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    """Validate settings on startup and dispose lazy DB engine on shutdown."""
    settings = get_settings()
    logger = configure_logging(settings.log_level)
    logger.info(
        "Starting %s (env=%s, port=%s)",
        settings.app_name,
        settings.app_env,
        settings.api_port,
    )
    try:
        yield
    finally:
        await dispose_engine()
        logger.info("Shutdown complete for %s", settings.app_name)


def create_app() -> FastAPI:
    """Create and configure the Twiggy Genie FastAPI application."""
    settings = get_settings()
    configure_logging(settings.log_level)

    application = FastAPI(
        title=settings.app_name,
        lifespan=lifespan,
    )

    application.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type"],
    )

    register_exception_handlers(application)
    application.include_router(api_router)
    return application


app = create_app()
