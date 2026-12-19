"""`expect_column_values_to_be_unique` evaluated by DataQ on the generic SQL engines (#3106).

GX counts unexpected rows as ``sum(CASE WHEN col IN (<duplicated values>) ...)``. In a SELECT
list that ``IN`` is a SubPlan, and once PostgreSQL's estimate of the duplicated values outgrows
`work_mem` it rescans them for every row: the cost is rows times duplicated values, and a
failing check on a few hundred thousand rows ran past the query limit. Here the count is one
GROUP BY, and the sample rows come from ``WHERE col IN (...)``, which engines plan as a join.

The result carries the keys GX's SUMMARY format gives the rest of the pipeline, under GX's
rules: `unexpected_percent` is over the non-null rows, and an empty or all-null column passes.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from sqlalchemy import BigInteger, case, cast, func, literal, select
from sqlalchemy import column as sql_column
from sqlalchemy.engine import Connection, Dialect
from sqlalchemy.sql import TableClause
from sqlalchemy.sql.expression import ColumnClause

from backend.app.core.logging import get_logger
from backend.app.datasources.base import (
    SAMPLE_ROW_CAP,
    VALUE_SIGNAL_SAMPLE_FAILED,
    VALUE_SIGNAL_STATUS_KEY,
    VALUE_SIGNAL_SUMMARY_KEY,
    CheckOutcome,
    CheckSpec,
    ValueSignalGate,
)
from backend.app.datasources.sql import folding_identifier, is_sql_identifier

log = get_logger(__name__)

UNIQUE_TYPE = "expect_column_values_to_be_unique"
_NATIVE_KWARGS = frozenset({"column", "mostly"})


def is_native_unique(spec: CheckSpec) -> bool:
    """A uniqueness check this module evaluates: only `column` and `mostly` set."""
    column = spec.kwargs.get("column")
    return (
        spec.expectation_type == UNIQUE_TYPE
        and set(spec.kwargs) <= _NATIVE_KWARGS
        and isinstance(column, str)
        and is_sql_identifier(column)
    )


def _count(value: Any) -> int:
    return int(value) if value is not None else 0


def _mostly(spec: CheckSpec) -> float:
    mostly = spec.kwargs.get("mostly")
    return 1.0 if mostly is None else float(mostly)


def counts_statement(target: TableClause, column: str, dialect: Dialect | None) -> Any:
    """``(rows, non-null rows, rows whose value is duplicated)`` in one aggregation."""
    col: ColumnClause[Any] = sql_column(folding_identifier(column, dialect))
    groups = (
        select(col.label("v"), cast(func.count(), BigInteger).label("n"))
        .select_from(target)
        .group_by(col)
        .subquery("dq_groups")
    )
    value, n = groups.c.v, groups.c.n
    return select(
        func.sum(n),
        func.sum(case((value.is_not(None), n), else_=literal(0))),
        func.sum(case((value.is_not(None) & (n > 1), n), else_=literal(0))),
    )


def rows_statement(
    target: TableClause,
    column: str,
    index_columns: list[str],
    dialect: Dialect | None,
    limit: int,
) -> Any:
    """Up to ``limit`` rows whose value is duplicated: the index columns, then the column."""
    col: ColumnClause[Any] = sql_column(folding_identifier(column, dialect))
    duplicated = (
        select(col)
        .select_from(target)
        .where(col.is_not(None))
        .group_by(col)
        .having(func.count() > 1)
    )
    selected: list[ColumnClause[Any]] = [
        sql_column(folding_identifier(name, dialect)) for name in index_columns
    ]
    return select(*selected, col).select_from(target).where(col.in_(duplicated)).limit(limit)


def evaluate_unique(
    conn: Connection,
    *,
    target: TableClause,
    spec: CheckSpec,
    index_columns: list[str] | None,
    value_signal_gate: ValueSignalGate | None,
    value_signal_summary: Callable[[list[Any]], dict[str, Any]],
    population_row_cap: int,
) -> CheckOutcome:
    """The check's outcome; a failed statement is the check's error, as GX reports one."""
    column: str = spec.kwargs["column"]
    expected = dict(spec.kwargs)
    try:
        total, nonnull, unexpected = conn.execute(
            counts_statement(target, column, conn.dialect)
        ).one()
    except Exception as exc:
        conn.rollback()
        return CheckOutcome(
            expectation_type=spec.expectation_type,
            success=False,
            expected_value=expected,
            errored=True,
            error_message=str(exc),
        )
    total, nonnull, unexpected = _count(total), _count(nonnull), _count(unexpected)
    if total == 0 or nonnull == 0:
        success = True
    else:
        success = (nonnull - unexpected) / nonnull >= _mostly(spec)
    sample: dict[str, Any] = {
        "partial_unexpected_list": [],
        "unexpected_count": unexpected,
        "unexpected_percent": unexpected / nonnull * 100 if nonnull else None,
    }
    if unexpected:
        sample.update(
            _sample_rows(
                conn,
                target=target,
                column=column,
                index_columns=list(index_columns or ()),
                unexpected=unexpected,
                value_signal_gate=value_signal_gate,
                value_signal_summary=value_signal_summary,
                population_row_cap=population_row_cap,
            )
        )
    return CheckOutcome(
        expectation_type=spec.expectation_type,
        success=success,
        expected_value=expected,
        sample_failures=sample,
    )


def _sample_rows(
    conn: Connection,
    *,
    target: TableClause,
    column: str,
    index_columns: list[str],
    unexpected: int,
    value_signal_gate: ValueSignalGate | None,
    value_signal_summary: Callable[[list[Any]], dict[str, Any]],
    population_row_cap: int,
) -> dict[str, Any]:
    """The capped sample, the identifier rows and, when the value signal decides masking, the
    population summary, all from one bounded query. A failed query is retried without the
    identifier columns, as GX re-runs without them, so a renamed identifier keeps the sample."""
    attempts = [index_columns, []] if index_columns else [[]]
    population = False
    for attempt in attempts:
        population = (
            value_signal_gate is not None
            and unexpected > SAMPLE_ROW_CAP
            and any(value_signal_gate(name) for name in (column, *attempt))
        )
        limit = population_row_cap if population else SAMPLE_ROW_CAP
        try:
            fetched = conn.execute(
                rows_statement(target, column, attempt, conn.dialect, limit)
            ).all()
        except Exception as exc:
            conn.rollback()
            log.warning(
                "native_unique_sample_failed",
                error_type=type(exc).__name__,
                with_index_columns=bool(attempt),
            )
            continue
        return _shaped(fetched, column, attempt, population, value_signal_summary)
    return {VALUE_SIGNAL_STATUS_KEY: VALUE_SIGNAL_SAMPLE_FAILED} if population else {}


def _shaped(
    fetched: Any,
    column: str,
    index_columns: list[str],
    population: bool,
    value_signal_summary: Callable[[list[Any]], dict[str, Any]],
) -> dict[str, Any]:
    names = [*index_columns, column]
    rows = [dict(zip(names, row, strict=True)) for row in fetched]
    out: dict[str, Any] = {
        "partial_unexpected_list": [row[column] for row in rows[:SAMPLE_ROW_CAP]],
    }
    if index_columns and rows:
        out["unexpected_index_list"] = rows[:SAMPLE_ROW_CAP]
    if population:
        summary = value_signal_summary(rows)
        if summary:
            out[VALUE_SIGNAL_SUMMARY_KEY] = summary
    return out
