"""Session conversation id and chat turns for the Ask / Help modal."""

from __future__ import annotations

from dataclasses import replace
from typing import Protocol
from uuid import uuid4

from streamlit_app.help_assistant.models import (
    CONVERSATION_KEY,
    TURNS_KEY,
    AssistantReply,
    QueryReview,
    QueryTable,
    SeriesIdentity,
    Turn,
    TurnDetail,
)


class StateStore(Protocol):
    def get(self, key: str, default: object = None) -> object: ...

    def __setitem__(self, key: str, value: object) -> None: ...


class MemoryStore:
    """In-memory stand-in for the Streamlit session map."""

    def __init__(self) -> None:
        self.items: dict[str, object] = {}

    def get(self, key: str, default: object = None) -> object:
        return self.items.get(key, default)

    def __setitem__(self, key: str, value: object) -> None:
        self.items[key] = value


class ConversationBook:
    """One Ask / Help thread stored in the Streamlit session."""

    def __init__(self, state: StateStore) -> None:
        self._state = state

    def ensure(self) -> str:
        current = self._state.get(CONVERSATION_KEY)
        if isinstance(current, str) and current:
            return current
        return self.reset()

    def reset(self) -> str:
        fresh = str(uuid4())
        self._state[CONVERSATION_KEY] = fresh
        self._state[TURNS_KEY] = []
        return fresh

    def conversation_id(self) -> str:
        return self.ensure()

    def turns(self) -> tuple[Turn, ...]:
        raw = self._state.get(TURNS_KEY)
        if not isinstance(raw, list):
            return ()
        return tuple(item for item in raw if isinstance(item, Turn))

    def add_user(self, text: str) -> None:
        self._append(Turn("user", text, TurnDetail.empty()))

    def add_reply(self, reply: AssistantReply, thoughts: tuple[str, ...] = ()) -> None:
        self._append(turn_from_reply(reply, thoughts))

    def add_notice(self, text: str) -> None:
        detail = TurnDetail("", "failed", (), (), "", ())
        self._append(Turn("assistant", text, detail))

    def apply_decision(self, approval_id: str, text: str, table: QueryTable | None) -> None:
        self._state[TURNS_KEY] = [
            _decided(turn, approval_id, text, table) for turn in self.turns()
        ]

    def _append(self, turn: Turn) -> None:
        self._state[TURNS_KEY] = [*self.turns(), turn]


def turn_from_reply(reply: AssistantReply, thoughts: tuple[str, ...] = ()) -> Turn:
    snapshot = reply.presentation.snapshot
    detail = TurnDetail(
        reply.intent,
        reply.status,
        reply.presentation.sources,
        snapshot.observations,
        series_caption(snapshot.identity),
        thoughts,
        _review(reply),
    )
    return Turn("assistant", reply.answer, detail)


def _review(reply: AssistantReply) -> QueryReview | None:
    if reply.approval is None:
        return None
    return QueryReview(reply.approval, None)


def _decided(turn: Turn, approval_id: str, text: str, table: QueryTable | None) -> Turn:
    review = turn.detail.review
    if review is None or review.approval.approval_id != approval_id:
        return turn
    status = "executed" if table is not None else "rejected"
    detail = replace(
        turn.detail,
        status=status,
        review=QueryReview(replace(review.approval, status=status), table),
    )
    return replace(turn, text=text, detail=detail)


def series_caption(identity: SeriesIdentity) -> str:
    parts = [
        identity.metric,
        identity.instrument_symbol,
        identity.exchange_code,
        identity.timeframe,
    ]
    if identity.window > 0:
        parts.append(str(identity.window))
    return " · ".join(part for part in parts if part)
