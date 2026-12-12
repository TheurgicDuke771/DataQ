"""DataQ's overrides of GX metric providers — imported once, before any validation runs.

GX's `unexpected_rows_query.table` metric (the custom-SQL row sample) sends the user's
statement unbounded and `fetchmany`s at most `MAX_RESULT_RECORDS` rows client-side, so the
warehouse materialises every failing row first (#2082). The override bounds the statement at
the same cap, so every result format sees the same number of rows as before. A statement that
orders its rows is left unbounded: an ORDER BY inside a derived table is not guaranteed to
survive the outer LIMIT, so wrapping it could return an arbitrary 200 rather than the first.

GX's `column.distinct_values.missing_from_column` (`expect_column_distinct_values_to_contain_set`)
fetches the column's whole distinct set to find which expected values are absent, so a
high-cardinality column materialises in the worker. The override asks only for the distinct
values that are in the expected set — the same `IN` the metric's count sibling already sends —
so the fetch is bounded by the set, not the column.

GX's SQL providers for the distinct-values set metrics (`_contain_set`, `_be_in_set`,
`_equal_set`) turn every value_set string that parses as a date into a `datetime.date`, so a
text column holding codes like `2026-01-01` compared text with a date and the check errored.
The overrides coerce only when the column's reflected type is a date or timestamp, or unknown.
"""

from __future__ import annotations

import re
from typing import Any

import sqlalchemy as sa
from great_expectations.constants import MAX_DISTINCT_VALUES, MAX_RESULT_RECORDS
from great_expectations.core.metric_domain_types import MetricDomainTypes
from great_expectations.execution_engine import SqlAlchemyExecutionEngine, pandas_execution_engine
from great_expectations.expectations.metrics.column_aggregate_metrics.column_distinct_values import (  # noqa: E501
    _coerce_value_set_for_sql,
)
from great_expectations.expectations.metrics.column_aggregate_metrics.column_distinct_values_missing_from_column import (  # noqa: E501
    ColumnDistinctValuesMissingFromColumn,
    ColumnDistinctValuesMissingFromColumnCount,
)
from great_expectations.expectations.metrics.column_aggregate_metrics.column_distinct_values_not_in_set import (  # noqa: E501
    ColumnDistinctValuesNotInSet,
    ColumnDistinctValuesNotInSetCount,
)
from great_expectations.expectations.metrics.metric_provider import metric_value
from great_expectations.expectations.metrics.query_metrics.query_table.unexpected_rows_query_table import (  # noqa: E501
    UnexpectedRowsQueryTable,
)

#: T-SQL rejects an ORDER BY inside a derived table without TOP, which a user's statement
#: may carry; it keeps GX's client-side bound only.
_UNWRAPPED_DIALECTS = frozenset({"mssql"})
#: Anywhere in the statement, deliberately: a nested ORDER BY only costs the old behaviour.
_ORDER_BY = re.compile(r"\border\s+by\b", re.IGNORECASE)


def bounded_statement(statement: str, *, dialect: Any, limit: int) -> Any:
    """``statement`` as a derived table with a dialect-compiled row limit."""
    if dialect.name in _UNWRAPPED_DIALECTS or _ORDER_BY.search(statement):
        return sa.text(statement)
    derived = sa.text(f"({statement}) AS dataq_unexpected_rows")
    return sa.select(sa.literal_column("*")).select_from(derived).limit(limit)


class BoundedUnexpectedRowsQueryTable(UnexpectedRowsQueryTable):  # type: ignore[misc]
    """`unexpected_rows_query.table` with the row cap pushed into the statement.

    GX registers providers from the `metric_value` methods a class declares, so the SQL
    provider is redeclared here — the body is `QueryTable._sqlalchemy` with the bound added.
    """

    # A staticmethod, not a method: GX looks the provider up with getattr(cls, ...), which returns
    # the same plain function either way, and calls it as metric_fn(cls=<provider class>, ...) —
    # so `cls` arrives by keyword and its name is load-bearing. Declared static so linters (and
    # CodeQL py/not-named-self) don't read `cls` as a misnamed `self`.
    @staticmethod
    @metric_value(engine=SqlAlchemyExecutionEngine)  # type: ignore[untyped-decorator]
    def _sqlalchemy(
        cls: Any,
        execution_engine: SqlAlchemyExecutionEngine,
        metric_domain_kwargs: dict[str, Any],
        metric_value_kwargs: dict[str, Any],
        metrics: dict[str, Any],
        runtime_configuration: dict[str, Any],
    ) -> list[dict[str, Any]]:
        batch_selectable, _, _ = execution_engine.get_compute_domain(
            metric_domain_kwargs, domain_type=MetricDomainTypes.TABLE
        )
        substituted = cls._get_substituted_batch_subquery_from_query_and_batch_selectable(
            query=cls._get_query_from_metric_value_kwargs(metric_value_kwargs),
            batch_selectable=batch_selectable,
            execution_engine=execution_engine,
        )
        if metric_value_kwargs.get("fetch_all", False):
            records: list[dict[str, Any]] = (
                cls._get_sqlalchemy_records_from_substituted_batch_subquery(
                    substituted_batch_subquery=substituted,
                    execution_engine=execution_engine,
                    fetch_all=True,
                )
            )
            return records
        statement = bounded_statement(
            substituted, dialect=execution_engine.engine.dialect, limit=MAX_RESULT_RECORDS
        )
        rows = execution_engine.execute_query(statement).fetchmany(MAX_RESULT_RECORDS)
        return [row._asdict() for row in rows]


