"""Typed Ask / Help replies. Streamlit renders these and never calls an LLM."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from http import HTTPStatus
from typing import Literal

CHAT_PATH = "/api/v1/assistant/chat/"
STREAM_PATH = "/api/v1/assistant/chat/stream/"
CONVERSATION_KEY = "assistant_conversation_id"
OPEN_KEY = "help_assistant_open"
TURNS_KEY = "help_assistant_turns"
PENDING_KEY = "help_assistant_pending"
PHASE_KEY = "help_assistant_phase"
PHASE_LOGO = "logo"
PHASE_FETCH = "fetch"
ANALYTICS_INTENT = "analytics"
WORKING_TEXT = "Working on your question"

_FIXED_MESSAGES: dict[int, str] = {
    int(HTTPStatus.UNAUTHORIZED): "Your session expired. Log out and sign in again.",
    int(HTTPStatus.TOO_MANY_REQUESTS): (
        "The assistant is rate limited. Wait a moment and try again."
    ),
    int(HTTPStatus.BAD_GATEWAY): "The assistant is temporarily unavailable.",
    int(HTTPStatus.SERVICE_UNAVAILABLE): "The assistant is temporarily unavailable.",
    int(HTTPStatus.GATEWAY_TIMEOUT): "The assistant did not respond in time.",
}
_VALIDATION_STATUSES = frozenset(
    {int(HTTPStatus.BAD_REQUEST), int(HTTPStatus.UNPROCESSABLE_ENTITY)}
)


class AssistantError(Exception):
    """A FastAPI assistant call failed. ``message`` is safe to show in the chat."""

    def __init__(self, message: str, status_code: int) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


@dataclass(frozen=True)
class SourceBadge:
    type: str
    name: str


@dataclass(frozen=True)
class Observation:
    """One analytics point. Numeric warm-up gaps stay ``None``."""

    time: str
    numbers: tuple[tuple[str, float | None], ...]


@dataclass(frozen=True)
class SeriesIdentity:
    metric: str
    instrument_symbol: str
    exchange_code: str
    timeframe: str
    window: int


@dataclass(frozen=True)
class AnalyticsSnapshot:
    identity: SeriesIdentity
    observations: tuple[Observation, ...]

    @staticmethod
    def empty() -> AnalyticsSnapshot:
        return AnalyticsSnapshot(SeriesIdentity("", "", "", "", 0), ())


@dataclass(frozen=True)
class Presentation:
    sources: tuple[SourceBadge, ...]
    snapshot: AnalyticsSnapshot


@dataclass(frozen=True)
class SqlApproval:
    """Exact read query the user must accept before MySQL runs."""

    approval_id: str
    sql: str
    parameters: tuple[tuple[str, str], ...]
    database: str
    views: tuple[str, ...]
    scope: str
    row_limit: int
    django_gap: str
    expires_at: str
    status: str


@dataclass(frozen=True)
class QueryTable:
    """Rows returned after the user approves the fallback query."""

    columns: tuple[str, ...]
    rows: tuple[tuple[tuple[str, str | None], ...], ...]
    limited: bool


@dataclass(frozen=True)
class QueryReview:
    approval: SqlApproval
    table: QueryTable | None


@dataclass(frozen=True)
class ApprovalOutcome:
    text: str
    table: QueryTable | None


@dataclass(frozen=True)
class AssistantReply:
    conversation_id: str
    answer: str
    intent: str
    status: str
    presentation: Presentation
    approval: SqlApproval | None = None


@dataclass(frozen=True)
class TurnDetail:
    intent: str
    status: str
    sources: tuple[SourceBadge, ...]
    observations: tuple[Observation, ...]
    caption: str
    thoughts: tuple[str, ...]
    review: QueryReview | None = None

    @staticmethod
    def empty() -> TurnDetail:
        return TurnDetail("", "", (), (), "", ())


@dataclass(frozen=True)
class Turn:
    role: Literal["user", "assistant"]
    text: str
    detail: TurnDetail


def message_for_status(status_code: int, payload: Mapping[str, object]) -> str:
    fixed = _FIXED_MESSAGES.get(status_code, "")
    if fixed:
        return fixed
    if status_code in _VALIDATION_STATUSES or payload.get("success") is False:
        return _safe_detail(payload)
    return "The assistant could not answer that request."


def _safe_detail(payload: Mapping[str, object]) -> str:
    text = _first_error(payload.get("errors")) or _string(payload.get("message"))
    if text == "" or _leaks_secret(text):
        return "The assistant rejected that message."
    return text


def _first_error(value: object) -> str:
    if not isinstance(value, list):
        return ""
    for item in value:
        if isinstance(item, str) and item:
            return item
    return ""


def _string(value: object) -> str:
    if isinstance(value, str):
        return value
    return ""


def _leaks_secret(text: str) -> bool:
    lowered = text.lower()
    if "bearer " in lowered or "eyj" in lowered:
        return True
    return "api_key" in lowered or "api key" in lowered
