"""User-scoped chat transcript persistence and single-process concurrency guard.

Schema limitation: the existing ``chat_messages`` table has no ``session_id``
or ``tool_call_id`` columns. Therefore history loads bounded plain ``user`` and
``assistant`` text rows across the authenticated user's transcript in
deterministic chronological order, while ``tool`` rows store sanitized audit
summaries only and are never replayed as uncorrelated LLM tool messages.
"""

from __future__ import annotations

import json
import logging
import math
from collections.abc import Sequence
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import redact_sensitive_text
from app.models.chat import ChatMessage as ChatMessageRow

if TYPE_CHECKING:
    from app.agent.orchestrator import ToolAuditRecord
    from app.agent.types import ChatMessage

logger = logging.getLogger("twiggy_genie.chat")
MAX_HISTORY_MESSAGES = 20
MAX_HISTORY_CHARS = 8_000


_SENSITIVE_AUDIT_KEYS = frozenset(
    {
        "password",
        "passwd",
        "api_key",
        "apikey",
        "groq_api_key",
        "jwt_secret",
        "secret",
        "token",
        "access_token",
        "refresh_token",
        "authorization",
        "database_url",
    }
)
_SENSITIVE_AUDIT_SUFFIXES = ("_password", "_secret", "_token", "_api_key")


def _is_sensitive_audit_key(key: str) -> bool:
    normalized = key.strip().lower()
    return normalized in _SENSITIVE_AUDIT_KEYS or normalized.endswith(
        _SENSITIVE_AUDIT_SUFFIXES
    )


def _redact_json_value(value: object) -> object:
    """Recursively sanitize structured values without regex-editing JSON syntax.

    Preserves valid JSON types (dict, list, str, int, finite float, bool, None),
    escapes, backslashes, braces, and Unicode. Values under recognized sensitive
    keys are replaced with ``"[REDACTED]"``; string values pass through
    ``redact_sensitive_text()``. Arbitrary unlabeled PII is not guaranteed to
    be detected.
    """
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else "[NON_FINITE_FLOAT]"
    if isinstance(value, str):
        return redact_sensitive_text(value)
    if isinstance(value, dict):
        sanitized: dict[str, object] = {}
        for raw_key, raw_val in value.items():
            key_str = str(raw_key)
            safe_key = redact_sensitive_text(key_str)
            if _is_sensitive_audit_key(key_str) and raw_val is not None:
                sanitized[safe_key] = "[REDACTED]"
            else:
                sanitized[safe_key] = _redact_json_value(raw_val)
        return sanitized
    if isinstance(value, (list, tuple)):
        return [_redact_json_value(item) for item in value]
    return redact_sensitive_text(str(value))


def _sanitize_tool_audit_payload(record: ToolAuditRecord) -> dict[str, object]:
    raw_payload: dict[str, object] = {
        "status": record.status,
        "error_code": record.error_code,
        "summary": record.summary,
        "arguments": record.arguments,
    }
    sanitized = _redact_json_value(raw_payload)
    return sanitized if isinstance(sanitized, dict) else {"status": record.status}


def _compact_tool_audit_content(record: ToolAuditRecord) -> str:
    payload = _sanitize_tool_audit_payload(record)
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


async def load_recent_history(
    session: AsyncSession,
    user_id: UUID,
    *,
    max_messages: int = MAX_HISTORY_MESSAGES,
    max_chars: int = MAX_HISTORY_CHARS,
) -> list[ChatMessage]:
    """Load bounded chronological user/assistant text history for one user.

    Deterministic tie-breaking uses ``(created_at DESC, id DESC)`` for the
    bounded fetch, then reverses rows into chronological order. Historical
    ``tool`` rows are excluded from LLM replay because ``chat_messages`` stores
    no ``tool_call_id`` correlation column.
    """
    from app.agent.prompts import sanitize_history_messages
    from app.agent.types import AssistantMessage, UserMessage

    if max_messages <= 0 or max_chars <= 0:
        return []
    stmt = (
        select(ChatMessageRow.role, ChatMessageRow.content)
        .where(
            ChatMessageRow.user_id == user_id,
            ChatMessageRow.role.in_(("user", "assistant")),
        )
        .order_by(ChatMessageRow.created_at.desc(), ChatMessageRow.id.desc())
        .limit(max_messages)
    )
    rows = (await session.execute(stmt)).all()
    ordered: list[ChatMessage] = []
    for role, content in reversed(rows):
        if not isinstance(content, str):
            continue
        if role == "user":
            ordered.append(UserMessage(content=content))
        elif role == "assistant":
            ordered.append(AssistantMessage(content=content, tool_calls=[]))
    return sanitize_history_messages(
        ordered, max_messages=max_messages, max_chars=max_chars
    )