_TEMPORAL_TYPES = (sa.types.Date, sa.types.DateTime)


def _is_temporal(column_type: Any) -> bool:
    """Whether a reflected column type is a date or timestamp; an unknown type counts as one,
    which keeps GX's coercion where DataQ cannot tell."""
    if isinstance(column_type, sa.types.TypeDecorator):
        column_type = column_type.impl_instance
    if column_type is None or isinstance(column_type, sa.types.NullType):
        return True
    if isinstance(column_type, _TEMPORAL_TYPES):
        return True
    name = (
        type(column_type).__name__ if isinstance(column_type, sa.types.TypeEngine) else column_type
    )
    return any(word in str(name).upper() for word in ("DATE", "TIMESTAMP"))


def _column_type(column: str, metrics: dict[str, Any] | None) -> Any:
    types = (metrics or {}).get("table.column_types") or []
    exact = [entry.get("type") for entry in types if entry.get("name") == column]
    if exact:
        return exact[0]
    folded = [
        entry.get("type") for entry in types if str(entry.get("name")).lower() == column.lower()
    ]
    return folded[0] if len(folded) == 1 else None


def typed_value_set(value_set: list[Any], column: str, metrics: dict[str, Any] | None) -> list[Any]:
    """`value_set` as the column compares it: date-like strings become dates only for a
    temporal (or unknown) column."""
    if not value_set:
        return []
    if _is_temporal(_column_type(column, metrics)):
        return list(_coerce_value_set_for_sql(value_set))
    return list(value_set)


def _set_domain(
    execution_engine: SqlAlchemyExecutionEngine,
    metric_domain_kwargs: dict[str, Any],
    metric_value_kwargs: dict[str, Any],
    metrics: dict[str, Any] | None,
) -> tuple[Any, sa.ColumnClause[Any], list[Any]]:
    selectable, _, accessor = execution_engine.get_compute_domain(
        metric_domain_kwargs, MetricDomainTypes.COLUMN
    )
    name = accessor["column"]
    value_set = typed_value_set(metric_value_kwargs.get("value_set") or [], name, metrics)
    return selectable, sa.column(name), value_set


class BoundedDistinctValuesMissingFromColumn(ColumnDistinctValuesMissingFromColumn):  # type: ignore[misc]
    """`column.distinct_values.missing_from_column` with the expected set pushed into the query."""

    @staticmethod
    @metric_value(engine=SqlAlchemyExecutionEngine)  # type: ignore[untyped-decorator]
    def _sqlalchemy(
        cls: Any,
        execution_engine: SqlAlchemyExecutionEngine,
        metric_domain_kwargs: dict[str, Any],
        metric_value_kwargs: dict[str, Any],
        **kwargs: Any,
    ) -> list[Any]:
        selectable, column, value_set = _set_domain(
            execution_engine, metric_domain_kwargs, metric_value_kwargs, kwargs.get("metrics")
        )
        if not value_set:
            return []
        limit = metric_value_kwargs.get("limit") or MAX_DISTINCT_VALUES
        query = (
            sa.select(column)
            .where(column.is_not(None), column.in_(value_set))
            .distinct()
            .select_from(selectable)
        )
        present = {row[0] for row in execution_engine.execute_query(query).fetchall()}
        return [value for value in value_set if value not in present][:limit]


class TypedDistinctValuesMissingFromColumnCount(ColumnDistinctValuesMissingFromColumnCount):  # type: ignore[misc]
    """`column.distinct_values.missing_from_column.count`, coercing by the column's type."""

    @staticmethod
    @metric_value(engine=SqlAlchemyExecutionEngine)  # type: ignore[untyped-decorator]
    def _sqlalchemy(
        cls: Any,
        execution_engine: SqlAlchemyExecutionEngine,
        metric_domain_kwargs: dict[str, Any],
        metric_value_kwargs: dict[str, Any],
        **kwargs: Any,
    ) -> int:
        selectable, column, value_set = _set_domain(
            execution_engine, metric_domain_kwargs, metric_value_kwargs, kwargs.get("metrics")
        )
        if not value_set:
            return 0
        query = (
            sa.select(sa.func.count(sa.distinct(column)))
            .where(column.is_not(None), column.in_(value_set))
            .select_from(selectable)
        )
        found = execution_engine.execute_query(query).scalar() or 0
        return len(set(value_set)) - int(found)  # a repeated value is missing once


