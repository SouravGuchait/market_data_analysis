"""Parse Django and FastAPI JSON into assistant models."""

from __future__ import annotations

from collections.abc import Mapping

from streamlit_app.import_assistant.models import (
    DATA_TYPE_ASSET,
    CompiledDocument,
    CompiledRuleRow,
    ContextOutcome,
    IngestionSnapshot,
    InterpretOutcome,
    OwnedConfiguration,
    ValidationRulesSummary,
)

_SCALAR = str | int | float


def queued_ids(payload: object) -> tuple[str, ...]:
    data = _mapping(payload)
    ids: list[str] = []
    for item in _items(data.get("queued")):
        ingestion_id = item.get("id")
        if isinstance(ingestion_id, str) and ingestion_id:
            ids.append(ingestion_id)
    return tuple(ids)


def ingestions_from_payload(payload: object) -> tuple[IngestionSnapshot, ...]:
    rows: list[IngestionSnapshot] = []
    for item in _rows(payload):
        parsed = _ingestion(item)
        if parsed is not None:
            rows.append(parsed)
    return tuple(rows)


def configurations_from_payload(payload: object) -> tuple[OwnedConfiguration, ...]:
    found: list[OwnedConfiguration] = []
    for item in _rows(payload):
        configuration_id = item.get("id")
        asset_type = item.get("asset_type")
        if isinstance(configuration_id, str) and asset_type in DATA_TYPE_ASSET.values():
            found.append(
                OwnedConfiguration(
                    configuration_id,
                    str(asset_type),
                    _text(item, "name"),
                    _version_status(item.get("current_version")),
                )
            )
    return tuple(found)


def interpret_from_payload(payload: object) -> InterpretOutcome:
    data = _mapping(payload)
    asset_type = _text(data, "asset_type")
    document = _document(data.get("compiled_config"), asset_type)
    return InterpretOutcome(
        configuration_id=_text(data, "configuration_id"),
        asset_type=asset_type,
        status=_text(data, "status"),
        is_new_rule=data.get("is_new_rule") is True,
        prompt_message=_text(data, "prompt_message"),
        compiled_config=document,
        issues=_issues(data.get("issues")),
    )


def context_from_payload(payload: object) -> ContextOutcome:
    return ContextOutcome(status=_text(_mapping(payload), "status"))


def _ingestion(item: Mapping[str, object]) -> IngestionSnapshot | None:
    ingestion_id = item.get("id")
    if not isinstance(ingestion_id, str):
        return None
    return IngestionSnapshot(
        ingestion_id=ingestion_id,
        filename=_text(item, "filename"),
        data_type=_text(item, "data_type"),
        status=_text(item, "status"),
        accepted_rows=_count(item.get("accepted_rows")),
        rejected_rows=_count(item.get("rejected_rows")),
        validation_rules=_rules_summary(item.get("validation_rules")),
    )


def _version_status(value: object) -> str:
    current = _mapping(value)
    return _text(current, "status")


def _document(value: object, asset_type: str) -> CompiledDocument | None:
    data = _mapping(value)
    schema_version = data.get("schema_version")
    rules = _rule_rows(data.get("rules"))
    if isinstance(schema_version, bool) or not isinstance(schema_version, int) or not rules:
        return None
    declared = _text(data, "asset_type") or asset_type
    return CompiledDocument(schema_version, declared, rules)


def _rule_rows(value: object) -> tuple[CompiledRuleRow, ...]:
    rows: list[CompiledRuleRow] = []
    for item in _items(value):
        rule = _rule(item)
        if rule is not None:
            rows.append(rule)
    return tuple(rows)


def _rule(item: Mapping[str, object]) -> CompiledRuleRow | None:
    rule_id = _text(item, "rule_id")
    column = _text(item, "column")
    operator = _text(item, "operator")
    severity = _text(item, "severity")
    message = _text(item, "message")
    if not rule_id or not column or not operator or not severity or not message:
        return None
    return CompiledRuleRow(
        rule_id=rule_id,
        column=column,
        operator=operator,
        severity=severity,
        message=message,
        value=_scalar(item.get("value")),
        compare_column=_text(item, "compare_column"),
        values=_scalars(item.get("values")),
    )


def _rules_summary(value: object) -> ValidationRulesSummary | None:
    data = _mapping(value)
    configuration_id = data.get("configuration_id")
    version = data.get("version")
    rules_count = data.get("rules_count")
    if not isinstance(configuration_id, str) or not isinstance(version, int):
        return None
    if (
        isinstance(version, bool)
        or not isinstance(rules_count, int)
        or isinstance(rules_count, bool)
    ):
        return None
    return ValidationRulesSummary(
        configuration_id=configuration_id,
        asset_type=_text(data, "asset_type"),
        version=version,
        status=_text(data, "status"),
        rules_count=rules_count,
    )


def _rows(payload: object) -> tuple[Mapping[str, object], ...]:
    data = _mapping(payload)
    source = data.get("results", payload)
    return _items(source)


def _items(value: object) -> tuple[Mapping[str, object], ...]:
    if not isinstance(value, list):
        return ()
    return tuple(_mapping(item) for item in value if isinstance(item, Mapping))


def _mapping(value: object) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        return {}
    return {str(key): item for key, item in value.items()}


def _text(data: Mapping[str, object], key: str) -> str:
    value = data.get(key)
    if isinstance(value, str):
        return value
    return ""


def _count(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return value


def _issues(value: object) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    return tuple(item for item in value if isinstance(item, str) and item)


def _scalar(value: object) -> _SCALAR | None:
    if isinstance(value, bool) or value in {None, ""}:
        return None
    if isinstance(value, str | int | float):
        return value
    return None


def _scalars(value: object) -> tuple[_SCALAR, ...]:
    if not isinstance(value, list):
        return ()
    found = [_scalar(item) for item in value]
    return tuple(item for item in found if item is not None)
