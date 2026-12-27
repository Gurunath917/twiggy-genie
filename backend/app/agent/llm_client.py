"""Provider-independent async chat-completion client for the Genie agent.

The client speaks the OpenAI-compatible chat-completions protocol (the
developer-selected free-tier endpoint is Groq's compatibility surface) using
the project's existing httpx dependency. It performs no commerce actions and
never executes tools; parsed tool calls are returned to orchestration as
validated candidates only.

Free-tier quota policy: zero automatic retries (httpx performs a single
attempt per request), no retries of partially streamed responses, no fallback
providers and no silent model substitution.

Trust boundary: injected ``http_client`` and ``transport`` objects are trusted
application dependencies (never user-controlled input). Even with an injected
client, every request explicitly targets the validated configured endpoint URL,
disables redirects, disables client-level auth handlers, applies the configured
timeout, and sets the configured bearer ``Authorization`` header.
"""

import json
import logging
import math
from collections.abc import AsyncIterator, Sequence
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Literal

import httpx
from pydantic import SecretStr, ValidationError

from app.agent.types import (
    ChatMessage,
    CompletionResult,
    StreamCompleted,
    StreamEvent,
    TextDelta,
    ToolCall,
    ToolResultMessage,
    ToolSpec,
    UsageStats,
    serialize_chat_messages,
    serialize_tool_specs,
)
from app.core.config import (
    normalize_llm_api_key,
    validate_llm_base_url,
    validate_llm_max_completion_tokens,
    validate_llm_model,
    validate_llm_timeout_seconds,
)
from app.core.logging import redact_sensitive_text

logger = logging.getLogger("twiggy_genie.agent")

CHAT_COMPLETIONS_PATH = "/chat/completions"
MAX_TOOL_IDENTIFIER_LENGTH = 128

CATEGORY_MISSING_CONFIGURATION = "MISSING_CONFIGURATION"
CATEGORY_AUTHENTICATION = "AUTHENTICATION"
CATEGORY_RATE_LIMITED = "RATE_LIMITED"
CATEGORY_TIMEOUT = "TIMEOUT"
CATEGORY_CONNECTION = "CONNECTION"
CATEGORY_PROVIDER_SERVER = "PROVIDER_SERVER"
CATEGORY_INVALID_RESPONSE = "INVALID_RESPONSE"
CATEGORY_STREAM_INTERRUPTED = "STREAM_INTERRUPTED"
CATEGORY_TRUNCATED = "TRUNCATED"
CATEGORY_INVALID_TOOL_CALL = "INVALID_TOOL_CALL"
CATEGORY_UNKNOWN_TOOL = "UNKNOWN_TOOL"

_RATE_LIMIT_HEADERS = (
    "x-ratelimit-limit-requests",
    "x-ratelimit-remaining-requests",
    "x-ratelimit-reset-requests",
    "x-ratelimit-limit-tokens",
    "x-ratelimit-remaining-tokens",
    "x-ratelimit-reset-tokens",
)


