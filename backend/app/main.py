from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from starlette.types import ASGIApp, Receive, Scope, Send

from app.api.router import api_router
from app.core.config import get_settings
from app.core.errors import register_exception_handlers
from app.core.logging import configure_logging
from app.db.session import dispose_engine
from app.mcp.server import MCP_PATH, MCPTransport
from app.services.order_simulator import OrderStatusSimulator


def _cors(app: ASGIApp, *, origins: list[str]) -> ASGIApp:
    """Select the header policy before CORS handles preflight without routing."""
    rest = CORSMiddleware(
        app,
        allow_origins=origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=[
            "Authorization",
            "Content-Type",
            "Idempotency-Key",
            "X-Genie-Thread-Id",
            "X-Approval-Challenge",
        ],
    )
    mcp = CORSMiddleware(
        app,
        allow_origins=origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
        allow_headers=[
            "Authorization", "Content-Type", "Last-Event-ID", "Mcp-Method",
            "Mcp-Name", "Mcp-Protocol-Version", "Mcp-Session-Id",
        ],
        expose_headers=["Mcp-Session-Id"],
    )

    async def dispatch(scope: Scope, receive: Receive, send: Send) -> None:
        policy = mcp if scope.get("path") == MCP_PATH else rest
        await policy(scope, receive, send)

    return dispatch


@asynccontextmanager
async def lifespan(application: FastAPI) -> AsyncIterator[None]:
    """Run the SDK manager explicitly and stop it before disposing the DB engine."""
    settings = get_settings()
    logger = configure_logging(settings.log_level)
    logger.info(
        "Starting %s (env=%s, port=%s)",
        settings.app_name,
        settings.app_env,
        settings.api_port,
    )
    try:
        async with application.state.mcp.run():
            simulator = OrderStatusSimulator()
            application.state.order_simulator = simulator
            simulator.start()
            try:
                yield
            finally:
                await simulator.stop()
                application.state.order_simulator = None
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

    application.add_middleware(_cors, origins=settings.cors_origins)

    register_exception_handlers(application)
    application.include_router(api_router)
    application.state.mcp = MCPTransport()
    application.add_route(MCP_PATH, application.state.mcp, name="mcp", include_in_schema=False)
    return application


app = create_app()
