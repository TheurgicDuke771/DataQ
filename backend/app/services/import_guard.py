"""Imported suites are never executed (ADR 0057 §5).

An imported suite holds the results of tests an orchestration provider already ran, so no run
path may queue it. Every run-creating path goes through `ensure_runnable` (one suite) or
`RUNNABLE_SUITE` (a query over many), and the run path leaves imported checks out.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import ColumnElement

from backend.app.core.errors import DataQError
from backend.app.db.models import IMPORTED_ORIGIN, Suite

__all__ = ["RUNNABLE_SUITE", "SuiteNotRunnableError", "ensure_runnable", "is_imported"]


class SuiteNotRunnableError(DataQError):
    status_code = 409
    code = "suite_imported_not_runnable"


#: The predicate a query over suites adds to leave imported suites out of a run.
RUNNABLE_SUITE: ColumnElement[bool] = Suite.origin != IMPORTED_ORIGIN


def is_imported(suite: Any) -> bool:
    return getattr(suite, "origin", None) == IMPORTED_ORIGIN


def ensure_runnable(suite: Suite) -> None:
    """Refuse to run an imported suite (409)."""
    if is_imported(suite):
        raise SuiteNotRunnableError(
            "this suite holds imported test results and is never run by DataQ; its results "
            "arrive when the provider's next build is imported",
            detail={"suite_id": str(suite.id), "origin": IMPORTED_ORIGIN},
        )
