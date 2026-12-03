"""Apply an approved compiled validation document to one staged chunk."""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation

import pandas as pd
from django.utils.dateparse import parse_datetime

from apps.ingestion.converters.types import SOURCE_ROW_COLUMN
from apps.ingestion.parsers.dataframe_processor import ProcessedChunk
from apps.ingestion.parsers.validation import REJECTION_COLUMNS, empty_rejection_frame
from apps.validation_rules.schema import COLUMN_METADATA
from apps.validation_rules.validators import CompiledConfigValidationError

_COLUMN_OPERATORS = frozenset({"greater_than_or_equal_column", "less_than_or_equal_column"})
_NUMERIC_TYPES = frozenset({"number", "integer"})
_BLANK = frozenset({"", "nan", "nat", "none", "<na>", "na"})


@dataclass(frozen=True)
class CompiledRule:
    """One executable rule taken from a stored compiled document."""

    rule_id: str
    column: str
    operator: str
    severity: str
    message: str
    value: str
    compare_column: str
    values: tuple[str, ...]


def rules_from_document(document: Mapping[str, object]) -> tuple[CompiledRule, ...]:
    """Read rules from a document that has already passed schema validation."""

    raw_rules = document.get("rules")
    if not isinstance(raw_rules, list):
        raise CompiledConfigValidationError("rules", "Must be a non-empty JSON array.")
    return tuple(_compiled_rule(item, index) for index, item in enumerate(raw_rules))


def apply_compiled_rules(
    chunk: ProcessedChunk,
    rules: tuple[CompiledRule, ...],
    asset_type: str,
) -> ProcessedChunk:
    """Drop rows that fail error-severity rules. Warnings stay in the valid frame."""

    errors = tuple(rule for rule in rules if rule.severity == "error")
    if chunk.valid_df.empty or not errors:
        return chunk
    remaining, extra = _reject_errors(chunk.valid_df, errors, asset_type)
    if extra.empty:
        return chunk
    rejected = _concat_frames(chunk.rejected_df, extra)
    return ProcessedChunk(
        chunk_path=chunk.chunk_path,
        valid_df=remaining,
        rejected_df=rejected,
        duplicate_df=chunk.duplicate_df,
    )


def _compiled_rule(raw: object, index: int) -> CompiledRule:
    rule = _rule_mapping(raw, index)
    return CompiledRule(
        rule_id=_required_text(rule, "rule_id", index),
        column=_required_text(rule, "column", index),
        operator=_required_text(rule, "operator", index),
        severity=_required_text(rule, "severity", index),
        message=_required_text(rule, "message", index),
        value=_optional_scalar(rule.get("value")),
        compare_column=_optional_text(rule.get("compare_column")),
        values=_optional_values(rule.get("values")),
    )


def _rule_mapping(raw: object, index: int) -> dict[str, object]:
    if not isinstance(raw, Mapping):
        raise CompiledConfigValidationError(f"rules[{index}]", "Must be a JSON object.")
    return {str(key): value for key, value in raw.items()}


def _required_text(rule: Mapping[str, object], key: str, index: int) -> str:
    value = rule.get(key)
    if not isinstance(value, str) or not value.strip():
        raise CompiledConfigValidationError(f"rules[{index}].{key}", "Must be a string.")
    return value


def _optional_text(value: object) -> str:
    if isinstance(value, str):
        return value
    return ""


def _optional_scalar(value: object) -> str:
    if value is None:
        return ""
    return _scalar_text(value)


def _optional_values(value: object) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    return tuple(_scalar_text(item) for item in value)


def _scalar_text(value: object) -> str:
    if isinstance(value, bool) or value is None:
        raise CompiledConfigValidationError("rules", "Rule values must be scalars.")
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise CompiledConfigValidationError("rules", "Rule values must be finite.")
        return format(Decimal(str(value)), "f")
    if isinstance(value, str):
        return value
    raise CompiledConfigValidationError("rules", "Rule values must be scalars.")


