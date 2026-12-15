"""The bounded pandas failing-row metrics: same results as GX's own, from a bounded set of rows."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pandas as pd
import pytest
from great_expectations.expectations import registry
from great_expectations.expectations.metrics.map_metric_provider import (
    map_condition_auxilliary_methods as gx_index,
)

from backend.app.datasources import gx_frame_metrics, gx_runner
from backend.app.datasources.base import CheckSpec, SuiteOutcome

_ROWS = 12_000


def _frame() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "id": range(_ROWS),
            "amount": [None if i % 7 == 0 else i % 50 for i in range(_ROWS)],
            "other": [None if i % 11 == 0 else i % 3 for i in range(_ROWS)],
            "code": [None if i % 5 == 0 else f"c{i % 40}" for i in range(_ROWS)],
        }
    )


def _arrow() -> pd.DataFrame:
    return _frame().convert_dtypes(dtype_backend="pyarrow")


def _shuffled() -> pd.DataFrame:
    return _frame().sample(frac=1.0, random_state=3)


def _duplicate_labels() -> pd.DataFrame:
    return _frame().set_index(pd.Index([i % 100 for i in range(_ROWS)]))


_CHECKS = [
    CheckSpec("expect_column_values_to_be_between", {"column": "amount", "max_value": 10}),
    CheckSpec("expect_column_values_to_not_be_null", {"column": "amount"}),
    CheckSpec("expect_column_values_to_be_null", {"column": "amount"}),
    CheckSpec("expect_column_values_to_be_unique", {"column": "code"}),
    CheckSpec("expect_column_values_to_be_unique", {"column": "id"}),
    CheckSpec("expect_column_values_to_match_regex", {"column": "code", "regex": "^c1"}),
    CheckSpec("expect_column_values_to_be_in_set", {"column": "code", "value_set": ["c1"]}),
    CheckSpec(
        "expect_column_values_to_be_between",
        {
            "column": "amount",
            "max_value": 10,
            "row_condition": "other == 1",
            "condition_parser": "pandas",
        },
    ),
    *[
        CheckSpec(
            "expect_column_pair_values_to_be_equal",
            {"column_A": "amount", "column_B": "other", "ignore_row_if": rule},
        )
        for rule in ("neither", "either_value_is_missing", "both_values_are_missing")
    ],
    CheckSpec(
        "expect_select_column_values_to_be_unique_within_record",
        {"column_list": ["amount", "other"], "ignore_row_if": "any_value_is_missing"},
    ),
    CheckSpec("expect_compound_columns_to_be_unique", {"column_list": ["amount", "code"]}),
]


def _run(frame: pd.DataFrame, checks: list[CheckSpec], index: list[str] | None) -> SuiteOutcome:
    with gx_runner.ephemeral_gx_context() as context:
        asset = context.data_sources.add_pandas(name="p").add_dataframe_asset(name="a")
        return gx_runner.run_expectations(
            context,
            batch_definition=asset.add_batch_definition_whole_dataframe(name="b"),
            checks=checks,
            name="s",
            batch_parameters={"dataframe": frame},
            index_columns=index,
        )


def _bounded_names() -> list[str]:
    return [
        name
        for name, definition in registry._registered_metrics.items()
        if hasattr(definition["providers"].get("PandasExecutionEngine", (0, 0))[1], "dataq_bounded")
    ]


@contextmanager
def _gx_own_metrics() -> Iterator[None]:
    """GX's own providers, for the results DataQ's must equal."""
    for name in _bounded_names():
        providers = registry._registered_metrics[name]["providers"]
        metric_class, bounded = providers["PandasExecutionEngine"]
        providers["PandasExecutionEngine"] = (metric_class, bounded.__wrapped__)
    try:
        assert _bounded_names() == []
        yield
    finally:
        gx_frame_metrics.install()


@pytest.mark.parametrize("index", [None, ["id"]], ids=["labels", "identifier"])
@pytest.mark.parametrize("frame", [_frame, _arrow, _shuffled], ids=["numpy", "arrow", "shuffled"])
def test_results_equal_gx_own(frame: Any, index: list[str] | None) -> None:
    bounded = _run(frame(), _CHECKS, index)
    with _gx_own_metrics():
        own = _run(frame(), _CHECKS, index)

    assert not any(check.errored for check in own.checks)
    assert sum(not check.success for check in own.checks) >= 10
    for spec, ours, theirs in zip(_CHECKS, bounded.checks, own.checks, strict=True):
        assert repr(ours) == repr(theirs), spec


def test_duplicate_row_labels_use_gx_own_path() -> None:
    checks = _CHECKS[:3]
    bounded = _run(_duplicate_labels(), checks, None)
    with _gx_own_metrics():
        own = _run(_duplicate_labels(), checks, None)
    assert repr(bounded) == repr(own)


@pytest.mark.parametrize("index", [None, ["id"]], ids=["labels", "identifier"])
def test_the_locator_is_built_from_the_rows_dataq_reads(
    monkeypatch: pytest.MonkeyPatch, index: list[str] | None
) -> None:
    built_from: list[int] = []
    original = gx_index.compute_unexpected_pandas_indices

    def counted(*, domain_records_df: pd.DataFrame, **kwargs: Any) -> Any:
        built_from.append(len(domain_records_df))
        return original(domain_records_df=domain_records_df, **kwargs)

    monkeypatch.setattr(gx_index, "compute_unexpected_pandas_indices", counted)
    outcome = _run(
        _frame(),
        [CheckSpec("expect_column_values_to_be_between", {"column": "id", "max_value": -1})],
        index,
    )

    assert outcome.checks[0].sample_failures["unexpected_count"] == _ROWS  # type: ignore[index]
    assert built_from == [gx_runner._FRAME_PARTIAL_UNEXPECTED_COUNT]


def test_the_index_query_is_never_built() -> None:
    """GX renders it as a string naming every failing row, for every failing check."""
    name = "column_values.between.unexpected_index_query"
    providers = registry._registered_metrics[name]["providers"]
    original = providers["PandasExecutionEngine"]
    built: list[Any] = []

    def recorded(**kwargs: Any) -> Any:
        built.append(original[1](**kwargs))
        return built[-1]

    providers["PandasExecutionEngine"] = (original[0], recorded)
    try:
        _run(_frame(), _CHECKS[:1], None)
    finally:
        providers["PandasExecutionEngine"] = original
    assert built == [None]


def test_every_gx_pandas_failing_row_metric_is_bounded() -> None:
    registered = [
        name
        for name, definition in registry._registered_metrics.items()
        if name.endswith((".unexpected_values", ".unexpected_index_list"))
        and "PandasExecutionEngine" in definition["providers"]
    ]
    assert len(registered) > 40
    assert sorted(_bounded_names()) == sorted(registered)
