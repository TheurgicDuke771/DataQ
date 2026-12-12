"""Imported suites are never executed, and only the import authors them (ADR 0057 §5).

An imported suite holds the results of tests an orchestration provider already ran, so no run
path may queue it. Every run-creating path goes through `ensure_runnable` (one suite) or
`RUNNABLE_SUITE` (a query over many), and the run path leaves imported checks out. Every
authoring path goes through `refuse_imported_suite` or `refuse_imported_checks`.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from sqlalchemy import ColumnElement

from backend.app.core.errors import DataQError
from backend.app.db.models import IMPORTED_KIND, IMPORTED_ORIGIN, Suite

__all__ = [
    "IMPORTED_CHECK_EDITABLE",
    "RUNNABLE_SUITE",
    "ImportedReadOnlyError",
    "SuiteNotRunnableError",
    "ensure_runnable",
    "is_imported",
    "is_imported_check",
    "refuse_imported_checks",
    "refuse_imported_suite",
]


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


class ImportedReadOnlyError(DataQError):
    status_code = 409
    code = "imported_read_only"


#: What a person may change on an imported check (ADR 0057 §5); everything else is the
#: provider's, and the next import would overwrite it.
IMPORTED_CHECK_EDITABLE = ("dimension", "tags", "enabled", "alert snooze")


def is_imported_check(check: Any) -> bool:
    return (
        getattr(check, "origin", None) == IMPORTED_ORIGIN
        or getattr(check, "kind", None) == IMPORTED_KIND
    )


def refuse_imported_suite(suite: Suite, *, action: str) -> None:
    """Refuse ``action`` on an imported suite (409): its checks and target come from the
    provider's tests, so only the import changes them."""
    if is_imported(suite):
        raise ImportedReadOnlyError(
            f"cannot {action}: this suite holds imported test results, which only the import "
            "changes",
            detail={"suite_id": str(suite.id), "origin": IMPORTED_ORIGIN},
        )


def refuse_imported_checks(checks: Iterable[Any], *, action: str) -> None:
    """Refuse ``action`` if any check is imported (409), naming the ones that are."""
    imported = [str(c.id) for c in checks if is_imported_check(c)]
    if imported:
        raise ImportedReadOnlyError(
            f"cannot {action}: {len(imported)} imported check(s) mirror a provider's tests; "
            f"only {', '.join(IMPORTED_CHECK_EDITABLE)} may change",
            detail={"imported_check_ids": imported[:20], "editable": list(IMPORTED_CHECK_EDITABLE)},
        )
