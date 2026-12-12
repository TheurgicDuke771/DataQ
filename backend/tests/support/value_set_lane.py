"""A date-like value_set on a text column and on a date column, for every SQL engine lane.

GX coerces each value_set string that parses as a date to a `datetime.date`; on a text column
the comparison errored (`text = date` in PostgreSQL). Each lane seeds `ROWS` into a table with
`id`, a text `code` and a date `day`, then runs `CASES` through the real runner.
"""

from __future__ import annotations

from typing import Any

import pytest

from backend.app.datasources.base import CheckSpec

#: (id, code, day): `code` holds a date-like string and a plain one.
ROWS = ((1, "2026-01-01", "2026-01-01"), (2, "x", "2026-01-02"))

CASES = pytest.mark.parametrize(
    ("expectation_type", "column", "value_set", "verdict"),
    [
        ("expect_column_distinct_values_to_contain_set", "code", ["2026-01-01"], True),
        ("expect_column_distinct_values_to_contain_set", "code", ["2026-01-01", "y"], False),
        ("expect_column_distinct_values_to_be_in_set", "code", ["2026-01-01", "x"], True),
        ("expect_column_distinct_values_to_be_in_set", "code", ["2026-01-01"], False),
        ("expect_column_distinct_values_to_equal_set", "code", ["x", "2026-01-01"], True),
        ("expect_column_distinct_values_to_contain_set", "day", ["2026-01-02"], True),
        ("expect_column_distinct_values_to_be_in_set", "day", ["2026-01-01"], False),
        ("expect_column_distinct_values_to_equal_set", "day", ["2026-01-01", "2026-01-02"], True),
    ],
)


def assert_verdict(
    runner: Any,
    *,
    table: str,
    schema: str | None,
    expectation_type: str,
    column: str,
    value_set: list[str],
    verdict: bool,
) -> None:
    try:
        outcome = runner.run_checks(
            table=table,
            schema=schema,
            checks=[CheckSpec(expectation_type, {"column": column, "value_set": value_set})],
            index_columns=["id"],
            value_signal_gate=lambda _column: True,
        )
    finally:
        runner.close()
    (result,) = outcome.checks
    assert (result.errored, result.error_message, result.success) == (False, None, verdict)
