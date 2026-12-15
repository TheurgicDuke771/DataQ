"""Pair and multicolumn checks give a Parquet frame the verdict they give the same data as CSV."""

from __future__ import annotations

import io
from typing import Any

import numpy as np
import pandas as pd
import pyarrow as pa
import pytest

from backend.app.datasources import gx_runner
from backend.app.datasources.base import CheckSpec, SuiteOutcome
from backend.app.datasources.flatfile import read_csv_bytes
from backend.app.datasources.gx_arrow_nulls import numpy_nulls

_SOURCE = pd.DataFrame(
    {
        "a": [1, 2, None, 4, None, 6, 7, 8],
        "b": [1, 3, 3, None, None, 6, 2, 8],
        "c": [1, 5, 6, 7, None, -9, 1, -13],
        "s": ["x", "y", None, "x", None, "z", "x", None],
        "t": ["x", "x", "x", None, None, "z", "y", "w"],
        "d": pd.to_datetime(
            [
                "2026-01-01",
                None,
                "2026-01-03",
                "2026-01-04",
                None,
                "2026-01-06",
                "2026-01-07",
                "2026-01-08",
            ]
        ),
        "e": pd.to_datetime(
            [
                "2026-01-01",
                "2026-01-02",
                None,
                "2026-01-01",
                None,
                "2026-01-06",
                "2026-01-01",
                "2026-01-09",
            ]
        ),
    }
)


def _csv() -> pd.DataFrame:
    return read_csv_bytes(io.BytesIO(_SOURCE.to_csv(index=False).encode()))


def _parquet() -> pd.DataFrame:
    raw = io.BytesIO()
    _SOURCE.to_parquet(raw, index=False)
    raw.seek(0)
    return pd.read_parquet(raw, dtype_backend="pyarrow")


def _pair(expectation: str, a: str, b: str, **kwargs: Any) -> CheckSpec:
    return CheckSpec(expectation, {"column_A": a, "column_B": b, **kwargs})


_CHECKS = [
    *[
        _pair(expectation, a, b, **({"ignore_row_if": rule} if rule else {}))
        for expectation in (
            "expect_column_pair_values_to_be_equal",
            "expect_column_pair_values_a_to_be_greater_than_b",
        )
        for a, b in (("a", "b"), ("s", "t"), ("d", "e"))
        for rule in (None, "neither", "either_value_is_missing")
    ],
    _pair("expect_column_pair_values_a_to_be_greater_than_b", "a", "b", or_equal=True),
    _pair("expect_column_pair_values_to_be_in_set", "a", "b", value_pairs_set=[(1, 1), (6, 6)]),
    CheckSpec("expect_multicolumn_sum_to_equal", {"column_list": ["a", "b", "c"], "sum_total": 3}),
    CheckSpec(
        "expect_multicolumn_sum_to_equal",
        {"column_list": ["a", "b"], "sum_total": 12, "ignore_row_if": "any_value_is_missing"},
    ),
    CheckSpec("expect_compound_columns_to_be_unique", {"column_list": ["a", "s"]}),
    CheckSpec(
        "expect_select_column_values_to_be_unique_within_record", {"column_list": ["a", "b", "c"]}
    ),
]


def _run(frame: pd.DataFrame) -> SuiteOutcome:
    with gx_runner.ephemeral_gx_context() as context:
        asset = context.data_sources.add_pandas(name="p").add_dataframe_asset(name="a")
        return gx_runner.run_expectations(
            context,
            batch_definition=asset.add_batch_definition_whole_dataframe(name="b"),
            checks=_CHECKS,
            name="s",
            batch_parameters={"dataframe": frame},
        )


def _verdict(outcome: SuiteOutcome) -> list[tuple[Any, ...]]:
    return [
        (
            check.success,
            check.errored,
            (check.sample_failures or {}).get("unexpected_count"),
            (check.sample_failures or {}).get("unexpected_percent"),
        )
        for check in outcome.checks
    ]


def test_parquet_verdicts_equal_csv() -> None:
    parquet, csv = _run(_parquet()), _run(_csv())

    assert not any(check.errored for check in csv.checks)
    assert sum(not check.success for check in csv.checks) >= 15
    for spec, ours, expected in zip(_CHECKS, _verdict(parquet), _verdict(csv), strict=True):
        assert ours == expected, spec


@pytest.mark.parametrize(
    ("arrow_type", "values", "expected"),
    [
        (pa.int64(), [1, None], [1.0, np.nan]),
        (pa.float64(), [1.5, None], [1.5, np.nan]),
        (pa.string(), ["x", None], ["x", np.nan]),
        (pa.bool_(), [True, None], [True, np.nan]),
        (pa.timestamp("ms"), [0, None], [pd.Timestamp(0), pd.NaT]),
        (pa.decimal128(5, 2), [None, None], [np.nan, np.nan]),
    ],
)
def test_numpy_nulls_never_leaves_na(
    arrow_type: Any, values: list[Any], expected: list[Any]
) -> None:
    series = pd.Series(pa.array(values, type=arrow_type), dtype=pd.ArrowDtype(arrow_type))
    converted = numpy_nulls(series)

    assert not any(value is pd.NA for value in converted)
    pd.testing.assert_series_equal(
        converted.astype(object), pd.Series(expected, dtype=object), check_index=False
    )


def test_a_column_without_nulls_keeps_its_numpy_type() -> None:
    series = pd.Series([1, 2], dtype=pd.ArrowDtype(pa.int64()))
    assert numpy_nulls(series).dtype == np.dtype("int64")


def test_a_numpy_column_is_left_alone() -> None:
    series = pd.Series([1.0, np.nan])
    assert numpy_nulls(series) is series
