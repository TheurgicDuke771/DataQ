"""Bounds GX's pandas failing-row metrics to the rows DataQ reads.

For each failing check GX copies every failing row of the whole frame, and lists every failing
index, before it slices the result to `partial_unexpected_count`. At the scan cap that ran a 2 GiB
worker out of memory (#2818). GX's own providers still build the result here; they are given only
the first `partial_unexpected_count` failing rows to build it from.

GX compares `expect_column_values_to_be_between` vectorized only for numpy numbers and datetimes;
an Arrow-typed column (Parquet, JSON, Iceberg, the Unity Catalog frame) was compared one cell at
a time in Python, about 1 s and 320 MiB per check at 6M rows (#3085). An Arrow integer or float
column with numeric bounds takes GX's own vectorized comparison; everything else keeps GX's path.
"""

from __future__ import annotations

import inspect
from collections.abc import Callable
from functools import wraps
from typing import Any

import numpy as np
import pandas as pd
import pyarrow as pa
from great_expectations.core.metric_function_types import SummarizationMetricNameSuffixes as Suffix
from great_expectations.execution_engine import PandasExecutionEngine
from great_expectations.expectations import registry
from great_expectations.expectations.metrics.column_map_metrics.column_values_between import (
    ColumnValuesBetween,
)
from great_expectations.expectations.metrics.map_metric_provider import column_condition_partial

_ENGINE = "PandasExecutionEngine"
_BOUNDED_SUFFIXES = (Suffix.UNEXPECTED_VALUES.value, Suffix.UNEXPECTED_INDEX_LIST.value)


class _FailingRows:
    """Stands in for the execution engine: its only records are the failing rows kept."""

    def __init__(self, rows: pd.DataFrame) -> None:
        self._rows = rows

    def get_domain_records(self, domain_kwargs: dict[str, Any]) -> pd.DataFrame:
        return self._rows


def _first_failing_rows(
    execution_engine: Any, condition: tuple[Any, dict[str, Any], dict[str, Any]], limit: int
) -> pd.DataFrame | None:
    """The first ``limit`` failing rows, or ``None`` where labels cannot select them."""
    failing, compute_domain, _ = condition
    # Only the batch id: the mask's labels already reflect the row condition and ignore_row_if.
    frame = execution_engine.get_domain_records({"batch_id": compute_domain.get("batch_id")})
    if not isinstance(failing, pd.Series) or not frame.index.is_unique:
        return None
    positions = np.flatnonzero(failing.to_numpy(dtype=bool, na_value=False))[:limit]
    return frame.loc[failing.index[positions]]


def _bounded(provider: Callable[..., Any]) -> Callable[..., Any]:
    @wraps(provider)
    def inner(**kwargs: Any) -> Any:
        result_format = kwargs["metric_value_kwargs"]["result_format"]
        if result_format["result_format"] == "COMPLETE":
            return provider(**kwargs)
        condition = kwargs["metrics"]["unexpected_condition"]
        rows = _first_failing_rows(
            kwargs["execution_engine"], condition, result_format["partial_unexpected_count"]
        )
        if rows is None:
            return provider(**kwargs)
        kept = (pd.Series(True, index=rows.index), *condition[1:])
        return provider(
            **{
                **kwargs,
                "execution_engine": _FailingRows(rows),
                "metrics": {**kwargs["metrics"], "unexpected_condition": kept},
            }
        )

    inner.dataq_bounded = True  # type: ignore[attr-defined]
    return inner


_BETWEEN = f"{ColumnValuesBetween.condition_metric_name}.condition"
_PER_CELL_BETWEEN = inspect.unwrap(ColumnValuesBetween._pandas)


def _is_number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _vectorizable(column: pd.Series, min_value: Any, max_value: Any) -> bool:
    if not isinstance(column.dtype, pd.ArrowDtype):
        return False
    arrow = column.dtype.pyarrow_dtype
    if not (pa.types.is_integer(arrow) or pa.types.is_floating(arrow)):
        return False
    bounds = [value for value in (min_value, max_value) if value is not None]
    return bool(bounds) and all(_is_number(value) for value in bounds)


def between_values(
    cls: Any,
    column: pd.Series,
    min_value: Any = None,
    max_value: Any = None,
    strict_min: Any = None,
    strict_max: Any = None,
    **kwargs: Any,
) -> pd.Series:
    if not _vectorizable(column, min_value, max_value) or (
        min_value is not None and max_value is not None and min_value > max_value
    ):
        return _PER_CELL_BETWEEN(
            cls, column, min_value, max_value, strict_min, strict_max, **kwargs
        )
    try:
        meets = ColumnValuesBetween._pandas_vectorized(
            column, min_value, max_value, strict_min, strict_max
        )
    except (pa.ArrowException, OverflowError, TypeError):
        # A bound Arrow cannot hold as the column's type, such as an integer past int64.
        return _PER_CELL_BETWEEN(
            cls, column, min_value, max_value, strict_min, strict_max, **kwargs
        )
    return pd.Series(meets.to_numpy(dtype=bool, na_value=False), index=column.index)


_between = column_condition_partial(engine=PandasExecutionEngine)(between_values)
_between.dataq_vectorized = True


def install() -> None:
    """Install the bounded failing-row metrics and the vectorized Arrow range check; calling it
    again changes nothing."""
    registry.register_core_metrics()
    between = registry._registered_metrics[_BETWEEN]["providers"]
    if not getattr(between[_ENGINE][1], "dataq_vectorized", False):
        between[_ENGINE] = (between[_ENGINE][0], _between)
    for name, definition in registry._registered_metrics.items():
        if name.rpartition(".")[2] not in _BOUNDED_SUFFIXES:
            continue
        registered = definition["providers"].get(_ENGINE)
        if registered is None or getattr(registered[1], "dataq_bounded", False):
            continue
        metric_class, provider = registered
        definition["providers"][_ENGINE] = (metric_class, _bounded(provider))
