"""Column-pair and multicolumn checks on Arrow-typed frames compare nulls as numpy columns do.

Parquet and Iceberg frames are Arrow-typed, where a comparison with a null is NA rather than
False. GX's pair and multicolumn conditions then hand it a mask holding NA, and the check errors
with "boolean value of NA is ambiguous" (#3084). The same data read from CSV gives a verdict.
Those conditions are given the compared columns with numpy null semantics, so both formats agree.
"""

from __future__ import annotations

from collections.abc import Callable
from functools import wraps
from typing import Any

import numpy as np
import pandas as pd
import pyarrow as pa
from great_expectations.core.metric_domain_types import MetricDomainTypes
from great_expectations.expectations import registry

_ENGINE = "PandasExecutionEngine"
_DOMAINS = (MetricDomainTypes.COLUMN_PAIR, MetricDomainTypes.MULTICOLUMN)


def _has_arrow_nulls(series: pd.Series) -> bool:
    return isinstance(series.dtype, pd.ArrowDtype) and bool(series.hasnans)


def numpy_nulls(series: pd.Series) -> pd.Series:
    """``series`` as a CSV read would type it: numpy-backed, NaN or NaT for a null, never NA."""
    if not isinstance(series.dtype, pd.ArrowDtype):
        return series
    arrow = series.dtype.pyarrow_dtype
    if (pa.types.is_integer(arrow) or pa.types.is_boolean(arrow)) and not series.hasnans:
        values: Any = series.to_numpy(dtype=series.dtype.numpy_dtype)
    elif pa.types.is_integer(arrow) or pa.types.is_floating(arrow):
        values = series.to_numpy(dtype="float64", na_value=np.nan)
    elif pa.types.is_timestamp(arrow) or pa.types.is_duration(arrow):
        values = series.to_numpy()
    elif pa.types.is_string(arrow) or pa.types.is_large_string(arrow):
        return series.astype("str")
    else:
        values = series.to_numpy(dtype=object, na_value=np.nan)
    return pd.Series(values, index=series.index, name=series.name)


class _NumpyNulls:
    """The execution engine, with the domain's compared columns given numpy null semantics."""

    def __init__(self, engine: Any) -> None:
        self._engine = engine

    def __getattr__(self, name: str) -> Any:
        return getattr(self._engine, name)

    def get_compute_domain(self, *args: Any, **kwargs: Any) -> Any:
        frame, compute, accessor = self._engine.get_compute_domain(*args, **kwargs)
        compared = [accessor[key] for key in ("column_A", "column_B") if key in accessor]
        compared += list(accessor.get("column_list", ()))
        # All or none: an Arrow column beside a numpy one brings NA back into the arithmetic.
        if not any(_has_arrow_nulls(frame[column]) for column in compared):
            return frame, compute, accessor
        converted = {column: numpy_nulls(frame[column]) for column in compared}
        return frame.assign(**converted), compute, accessor


def _with_numpy_nulls(provider: Callable[..., Any]) -> Callable[..., Any]:
    @wraps(provider)
    def inner(**kwargs: Any) -> Any:
        return provider(**{**kwargs, "execution_engine": _NumpyNulls(kwargs["execution_engine"])})

    inner.dataq_numpy_nulls = True  # type: ignore[attr-defined]
    return inner


def install() -> None:
    """Wrap every registered pandas pair and multicolumn condition; calling it again changes
    nothing."""
    registry.register_core_metrics()
    for name, definition in registry._registered_metrics.items():
        if not name.endswith(".condition"):
            continue
        registered = definition["providers"].get(_ENGINE)
        if registered is None or getattr(registered[1], "dataq_numpy_nulls", False):
            continue
        metric_class, provider = registered
        if getattr(provider, "domain_type", None) in _DOMAINS:
            definition["providers"][_ENGINE] = (metric_class, _with_numpy_nulls(provider))
