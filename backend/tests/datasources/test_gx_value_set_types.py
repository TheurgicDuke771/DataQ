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
