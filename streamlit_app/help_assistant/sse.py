"""Parse server-sent events from the assistant stream."""

from __future__ import annotations

import json
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from http import HTTPStatus

from streamlit_app.help_assistant.models import AssistantError, AssistantReply
from streamlit_app.help_assistant.parse import reply_from_payload


@dataclass(frozen=True)
class StatusUpdate:
    text: str


@dataclass(frozen=True)
class TokenUpdate:
    text: str


@dataclass(frozen=True)
class ReplyUpdate:
    reply: AssistantReply


StreamUpdate = StatusUpdate | TokenUpdate | ReplyUpdate


def iter_frames(lines: Iterable[str]) -> Iterator[tuple[str, str]]:
    event = "message"
    data: list[str] = []
    for line in lines:
        if line == "":
            if data:
                yield event, "\n".join(data)
            event = "message"
            data = []
            continue
        event, data = _take(line, event, data)
    if data:
        yield event, "\n".join(data)


def updates_from_frames(lines: Iterable[str]) -> Iterator[StreamUpdate]:
    for event, data in iter_frames(lines):
        update = _update(event, data)
        if update is not None:
            yield update


def replay(reply: AssistantReply) -> Iterator[StreamUpdate]:
    yield StatusUpdate("Reading the finished answer because the live stream was unavailable.")
    yield StatusUpdate("Writing that answer out.")
    for piece in text_chunks(reply.answer):
        yield TokenUpdate(piece)
    yield ReplyUpdate(reply)


def text_chunks(text: str) -> tuple[str, ...]:
    if text == "":
        return ()
    words = text.split(" ")
    if len(words) == 1:
        return (text,)
    chunks = [f"{word} " for word in words[:-1]]
    tail = words[-1]
    if tail:
        chunks.append(tail)
    return tuple(chunks)


def _take(line: str, event: str, data: list[str]) -> tuple[str, list[str]]:
    name = event
    rows = data
    if line.startswith("event:"):
        name = line.removeprefix("event:").strip()
    elif line.startswith("data:"):
        rows = [*data, line.removeprefix("data:").lstrip()]
    return name, rows


def _update(event: str, data: str) -> StreamUpdate | None:
    if event == "error":
        raise _error(data)
    if event == "status":
        return StatusUpdate(_text(data))
    return _token_or_done(event, data)


def _token_or_done(event: str, data: str) -> StreamUpdate | None:
    if event == "token":
        return TokenUpdate(_text(data))
    if event != "done":
        return None
    return ReplyUpdate(reply_from_payload(_object(data)))


def _text(data: str) -> str:
    payload = _object(data)
    value = payload.get("text")
    if isinstance(value, str):
        return value
    return ""


def _error(data: str) -> AssistantError:
    payload = _object(data)
    message = payload.get("message")
    status = payload.get("status_code")
    text = message if isinstance(message, str) and message else "The assistant could not answer."
    if _leaks(text):
        text = "The assistant rejected that message."
    code = (
        status
        if isinstance(status, int) and not isinstance(status, bool)
        else int(HTTPStatus.BAD_GATEWAY)
    )
    return AssistantError(text, code)


def _object(data: str) -> dict[str, object]:
    try:
        payload = json.loads(data)
    except json.JSONDecodeError as exc:
        raise AssistantError(
            "Unexpected response from the assistant",
            int(HTTPStatus.BAD_GATEWAY),
        ) from exc
    if not isinstance(payload, dict):
        raise AssistantError(
            "Unexpected response from the assistant",
            int(HTTPStatus.BAD_GATEWAY),
        )
    return {str(key): value for key, value in payload.items()}


def _leaks(text: str) -> bool:
    lowered = text.lower()
    if "bearer " in lowered or "eyj" in lowered:
        return True
    return "api_key" in lowered or "api key" in lowered
