"""`expect_column_distinct_values_to_contain_set` on a SQL batch fetches only the expected set.

GX's SQL provider for `column.distinct_values.missing_from_column` selected the column's whole
distinct set (+608 MiB of worker RSS on 2M distinct values, perf-baseline). Real GX end to end on
a sqlite batch: providers register against the engine class, so the dialect does not pick the
path. The assertions sit on the statements GX emits and on the mapped outcome.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import great_expectations as gx
import pandas as pd
import pytest
import sqlalchemy as sa
from great_expectations.validator.metric_configuration import MetricConfiguration
from sqlalchemy import event
from sqlalchemy.engine import Engine

from backend.app.datasources.base import CheckSpec
from backend.app.datasources.gx_runner import run_expectations

_TYPE = "expect_column_distinct_values_to_contain_set"
_DISTINCT = 5_000


def _batch(tmp_path: Path, frame: pd.DataFrame) -> tuple[Any, Any]:
    url = f"sqlite:///{tmp_path / 'codes.db'}"
    engine = sa.create_engine(url)
    frame.to_sql("codes", engine, index=False)
    engine.dispose()
    context = gx.get_context(mode="ephemeral")
    source = context.data_sources.add_sqlite(name="sq", connection_string=url)
    asset = source.add_table_asset(name="codes", table_name="codes")
    return context, asset.add_batch_definition_whole_table("bd")


def _codes() -> pd.DataFrame:
    return pd.DataFrame({"code": [f"C{i:05d}" for i in range(_DISTINCT)] + [None, "C00001"]})


class _Fetched:
    """Every DISTINCT select GX sends, and how many rows each returned."""

    def __init__(self) -> None:
        self.selects: list[tuple[str, int]] = []

    def __enter__(self) -> _Fetched:
        event.listen(Engine, "after_cursor_execute", self._record)
        return self

    def __exit__(self, *exc: object) -> None:
        event.remove(Engine, "after_cursor_execute", self._record)

    def _record(self, conn: Any, cursor: Any, statement: str, *rest: Any) -> None:
        flat = " ".join(statement.split())
        if flat.upper().startswith("SELECT DISTINCT"):
            self.selects.append((flat, cursor.rowcount))


def _run(tmp_path: Path, value_set: list[Any]) -> tuple[Any, _Fetched]:
    context, batch_definition = _batch(tmp_path, _codes())
    with _Fetched() as fetched:
        outcome = run_expectations(
            context,
            batch_definition=batch_definition,
            checks=[CheckSpec(_TYPE, {"column": "code", "value_set": value_set})],
            name="contain",
        )
    return outcome.checks[0], fetched


def test_the_distinct_fetch_is_bounded_by_the_set_not_the_column(tmp_path: Path) -> None:
    check, fetched = _run(tmp_path, ["C00001", "C04999", "NOPE"])

    assert fetched.selects, "no DISTINCT select was sent"
    for statement, _rows in fetched.selects:
        assert " IN (" in statement, statement
    assert check.success is False


def _missing(tmp_path: Path, frame: pd.DataFrame, value_set: list[Any]) -> list[Any]:
    """The metric's value, resolved by GX through the registered (overriding) provider."""
    context, batch_definition = _batch(tmp_path, frame)
    batch = batch_definition.get_batch()
    validator = context.get_validator(batch_request=batch_definition.build_batch_request())
    metric = MetricConfiguration(
        "column.distinct_values.missing_from_column",
        {"column": "code", "batch_id": batch.id},
        {"value_set": value_set, "limit": None},
    )
    return list(validator.get_metric(metric))


@pytest.mark.parametrize(
    ("value_set", "success", "missing"),
    [
        (["C00001", "C04999"], True, []),
        (["C00001", "NOPE", "C00002", "ALSO-NOPE"], False, ["NOPE", "ALSO-NOPE"]),
        (["NOPE"], False, ["NOPE"]),
    ],
)
def test_the_outcome_is_what_the_whole_set_fetch_gave(
    tmp_path: Path, value_set: list[str], success: bool, missing: list[str]
) -> None:
    check, _ = _run(tmp_path, value_set)
    assert check.success is success
    # In the expected set's order, as GX's whole-set provider returns them.
    (tmp_path / "metric").mkdir()
    assert _missing(tmp_path / "metric", _codes(), value_set) == missing


@pytest.mark.parametrize(
    ("codes", "value_set", "missing"),
    [
        ([1, 2, 3], [2, 4, 1, 5], [4, 5]),
        (["a", None], ["a", "b"], ["b"]),
        (["dup", "dup"], ["dup", "dup", "z"], ["z"]),
        ([None, None], ["a"], ["a"]),
    ],
)
def test_types_nulls_and_duplicates_match_the_old_provider(
    tmp_path: Path, codes: list[Any], value_set: list[Any], missing: list[Any]
) -> None:
    (tmp_path / "metric").mkdir()
    assert _missing(tmp_path / "metric", pd.DataFrame({"code": codes}), value_set) == missing
