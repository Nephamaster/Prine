from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

try:  # pragma: no cover - optional in minimal stdlib-only test env
    from pydantic import BaseModel, Field  # type: ignore[import-not-found]

    HAS_PYDANTIC = True
except ImportError:  # pragma: no cover
    HAS_PYDANTIC = False
    BaseModel = object  # type: ignore[assignment,misc]

    def Field(default: Any = None, **_kwargs: Any) -> Any:  # type: ignore[misc]
        return default


if HAS_PYDANTIC:

    class CreateConversationRequest(BaseModel):
        title: str = ""
        conversation_id: str | None = None

    class SubmitRequest(BaseModel):
        request_id: str | None = None
        content: str = Field(..., min_length=1)
        when_busy: Literal["steer", "follow_up", "reject"] = "follow_up"
        response_style: Literal["natural", "concise", "detailed"] | None = None

    class ResolveWaitRequest(BaseModel):
        decision: Literal["approve", "deny", "answer", "cancel"]
        session_grant: bool = False
        answer: str | None = None
        comment: str | None = None

    class CompactRequest(BaseModel):
        keep_recent_entries: int | None = None

else:

    @dataclass
    class CreateConversationRequest:  # type: ignore[no-redef]
        title: str = ""
        conversation_id: str | None = None

    @dataclass
    class SubmitRequest:  # type: ignore[no-redef]
        content: str = ""
        request_id: str | None = None
        when_busy: Literal["steer", "follow_up", "reject"] = "follow_up"
        response_style: Literal["natural", "concise", "detailed"] | None = None

    @dataclass
    class ResolveWaitRequest:  # type: ignore[no-redef]
        decision: Literal["approve", "deny", "answer", "cancel"] = "approve"
        session_grant: bool = False
        answer: str | None = None
        comment: str | None = None

    @dataclass
    class CompactRequest:  # type: ignore[no-redef]
        keep_recent_entries: int | None = None