class LLMError(Exception):
    """Sanitized provider failure with a stable category and quota metadata."""

    def __init__(
        self,
        category: str,
        message: str,
        *,
        status_code: int | None = None,
        retry_after: float | None = None,
        quota: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.category = category
        self.message = message
        self.status_code = status_code
        self.retry_after = retry_after
        self.quota = dict(quota) if quota else {}


def _fail(category: str, message: str, **kwargs: Any) -> LLMError:
    """Build a sanitized provider error, logging only its category metadata."""
    error = LLMError(category, message, **kwargs)
    logger.error(
        "LLM provider failure category=%s status=%s retry_after=%s",
        category,
        error.status_code,
        error.retry_after,
    )
    return error


def _sanitize_identifier(value: str) -> str:
    redacted = redact_sensitive_text(value)[:64]
    return "".join(" " if ord(ch) < 32 or ord(ch) == 127 else ch for ch in redacted)


class _StrictJsonError(ValueError):
    """Internal signal carrying a machine-readable strict JSON rejection code."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise _StrictJsonError("duplicate_key")
        result[key] = value
    return result


def _reject_non_finite(_value: str) -> Any:
    raise _StrictJsonError("non_finite_number")


def _parse_finite_float(value: str) -> float:
    parsed = float(value)
    if not math.isfinite(parsed):
        raise _StrictJsonError("non_finite_number")
    return parsed


def _loads_strict_json(raw: str) -> Any:
    """Parse JSON while rejecting duplicate keys, NaN/Infinity, and overflow."""
    try:
        return json.loads(
            raw,
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_non_finite,
            parse_float=_parse_finite_float,
        )
    except _StrictJsonError:
        raise
    except (json.JSONDecodeError, ValueError):
        raise _StrictJsonError("malformed_json") from None


def _parse_tool_arguments(raw: Any) -> dict[str, Any]:
    """Strictly parse provider tool arguments into a JSON object."""
    if raw is None:
        return {}
    if not isinstance(raw, str):
        raise _StrictJsonError("non_string_arguments")
    if not raw.strip():
        return {}
    parsed = _loads_strict_json(raw)
    if not isinstance(parsed, dict):
        raise _StrictJsonError("non_object_arguments")
    return parsed


def _tool_issue_error(
    *,
    code: str,
    tool_id: str | None = None,
    tool_name: str | None = None,
    finish_reason: str | None = None,
) -> LLMError:
    if finish_reason == "length":
        return _fail(
            CATEGORY_TRUNCATED,
            "Provider completion was truncated before finishing.",
        )
    suffix_parts = []
    if tool_id:
        suffix_parts.append(f"tool_call_id={_sanitize_identifier(tool_id)}")
    if tool_name:
        suffix_parts.append(f"tool={_sanitize_identifier(tool_name)}")
    message = f"Provider returned an invalid tool call ({code})."
    if suffix_parts:
        message += " " + "; ".join(suffix_parts) + "."
    return _fail(CATEGORY_INVALID_TOOL_CALL, message)


def _validate_tool_call_type(raw: dict[str, Any], *, finish_reason: str | None) -> None:
    if "type" in raw and raw["type"] is not None:
        call_type = raw["type"]
        if not isinstance(call_type, str) or call_type != "function":
            raw_id = raw.get("id")
            raise _tool_issue_error(
                code="unsupported_tool_call_type",
                tool_id=raw_id if isinstance(raw_id, str) else None,
                finish_reason=finish_reason,
            )


def _build_tool_call(
    *,
    call_id: str,
    name: str,
    arguments: dict[str, Any],
    finish_reason: str | None,
) -> ToolCall:
    if len(call_id) > MAX_TOOL_IDENTIFIER_LENGTH:
        raise _tool_issue_error(
            code="tool_call_id_too_long",
            tool_id=call_id,
            tool_name=name,
            finish_reason=finish_reason,
        )
    if len(name) > MAX_TOOL_IDENTIFIER_LENGTH:
        raise _tool_issue_error(
            code="function_name_too_long",
            tool_id=call_id,
            tool_name=name,
            finish_reason=finish_reason,
        )
    try:
        return ToolCall(id=call_id, name=name, arguments=arguments)
    except ValidationError:
        raise _tool_issue_error(
            code="invalid_tool_call",
            tool_id=call_id,
            tool_name=name,
            finish_reason=finish_reason,
        ) from None


def _build_completion_result(
    *,
    text: str | None,
    tool_calls: list[ToolCall],
    finish_reason: str | None,
    usage: UsageStats | None,
) -> CompletionResult:
    try:
        return CompletionResult(
            text=text,
            tool_calls=tool_calls,
            finish_reason=finish_reason,
            usage=usage,
        )
    except ValidationError:
        raise _fail(
            CATEGORY_INVALID_RESPONSE,
            "LLM provider returned an invalid completion result.",
        ) from None


class _PendingToolCall:
    __slots__ = ("id", "name_fragments", "argument_fragments")

    def __init__(self) -> None:
        self.id: str | None = None
        self.name_fragments: list[str] = []
        self.argument_fragments: list[str] = []


class LLMClient:
    """Async OpenAI-compatible chat client with strict response validation.

    Configuration comes exclusively from operator-managed settings; callers
    cannot supply provider URLs, models or credentials through chat input.
    Injected ``http_client`` and ``transport`` objects are trusted application
    dependencies only.
    """

    def __init__(
        self,
        *,
        base_url: str,
        model: str,
        api_key: str | SecretStr | None,
        timeout_seconds: float,
        max_completion_tokens: int,
        retry_initial_tool_failure: bool = False,
        allow_loopback_http: bool = False,
        http_client: httpx.AsyncClient | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._base_url = validate_llm_base_url(
            base_url, allow_loopback_http=allow_loopback_http
        )
        self._endpoint_url = f"{self._base_url}{CHAT_COMPLETIONS_PATH}"
        self._model = validate_llm_model(model)
        normalized_key = normalize_llm_api_key(api_key)
        self._api_key: SecretStr | None = (
            SecretStr(normalized_key) if normalized_key is not None else None
        )
        self._timeout_seconds = validate_llm_timeout_seconds(timeout_seconds)
        self._max_completion_tokens = validate_llm_max_completion_tokens(
            max_completion_tokens
        )
        self._retry_initial_tool_failure = retry_initial_tool_failure
        self._external_client = http_client
        self._injected_transport = transport
        self._client: httpx.AsyncClient | None = None

    @classmethod
    def from_settings(cls, settings: Any, **kwargs: Any) -> "LLMClient":
        allow_loopback = kwargs.pop(
            "allow_loopback_http", getattr(settings, "app_env", None) == "test"
        )
        return cls(
            base_url=settings.llm_base_url,
            model=settings.llm_model,
            api_key=getattr(settings, "groq_api_key", None),
            timeout_seconds=settings.llm_timeout_seconds,
            max_completion_tokens=settings.llm_max_completion_tokens,
            allow_loopback_http=allow_loopback,
            **kwargs,
        )

    def _require_api_key(self) -> SecretStr:
        if self._api_key is None or not self._api_key.get_secret_value():
            raise _fail(
                CATEGORY_MISSING_CONFIGURATION,
                "LLM provider credentials are not configured; this feature is unavailable.",
            )
        return self._api_key

    def _request_headers(self, *, accept: str) -> dict[str, str]:
        api_key = self._require_api_key()
        return {
            "Authorization": f"Bearer {api_key.get_secret_value()}",
            "Content-Type": "application/json",
            "Accept": accept,
        }

    def _ensure_client(self) -> httpx.AsyncClient:
        if self._external_client is not None:
            return self._external_client
        if self._client is None:
            self._client = httpx.AsyncClient(
                base_url=self._base_url,
                timeout=httpx.Timeout(self._timeout_seconds),
                # Credentials must never be re-sent to a redirect target.
                follow_redirects=False,
                transport=self._injected_transport,
            )
        return self._client

    async def aclose(self) -> None:
        """Close internally owned connections; injected clients stay open."""
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def __aenter__(self) -> "LLMClient":
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.aclose()

    def _payload_bytes(
        self,
        messages: Sequence[ChatMessage],
        tools: Sequence[ToolSpec] | None,
        *,
        stream: bool,
        tool_choice: Literal["auto", "none"] | None = None,
    ) -> bytes:
        if tool_choice not in (None, "auto", "none"):
            raise ValueError("tool_choice must be 'auto', 'none', or None.")
        payload: dict[str, Any] = {
            "model": self._model,
            "messages": serialize_chat_messages(list(messages)),
            "max_completion_tokens": self._max_completion_tokens,
        }
        if tools:
            payload["tools"] = serialize_tool_specs(list(tools))
            payload["tool_choice"] = "auto" if tool_choice is None else tool_choice
        if stream:
            payload["stream"] = True
        return json.dumps(
            payload, separators=(",", ":"), ensure_ascii=False, allow_nan=False
        ).encode("utf-8")

    async def complete(
        self,
        messages: Sequence[ChatMessage],
        *,
        tools: Sequence[ToolSpec] | None = None,
        tool_choice: Literal["auto", "none"] | None = None,
    ) -> CompletionResult:
        """Perform one non-streamed chat completion and validate it."""
        headers = self._request_headers(accept="application/json")
        body_bytes = self._payload_bytes(
            messages, tools, stream=False, tool_choice=tool_choice
        )
        client = self._ensure_client()
        timeout = httpx.Timeout(self._timeout_seconds)
        try:
            # Only the chat factory opts in. Eval owns its request budget.
            for attempt in range(2):
                response = await client.post(
                    self._endpoint_url,
                    content=body_bytes,
                    headers=headers,
                    timeout=timeout,
                    follow_redirects=False,
                    auth=None,
                )
                if not (
                    self._retry_initial_tool_failure
                    and attempt == 0
                    and tools
                    and tool_choice != "none"
                    and messages
                    and not any(isinstance(m, ToolResultMessage) for m in messages)
                    and _failed_tool_generation(response)
                ):
                    break
                # Reissue only the model request. Never use failed_generation.
                logger.warning("Retrying initial tool generation once (tool_use_failed)")
                retry_payload = json.loads(body_bytes)
                retry_payload["temperature"] = 0.2
                body_bytes = json.dumps(retry_payload, ensure_ascii=False).encode("utf-8")
        except httpx.TimeoutException:
            raise _fail(
                CATEGORY_TIMEOUT, "LLM provider request timed out."
            ) from None
        except httpx.TransportError:
            raise _fail(
                CATEGORY_CONNECTION, "Could not connect to the LLM provider."
            ) from None
        self._raise_for_status(response)
        try:
            raw_text = response.content.decode(response.encoding or "utf-8")
            body = _loads_strict_json(raw_text)
        except (UnicodeDecodeError, LookupError, _StrictJsonError):
            raise _fail(
                CATEGORY_INVALID_RESPONSE, "LLM provider returned an invalid JSON body."
            ) from None
        return self._parse_completion(body, known_tools=_known_tool_names(tools))

    async def stream(
        self,
        messages: Sequence[ChatMessage],
        *,
        tools: Sequence[ToolSpec] | None = None,
    ) -> AsyncIterator[StreamEvent]:
        """Stream public assistant text, then emit one assembled completion.

        Tool-call fragments (names, JSON arguments, indexes and IDs, possibly
        interleaved) are accumulated and only surfaced as complete, validated
        candidates in the terminal ``StreamCompleted`` event. Partial JSON is
        never exposed as a tool call, truncated streams raise ``TRUNCATED``
        without emitting ``StreamCompleted``, and provider reasoning fields are
        never emitted as text.
        """
        headers = self._request_headers(accept="text/event-stream")
        body_bytes = self._payload_bytes(messages, tools, stream=True)
        client = self._ensure_client()
        timeout = httpx.Timeout(self._timeout_seconds)
        text_fragments: list[str] = []
        pending: dict[int, _PendingToolCall] = {}
        finish_reason: str | None = None
        usage: UsageStats | None = None
        saw_done_marker = False
        current_event: str | None = None
        try:
            async with client.stream(
                "POST",
                self._endpoint_url,
                content=body_bytes,
                headers=headers,
                timeout=timeout,
                follow_redirects=False,
                auth=None,
            ) as response:
                if response.status_code != 200:
                    await response.aread()
                    self._raise_for_status(response)
                async for line in response.aiter_lines():
                    if not line:
                        current_event = None
                        continue
                    if line.startswith(":"):
                        continue
                    if line.startswith("event:"):
                        current_event = line[len("event:"):].strip().lower()
                        continue
                    if not line.startswith("data:"):
                        continue
                    if current_event == "error":
                        raise _fail(
                            CATEGORY_PROVIDER_SERVER,
                            "LLM provider streamed an error event.",
                        )
                    data = line[len("data:"):].strip()
                    if data == "[DONE]":
                        saw_done_marker = True
                        break
                    try:
                        chunk = _loads_strict_json(data)
                    except _StrictJsonError:
                        raise _fail(
                            CATEGORY_INVALID_RESPONSE,
                            "LLM provider streamed an invalid JSON chunk.",
                        ) from None
                    if not isinstance(chunk, dict):
                        raise _fail(
                            CATEGORY_INVALID_RESPONSE,
                            "LLM provider streamed a non-object chunk.",
                        )
                    if "usage" in chunk and chunk["usage"] is not None:
                        usage = self._parse_usage(chunk["usage"])
                    if "choices" not in chunk or chunk["choices"] is None:
                        continue
                    choices = chunk["choices"]
                    if not isinstance(choices, list):
                        raise _fail(
                            CATEGORY_INVALID_RESPONSE,
                            "LLM provider streamed invalid choices.",
                        )
                    if not choices:
                        # Metadata-only chunk (usage, keep-alives): already handled.
                        continue
                    choice = choices[0]
                    if not isinstance(choice, dict):
                        raise _fail(
                            CATEGORY_INVALID_RESPONSE,
                            "LLM provider streamed an invalid choice.",
                        )
                    if "finish_reason" in choice and choice["finish_reason"] is not None:
                        raw_finish = choice["finish_reason"]
                        if not isinstance(raw_finish, str) or not raw_finish:
                            raise _fail(
                                CATEGORY_INVALID_RESPONSE,
                                "LLM provider streamed an invalid finish reason.",
                            )
                        finish_reason = raw_finish
                    if "delta" not in choice or choice["delta"] is None:
                        continue
                    delta = choice["delta"]
                    if not isinstance(delta, dict):
                        raise _fail(
                            CATEGORY_INVALID_RESPONSE,
                            "LLM provider streamed an invalid delta.",
                        )
                    # Only public content deltas are surfaced; reasoning and any
                    # other hidden provider fields are ignored by construction.
                    if "content" in delta and delta["content"] is not None:
                        content = delta["content"]
                        if not isinstance(content, str):
                            raise _fail(
                                CATEGORY_INVALID_RESPONSE,
                                "LLM provider streamed invalid assistant content.",
                            )
                        if content:
                            text_fragments.append(content)
                            try:
                                event = TextDelta(text=content)
                            except ValidationError:
                                raise _fail(
                                    CATEGORY_INVALID_RESPONSE,
                                    "LLM provider streamed an invalid text delta.",
                                ) from None
                            yield event
                    if "tool_calls" in delta and delta["tool_calls"] is not None:
                        raw_calls = delta["tool_calls"]
                        if not isinstance(raw_calls, list):
                            raise _fail(
                                CATEGORY_INVALID_RESPONSE,
                                "LLM provider streamed invalid tool calls.",
                            )
                        if finish_reason != "length":
                            self._absorb_stream_tool_calls(
                                raw_calls, pending, finish_reason=finish_reason
                            )
        except LLMError:
            raise
        except httpx.TimeoutException:
            raise _fail(
                CATEGORY_TIMEOUT, "LLM provider stream timed out."
            ) from None
        except httpx.TransportError:
            raise _fail(
                CATEGORY_CONNECTION, "LLM provider stream connection failed."
            ) from None
        except (httpx.StreamError, UnicodeDecodeError):
            raise _fail(
                CATEGORY_STREAM_INTERRUPTED, "LLM provider stream ended unexpectedly."
            ) from None

        if finish_reason == "length":
            raise _fail(
                CATEGORY_TRUNCATED,
                "Provider completion was truncated before finishing.",
            )
        if not saw_done_marker and finish_reason is None:
            raise _fail(
                CATEGORY_STREAM_INTERRUPTED,
                "LLM provider stream ended before completion was signalled.",
            )
        if finish_reason is None and not text_fragments and not pending:
            raise _fail(
                CATEGORY_STREAM_INTERRUPTED,
                "LLM provider stream ended without completion evidence.",
            )

        tool_calls = self._finalize_stream_tool_calls(
            pending, finish_reason=finish_reason, known_tools=_known_tool_names(tools)
        )
        result = _build_completion_result(
            text="".join(text_fragments) or None,
            tool_calls=tool_calls,
            finish_reason=finish_reason,
            usage=usage,
        )
        try:
            completed = StreamCompleted(result=result)
        except ValidationError:
            raise _fail(
                CATEGORY_INVALID_RESPONSE,
                "LLM provider stream produced an invalid completion event.",
            ) from None
        yield completed

    @staticmethod
    def _absorb_stream_tool_calls(
        raw_calls: list[Any],
        pending: dict[int, _PendingToolCall],
        *,
        finish_reason: str | None,
    ) -> None:
        for raw in raw_calls:
            if not isinstance(raw, dict):
                raise _fail(
                    CATEGORY_INVALID_RESPONSE,
                    "LLM provider streamed an invalid tool-call fragment.",
                )
            index = raw.get("index")
            if isinstance(index, bool) or not isinstance(index, int) or index < 0:
                raise _fail(
                    CATEGORY_INVALID_RESPONSE,
                    "LLM provider streamed a tool-call fragment without a valid index.",
                )
            _validate_tool_call_type(raw, finish_reason=finish_reason)
            entry = pending.setdefault(index, _PendingToolCall())
            if "id" in raw and raw["id"] is not None:
                call_id = raw["id"]
                if not isinstance(call_id, str) or not call_id:
                    raise _tool_issue_error(
                        code="invalid_tool_call_id",
                        finish_reason=finish_reason,
                    )
                if len(call_id) > MAX_TOOL_IDENTIFIER_LENGTH:
                    raise _tool_issue_error(
                        code="tool_call_id_too_long",
                        tool_id=call_id,
                        finish_reason=finish_reason,
                    )
                if entry.id is not None and entry.id != call_id:
                    raise _fail(
                        CATEGORY_INVALID_RESPONSE,
                        "LLM provider streamed conflicting tool-call identifiers.",
                    )
                entry.id = call_id
            if "function" in raw and raw["function"] is not None:
                function = raw["function"]
                if not isinstance(function, dict):
                    raise _tool_issue_error(
                        code="invalid_function_payload",
                        tool_id=entry.id,
                        finish_reason=finish_reason,
                    )
                if "name" in function and function["name"] is not None:
                    name = function["name"]
                    if not isinstance(name, str):
                        raise _tool_issue_error(
                            code="invalid_function_name",
                            tool_id=entry.id,
                            finish_reason=finish_reason,
                        )
                    # Name fragments are concatenated in arrival order without
                    # speculative deduplication, because valid tool names can
                    # contain repeated substrings split across chunk boundaries.
                    if name:
                        entry.name_fragments.append(name)
                if "arguments" in function and function["arguments"] is not None:
                    arguments = function["arguments"]
                    if not isinstance(arguments, str):
                        raise _tool_issue_error(
                            code="non_string_arguments",
                            tool_id=entry.id,
                            finish_reason=finish_reason,
                        )
                    entry.argument_fragments.append(arguments)

    def _finalize_stream_tool_calls(
        self,
        pending: dict[int, _PendingToolCall],
        *,
        finish_reason: str | None,
        known_tools: set[str] | None,
    ) -> list[ToolCall]:
        calls: list[ToolCall] = []
        seen_ids: set[str] = set()
        for index in sorted(pending):
            entry = pending[index]
            name = "".join(entry.name_fragments)
            code = (
                "missing_tool_call_id"
                if not entry.id
                else ("missing_function_name" if not name else None)
            )
            arguments: dict[str, Any] = {}
            if code is None:
                try:
                    arguments = _parse_tool_arguments("".join(entry.argument_fragments))
                except _StrictJsonError as exc:
                    code = exc.code
            if code is not None:
                raise _tool_issue_error(
                    code=code,
                    tool_id=entry.id,
                    tool_name=name or None,
                    finish_reason=finish_reason,
                )
            assert entry.id is not None
            if entry.id in seen_ids:
                raise _tool_issue_error(
                    code="duplicate_tool_call_id",
                    tool_id=entry.id,
                    tool_name=name,
                    finish_reason=finish_reason,
                )
            seen_ids.add(entry.id)
            if len(name) > MAX_TOOL_IDENTIFIER_LENGTH:
                raise _tool_issue_error(
                    code="function_name_too_long",
                    tool_id=entry.id,
                    tool_name=name,
                    finish_reason=finish_reason,
                )
            if known_tools is not None and name not in known_tools:
                raise _fail(
                    CATEGORY_UNKNOWN_TOOL,
                    "Provider requested a tool outside the supplied manifest: "
                    + _sanitize_identifier(name),
                )
            calls.append(
                _build_tool_call(
                    call_id=entry.id,
                    name=name,
                    arguments=arguments,
                    finish_reason=finish_reason,
                )
            )
        return calls

    def _parse_completion(
        self, body: Any, *, known_tools: set[str] | None
    ) -> CompletionResult:
        if not isinstance(body, dict):
            raise _fail(
                CATEGORY_INVALID_RESPONSE, "LLM provider returned a non-object body."
            )
        choices = body.get("choices")
        if not isinstance(choices, list) or not choices:
            raise _fail(
                CATEGORY_INVALID_RESPONSE, "LLM provider returned no completion choices."
            )
        choice = choices[0]
        if not isinstance(choice, dict) or not isinstance(choice.get("message"), dict):
            raise _fail(
                CATEGORY_INVALID_RESPONSE, "LLM provider returned an invalid choice."
            )
        message = choice["message"]
        if "content" in message and message["content"] is not None:
            content = message["content"]
            if not isinstance(content, str):
                raise _fail(
                    CATEGORY_INVALID_RESPONSE,
                    "LLM provider returned invalid assistant content.",
                )
        else:
            content = None
        if "finish_reason" in choice and choice["finish_reason"] is not None:
            finish = choice["finish_reason"]
            if not isinstance(finish, str) or not finish:
                raise _fail(
                    CATEGORY_INVALID_RESPONSE,
                    "LLM provider returned an invalid finish reason.",
                )
        else:
            finish = None
        if "tool_calls" in message and message["tool_calls"] is not None:
            raw_calls = message["tool_calls"]
            if not isinstance(raw_calls, list):
                raise _fail(
                    CATEGORY_INVALID_RESPONSE, "LLM provider returned invalid tool calls."
                )
        else:
            raw_calls = None
        usage = None
        if "usage" in body and body["usage"] is not None:
            usage = self._parse_usage(body["usage"])
        if finish == "length":
            raise _fail(
                CATEGORY_TRUNCATED,
                "Provider completion was truncated before finishing.",
            )
        tool_calls = self._parse_tool_calls(
            raw_calls or [], known_tools=known_tools, finish_reason=finish
        )
        return _build_completion_result(
            text=content,
            tool_calls=tool_calls,
            finish_reason=finish,
            usage=usage,
        )

    @staticmethod
    def _parse_usage(raw: Any) -> UsageStats:
        if not isinstance(raw, dict):
            raise _fail(
                CATEGORY_INVALID_RESPONSE, "LLM provider returned invalid usage metadata."
            )

        def _token(value: Any) -> int | None:
            if value is None:
                return None
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise _fail(
                    CATEGORY_INVALID_RESPONSE, "LLM provider returned invalid usage metadata."
                )
            return value

        try:
            return UsageStats(
                prompt_tokens=_token(raw.get("prompt_tokens")),
                completion_tokens=_token(raw.get("completion_tokens")),
                total_tokens=_token(raw.get("total_tokens")),
            )
        except ValidationError:
            raise _fail(
                CATEGORY_INVALID_RESPONSE, "LLM provider returned invalid usage metadata."
            ) from None

    @classmethod
    def _parse_tool_calls(
        cls,
        raw_calls: list[Any],
        *,
        known_tools: set[str] | None,
        finish_reason: str | None,
    ) -> list[ToolCall]:
        calls: list[ToolCall] = []
        seen_ids: set[str] = set()
        for raw in raw_calls:
            if not isinstance(raw, dict):
                raise _fail(
                    CATEGORY_INVALID_TOOL_CALL,
                    "Provider returned an invalid tool call entry.",
                )
            _validate_tool_call_type(raw, finish_reason=finish_reason)
            call_id = raw.get("id")
            if not isinstance(call_id, str) or not call_id:
                raise _tool_issue_error(
                    code="missing_tool_call_id",
                    finish_reason=finish_reason,
                )
            if len(call_id) > MAX_TOOL_IDENTIFIER_LENGTH:
                raise _tool_issue_error(
                    code="tool_call_id_too_long",
                    tool_id=call_id,
                    finish_reason=finish_reason,
                )
            if call_id in seen_ids:
                raise _tool_issue_error(
                    code="duplicate_tool_call_id",
                    tool_id=call_id,
                    finish_reason=finish_reason,
                )
            seen_ids.add(call_id)
            function = raw.get("function")
            if not isinstance(function, dict):
                raise _tool_issue_error(
                    code="missing_function_name",
                    tool_id=call_id,
                    finish_reason=finish_reason,
                )
            name = function.get("name")
            if not isinstance(name, str) or not name:
                raise _tool_issue_error(
                    code="missing_function_name",
                    tool_id=call_id,
                    finish_reason=finish_reason,
                )
            if len(name) > MAX_TOOL_IDENTIFIER_LENGTH:
                raise _tool_issue_error(
                    code="function_name_too_long",
                    tool_id=call_id,
                    tool_name=name,
                    finish_reason=finish_reason,
                )
            try:
                arguments = _parse_tool_arguments(function.get("arguments"))
            except _StrictJsonError as exc:
                raise _tool_issue_error(
                    code=exc.code,
                    tool_id=call_id,
                    tool_name=name,
                    finish_reason=finish_reason,
                ) from None
            if known_tools is not None and name not in known_tools:
                raise _fail(
                    CATEGORY_UNKNOWN_TOOL,
                    "Provider requested a tool outside the supplied manifest: "
                    + _sanitize_identifier(name),
                )
            calls.append(
                _build_tool_call(
                    call_id=call_id,
                    name=name,
                    arguments=arguments,
                    finish_reason=finish_reason,
                )
            )
        return calls

    @staticmethod
    def _raise_for_status(response: httpx.Response) -> None:
        status = response.status_code
        if status == 200:
            return
        if status in (401, 403):
            raise _fail(
                CATEGORY_AUTHENTICATION,
                "LLM provider rejected the configured credentials.",
                status_code=status,
            )
        if status == 429:
            raise _fail(
                CATEGORY_RATE_LIMITED,
                "LLM provider rate limit reached.",
                status_code=status,
                retry_after=_parse_retry_after(response.headers.get("retry-after")),
                quota={
                    header: response.headers[header]
                    for header in _RATE_LIMIT_HEADERS
                    if header in response.headers
                },
            )
        if 500 <= status < 600:
            raise _fail(
                CATEGORY_PROVIDER_SERVER,
                "LLM provider returned a server error.",
                status_code=status,
            )
        raise _fail(
            CATEGORY_INVALID_RESPONSE,
            "LLM provider returned an unexpected response status.",
            status_code=status,
        )


def _parse_retry_after(value: str | None) -> float | None:
    if not value:
        return None
    stripped = value.strip()
    if not stripped:
        return None
    try:
        parsed = float(stripped)
    except (TypeError, ValueError):
        parsed = None
    if parsed is not None:
        if not math.isfinite(parsed):
            return None
        return max(0.0, parsed)
    try:
        when = parsedate_to_datetime(stripped)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    delay = (when - datetime.now(timezone.utc)).total_seconds()
    if not math.isfinite(delay):
        return None
    return delay if delay > 0 else 0.0


def _known_tool_names(tools: Sequence[ToolSpec] | None) -> set[str] | None:
    if tools is None:
        return None
    return {tool.name for tool in tools}


def _failed_tool_generation(response: httpx.Response) -> bool:
    if response.status_code != 400 or len(response.content) > 65536:
        return False
    try:
        body = _loads_strict_json(response.content.decode("utf-8"))
    except (UnicodeDecodeError, _StrictJsonError, RecursionError):
        return False
    error = body.get("error") if isinstance(body, dict) else None
    return isinstance(error, dict) and error.get("code") == "tool_use_failed"


def build_llm_client() -> LLMClient:
    """Construct the settings-driven client; configuration errors surface on use."""
    from app.core.config import get_settings

    return LLMClient.from_settings(get_settings(), retry_initial_tool_failure=True)


__all__ = [
    "CHAT_COMPLETIONS_PATH",
    "LLMClient",
    "LLMError",
    "build_llm_client",
]
