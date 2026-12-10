"""Deadlock retries for short unique-key inserts."""

from __future__ import annotations

import pytest
from django.db import OperationalError

from apps.ingestion.deadlock import retry_on_deadlock

_DEADLOCK = 1213
_LOCK_WAIT = 1205


def test_deadlock_is_retried_until_the_write_succeeds() -> None:
    calls = {"count": 0}

    def operation() -> str:
        calls["count"] += 1
        if calls["count"] < 3:
            raise OperationalError(_DEADLOCK, "Deadlock found when trying to get lock")
        return "stored"

    assert retry_on_deadlock(operation) == "stored"
    assert calls["count"] == 3


def test_other_database_errors_are_not_retried() -> None:
    calls = {"count": 0}

    def operation() -> None:
        calls["count"] += 1
        raise OperationalError(_LOCK_WAIT, "Lock wait timeout exceeded")

    with pytest.raises(OperationalError):
        retry_on_deadlock(operation)
    assert calls["count"] == 1


def test_a_deadlock_on_the_last_attempt_propagates() -> None:
    calls = {"count": 0}

    def operation() -> None:
        calls["count"] += 1
        raise OperationalError(_DEADLOCK, "Deadlock found when trying to get lock")

    with pytest.raises(OperationalError):
        retry_on_deadlock(operation)
    assert calls["count"] == 3


def test_an_operational_error_without_a_code_is_not_retried() -> None:
    calls = {"count": 0}

    def operation() -> None:
        calls["count"] += 1
        raise OperationalError()

    with pytest.raises(OperationalError):
        retry_on_deadlock(operation)
    assert calls["count"] == 1
