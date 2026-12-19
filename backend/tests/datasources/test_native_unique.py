"""`expect_column_values_to_be_unique` evaluated natively on the generic SQL engines (#3106)."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from sqlalchemy import create_engine, make_url, text
from sqlalchemy.engine import Connection

from backend.app.datasources import gx_runner
from backend.app.datasources.base import (
    SAMPLE_ROW_CAP,
    VALUE_SIGNAL_SAMPLE_FAILED,
    VALUE_SIGNAL_STATUS_KEY,
    VALUE_SIGNAL_SUMMARY_KEY,
    CheckSpec,
)
from backend.app.datasources.native_unique import (
    counts_statement,
    evaluate_unique,
    is_native_unique,
    rows_statement,
)
from backend.app.datasources.sql import core_table


@pytest.fixture
def conn() -> Iterator[Connection]:
    engine = create_engine("sqlite://")
    with engine.connect() as connection:
        connection.execute(text("CREATE TABLE t (id INTEGER, k INTEGER, tag TEXT)"))
        yield connection
    engine.dispose()


def _load(conn: Connection, rows: list[tuple[Any, ...]]) -> None:
    for row in rows:
        conn.execute(
            text("INSERT INTO t VALUES (:id, :k, :tag)"),
            dict(zip(("id", "k", "tag"), row, strict=True)),
        )
    conn.commit()


def _run(conn: Connection, spec: CheckSpec, **kwargs: Any) -> Any:
    return evaluate_unique(
        conn,
        target=core_table(table="t", schema=None, catalog=None, dialect=conn.dialect),
        spec=spec,
        index_columns=kwargs.pop("index_columns", None),
        value_signal_gate=kwargs.pop("value_signal_gate", None),
        value_signal_summary=gx_runner._value_signal_summary_by_column,
        population_row_cap=kwargs.pop("population_row_cap", 5_000),
    )


def test_only_column_and_mostly_are_evaluated_natively() -> None:
    assert is_native_unique(CheckSpec("expect_column_values_to_be_unique", {"column": "k"}))
    assert is_native_unique(
        CheckSpec("expect_column_values_to_be_unique", {"column": "k", "mostly": 0.9})
    )
    assert not is_native_unique(
        CheckSpec("expect_column_values_to_be_unique", {"column": "k", "row_condition": "x"})
    )
    assert not is_native_unique(CheckSpec("expect_column_values_to_be_unique", {"column": "a;b"}))
    assert not is_native_unique(CheckSpec("expect_column_values_to_not_be_null", {"column": "k"}))


def test_distinct_values_pass_with_an_empty_sample(conn: Connection) -> None:
    _load(conn, [(1, 1, "a"), (2, 2, "b"), (3, 3, "c")])
    result = _run(conn, CheckSpec("expect_column_values_to_be_unique", {"column": "k"}))
    assert (result.success, result.errored) == (True, False)
    assert result.sample_failures == {
        "partial_unexpected_list": [],
        "unexpected_count": 0,
        "unexpected_percent": 0.0,
    }
    assert result.expected_value == {"column": "k"}


def test_every_row_of_a_duplicated_value_is_unexpected_and_nulls_are_not(conn: Connection) -> None:
    # 7 is held twice, 8 three times; the two NULLs are missing values, never duplicates.
    _load(conn, [(1, 7, "a"), (2, 7, "b"), (3, 8, "c"), (4, 8, "d"), (5, 8, "e"), (6, 9, "f")])
    _load(conn, [(7, None, "g"), (8, None, "h")])
    result = _run(conn, CheckSpec("expect_column_values_to_be_unique", {"column": "k"}))
    sample = result.sample_failures
    assert result.success is False
    assert sample["unexpected_count"] == 5
    assert sample["unexpected_percent"] == pytest.approx(5 / 6 * 100)
    assert sorted(sample["partial_unexpected_list"]) == [7, 7, 8, 8, 8]
    assert "unexpected_index_list" not in sample


def test_mostly_admits_the_duplicated_share_it_allows(conn: Connection) -> None:
    _load(conn, [(i, i, "x") for i in range(1, 9)] + [(9, 1, "x"), (10, 2, "x")])
    loose = CheckSpec("expect_column_values_to_be_unique", {"column": "k", "mostly": 0.6})
    strict = CheckSpec("expect_column_values_to_be_unique", {"column": "k", "mostly": 0.7})
    # Four of ten rows hold a duplicated value: 60 % are unique.
    assert _run(conn, loose).success is True
    assert _run(conn, strict).success is False
    assert _run(conn, loose).sample_failures["unexpected_count"] == 4


@pytest.mark.parametrize("rows", [[], [(1, None, "a"), (2, None, "b")]])
def test_an_empty_or_all_null_column_passes_as_gx_does(
    conn: Connection, rows: list[tuple[Any, ...]]
) -> None:
    _load(conn, rows)
    result = _run(conn, CheckSpec("expect_column_values_to_be_unique", {"column": "k"}))
    assert (result.success, result.errored) == (True, False)
    assert result.sample_failures["unexpected_count"] == 0
    assert result.sample_failures["unexpected_percent"] is None


def test_the_identifier_columns_locate_the_duplicated_rows(conn: Connection) -> None:
    _load(conn, [(1, 7, "a"), (2, 7, "b"), (3, 8, "c")])
    result = _run(
        conn,
        CheckSpec("expect_column_values_to_be_unique", {"column": "k"}),
        index_columns=["id"],
    )
    rows = sorted(result.sample_failures["unexpected_index_list"], key=lambda row: row["id"])
    assert rows == [{"id": 1, "k": 7}, {"id": 2, "k": 7}]


def test_the_sample_is_capped(conn: Connection) -> None:
    _load(conn, [(i, i % 5, "x") for i in range(100)])
    result = _run(
        conn,
        CheckSpec("expect_column_values_to_be_unique", {"column": "k"}),
        index_columns=["id"],
    )
    sample = result.sample_failures
    assert sample["unexpected_count"] == 100
    assert len(sample["partial_unexpected_list"]) == SAMPLE_ROW_CAP
    assert len(sample["unexpected_index_list"]) == SAMPLE_ROW_CAP
    assert VALUE_SIGNAL_SUMMARY_KEY not in sample


def test_a_gated_column_gets_its_population_summary_from_the_bounded_rows(
    conn: Connection,
) -> None:
    _load(conn, [(i, i % 5, f"user{i}@example.com") for i in range(60)])
    spec = CheckSpec("expect_column_values_to_be_unique", {"column": "tag"})
    # Every tag is distinct: nothing to summarise.
    assert _run(conn, spec, value_signal_gate=lambda _: True).success is True
    result = _run(
        conn,
        CheckSpec("expect_column_values_to_be_unique", {"column": "k"}),
        index_columns=["tag"],
        value_signal_gate=lambda name: name == "tag",
        population_row_cap=50,
    )
    summary = result.sample_failures[VALUE_SIGNAL_SUMMARY_KEY]
    assert set(summary) == {"tag", "k"}
    assert (
        summary["tag"]
        == gx_runner._value_signal_summary_by_column(
            [{"tag": f"user{i}@example.com"} for i in range(50)]
        )["tag"]
    )
    assert len(result.sample_failures["partial_unexpected_list"]) == SAMPLE_ROW_CAP


def test_an_ungated_check_reads_only_the_capped_rows(conn: Connection) -> None:
    _load(conn, [(i, i % 5, "x") for i in range(60)])
    result = _run(
        conn,
        CheckSpec("expect_column_values_to_be_unique", {"column": "k"}),
        value_signal_gate=lambda _: False,
    )
    assert VALUE_SIGNAL_SUMMARY_KEY not in result.sample_failures


def test_a_missing_column_is_the_checks_error(conn: Connection) -> None:
    _load(conn, [(1, 1, "a")])
    result = _run(conn, CheckSpec("expect_column_values_to_be_unique", {"column": "nope"}))
    assert result.errored is True
    assert result.success is False
    assert "nope" in (result.error_message or "")
    # The connection is still usable for the next check, and still sees the rows.
    after = _run(conn, CheckSpec("expect_column_values_to_be_unique", {"column": "k"}))
    assert after.success is True
    assert after.sample_failures["unexpected_percent"] == 0.0


def test_a_missing_identifier_column_still_keeps_the_sample(conn: Connection) -> None:
    """GX re-runs without the identifier columns when they break every check; the native
    sample query does the same, so a renamed identifier costs the locators, not the sample."""
    _load(conn, [(1, 7, "a"), (2, 7, "b"), (3, 8, "c")])
    result = _run(
        conn,
        CheckSpec("expect_column_values_to_be_unique", {"column": "k"}),
        index_columns=["renamed_id"],
    )
    sample = result.sample_failures
    assert (result.success, result.errored) == (False, False)
    assert sample["partial_unexpected_list"] == [7, 7]
    assert "unexpected_index_list" not in sample
    assert VALUE_SIGNAL_STATUS_KEY not in sample


def test_a_failed_sample_keeps_the_verdict_and_marks_the_population(
    conn: Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    from backend.app.datasources import native_unique

    _load(conn, [(i, i % 5, "x") for i in range(60)])

    def _broken(*_: Any, **__: Any) -> Any:
        return text("SELECT nope FROM t")

    monkeypatch.setattr(native_unique, "rows_statement", _broken)
    spec = CheckSpec("expect_column_values_to_be_unique", {"column": "k"})
    gated = _run(conn, spec, value_signal_gate=lambda _: True)
    assert (gated.success, gated.errored) == (False, False)
    assert gated.sample_failures["unexpected_count"] == 60
    assert gated.sample_failures[VALUE_SIGNAL_STATUS_KEY] == VALUE_SIGNAL_SAMPLE_FAILED
    assert VALUE_SIGNAL_STATUS_KEY not in _run(conn, spec).sample_failures


def _sql(statement: Any, dialect: Any) -> str:
    return " ".join(str(statement.compile(dialect=dialect)).upper().split())


@pytest.mark.parametrize("driver", ["postgresql", "mysql+pymysql", "mssql+pytds"])
def test_no_statement_puts_a_subquery_in_the_select_list(driver: str) -> None:
    """The quadratic shape is an `IN (subquery)` evaluated per row in the SELECT list; the
    count reads one derived table and the rows put the `IN` in WHERE, where it is a join."""
    dialect = make_url(f"{driver}://").get_dialect()()
    target = core_table(table="Orders", schema="Sales", catalog=None, dialect=dialect)
    counts = _sql(counts_statement(target, "CustomerId", dialect), dialect)
    assert " IN " not in counts
    assert counts.count("GROUP BY") == 1
    rows = _sql(rows_statement(target, "CustomerId", ["order_id"], dialect, 20), dialect)
    select_list = rows.split(" FROM ", 1)[0]
    assert " IN " not in select_list
    assert " IN (" in rows.split(" WHERE ", 1)[1]
