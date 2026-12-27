from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from app.api.router import api_router
from app.core.config import get_settings
from app.core.errors import error_payload, register_exception_handlers
from app.core.logging import configure_logging
from app.db.session import dispose_engine
from app.mcp.server import MCP_PATH, MCPTransport
from app.services.order_simulator import OrderStatusSimulator

_RESERVED_PREFIXES = ("api", "mcp", "docs", "redoc", "openapi.json")


def _register_spa_routes(application: FastAPI, dist_dir: str) -> None:
    """Serve the built React SPA and deep-link fallback without shadowing API/MCP routes."""
    root = Path(dist_dir).resolve()
    index_file = (root / "index.html").resolve()
    if not root.is_dir() or not index_file.is_file():
        raise RuntimeError(
            "FRONTEND_DIST_DIR is configured but does not contain a built index.html."
        )

    @application.get("/", include_in_schema=False)
    @application.head("/", include_in_schema=False)
    async def serve_spa_root() -> FileResponse:
        return FileResponse(index_file, headers={"Cache-Control": "no-cache"})

    @application.api_route(
        "/{full_path:path}",
        methods=["GET", "HEAD"],
        include_in_schema=False,
    )
    async def serve_spa_path(request: Request, full_path: str):
        first_segment = full_path.split("/", 1)[0].lower()
        if first_segment in _RESERVED_PREFIXES:
            return JSONResponse(
                status_code=404,
                content=error_payload("NOT_FOUND", "Not found.", {}),
            )
        if "\x00" in full_path or "\\" in full_path:
            return JSONResponse(
                status_code=404,
                content=error_payload("NOT_FOUND", "Not found.", {}),
            )
        candidate = (root / full_path).resolve()
        if not candidate.is_relative_to(root):
            return JSONResponse(
                status_code=404,
                content=error_payload("NOT_FOUND", "Not found.", {}),
            )
        if candidate.is_file():
            headers = (
                {"Cache-Control": "public, max-age=31536000, immutable"}
                if full_path.startswith("assets/")
                else {"Cache-Control": "no-cache"}
            )
            return FileResponse(candidate, headers=headers)
        # Missing file-extension assets (e.g. .js/.css/.png) must return 404, not index.html.
        if "." in Path(full_path).name:
            return JSONResponse(
                status_code=404,
                content=error_payload("NOT_FOUND", "Not found.", {}),
            )
        return FileResponse(index_file, headers={"Cache-Control": "no-cache"})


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
        settings.effective_port(),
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
    if settings.frontend_dist_dir:
        _register_spa_routes(application, settings.frontend_dist_dir)
    return application


app = create_app()
