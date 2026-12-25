"""Provider-independent chat and tool-calling types for the Genie agent.

These models isolate future orchestration from provider-specific response
structures: nothing here imports an HTTP client or the provider wire format,
and tool execution is intentionally out of scope.
"""

import json
from typing import Annotated, Any, Union

from pydantic import BaseModel, ConfigDict, Field

ToolName = Annotated[str, Field(min_length=1, max_length=128)]


class ToolSpec(BaseModel):
    """A callable tool advertised to the provider (OpenAI function schema)."""

    model_config = ConfigDict(extra="forbid")

    name: ToolName
    description: str = ""
    parameters: dict[str, Any] = Field(default_factory=dict)


class ToolCall(BaseModel):
    """A validated, executable tool-call candidate produced by the provider."""

    model_config = ConfigDict(extra="forbid")

    id: ToolName
    name: ToolName
    arguments: dict[str, Any] = Field(default_factory=dict)


class UsageStats(BaseModel):
    """Token usage metadata when the provider reports it."""

    model_config = ConfigDict(extra="forbid")

    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    total_tokens: int | None = None


class SystemMessage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    content: str


class UserMessage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    content: str


class AssistantMessage(BaseModel):
    """Assistant history entry: plain text, tool calls, or both."""

    model_config = ConfigDict(extra="forbid")

    content: str | None = None
    tool_calls: list[ToolCall] = Field(default_factory=list)


class ToolResultMessage(BaseModel):
    """A tool outcome correlated with the originating tool-call ID."""

    model_config = ConfigDict(extra="forbid")

    tool_call_id: str
    name: str = ""
    content: str


ChatMessage = Union[SystemMessage, UserMessage, AssistantMessage, ToolResultMessage]


class CompletionResult(BaseModel):
    """A fully validated assistant turn ready for orchestration."""

    model_config = ConfigDict(extra="forbid")

    text: str | None = None
    tool_calls: list[ToolCall] = Field(default_factory=list)
    finish_reason: str | None = None
    usage: UsageStats | None = None


class TextDelta(BaseModel):
    """A streamed fragment of public assistant text (never provider reasoning)."""

    model_config = ConfigDict(extra="forbid")

    text: str


class StreamCompleted(BaseModel):
    """Terminal stream event carrying the assembled, validated completion."""

    model_config = ConfigDict(extra="forbid")

    result: CompletionResult


StreamEvent = Union[TextDelta, StreamCompleted]


def serialize_chat_messages(messages: list[ChatMessage]) -> list[dict[str, Any]]:
    """Render provider-independent messages into OpenAI-compatible wire form."""
    wire: list[dict[str, Any]] = []
    for message in messages:
        if isinstance(message, SystemMessage):
            wire.append({"role": "system", "content": message.content})
        elif isinstance(message, UserMessage):
            wire.append({"role": "user", "content": message.content})
        elif isinstance(message, AssistantMessage):
            entry: dict[str, Any] = {"role": "assistant"}
            if message.content is not None:
                entry["content"] = message.content
            if message.tool_calls:
                entry["tool_calls"] = [
                    {
                        "id": call.id,
                        "type": "function",
                        "function": {
                            "name": call.name,
                            "arguments": json.dumps(
                                call.arguments,
                                separators=(",", ":"),
                                ensure_ascii=False,
                                allow_nan=False,
                            ),
                        },
                    }
                    for call in message.tool_calls
                ]
            wire.append(entry)
        elif isinstance(message, ToolResultMessage):
            entry = {"role": "tool", "tool_call_id": message.tool_call_id, "content": message.content}
            if message.name:
                entry["name"] = message.name
            wire.append(entry)
        else:  # pragma: no cover - guarded by the Union type
            raise TypeError("Unsupported chat message type.")
    return wire


def serialize_tool_specs(tools: list[ToolSpec]) -> list[dict[str, Any]]:
    """Render the tool manifest into OpenAI-compatible function schemas."""
    return [
        {
            "type": "function",
            "function": {
                "name": tool.name,
                "description": tool.description,
                "parameters": tool.parameters,
            },
        }
        for tool in tools
    ]


__all__ = [
    "AssistantMessage",
    "ChatMessage",
    "CompletionResult",
    "StreamCompleted",
    "StreamEvent",
    "SystemMessage",
    "TextDelta",
    "ToolCall",
    "ToolName",
    "ToolResultMessage",
    "ToolSpec",
    "UsageStats",
    "UserMessage",
    "serialize_chat_messages",
    "serialize_tool_specs",
]
