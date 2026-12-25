"""Authenticated Server-Sent Events endpoint for the Twiggy Genie agent.

Chat turns use buffered orchestration completions: tool progress and verified
state-change events emit as each tool finishes, and final verified assistant
text emits through ``message_delta`` after orchestration safety validation.
Chat requests never record backend order consent.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

import anyio
from fastapi import APIRouter, Depends, Request, status
from fastapi.responses import StreamingResponse

from app.api.deps import get_current_user, get_current_user_id
from app.core.errors import AppError, error_payload
from app.core.logging import redact_sensitive_text
from app.db.errors import is_db_connectivity_error
from app.db.session import get_session_factory
from app.schemas.chat import ChatRequest
from app.services.chat_service import (
    ChatConcurrencyGuard,
    load_recent_history,
    persist_chat_turn,
)

if TYPE_CHECKING:
    from app.agent import AgentEvent, LLMClient, MCPToolExecutor, TurnCompletedEvent

logger = logging.getLogger("twiggy_genie.chat")
router = APIRouter(tags=["chat"])

MAX_SSE_QUEUE_SIZE = 64
_SSE_HEADERS = {
    "Cache-Control": "no-cache, no-transform",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
}
_DEFAULT_CHAT_GUARD = ChatConcurrencyGuard()
_SENTINEL = object()


def _reject_query_params(request: Request) -> None:
    if request.query_params:
        raise AppError(
            status_code=422,
            code="VALIDATION",
            message="Unsupported query parameter.",
            details={},
        )


def _format_sse(event_name: str, data: dict[str, Any]) -> bytes:
    payload = json.dumps(
        data, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )
    return f"event: {event_name}\ndata: {payload}\n\n".encode("utf-8")


def _get_chat_guard(request: Request) -> ChatConcurrencyGuard:
    guard = getattr(request.app.state, "chat_guard", None)
    return guard if isinstance(guard, ChatConcurrencyGuard) else _DEFAULT_CHAT_GUARD


def _resolve_llm_client(request: Request) -> tuple[LLMClient, bool]:
    """Return ``(client, owns_client)``; externally supplied clients stay open."""
    from app.agent import build_llm_client

    injected = getattr(request.app.state, "chat_llm_client", None)
    if injected is not None:
        return injected, False
    return build_llm_client(), True


def _resolve_tool_executor(request: Request) -> MCPToolExecutor:
    from app.agent import InProcessMCPExecutor

    injected = getattr(request.app.state, "chat_tool_executor", None)
    if injected is not None:
        return injected
    return InProcessMCPExecutor()


def _map_agent_event(event: AgentEvent, *, turn_id: str) -> tuple[str, dict[str, Any]]:
    from app.agent import (
        CartUpdatedEvent,
        ConfirmationCreatedEvent,
        MessageDeltaEvent,
        OrderUpdatedEvent,
        ToolCallEvent,
        ToolResultEvent,
        TurnCompletedEvent,
        TurnErrorEvent,
    )

    if isinstance(event, MessageDeltaEvent):
        return "message_delta", {"text": event.text}
    if isinstance(event, ToolCallEvent):
        return "tool_call", {"tool": event.tool, "args": event.args}
    if isinstance(event, ToolResultEvent):
        body: dict[str, Any] = {
            "tool": event.tool,
            "ok": event.ok,
            "status": event.status,
            "summary": event.summary,
        }
        if event.error_code is not None:
            body["error_code"] = event.error_code
        return "tool_result", body
    if isinstance(event, CartUpdatedEvent):
        return "cart_updated", event.cart
    if isinstance(event, OrderUpdatedEvent):
        return "order_updated", event.order
    if isinstance(event, ConfirmationCreatedEvent):
        return "confirmation_created", event.confirmation
    if isinstance(event, TurnErrorEvent):
        return "error", error_payload(event.code, event.message, event.details)
    assert isinstance(event, TurnCompletedEvent)
    return "done", {
        "turn_id": turn_id,
        "tool_calls": event.tool_calls,
        "outcome": event.outcome,
        "response_mode": event.response_mode,
    }


async def _persist_safely(
    user_id: UUID,
    *,
    user_message: str,
    assistant_message: str | None,
    tool_records: list[Any],
) -> None:
    """Persist transcript in a fresh short-lived session without failing commerce."""
    try:
        async with get_session_factory()() as session:
            await persist_chat_turn(
                session,
                user_id,
                user_message=user_message,
                assistant_message=assistant_message,
                tool_records=tool_records,
            )
    except Exception:
        # Never rerun an agent turn or mask verified commerce outcomes on failure.
        logger.error("Chat transcript persistence failed")


@router.post(
    "/chat",
    status_code=status.HTTP_200_OK,
    responses={
        200: {
            "description": "Server-Sent Events stream for the authenticated chat turn.",
            "content": {"text/event-stream": {}},
        }
    },
)
async def chat_turn(
    request: Request,
    payload: ChatRequest,
    user_id: UUID = Depends(get_current_user_id),
) -> StreamingResponse:
    """Execute one bounded Genie agent turn and stream structured SSE events."""
    from app.agent import (
        AgentContext,
        GenieOrchestrator,
        ProfileDigest,
        ToolAuditRecord,
        ToolResultEvent,
        TurnCompletedEvent,
    )

    _reject_query_params(request)

    # Validate user existence, profile, and bounded history in a short-lived
    # session BEFORE opening the SSE response. No DB session is held across LLM calls.
    try:
        async with get_session_factory()() as session:
            user = await get_current_user(user_id, session)
            profile_digest = ProfileDigest.from_user_profile(
                user.profile, {a.allergen_code for a in user.user_allergens}
            )
            history = await load_recent_history(session, user_id)
    except AppError:
        raise
    except Exception as exc:
        if is_db_connectivity_error(exc):
            raise AppError(
                status_code=503,
                code="DATABASE_UNAVAILABLE",
                message="Database connectivity check failed.",
                details={},
            ) from exc
        raise

    guard = _get_chat_guard(request)
    if not guard.try_acquire(user_id):
        raise AppError(
            status_code=409,
            code="CONFLICT",
            message="A chat turn is already in progress for this user.",
            details={},
        )

    try:
        llm_client, owns_client = _resolve_llm_client(request)
        tool_executor = _resolve_tool_executor(request)
        orchestrator = GenieOrchestrator(llm_client, tool_executor)
        context = AgentContext(
            user_id=user_id,
            profile=profile_digest,
            user_message=payload.message,
            history=tuple(history),
        )
    except Exception:
        guard.release(user_id)
        logger.error("Chat orchestrator initialization failed")
        raise AppError(
            status_code=500,
            code="INTERNAL_ERROR",
            message="An unexpected internal error occurred.",
            details={},
        ) from None

    turn_id = str(uuid4())
    queue: asyncio.Queue[bytes | object] = asyncio.Queue(maxsize=MAX_SSE_QUEUE_SIZE)

    async def _stream_events() -> AsyncIterator[bytes]:
        terminal_sent = False
        # At-most-once persistence attempt guard: prevents duplicate writes when
        # cancellation fires during normal persistence. Ambiguous or failed
        # commits are never retried and may leave transcript rows missing.
        persist_attempted = False
        observed_tools: list[Any] = []
        done_event: TurnCompletedEvent | None = None
        completed_result = None

        async def _enqueue(event_name: str, data: dict[str, Any]) -> None:
            await queue.put(_format_sse(event_name, data))

        async def _on_event(event: AgentEvent) -> None:
            nonlocal done_event
            if isinstance(event, ToolResultEvent):
                # Record completed tool attempts as they happen so a mid-turn
                # disconnect still preserves a sanitized audit record.
                observed_tools.append(
                    ToolAuditRecord(
                        tool=event.tool,
                        arguments={},
                        status=event.status,
                        error_code=event.error_code,
                        summary=event.summary,
                    )
                )
            if isinstance(event, TurnCompletedEvent):
                # Hold terminal done until transcript persistence attempts finish.
                done_event = event
                return
            event_name, body = _map_agent_event(event, turn_id=turn_id)
            await _enqueue(event_name, body)

        async def _producer() -> None:
            nonlocal completed_result, observed_tools, persist_attempted, terminal_sent
            cancelled = False
            try:
                completed_result = await orchestrator.run_turn(
                    context, on_event=_on_event
                )
                observed_tools = list(completed_result.tool_records)
                persist_attempted = True
                await _persist_safely(
                    user_id,
                    user_message=payload.message,
                    assistant_message=completed_result.final_text,
                    tool_records=observed_tools,
                )
                if not terminal_sent:
                    terminal_sent = True
                    if done_event is not None:
                        name, body = _map_agent_event(done_event, turn_id=turn_id)
                    else:
                        name, body = "done", {
                            "turn_id": turn_id,
                            "tool_calls": completed_result.tool_call_count,
                            "outcome": completed_result.outcome,
                            "response_mode": completed_result.response_mode,
                        }
                    await _enqueue(name, body)
            except asyncio.CancelledError:
                cancelled = True
                if observed_tools and not persist_attempted:
                    persist_attempted = True
                    with anyio.CancelScope(shield=True):
                        await _persist_safely(
                            user_id,
                            user_message=payload.message,
                            assistant_message=(
                                "Turn was interrupted before completion. "
                                "Check your current cart or order status for any "
                                "completed actions."
                            ),
                            tool_records=observed_tools,
                        )
                raise
            except Exception:
                logger.error("Unexpected chat turn failure")
                if not terminal_sent:
                    await _enqueue(
                        "error",
                        error_payload(
                            "INTERNAL_ERROR",
                            redact_sensitive_text("An unexpected internal error occurred."),
                            {},
                        ),
                    )
                    terminal_sent = True
                    await _enqueue(
                        "done",
                        {
                            "turn_id": turn_id,
                            "tool_calls": len(observed_tools),
                            "outcome": "provider_error",
                            "response_mode": "general",
                        },
                    )
            finally:
                # Never block on a full queue when cancelled during client disconnect.
                if not cancelled:
                    try:
                        queue.put_nowait(_SENTINEL)
                    except asyncio.QueueFull:
                        try:
                            queue.get_nowait()
                        except asyncio.QueueEmpty:
                            pass
                        queue.put_nowait(_SENTINEL)

        producer = asyncio.create_task(_producer())
        try:
            while True:
                if await request.is_disconnected():
                    break
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=0.5)
                except asyncio.TimeoutError:
                    continue
                if item is _SENTINEL:
                    break
                yield item  # type: ignore[misc]
        finally:
            if not producer.done():
                producer.cancel()
            with anyio.CancelScope(shield=True):
                await asyncio.gather(producer, return_exceptions=True)
                if owns_client and hasattr(llm_client, "aclose"):
                    await llm_client.aclose()
            guard.release(user_id)

    return StreamingResponse(
        _stream_events(),
        media_type="text/event-stream",
        headers=_SSE_HEADERS,
    )


__all__ = ["MAX_SSE_QUEUE_SIZE", "router"]
