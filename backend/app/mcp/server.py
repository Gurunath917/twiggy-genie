import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi.security import HTTPBearer
from mcp.server import MCPServer
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser, authorization_context
from mcp.server.auth.provider import AccessToken
from mcp.server.streamable_http import MCP_SESSION_ID_HEADER
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.types import ASGIApp, Receive, Scope, Send

from app.api.deps import get_current_user, get_current_user_id
from app.core.config import get_settings
from app.core.errors import AppError
from app.mcp.context import database_session
from app.mcp.tools import commerce_tools

MCP_PATH = "/mcp"
logger = logging.getLogger("twiggy_genie.mcp")
_bearer = HTTPBearer(auto_error=False)


class _SDKLogHandler(logging.Handler):
    """Keep SDK diagnostics without forwarding raw headers, session IDs or exceptions."""

    def emit(self, record: logging.LogRecord) -> None:
        logger.log(record.levelno, "MCP diagnostic from %s.%s", record.name, record.funcName)


def create_server() -> MCPServer:
    """Construct a fresh server without configuring root logging or starting tasks."""
    sdk_logger = logging.getLogger("mcp.server")
    sdk_logger.propagate = False
    if not any(isinstance(handler, _SDKLogHandler) for handler in sdk_logger.handlers):
        sdk_logger.addHandler(_SDKLogHandler(logging.WARNING))
    return MCPServer(get_settings().app_name, log_level=None, tools=commerce_tools())


async def _authenticated_scope(scope: Scope, server: MCPServer) -> Scope:
    request = Request(scope)
    credentials = None
    if len(request.headers.getlist("authorization")) == 1:
        credentials = await _bearer(request)
    user_id = get_current_user_id(credentials)
    async with database_session() as session:
        await get_current_user(user_id, session)

    # The SDK compares client, issuer and subject, so a renewed JWT is valid for
    # the same user. Never pass the actual bearer token into a long-lived task.
    settings = get_settings()
    principal = AuthenticatedUser(
        AccessToken(
            token="",
            client_id=settings.jwt_audience,
            scopes=[],
            subject=str(user_id),
            claims={"iss": settings.jwt_issuer},
        )
    )
    session_ids = request.headers.getlist(MCP_SESSION_ID_HEADER)
    if len(session_ids) > 1:
        raise AppError(400, "BAD_REQUEST", "Ambiguous MCP session identifier.")
    if session_ids:
        # mcp 2.4.1 masks an owner mismatch as 404. Read its authoritative
        # binding for our 403 contract, leaving expiry and removal to the SDK.
        owner = server.session_manager._session_owners.get(session_ids[0])
        if owner is not None and owner != authorization_context(principal):
            raise AppError(403, "FORBIDDEN", "MCP session belongs to another user.")

    return {
        **scope,
        "headers": [(k, v) for k, v in scope["headers"] if k.lower() != b"authorization"],
        "state": {**scope.get("state", {}), "mcp_user_id": user_id},
        "user": principal,
    }


class MCPTransport:
    """An exact ASGI route with a single-use SDK manager per FastAPI lifespan."""

    def __init__(self) -> None:
        self.server: MCPServer | None = None
        self._http: ASGIApp | None = None

    @asynccontextmanager
    async def run(self) -> AsyncIterator[None]:
        if self.server is not None:
            raise RuntimeError("MCP transport is already running.")
        server = create_server()
        http = server.streamable_http_app(
            streamable_http_path=MCP_PATH,
            stateless_http=False,
            transport_security=TransportSecuritySettings(
                allowed_hosts=[
                    "localhost", "localhost:*", "127.0.0.1", "127.0.0.1:*", "[::1]", "[::1]:*",
                ],
                allowed_origins=get_settings().cors_origins,
            ),
        )
        async with server.session_manager.run():
            self.server, self._http = server, http
            try:
                yield
            finally:
                self.server = self._http = None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if self.server is None or self._http is None:
            raise AppError(503, "SERVICE_UNAVAILABLE", "MCP transport is unavailable.")
        try:
            authenticated = await _authenticated_scope(scope, self.server)
        except AppError:
            raise
        except Exception:
            logger.error("Unexpected MCP authentication failure")
            raise AppError(500, "INTERNAL_ERROR", "An unexpected internal error occurred.") from None
        await self._http(authenticated, receive, send)
