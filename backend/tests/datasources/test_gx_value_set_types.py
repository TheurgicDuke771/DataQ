"""A date-like value_set string is a date only on a date or timestamp column.

GX coerced every value_set string that parses as a date to a `datetime.date` on SQL batches, so a
text column holding `2026-01-01` compared text with a date and the check errored. Real GX end to
end on sqlite; the engine lanes run the same cases (`tests/support/value_set_lane.py`).
"""

from __future__ import annotations

import datetime
from pathlib import Path
from typing import Any

import great_expectations as gx
import pytest
import sqlalchemy as sa

from backend.app.datasources import gx_metrics
from backend.app.datasources.base import CheckSpec
from backend.app.datasources.gx_runner import run_expectations
from backend.tests.support import value_set_lane


@pytest.fixture
def batch(tmp_path: Path) -> tuple[Any, Any]:
    url = f"sqlite:///{tmp_path / 'codes.db'}"
    engine = sa.create_engine(url)
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE codes (id INTEGER, code VARCHAR(20), day DATE)")
        for row in value_set_lane.ROWS:
            conn.exec_driver_sql("INSERT INTO codes VALUES (?, ?, ?)", row)
    engine.dispose()
    context = gx.get_context(mode="ephemeral")
    source = context.data_sources.add_sqlite(name="sq", connection_string=url)
    asset = source.add_table_asset(name="codes", table_name="codes")
    return context, asset.add_batch_definition_whole_table("bd")


@value_set_lane.CASES
def test_a_date_like_code_is_text_on_a_text_column(
    batch: tuple[Any, Any], expectation_type: str, column: str, value_set: list[str], verdict: bool
) -> None:
    context, batch_definition = batch
    outcome = run_expectations(
        context,
        batch_definition=batch_definition,
        checks=[CheckSpec(expectation_type, {"column": column, "value_set": value_set})],
        name="codes",
    )
    (result,) = outcome.checks
    assert (result.errored, result.error_message, result.success) == (False, None, verdict)


def _driver(module: str, name: str) -> Any:
    import importlib

    return getattr(importlib.import_module(module), name)()


class _Wrapped(sa.types.TypeDecorator[Any]):
    impl = sa.types.Date
    cache_ok = True


@pytest.mark.parametrize(
    ("column_type", "temporal"),
    [
        (sa.types.Date(), True),
        (sa.types.DateTime(), True),
        (sa.types.TIMESTAMP(), True),
        (_Wrapped(), True),
        (sa.types.NullType(), True),  # unknown keeps GX's coercion
        (None, True),
        ("TIMESTAMP_NTZ", True),
        ("date", True),
        # Real dialect classes that are not sa.Date/DateTime subclasses, or wrap one.
        (_driver("snowflake.sqlalchemy", "TIMESTAMP_NTZ"), True),
        (_driver("snowflake.sqlalchemy", "TIMESTAMP_TZ"), True),
        (_driver("databricks.sqlalchemy", "TIMESTAMP"), True),
        (_driver("databricks.sqlalchemy", "TIMESTAMP_NTZ"), True),
        (_driver("pyathena.sqlalchemy.types", "AthenaTimestamp"), True),
        (_driver("pyathena.sqlalchemy.types", "AthenaDate"), True),
        (_driver("sqlalchemy_bigquery", "STRING"), False),
        (sa.types.String(), False),
        (sa.types.Integer(), False),
        ("VARCHAR(20)", False),
    ],
)
def test_only_a_date_timestamp_or_unknown_type_is_temporal(
    column_type: Any, temporal: bool
) -> None:
    assert gx_metrics._is_temporal(column_type) is temporal


def test_the_value_set_follows_the_named_column_case_insensitively_when_unambiguous() -> None:
    raw = ["2026-01-01", "x"]
    metrics = {
        "table.column_types": [
            {"name": "Code", "type": sa.types.String()},
            {"name": "day", "type": sa.types.Date()},
        ]
    }
    assert gx_metrics.typed_value_set(raw, "code", metrics) == raw
    assert gx_metrics.typed_value_set(raw, "day", metrics) == [datetime.date(2026, 1, 1), "x"]
    ambiguous = {"table.column_types": [{"name": "A", "type": sa.types.String()}] * 2}
    assert gx_metrics.typed_value_set(raw, "a", ambiguous)[0] == datetime.date(2026, 1, 1)
    assert gx_metrics.typed_value_set(raw, "missing", None)[0] == datetime.date(2026, 1, 1)
    assert gx_metrics.typed_value_set([], "code", metrics) == []


@pytest.mark.parametrize(
    "value_set",
    [["x", "x"], ["2026-01-01", "2026-01-01"], ["x", "2026-01-01", "x"]],
    ids=["text", "date-like", "mixed"],
)
def test_a_repeated_value_is_counted_once(batch: tuple[Any, Any], value_set: list[str]) -> None:
    context, batch_definition = batch
    checks = [
        CheckSpec("expect_column_distinct_values_to_contain_set", {"column": c, "value_set": v})
        for c, v in (("code", value_set), ("day", ["2026-01-02", "2026-01-02"]))
    ]
    outcome = run_expectations(
        context, batch_definition=batch_definition, checks=checks, name="dup"
    )
    assert [(r.errored, r.success) for r in outcome.checks] == [(False, True), (False, True)]


@pytest.mark.parametrize(
    "provider",
    [
        gx_metrics.BoundedDistinctValuesMissingFromColumn,
        gx_metrics.TypedDistinctValuesMissingFromColumnCount,
        gx_metrics.TypedDistinctValuesNotInSet,
        gx_metrics.TypedDistinctValuesNotInSetCount,
    ],
)
def test_each_provider_receives_the_column_types(provider: Any) -> None:
    """Without this GX dependency every column reads as unknown and the old coercion returns."""
    from great_expectations.validator.metric_configuration import MetricConfiguration

    metric = MetricConfiguration(
        provider.metric_name, {"column": "code", "batch_id": "b"}, {"value_set": []}
    )
    assert "table.column_types" in provider._get_evaluation_dependencies(metric)
