"""Render decisions that do not depend on Streamlit widgets."""

from __future__ import annotations

from streamlit_app.import_assistant.models import (
    SAVING_TEXT,
    AssistantState,
    CompiledRuleRow,
    IngestionSnapshot,
    ResultRow,
    ValidationRulesSummary,
)

_CLOSE_PHASES = frozenset({"review", "needs_edit", "results", "rejected", "blocked"})


def dialog_dismissible() -> bool:
    """The Close button is the only dismiss control."""

    return False


def close_visible(state: AssistantState) -> bool:
    return state.phase in _CLOSE_PHASES


def saving_active(state: AssistantState) -> bool:
    return any(line.kind == "loading" and line.text == SAVING_TEXT for line in state.messages)


def result_table(state: AssistantState) -> tuple[ResultRow, ...]:
    by_id = {item.ingestion_id: item for item in state.files}
    return tuple(
        _result_row(by_id[ingestion_id])
        for ingestion_id in state.tracked_ids
        if ingestion_id in by_id
    )


def schema_rows(rules: tuple[CompiledRuleRow, ...]) -> tuple[dict[str, str], ...]:
    return tuple(_schema_row(rule) for rule in rules)


def _result_row(item: IngestionSnapshot) -> ResultRow:
    return ResultRow(
        file=item.filename,
        status=item.status,
        validation_rules=_rules_label(item.validation_rules),
        inserted_rows=item.accepted_rows,
        rejected_rows=item.rejected_rows,
    )


def _rules_label(summary: ValidationRulesSummary | None) -> str:
    if summary is None:
        return ""
    return f"{summary.asset_type} v{summary.version} {summary.status} ({summary.rules_count})"


def _schema_row(rule: CompiledRuleRow) -> dict[str, str]:
    return {
        "rule_id": rule.rule_id,
        "column": rule.column,
        "operator": rule.operator,
        "value": _shown_value(rule),
        "severity": rule.severity,
        "message": rule.message,
    }


def _shown_value(rule: CompiledRuleRow) -> str:
    if rule.compare_column:
        return rule.compare_column
    if rule.values:
        return ", ".join(str(item) for item in rule.values)
    return _scalar_text(rule.value)


def _scalar_text(value: str | int | float | None) -> str:
    if value is None:
        return ""
    return str(value)
