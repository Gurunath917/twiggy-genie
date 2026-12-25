"""Request schema for the authenticated Genie chat endpoint."""

from pydantic import BaseModel, ConfigDict, field_validator

MAX_CHAT_MESSAGE_CHARS = 2_000


class ChatRequest(BaseModel):
    """Minimal user-turn payload; identity, prompts, history and consent are server-owned."""

    model_config = ConfigDict(extra="forbid")

    message: str

    @field_validator("message", mode="before")
    @classmethod
    def _validate_message(cls, value: object) -> str:
        from app.agent.prompts import validate_user_message

        return validate_user_message(value)  # type: ignore[arg-type]


__all__ = ["ChatRequest", "MAX_CHAT_MESSAGE_CHARS"]
