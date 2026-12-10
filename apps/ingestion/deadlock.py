"""Retry a short database write when MySQL reports a deadlock."""

from __future__ import annotations

from collections.abc import Callable

from django.db import OperationalError

_MYSQL_DEADLOCK = 1213
_ATTEMPTS = 3


def retry_on_deadlock[Result](operation: Callable[[], Result]) -> Result:
    """Run `operation` again when MySQL reports a deadlock.

    Call this only when no transaction is open. Error 1213 rolls the whole
    MySQL transaction back, so a retry inside that block runs on a broken
    connection. `operation` must open and finish its own transaction. The last
    attempt is not caught, so a deadlock that keeps happening propagates.
    """

    for _ in range(_ATTEMPTS - 1):
        try:
            return operation()
        except OperationalError as exc:
            if not _is_deadlock(exc):
                raise
    return operation()


def _is_deadlock(exc: OperationalError) -> bool:
    return bool(exc.args) and exc.args[0] == _MYSQL_DEADLOCK
