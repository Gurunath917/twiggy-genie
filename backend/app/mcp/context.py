import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from uuid import UUID

import anyio
from mcp.server.mcpserver import Context
from mcp_types import CallToolResult, TextContent
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request

from app.core.errors import AppError, error_payload
from app.db.session import get_session_factory

logger = logging.getLogger("twiggy_genie.mcp")


@asynccontextmanager
async def database_session() -> AsyncIterator[AsyncSession]:
    """Leave transactions to Commerce services, including their session.begin()."""
    session = get_session_factory()()
    try:
        yield session
    finally:
        # The SDK can cancel a request or the entire session task group.
        with anyio.CancelScope(shield=True):
            await session.close()


def current_user_id(ctx: Context) -> UUID:
    """Read the current HTTP message, never connection state or tool arguments."""
    request = ctx.request_context.request
    if isinstance(request, Request):
        user_id = getattr(request.state, "mcp_user_id", None)
        if isinstance(user_id, UUID):
            return user_id
    raise AppError(401, "UNAUTHENTICATED", "Authentication required.")


async def run_commerce_tool(
    ctx: Context,
    operation: Callable[[UUID, AsyncSession], Awaitable[CallToolResult]],
) -> CallToolResult:
    """Run a future tool with a fresh session and return failures as MCP tool results."""
    try:
        user_id = current_user_id(ctx)
        async with database_session() as session:
            return await operation(user_id, session)
    except AppError as exc:
        payload = error_payload(exc.code, exc.message, exc.details)
    except Exception:
        logger.error("Unexpected MCP tool failure")
        payload = error_payload("INTERNAL_ERROR", "An unexpected internal error occurred.")

    return CallToolResult(
        is_error=True,
        structured_content=payload,
        content=[TextContent(type="text", text=json.dumps(payload))],
    )
