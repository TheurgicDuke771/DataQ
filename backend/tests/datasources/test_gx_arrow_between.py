"""`between` on an Arrow number column: GX's vectorized comparison, the per-cell verdict."""

from __future__ import annotations

import io
import itertools
from datetime import datetime
from typing import Any

import numpy as np
import pandas as pd
import pyarrow as pa
import pytest
from great_expectations.expectations import registry
from great_expectations.expectations.metrics.column_map_metrics.column_values_between import (
    ColumnValuesBetween,
)

from backend.app.datasources import gx_frame_metrics, gx_runner
from backend.app.datasources.base import CheckSpec
from backend.app.datasources.flatfile import read_csv_bytes

_PER_CELL = gx_frame_metrics._PER_CELL_BETWEEN
_VALUES = {
    "int": pa.array([-3, 0, 1, 5, 10, 11, 2**62], type=pa.int64()),
    "int8": pa.array([-3, 0, 1, 5, 10, 11, 127], type=pa.int8()),
    "uint": pa.array([0, 1, 5, 10, 11, 2**63], type=pa.uint64()),
    "float": pa.array([-0.5, 0.0, 1.0, 5.5, 10.0, 10.5, float("nan"), float("inf")]),
    "float32": pa.array([-0.5, 0.0, 1.0, 5.5, 10.0, 10.5], type=pa.float32()),
}
_BOUNDS = [None, 0, 1, 10, 10.0, 5.5, -1, 2**63, 2**70, -(2**70)]


def _arrow(name: str) -> pd.Series:
    values = _VALUES[name]
    return pd.Series(values, dtype=pd.ArrowDtype(values.type))


def _verdict(fn: Any, column: pd.Series, *args: Any) -> Any:
    try:
        return pd.Series(fn(ColumnValuesBetween, column, *args)).astype(bool).tolist()
    except Exception as exc:  # the per-cell path's own errors must survive
        return type(exc)


@pytest.mark.parametrize("name", sorted(_VALUES))
def test_matches_the_per_cell_comparison(name: str) -> None:
    column = _arrow(name)
    compared = 0
    for low, high, strict_min, strict_max in itertools.product(
        _BOUNDS, _BOUNDS, (None, True), (None, True)
    ):
        args = (low, high, strict_min, strict_max)
        expected = _verdict(_PER_CELL, column, *args)
        ours = _verdict(gx_frame_metrics.between_values, column, *args)
        assert ours == expected, args
        compared += isinstance(expected, list)
    assert compared >= 250


@pytest.mark.parametrize("bounds", [("1", "9"), (True, 5), (1, None)])
def test_only_numeric_bounds_on_number_columns_are_vectorized(bounds: tuple[Any, Any]) -> None:
    vectorizable = gx_frame_metrics._vectorizable(_arrow("int"), *bounds)
    assert vectorizable is (bounds == (1, None))
    assert not gx_frame_metrics._vectorizable(pd.Series([1, 2]), 1, None)
    assert not gx_frame_metrics._vectorizable(
        pd.Series(["a"], dtype=pd.ArrowDtype(pa.string())), 1, None
    )


def test_the_installed_check_never_maps_a_parquet_column(monkeypatch: pytest.MonkeyPatch) -> None:
    source = pd.DataFrame(
        {
            "n": [None if i % 9 == 0 else i % 30 for i in range(3_000)],
            "ts": pd.to_datetime(
                [None if i % 7 == 0 else f"2026-01-{1 + i % 28:02d}" for i in range(3_000)]
            ),
        }
    )
    raw = io.BytesIO()
    source.to_parquet(raw, index=False)
    raw.seek(0)
    parquet = pd.read_parquet(raw, dtype_backend="pyarrow")
    csv = read_csv_bytes(io.BytesIO(source.to_csv(index=False).encode()))
    checks = [
        CheckSpec("expect_column_values_to_be_between", {"column": "n", **bounds})
        for bounds in ({"min_value": 2, "max_value": 20}, {"max_value": 7, "strict_max": True})
    ]
    assert (
        registry._registered_metrics["column_values.between.condition"]["providers"][
            "PandasExecutionEngine"
        ][1]
        is gx_frame_metrics._between
    )

    def run(frame: pd.DataFrame, checks: list[CheckSpec]) -> list[Any]:
        with gx_runner.ephemeral_gx_context() as context:
            asset = context.data_sources.add_pandas(name="p").add_dataframe_asset(name="a")
            outcome = gx_runner.run_expectations(
                context,
                batch_definition=asset.add_batch_definition_whole_dataframe(name="b"),
                checks=checks,
                name="s",
                batch_parameters={"dataframe": frame},
            )
        return [
            (
                c.success,
                c.errored,
                (c.sample_failures or {}).get("unexpected_count"),
                (c.sample_failures or {}).get("unexpected_percent"),
            )
            for c in outcome.checks
        ]

    on_time = [
        CheckSpec(
            "expect_column_values_to_be_between",
            {"column": "ts", "min_value": datetime(2026, 1, 5), "max_value": datetime(2026, 1, 20)},
        )
    ]
    ours = run(parquet, on_time)
    providers = registry._registered_metrics["column_values.between.condition"]["providers"]
    monkeypatch.setitem(
        providers, "PandasExecutionEngine", (ColumnValuesBetween, ColumnValuesBetween._pandas)
    )
    assert ours == run(parquet, on_time)
    assert ours[0][2]
    monkeypatch.undo()

    expected = run(csv, checks)
    monkeypatch.setattr(pd.Series, "map", _no_map)
    assert run(parquet, checks) == expected
    assert not expected[0][0] and not expected[0][1]


def _no_map(*_args: Any, **_kwargs: Any) -> Any:
    raise AssertionError("compared one cell at a time")


def test_numpy_columns_keep_gx_path() -> None:
    column = pd.Series(np.arange(5))
    assert _verdict(gx_frame_metrics.between_values, column, 1, 3, None, None) == [
        False,
        True,
        True,
        True,
        False,
    ]
