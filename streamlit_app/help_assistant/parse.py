"""Parse FastAPI assistant JSON into typed replies."""

from __future__ import annotations

from collections.abc import Mapping
from http import HTTPStatus

import httpx

from streamlit_app.help_assistant.models import (
    AnalyticsSnapshot,
    ApprovalOutcome,
    AssistantError,
    AssistantReply,
    Observation,
    Presentation,
    QueryTable,
    SeriesIdentity,
    SourceBadge,
    SqlApproval,
    message_for_status,
)

_TIME_KEYS = ("timestamp", "bucket_start", "trading_date", "date")
_SERIES_KEYS = (
    "open",
    "high",
    "low",
    "close",
    "volume",
    "value",
    "sma",
    "ema",
    "macd",
    "signal",
    "histogram",
    "middle",
    "upper",
    "lower",
    "width",
    "atr",
    "rsi",
    "percent_k",
    "percent_d",
    "simple_return",
    "log_return",
    "drawdown",
    "peak",
)


def reply_from_response(response: httpx.Response) -> AssistantReply:
    payload = _json_object(response)
    failed = response.status_code >= HTTPStatus.BAD_REQUEST or payload.get("success") is False
    if failed:
        raise AssistantError(
            message_for_status(response.status_code, payload),
            response.status_code,
        )
    return reply_from_payload(payload)


def reply_from_payload(payload: Mapping[str, object]) -> AssistantReply:
    _reject_failure(payload)
    body = _body(payload)
    if _text_field(body, "answer") or _text_field(body, "intent"):
        return _unified(body)
    if _text_field(body, "response"):
        return _plain_chat(body)
    raise AssistantError(
        "Unexpected response from the assistant",
        int(HTTPStatus.BAD_GATEWAY),
    )


def _reject_failure(payload: Mapping[str, object]) -> None:
    if payload.get("success") is not False:
        return
    code = int(HTTPStatus.BAD_REQUEST)
    raise AssistantError(message_for_status(code, payload), code)


def _body(payload: Mapping[str, object]) -> Mapping[str, object]:
    """Unwrap ``{success, data}`` only. Flat replies keep their analytics ``data``."""

    data = payload.get("data")
    if "success" in payload and isinstance(data, dict):
        return _row(data)
    return payload


def _unified(body: Mapping[str, object]) -> AssistantReply:
    data = _mapping(body.get("data"))
    return AssistantReply(
        conversation_id=_string(body.get("conversation_id")),
        answer=_string(body.get("answer")),
        intent=_string(body.get("intent")),
        status=_status(body.get("status")),
        presentation=Presentation(_sources(body.get("sources")), _snapshot(data)),
        approval=_approval(body.get("mysql_approval")),
    )


def outcome_from_response(response: httpx.Response) -> ApprovalOutcome:
    payload = _json_object(response)
    failed = response.status_code >= HTTPStatus.BAD_REQUEST or payload.get("success") is False
    if failed:
        raise AssistantError(
            message_for_status(response.status_code, payload),
            response.status_code,
        )
    data = _mapping(payload.get("data"))
    if "rows" not in data:
        return ApprovalOutcome("The query was not approved.", None)
    return ApprovalOutcome(_result_text(data), _query_table(data))


def _plain_chat(body: Mapping[str, object]) -> AssistantReply:
    return AssistantReply(
        conversation_id=_string(body.get("conversation_id")),
        answer=_string(body.get("response")),
        intent="documentation",
        status="completed",
        presentation=Presentation((), AnalyticsSnapshot.empty()),
    )


def _snapshot(data: Mapping[str, object]) -> AnalyticsSnapshot:
    identity = SeriesIdentity(
        _string(data.get("metric")),
        _string(data.get("instrument_symbol")),
        _string(data.get("exchange_code")),
        _string(data.get("timeframe")),
        _window(data.get("window")),
    )
    return AnalyticsSnapshot(identity, _observations(data))


def _observations(data: Mapping[str, object]) -> tuple[Observation, ...]:
    raw = data.get("results")
    if not isinstance(raw, list):
        return ()
    found: list[Observation] = []
    for item in raw:
        parsed = _observation(item)
        if parsed is not None:
            found.append(parsed)
    return tuple(found)


def _observation(item: object) -> Observation | None:
    if not isinstance(item, dict):
        return None
    row = _row(item)
    stamp = _time(row)
    if stamp == "":
        return None
    return Observation(stamp, _numbers(row))


