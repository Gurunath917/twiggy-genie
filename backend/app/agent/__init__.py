"""Genie agent foundation: provider-independent async LLM client and chat types."""

from app.agent.llm_client import LLMClient, LLMError, build_llm_client
from app.agent.types import (
    AssistantMessage,
    ChatMessage,
    CompletionResult,
    StreamCompleted,
    StreamEvent,
    SystemMessage,
    TextDelta,
    ToolCall,
    ToolResultMessage,
    ToolSpec,
    UsageStats,
    UserMessage,
    serialize_chat_messages,
    serialize_tool_specs,
)

__all__ = [
    "AssistantMessage",
    "ChatMessage",
    "CompletionResult",
    "LLMClient",
    "LLMError",
    "StreamCompleted",
    "StreamEvent",
    "SystemMessage",
    "TextDelta",
    "ToolCall",
    "ToolResultMessage",
    "ToolSpec",
    "UsageStats",
    "UserMessage",
    "build_llm_client",
    "serialize_chat_messages",
    "serialize_tool_specs",
]