def _not_in_set(column: sa.ColumnClause[Any], value_set: list[Any]) -> list[Any]:
    """Non-null values outside the set; an empty set makes every non-null value a violation."""
    return [column.is_not(None), *([column.notin_(value_set)] if value_set else [])]


class TypedDistinctValuesNotInSetCount(ColumnDistinctValuesNotInSetCount):  # type: ignore[misc]
    """`column.distinct_values.not_in_set.count`, coercing by the column's type."""

    @staticmethod
    @metric_value(engine=SqlAlchemyExecutionEngine)  # type: ignore[untyped-decorator]
    def _sqlalchemy(
        cls: Any,
        execution_engine: SqlAlchemyExecutionEngine,
        metric_domain_kwargs: dict[str, Any],
        metric_value_kwargs: dict[str, Any],
        **kwargs: Any,
    ) -> int:
        selectable, column, value_set = _set_domain(
            execution_engine, metric_domain_kwargs, metric_value_kwargs, kwargs.get("metrics")
        )
        query = (
            sa.select(sa.func.count(sa.distinct(column)))
            .where(*_not_in_set(column, value_set))
            .select_from(selectable)
        )
        return int(execution_engine.execute_query(query).scalar() or 0)


class TypedDistinctValuesNotInSet(ColumnDistinctValuesNotInSet):  # type: ignore[misc]
    """`column.distinct_values.not_in_set`, coercing by the column's type."""

    @staticmethod
    @metric_value(engine=SqlAlchemyExecutionEngine)  # type: ignore[untyped-decorator]
    def _sqlalchemy(
        cls: Any,
        execution_engine: SqlAlchemyExecutionEngine,
        metric_domain_kwargs: dict[str, Any],
        metric_value_kwargs: dict[str, Any],
        **kwargs: Any,
    ) -> list[Any]:
        selectable, column, value_set = _set_domain(
            execution_engine, metric_domain_kwargs, metric_value_kwargs, kwargs.get("metrics")
        )
        limit = metric_value_kwargs.get("limit") or MAX_DISTINCT_VALUES
        query = (
            sa.select(column)
            .where(*_not_in_set(column, value_set))
            .distinct()
            .limit(limit)
            .select_from(selectable)
        )
        return [row[0] for row in execution_engine.execute_query(query).fetchall()]


# GX fingerprints every pandas batch under this size by hashing the WHOLE frame — every column,
# not just the checked ones — into a batch marker DataQ never reads. On a text column that
# materialises one Python string per cell, and an unhashable cell falls back to pickling the frame:
# a unique 49-char column peaked at 626 B/row with the hash, 48 without (#2149).
pandas_execution_engine.HASH_THRESHOLD = 0


_REGEX_MODULES = (
    "great_expectations.expectations.metrics.util",
    "great_expectations.expectations.regex_based_column_map_expectation",
    "great_expectations.expectations.metrics.column_aggregate_metrics.column_values_match_regex_values",
    "great_expectations.expectations.metrics.column_aggregate_metrics.column_values_not_match_regex_values",
    "great_expectations.expectations.metrics.column_map_metrics.column_values_match_regex",
    "great_expectations.expectations.metrics.column_map_metrics.column_values_not_match_regex",
    "great_expectations.expectations.metrics.column_map_metrics.column_values_match_regex_list",
    "great_expectations.expectations.metrics.column_map_metrics.column_values_not_match_regex_list",
)


def _with_athena_regex(original: Any) -> Any:
    """GX has a regex branch for Trino but none for Athena, whose engine is Trino's: every regex
    expectation errored on the pyathena dialect (#2131, live-found)."""

    def get_dialect_regex_expression(
        column: Any, regex: str, dialect: Any, positive: bool = True
    ) -> Any:
        if getattr(dialect, "name", None) == "awsathena":
            match = sa.func.regexp_like(column, sa.literal(regex))
            return match if positive else sa.not_(match)
        return original(column, regex, dialect, positive)

    get_dialect_regex_expression.dataq_athena = True  # type: ignore[attr-defined]
    return get_dialect_regex_expression


def _install_athena_regex() -> None:
    import importlib

    name = "get_dialect_regex_expression"
    for module_name in _REGEX_MODULES:
        module = importlib.import_module(module_name)
        current = getattr(module, name)
        if not getattr(current, "dataq_athena", False):
            setattr(module, name, _with_athena_regex(current))


_install_athena_regex()