def _time(row: Mapping[str, object]) -> str:
    for key in _TIME_KEYS:
        text = row.get(key)
        if isinstance(text, str) and text:
            return text
    return ""


def _numbers(row: Mapping[str, object]) -> tuple[tuple[str, float | None], ...]:
    found: list[tuple[str, float | None]] = []
    for key in _SERIES_KEYS:
        if key not in row:
            continue
        include, number = _optional_float(row[key])
        if include:
            found.append((key, number))
    return tuple(found)


def _optional_float(value: object) -> tuple[bool, float | None]:
    include = False
    number: float | None = None
    if value is None:
        include = True
    elif isinstance(value, str):
        include, number = _float_text(value)
    elif isinstance(value, int | float) and not isinstance(value, bool):
        include = True
        number = float(value)
    return include, number


def _float_text(value: str) -> tuple[bool, float | None]:
    cleaned = value.strip()
    if cleaned == "":
        return False, None
    try:
        return True, float(cleaned)
    except ValueError:
        return False, None


def _sources(value: object) -> tuple[SourceBadge, ...]:
    if not isinstance(value, list):
        return ()
    found: list[SourceBadge] = []
    for item in value:
        badge = _source(item)
        if badge is not None:
            found.append(badge)
    return tuple(found)


def _source(item: object) -> SourceBadge | None:
    if not isinstance(item, dict):
        return None
    name = item.get("name")
    kind = item.get("type")
    if not isinstance(name, str) or name == "":
        return None
    label = kind if isinstance(kind, str) else ""
    return SourceBadge(label, name)


def _mapping(value: object) -> Mapping[str, object]:
    if isinstance(value, dict):
        return _row(value)
    return {}


def _row(value: dict[object, object]) -> dict[str, object]:
    return {str(key): item for key, item in value.items()}


def _json_object(response: httpx.Response) -> dict[str, object]:
    try:
        payload = response.json()
    except ValueError:
        return {}
    if not isinstance(payload, dict):
        return {}
    return _row(payload)


def _text_field(body: Mapping[str, object], key: str) -> bool:
    return isinstance(body.get(key), str)


def _approval(value: object) -> SqlApproval | None:
    row = _mapping(value)
    approval_id = _string(row.get("approval_id"))
    sql = _string(row.get("sql"))
    if approval_id == "" or sql == "":
        return None
    return SqlApproval(
        approval_id,
        sql,
        _pairs(row.get("parameters")),
        _string(row.get("database")),
        _strings(row.get("views")),
        _string(row.get("scope")),
        _window(row.get("row_limit")),
        _string(row.get("django_gap")),
        _string(row.get("expires_at")),
        _status(row.get("status")),
    )


def _query_table(data: Mapping[str, object]) -> QueryTable:
    columns = _strings(data.get("columns"))
    return QueryTable(columns, _query_rows(data.get("rows"), columns), data.get("limited") is True)


def _query_rows(
    value: object,
    columns: tuple[str, ...],
) -> tuple[tuple[tuple[str, str | None], ...], ...]:
    if not isinstance(value, list):
        return ()
    found: list[tuple[tuple[str, str | None], ...]] = []
    for item in value:
        parsed = _query_row(item, columns)
        if parsed is not None:
            found.append(parsed)
    return tuple(found)


def _query_row(
    item: object,
    columns: tuple[str, ...],
) -> tuple[tuple[str, str | None], ...] | None:
    if not isinstance(item, dict):
        return None
    row = _row(item)
    return tuple((name, _cell(row.get(name))) for name in columns)


def _cell(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    return _number_text(value)


def _number_text(value: object) -> str | None:
    if isinstance(value, int | float) and not isinstance(value, bool):
        return str(value)
    return None


def _pairs(value: object) -> tuple[tuple[str, str], ...]:
    row = _mapping(value)
    return tuple(
        (key, item) for key, item in row.items() if isinstance(item, str) and item != ""
    )


def _strings(value: object) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    return tuple(item for item in value if isinstance(item, str) and item)


def _result_text(data: Mapping[str, object]) -> str:
    text = _string(data.get("answer"))
    if text:
        return text
    return "The approved query finished."


def _status(value: object) -> str:
    if isinstance(value, str) and value:
        return value
    return "completed"


def _window(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return value


def _string(value: object) -> str:
    if isinstance(value, str):
        return value
    return ""
