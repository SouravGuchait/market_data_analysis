"""Chart rows for analytics replies. Warm-up gaps stay null."""

from __future__ import annotations

from streamlit_app.help_assistant.models import ANALYTICS_INTENT, Observation, QueryTable, Turn

ChartRecord = dict[str, str | float | None]


def shows_series(turn: Turn) -> bool:
    if turn.detail.intent != ANALYTICS_INTENT:
        return False
    return bool(turn.detail.observations)


def chart_records(observations: tuple[Observation, ...]) -> list[ChartRecord]:
    columns = chart_columns(observations)
    records: list[ChartRecord] = []
    for row in observations:
        record: ChartRecord = {"time": row.time}
        lookup = dict(row.numbers)
        for name in columns:
            record[name] = lookup.get(name)
        records.append(record)
    return records


def result_records(table: QueryTable) -> list[dict[str, str | None]]:
    frame: list[dict[str, str | None]] = []
    for row in table.rows:
        values = dict(row)
        frame.append({name: values.get(name) for name in table.columns})
    return frame


def chart_columns(observations: tuple[Observation, ...]) -> tuple[str, ...]:
    seen: list[str] = []
    for row in observations:
        for name, _number in row.numbers:
            if name not in seen:
                seen.append(name)
    return tuple(seen)
