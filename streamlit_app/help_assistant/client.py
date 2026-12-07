"""HTTP client for the unified FastAPI Ask / Help graph."""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Iterator
from http import HTTPStatus

import httpx

from streamlit_app.config import ai_base_url, assistant_timeout_seconds
from streamlit_app.help_assistant.models import (
    CHAT_PATH,
    STREAM_PATH,
    ApprovalOutcome,
    AssistantError,
    AssistantReply,
    message_for_status,
)
from streamlit_app.help_assistant.parse import outcome_from_response, reply_from_response
from streamlit_app.help_assistant.sse import StreamUpdate, replay, updates_from_frames

logger = logging.getLogger(__name__)
_APPROVAL_ID = re.compile(r"^[0-9a-f]{32}$")


class HelpAssistantClient:
    """Posts one chat turn with the caller's Django bearer token."""

    def __init__(self, access_token: str, *, base_url: str | None = None) -> None:
        self._token = access_token
        self._base_url = (base_url or ai_base_url()).rstrip("/")
        self._client = httpx.Client(timeout=_assistant_timeout())

    def close(self) -> None:
        self._client.close()

    def ask(self, message: str, conversation_id: str) -> AssistantReply:
        self._require_token()
        response = self._send(message, conversation_id)
        return reply_from_response(response)

    def decide(self, approval_id: str, *, approve: bool) -> ApprovalOutcome:
        """Approve or reject one MySQL fallback query. Approve returns the rows."""

        self._require_token()
        _require_approval_id(approval_id)
        response = self._guard(lambda: self._post_decision(approval_id, approve))
        return outcome_from_response(response)

    def iter_updates(self, message: str, conversation_id: str) -> Iterator[StreamUpdate]:
        """Stream SSE tokens. A missing stream route replays the JSON answer."""

        self._require_token()
        try:
            yield from self._read_sse(message, conversation_id)
        except _StreamMissing:
            yield from replay(self.ask(message, conversation_id))

    def _require_token(self) -> None:
        if self._token:
            return
        raise AssistantError("Not authenticated", int(HTTPStatus.UNAUTHORIZED))

    def _send(self, message: str, conversation_id: str) -> httpx.Response:
        return self._guard(lambda: self._post(message, conversation_id))

    def _guard(self, call: Callable[[], httpx.Response]) -> httpx.Response:
        try:
            return call()
        except httpx.TimeoutException as exc:
            logger.warning("Help assistant timed out")
            raise AssistantError(
                "The assistant did not respond in time.",
                int(HTTPStatus.GATEWAY_TIMEOUT),
            ) from exc
        except httpx.HTTPError as exc:
            logger.warning("Help assistant is unreachable")
            raise AssistantError(
                "The assistant is temporarily unavailable.",
                int(HTTPStatus.SERVICE_UNAVAILABLE),
            ) from exc

    def _post_decision(self, approval_id: str, approve: bool) -> httpx.Response:
        return self._client.post(
            f"{self._base_url}{_decision_path(approval_id, approve)}",
            headers=self._headers("application/json"),
            json={"comment": ""},
        )

    def _post(self, message: str, conversation_id: str) -> httpx.Response:
        return self._client.post(
            f"{self._base_url}{CHAT_PATH}",
            headers=self._headers("application/json"),
            json={"message": message, "conversation_id": conversation_id},
        )

    def _read_sse(self, message: str, conversation_id: str) -> Iterator[StreamUpdate]:
        try:
            yield from self._consume_sse(message, conversation_id)
        except httpx.TimeoutException as exc:
            logger.warning("Help assistant stream timed out")
            raise AssistantError(
                "The assistant did not respond in time.",
                int(HTTPStatus.GATEWAY_TIMEOUT),
            ) from exc
        except httpx.HTTPError as exc:
            logger.warning("Help assistant stream is unreachable")
            raise AssistantError(
                "The assistant is temporarily unavailable.",
                int(HTTPStatus.SERVICE_UNAVAILABLE),
            ) from exc

    def _consume_sse(self, message: str, conversation_id: str) -> Iterator[StreamUpdate]:
        with self._client.stream(
            "POST",
            f"{self._base_url}{STREAM_PATH}",
            headers=self._headers("text/event-stream"),
            json={"message": message, "conversation_id": conversation_id},
        ) as response:
            if response.status_code == HTTPStatus.NOT_FOUND:
                raise _StreamMissing
            _raise_for_status(response)
            yield from updates_from_frames(response.iter_lines())

    def _headers(self, accept: str) -> dict[str, str]:
        return {
            "Accept": accept,
            "Authorization": f"Bearer {self._token}",
        }


class _StreamMissing(Exception):
    """The AI service has no SSE route yet."""


def _require_approval_id(approval_id: str) -> None:
    if _APPROVAL_ID.fullmatch(approval_id):
        return
    raise AssistantError("That approval request is not valid.", int(HTTPStatus.BAD_REQUEST))


def _decision_path(approval_id: str, approve: bool) -> str:
    action = "approve" if approve else "reject"
    return f"/api/v1/mysql/approvals/{approval_id}/{action}"


def _assistant_timeout() -> httpx.Timeout:
    wait = assistant_timeout_seconds()
    return httpx.Timeout(connect=30.0, read=wait, write=30.0, pool=30.0)


def _raise_for_status(response: httpx.Response) -> None:
    if response.status_code < HTTPStatus.BAD_REQUEST:
        return
    raise AssistantError(
        message_for_status(response.status_code, _json_body(response)),
        response.status_code,
    )


def _json_body(response: httpx.Response) -> dict[str, object]:
    try:
        payload = response.json()
    except ValueError:
        return {}
    if not isinstance(payload, dict):
        return {}
    return {str(key): value for key, value in payload.items()}