async def persist_chat_turn(
    session: AsyncSession,
    user_id: UUID,
    *,
    user_message: str,
    assistant_message: str | None,
    tool_records: Sequence[ToolAuditRecord],
    supersede_open_challenges: bool = False,
    approval_idempotency: dict[str, object] | None = None,
    approval_challenge: dict[str, object] | None = None,
    order_constraints_payload: dict[str, object] | None = None,
) -> None:
    """Persist one completed or interrupted user turn inside a short transaction.

    Persists only redacted public text and sanitized tool audit summaries —
    never provider reasoning, discarded provisional model text, JWTs, API keys,
    or raw exception traces. Server-owned ``__approval_challenge`` rows (inserted
    last so their ``id`` exceeds this turn's user/assistant rows) and
    ``__approval_idempotency`` rows are excluded from LLM history replay.
    """
    async with session.begin():
        if supersede_open_challenges:
            await session.execute(
                text(
                    """
                    UPDATE chat_messages
                    SET tool_payload = jsonb_set(
                        tool_payload,
                        '{status}',
                        to_jsonb(CAST('superseded' AS text)),
                        false
                    )
                    WHERE user_id = :uid
                      AND role = 'tool'
                      AND tool_name = '__approval_challenge'
                      AND tool_payload->>'status' = 'open'
                    """
                ),
                {"uid": user_id},
            )
        rows: list[ChatMessageRow] = [
            ChatMessageRow(
                user_id=user_id,
                role="user",
                content=redact_sensitive_text(user_message),
                tool_name=None,
                tool_payload=None,
            )
        ]
        for record in tool_records:
            rows.append(
                ChatMessageRow(
                    user_id=user_id,
                    role="tool",
                    content=_compact_tool_audit_content(record),
                    tool_name=record.tool[:64],
                    tool_payload=_sanitize_tool_audit_payload(record),
                )
            )
        if assistant_message is not None:
            rows.append(
                ChatMessageRow(
                    user_id=user_id,
                    role="assistant",
                    content=redact_sensitive_text(assistant_message),
                    tool_name=None,
                    tool_payload=None,
                )
            )
        if approval_idempotency is not None:
            rows.append(
                ChatMessageRow(
                    user_id=user_id,
                    role="tool",
                    content='{"kind":"approval_idempotency"}',
                    tool_name="__approval_idempotency",
                    tool_payload=_redact_json_value(approval_idempotency),  # type: ignore[arg-type]
                )
            )
        if order_constraints_payload is not None:
            rows.append(
                ChatMessageRow(
                    user_id=user_id,
                    role="tool",
                    content='{"kind":"order_constraints"}',
                    tool_name="__order_constraints",
                    tool_payload=_redact_json_value(order_constraints_payload),  # type: ignore[arg-type]
                )
            )
        if approval_challenge is not None:
            rows.append(
                ChatMessageRow(
                    user_id=user_id,
                    role="tool",
                    content='{"kind":"approval_challenge"}',
                    tool_name="__approval_challenge",
                    tool_payload=_redact_json_value(approval_challenge),  # type: ignore[arg-type]
                )
            )
        session.add_all(rows)


class ChatConcurrencyGuard:
    """Process-local guard rejecting overlapping chat turns for the same user.

    Single-process limitation: this guard does not coordinate across multiple
    worker processes or replicas. Authoritative concurrency safety for cart and
    order state continues to live in PostgreSQL transactions and row locks.
    """

    def __init__(self) -> None:
        self._active_users: set[UUID] = set()

    def try_acquire(self, user_id: UUID) -> bool:
        if user_id in self._active_users:
            return False
        self._active_users.add(user_id)
        return True

    def release(self, user_id: UUID) -> None:
        self._active_users.discard(user_id)

    @property
    def active_count(self) -> int:
        return len(self._active_users)


__all__ = [
    "ChatConcurrencyGuard",
    "load_recent_history",
    "persist_chat_turn",
]
