"""Bounds GX's pandas failing-row metrics to the rows DataQ reads. Installed once, on import.

For each failing check GX copies every failing row of the whole frame, and lists every failing
index, before it slices the result to `partial_unexpected_count`. At the scan cap that ran a 2 GiB
worker out of memory (#2818). GX's own providers still build the result here; they are given only
the first `partial_unexpected_count` failing rows to build it from.
"""

from __future__ import annotations

from collections.abc import Callable
from functools import wraps
from typing import Any

import numpy as np
import pandas as pd
from great_expectations.core.metric_function_types import SummarizationMetricNameSuffixes as Suffix
from great_expectations.expectations import (
    metrics as _core_metrics,  # noqa: F401  (registers them)
)
from great_expectations.expectations import registry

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


def _install() -> None:
    for name, definition in registry._registered_metrics.items():
        if name.rpartition(".")[2] not in _BOUNDED_SUFFIXES:
            continue
        registered = definition["providers"].get(_ENGINE)
        if registered is None or getattr(registered[1], "dataq_bounded", False):
            continue
        metric_class, provider = registered
        definition["providers"][_ENGINE] = (metric_class, _bounded(provider))


_install()
