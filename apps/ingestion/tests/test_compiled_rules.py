"""Compiled user-rule filtering before market-data inserts."""

from __future__ import annotations

from pathlib import Path

import pandas as pd

from apps.ingestion.compiled_rules import CompiledRule, apply_compiled_rules, rules_from_document
from apps.ingestion.converters.types import SOURCE_ROW_COLUMN
from apps.ingestion.parsers.dataframe_processor import ProcessedChunk
from apps.ingestion.parsers.validation import empty_rejection_frame


def _chunk(rows: list[dict[str, object]]) -> ProcessedChunk:
    return ProcessedChunk(
        chunk_path=Path("chunk_000001.csv"),
        valid_df=pd.DataFrame(rows),
        rejected_df=empty_rejection_frame(),
        duplicate_df=empty_rejection_frame(),
    )


def _rule(**overrides: object) -> CompiledRule:
    payload: dict[str, object] = {
        "rule_id": "positive_volume",
        "column": "volume",
        "operator": "greater_than",
        "severity": "error",
        "message": "Volume must be positive.",
        "value": "0",
        "compare_column": "",
        "values": (),
    }
    payload.update(overrides)
    values = payload["values"]
    return CompiledRule(
        rule_id=str(payload["rule_id"]),
        column=str(payload["column"]),
        operator=str(payload["operator"]),
        severity=str(payload["severity"]),
        message=str(payload["message"]),
        value=str(payload["value"]),
        compare_column=str(payload["compare_column"]),
        values=tuple(values) if isinstance(values, tuple) else (),
    )


def test_error_rules_remove_failing_rows_and_keep_warnings() -> None:
    chunk = _chunk(
        [
            {SOURCE_ROW_COLUMN: 2, "volume": 0, "high": 12, "low": 9, "close": 11},
            {SOURCE_ROW_COLUMN: 3, "volume": 5, "high": 9, "low": 10, "close": 11},
            {SOURCE_ROW_COLUMN: 4, "volume": 5, "high": 12, "low": 9, "close": None},
        ]
    )
    rules = (
        _rule(),
        _rule(
            rule_id="high_at_least_low",
            column="high",
            operator="greater_than_or_equal_column",
            message="High must be at least low.",
            value="",
            compare_column="low",
        ),
        _rule(
            rule_id="close_present",
            column="close",
            operator="not_null",
            severity="warning",
            message="Close should be present.",
            value="",
        ),
    )

    result = apply_compiled_rules(chunk, rules, "ohlcv")

    assert result.valid_df[SOURCE_ROW_COLUMN].tolist() == [4]
    assert set(result.rejected_df[SOURCE_ROW_COLUMN]) == {2, 3}
    assert set(result.rejected_df["reason_code"]) == {"positive_volume", "high_at_least_low"}


def test_in_set_and_document_parser_accept_scalar_values() -> None:
    rules = rules_from_document(
        {
            "schema_version": 1,
            "asset_type": "ohlcv",
            "rules": [
                {
                    "rule_id": "known_currency",
                    "column": "currency",
                    "operator": "in_set",
                    "values": ["USD", "EUR"],
                    "severity": "error",
                    "message": "Currency must be listed.",
                }
            ],
        }
    )
    chunk = _chunk(
        [
            {SOURCE_ROW_COLUMN: 2, "currency": "USD"},
            {SOURCE_ROW_COLUMN: 3, "currency": "GBP"},
        ]
    )

    result = apply_compiled_rules(chunk, rules, "ohlcv")

    assert result.valid_df[SOURCE_ROW_COLUMN].tolist() == [2]
    assert result.rejected_df["message"].tolist() == ["Currency must be listed."]


def test_non_numeric_comparison_rejects_the_row_instead_of_failing() -> None:
    rules = (_rule(column="close", rule_id="close_positive", message="Close must be positive."),)
    chunk = _chunk(
        [
            {SOURCE_ROW_COLUMN: 2, "close": "nan"},
            {SOURCE_ROW_COLUMN: 3, "close": "12k"},
            {SOURCE_ROW_COLUMN: 4, "close": "11.5"},
        ]
    )

    result = apply_compiled_rules(chunk, rules, "ohlcv")

    assert result.valid_df[SOURCE_ROW_COLUMN].tolist() == [4]
    assert set(result.rejected_df[SOURCE_ROW_COLUMN]) == {2, 3}