def _reject_errors(
    frame: pd.DataFrame,
    rules: tuple[CompiledRule, ...],
    asset_type: str,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    remaining = frame
    parts: list[pd.DataFrame] = []
    for rule in rules:
        failed = _failed_rows(remaining, rule, asset_type)
        if failed.empty:
            continue
        parts.append(failed)
        remaining = _without_source_rows(remaining, failed[SOURCE_ROW_COLUMN].tolist())
    extra = pd.concat(parts, ignore_index=True) if parts else empty_rejection_frame()
    return remaining, extra


def _failed_rows(frame: pd.DataFrame, rule: CompiledRule, asset_type: str) -> pd.DataFrame:
    mask = _failure_mask(frame, rule, _column_type(asset_type, rule.column))
    if not bool(mask.any()):
        return empty_rejection_frame()
    selected = frame.loc[mask, [SOURCE_ROW_COLUMN]].copy()
    selected["reason_code"] = rule.rule_id
    selected["field_name"] = rule.column
    selected["message"] = rule.message
    selected["stage"] = "USER_RULE"
    return selected.loc[:, list(REJECTION_COLUMNS)]


def _column_type(asset_type: str, column: str) -> str:
    metadata = COLUMN_METADATA.get(asset_type, {})
    column_meta = metadata.get(column)
    if column_meta is None:
        return ""
    return column_meta[0]


def _column(frame: pd.DataFrame, name: str) -> pd.Series:
    return pd.Series(frame[name], index=frame.index)


def _failure_mask(frame: pd.DataFrame, rule: CompiledRule, column_type: str) -> pd.Series:
    if rule.column not in frame.columns:
        mask = pd.Series(True, index=frame.index)
    elif rule.operator == "not_null":
        mask = _missing_mask(_column(frame, rule.column))
    elif rule.operator == "in_set":
        mask = _set_fails(_column(frame, rule.column), rule.values, column_type)
    elif rule.operator in _COLUMN_OPERATORS:
        mask = _column_compare_fails(frame, rule, column_type)
    else:
        mask = _constant_compare_fails(frame, rule, column_type)
    return pd.Series(mask, index=frame.index, dtype=bool)


def _missing_mask(series: pd.Series) -> pd.Series:
    text = series.astype(str).str.strip().str.lower()
    return series.isna() | text.isin(_BLANK)


def _constant_compare_fails(
    frame: pd.DataFrame,
    rule: CompiledRule,
    column_type: str,
) -> pd.Series:
    series = _column(frame, rule.column)
    if column_type in _NUMERIC_TYPES:
        mask = _numeric_constant_fails(series, rule.operator, rule.value)
    elif column_type == "date":
        mask = _ordered_fails(series, rule.operator, rule.value, _date_or_none)
    elif column_type == "datetime":
        mask = _ordered_fails(series, rule.operator, rule.value, _datetime_or_none)
    else:
        mask = pd.Series(True, index=series.index, dtype=bool)
    return mask


def _column_compare_fails(
    frame: pd.DataFrame,
    rule: CompiledRule,
    column_type: str,
) -> pd.Series:
    comparable = column_type in _NUMERIC_TYPES or column_type in {"date", "datetime"}
    if rule.compare_column not in frame.columns or not comparable:
        mask = pd.Series(True, index=frame.index, dtype=bool)
    elif column_type in _NUMERIC_TYPES:
        mask = _numeric_column_fails(
            _column(frame, rule.column),
            _column(frame, rule.compare_column),
            rule.operator,
        )
    elif column_type == "date":
        mask = _paired_fails(
            _column(frame, rule.column),
            _column(frame, rule.compare_column),
            rule.operator,
            _date_or_none,
        )
    else:
        mask = _paired_fails(
            _column(frame, rule.column),
            _column(frame, rule.compare_column),
            rule.operator,
            _datetime_or_none,
        )
    return mask


def _set_fails(series: pd.Series, values: tuple[str, ...], column_type: str) -> pd.Series:
    if column_type in _NUMERIC_TYPES:
        allowed_numbers = _decimal_set(values)
        mask = _flags(series, lambda item: _decimal_or_none(item) not in allowed_numbers)
    elif column_type == "date":
        allowed_dates = _date_set(values)
        mask = _flags(series, lambda item: _date_or_none(item) not in allowed_dates)
    elif column_type == "datetime":
        allowed_times = _datetime_set(values)
        mask = _flags(series, lambda item: _datetime_or_none(item) not in allowed_times)
    else:
        allowed_text = set(values)
        mask = _flags(series, lambda item: _text_or_none(item) not in allowed_text)
    return mask


def _numeric_constant_fails(series: pd.Series, operator: str, raw_limit: str) -> pd.Series:
    limit = _decimal_text(raw_limit)
    return _flags(series, lambda item: _number_fails(_decimal_or_none(item), limit, operator))


def _numeric_column_fails(left: pd.Series, right: pd.Series, operator: str) -> pd.Series:
    flags = [
        _number_fails(_decimal_or_none(item), _decimal_or_none(other), operator)
        for item, other in zip(left.tolist(), right.tolist(), strict=True)
    ]
    return pd.Series(flags, index=left.index, dtype=bool)


def _ordered_fails(
    series: pd.Series,
    operator: str,
    raw_limit: str,
    parse: Callable[[object], date | datetime | None],
) -> pd.Series:
    limit = parse(raw_limit)
    return _flags(series, lambda item: _order_fails(parse(item), limit, operator))


def _paired_fails(
    left: pd.Series,
    right: pd.Series,
    operator: str,
    parse: Callable[[object], date | datetime | None],
) -> pd.Series:
    flags = [
        _order_fails(parse(item), parse(other), operator)
        for item, other in zip(left.tolist(), right.tolist(), strict=True)
    ]
    return pd.Series(flags, index=left.index, dtype=bool)


def _flags(series: pd.Series, fail: Callable[[object], bool]) -> pd.Series:
    return pd.Series([fail(item) for item in series.tolist()], index=series.index, dtype=bool)


def _number_fails(left: Decimal | None, right: Decimal | None, operator: str) -> bool:
    if left is None or right is None:
        return True
    return _decimal_comparison_fails(left, right, operator)


def _order_fails(
    left: date | datetime | None,
    right: date | datetime | None,
    operator: str,
) -> bool:
    return _number_fails(_time_key(left), _time_key(right), operator)


def _time_key(value: date | datetime | None) -> Decimal | None:
    key: Decimal | None = None
    if isinstance(value, datetime):
        key = Decimal(str(value.timestamp()))
    elif isinstance(value, date):
        key = Decimal(value.toordinal())
    return key


def _decimal_comparison_fails(left: Decimal, right: Decimal, operator: str) -> bool:
    try:
        return _ordered_comparison(
            left <= right, left < right, left >= right, left > right, operator
        )
    except InvalidOperation:
        return True


def _ordered_comparison(
    greater_fails: bool,
    greater_equal_fails: bool,
    less_fails: bool,
    less_equal_fails: bool,
    operator: str,
) -> bool:
    checked = {
        "greater_than": greater_fails,
        "greater_than_or_equal": greater_equal_fails,
        "greater_than_or_equal_column": greater_equal_fails,
        "less_than": less_fails,
        "less_than_or_equal_column": less_equal_fails,
    }
    return checked.get(operator, True)


def _decimal_set(values: tuple[str, ...]) -> set[Decimal]:
    parsed = {_decimal_text(item) for item in values}
    return {item for item in parsed if item is not None}


def _date_set(values: tuple[str, ...]) -> set[date]:
    parsed = {_date_or_none(item) for item in values}
    return {item for item in parsed if item is not None}


def _datetime_set(values: tuple[str, ...]) -> set[datetime]:
    parsed = {_datetime_or_none(item) for item in values}
    return {item for item in parsed if item is not None}


def _decimal_or_none(item: object) -> Decimal | None:
    parsed = _parsed_decimal(item)
    if parsed is None or not _is_finite(parsed):
        return None
    return parsed


def _parsed_decimal(item: object) -> Decimal | None:
    if isinstance(item, Decimal):
        return item
    text = _decimal_source(item)
    if text is None:
        return None
    return _decimal_text(text)


def _decimal_source(item: object) -> str | None:
    if _missing_decimal(item):
        return None
    if isinstance(item, int | float):
        return str(item)
    return str(item).strip()


def _missing_decimal(item: object) -> bool:
    if isinstance(item, bool) or item is None:
        return True
    return isinstance(item, float) and (math.isnan(item) or math.isinf(item))


def _decimal_text(value: str) -> Decimal | None:
    try:
        return Decimal(value)
    except InvalidOperation:
        return None


def _is_finite(value: Decimal) -> bool:
    try:
        return value.is_finite()
    except InvalidOperation:
        return False


def _date_or_none(item: object) -> date | None:
    parsed: date | None = None
    if isinstance(item, datetime):
        parsed = item.date()
    elif isinstance(item, date):
        parsed = item
    elif isinstance(item, str) and item.strip():
        parsed = _iso_date(item.strip())
    return parsed


def _iso_date(text: str) -> date | None:
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def _datetime_or_none(item: object) -> datetime | None:
    parsed: datetime | None = None
    if isinstance(item, datetime):
        parsed = item if item.tzinfo is not None else item.replace(tzinfo=UTC)
    elif isinstance(item, str) and item.strip():
        parsed = parse_datetime(item.strip())
        if parsed is not None and parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
    if parsed is None or parsed.tzinfo is None:
        return None
    return parsed.astimezone(UTC)


def _text_or_none(item: object) -> str | None:
    if item is None:
        return None
    text = str(item).strip()
    if text.lower() in _BLANK:
        return None
    return text


def _without_source_rows(frame: pd.DataFrame, source_rows: list[object]) -> pd.DataFrame:
    if not source_rows or SOURCE_ROW_COLUMN not in frame.columns:
        return frame
    keep = ~frame[SOURCE_ROW_COLUMN].isin(source_rows)
    return frame.loc[keep].copy()


def _concat_frames(left: pd.DataFrame, right: pd.DataFrame) -> pd.DataFrame:
    frames = [frame for frame in (left, right) if not frame.empty]
    if not frames:
        return empty_rejection_frame()
    return pd.concat(frames, ignore_index=True)
