"""FastAPI client for rule interpretation and approved-rule indexing."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from http import HTTPStatus

import httpx

from streamlit_app.config import ai_base_url, request_timeout_seconds
from streamlit_app.import_assistant.models import ContextOutcome, GatewayError, InterpretOutcome
from streamlit_app.import_assistant.parse import context_from_payload, interpret_from_payload

logger = logging.getLogger(__name__)


class RulesAiClient:
    """Calls the rules assistant with the caller's JWT and an empty JSON body."""

    def __init__(self, access_token: str, *, base_url: str | None = None) -> None:
        self._token = access_token
        self._base_url = (base_url or ai_base_url()).rstrip("/")
        self._client = httpx.Client(timeout=request_timeout_seconds())

    def close(self) -> None:
        self._client.close()

    def interpret(self, configuration_id: str) -> InterpretOutcome:
        payload = self._post(f"/api/v1/rules/{configuration_id}/interpret/")
        return interpret_from_payload(payload)

    def sync_context(self, configuration_id: str) -> ContextOutcome:
        payload = self._post(f"/api/v1/rules/{configuration_id}/context/")
        return context_from_payload(payload)

    def _post(self, path: str) -> Mapping[str, object]:
        if not self._token:
            raise GatewayError("Not authenticated")
        try:
            response = self._send(path)
        except httpx.HTTPError as exc:
            logger.warning("Rules assistant request failed for %s", path)
            raise GatewayError("Validation assistant is unreachable") from exc
        return _payload(response)

    def _send(self, path: str) -> httpx.Response:
        return self._client.post(
            f"{self._base_url}{path}",
            headers={
                "Accept": "application/json",
                "Authorization": f"Bearer {self._token}",
            },
            json={},
        )


def _payload(response: httpx.Response) -> Mapping[str, object]:
    data = _json_object(response)
    failed = response.status_code >= HTTPStatus.BAD_REQUEST or data.get("success") is False
    if failed:
        raise GatewayError(
            _error_text(data, response.status_code), status_code=response.status_code
        )
    return data


def _json_object(response: httpx.Response) -> Mapping[str, object]:
    try:
        payload = response.json()
    except ValueError as exc:
        raise GatewayError("Invalid response from the validation assistant") from exc
    if not isinstance(payload, dict):
        raise GatewayError("Unexpected response from the validation assistant")
    return {str(key): value for key, value in payload.items()}


def _error_text(payload: Mapping[str, object], status_code: int) -> str:
    text = _first_text(payload.get("errors")) or _string(payload.get("detail"))
    text = text or _string(payload.get("message"))
    if text:
        return text
    return f"HTTP {status_code}"


def _first_text(value: object) -> str:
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
