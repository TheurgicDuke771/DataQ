"""Column-profiler unit tests — pure, no DB / no warehouse."""

import dataclasses
import decimal
import json
import math
import uuid
from collections.abc import Mapping
from typing import Any

import numpy as np
import pandas as pd
import pytest
from sqlalchemy.engine.default import DefaultDialect
from sqlalchemy.exc import OperationalError

from backend.app.datasources.iceberg import IcebergConfig
from backend.app.services.profile_service import (
    ColumnProfile,
    ProfileColumnNotFoundError,
    ProfileIdentifierInvalidError,
    ProfileTargetInvalidError,
    ProfileUnsupportedError,
    assemble_profile,
    build_aggregate_query,
    build_batched_top_values_query,
    build_columns_query,
    build_top_values_query,
    collect_batched_top_values,
    derive_column_policy,
    infer_file_format,
    list_columns,
    list_file_columns,
    null_fraction,
    profile_dataframe,
    validate_identifier,
)
from backend.tests.support.fake_secret_store import FakeSecretStore


def _sql(stmt: object) -> str:
    """Compile a Core statement to literal SQL, lowercased, for assertions."""
    return str(stmt.compile(compile_kwargs={"literal_binds": True})).lower()  # type: ignore[attr-defined]


# ── validate_identifier ──


@pytest.mark.parametrize("name", ["id", "_x", "Col1", "amount$usd", "ORDERS"])
def test_validate_identifier_accepts_plain_identifiers(name: str) -> None:
    assert validate_identifier(name) == name


@pytest.mark.parametrize(
    "bad",
    ["a b", 'a"b', "a;b", "a.b", "a-b", "1col", "", "a)b", "a'b", "a b; DROP TABLE x"],
)
def test_validate_identifier_rejects_unsafe(bad: str) -> None:
    with pytest.raises(ProfileIdentifierInvalidError):
        validate_identifier(bad)


def test_validate_identifier_rejects_none() -> None:
    with pytest.raises(ProfileIdentifierInvalidError):
        validate_identifier(None)


# ── null_fraction (shared SQL/pandas stat contract) ──


@pytest.mark.parametrize(
    ("nulls", "rows", "expected"),
    [(0, 4, 0.0), (1, 4, 0.25), (4, 4, 1.0), (0, 0, 0.0), (3, 0, 0.0)],
)
def test_null_fraction_contract(nulls: int, rows: int, expected: float) -> None:
    # The one stat both profiler paths share — empty target is 0.0, never a
    # divide-by-zero (the contract assemble_profile + profile_dataframe both honour).
    assert null_fraction(nulls, rows) == expected


# ── query builders (compiled SQL inspection) ──


def test_aggregate_query_aggregates_and_labels_per_column() -> None:
    sql = _sql(build_aggregate_query("public", "orders", ["amount", "status"]))
    assert "count(*) as row_count" in sql
    assert "from public.orders" in sql
    # positional labels per column
    for token in ("nulls_0", "distinct_0", "min_0", "max_0", "nulls_1", "max_1"):
        assert token in sql
    assert "count(distinct amount)" in sql and "max(status)" in sql


def test_top_values_query_orders_and_limits() -> None:
    sql = _sql(build_top_values_query("public", "orders", "status", 5))
    assert "status as dq_value" in sql and "count(*) as dq_freq" in sql
    assert "from public.orders" in sql
    assert "where status is not null" in sql and "group by status" in sql
    assert "order by count(*) desc" in sql
    assert "limit 5" in sql


# ── build_batched_top_values_query / collect_batched_top_values (#327) ──


def test_batched_top_values_query_joins_one_derived_table_per_column() -> None:
    sql = _sql(build_batched_top_values_query("public", "orders", ["amount", "status"], 5))
    # One rank driver, LEFT-joined to one derived table per column …
    assert sql.count("left outer join") == 2
    assert "dq_ranks" in sql and "dq_top_0" in sql and "dq_top_1" in sql
    # … each of which keeps the per-column query's own semantics …
    assert "where amount is not null" in sql and "where status is not null" in sql
    assert "group by amount" in sql and "group by status" in sql
    assert sql.count("limit 5") == 2
    # … and numbers its own rows with the identical ordering expression, which is
    # both the join key and what restores per-column order across the join.
    assert sql.count("row_number() over (order by count(*) desc, amount)") == 1
    assert sql.count("row_number() over (order by count(*) desc, status)") == 1
    assert "dq_top_0.dq_rn = dq_ranks.rn" in sql and "dq_top_1.dq_rn = dq_ranks.rn" in sql
    # Each column's value keeps its OWN output column — nothing is ever unified
    # into a shared `value` projection (the coercion #327 warned about).
    for slot in ("v_0", "f_0", "v_1", "f_1"):
        assert f"as {slot}" in sql
    assert "dq_top_0.dq_value as v_0" in sql and "dq_top_0.dq_freq as f_0" in sql
    assert sql.rstrip().endswith("order by dq_ranks.rn")


def test_batched_top_values_query_drives_ranks_one_to_top_n() -> None:
    # The driver is what makes `top_n` a per-column limit rather than a limit on the joined result:
    # `top_n` rows come back, each carrying every column's value at that rank.
    sql = _sql(build_batched_top_values_query("public", "orders", ["amount"], 3))
    assert "(select 1 as rn union all select 2 as rn union all select 3 as rn) as dq_ranks" in sql


@pytest.mark.parametrize("col", ["freq", "value", "rn"])
def test_top_values_labels_cannot_capture_a_column_of_the_same_name(col: str) -> None:
    """#327 review, P2: no output alias may collide with a plausible column name."""
    single = _sql(build_top_values_query("public", "orders", col, 5))
    batched = _sql(build_batched_top_values_query("public", "orders", [col], 5))
    # The derived table is everything up to its own alias.
    derived = batched.split(") as dq_top_0")[0].rsplit("left outer join (", 1)[-1]
    for sql in (single, derived):
        assert f"order by count(*) desc, {col}" in sql
        # …and the thing that makes that resolve to the INPUT column: no output
        # alias at this query level shares the name.
        assert f" as {col}" not in sql
        assert "as dq_value" in sql and "as dq_freq" in sql


def test_batched_top_values_query_matches_the_per_column_query_it_replaces() -> None:
    """The batched derived table must be the per-column query plus a rank — same
    filter, grouping, ordering and limit — or the two paths can disagree on which
    rows a column contributes, and the fallback would silently change results.
    """
    batched = _sql(build_batched_top_values_query("public", "orders", ["status"], 7))
    single = _sql(build_top_values_query("public", "orders", "status", 7))
    for fragment in (
        "from public.orders",
        "where status is not null",
        "group by status",
        "order by count(*) desc, status",
        "limit 7",
    ):
        assert fragment in single and fragment in batched


def test_batched_top_values_query_quotes_a_mixed_case_column() -> None:
    # #476's rule holds inside the batch too: an all-lower-case name stays bare so
    # the warehouse folds it, a mixed-case one is only reachable quoted.
    sql = _sql(build_batched_top_values_query("public", "orders", ["Status", "amount"], 3))
    assert 'group by "status"' in sql and "group by amount" in sql
    assert '"status" as dq_value' in sql and "amount as dq_value" in sql


def test_batched_top_values_query_with_catalog_qualifies_three_part_namespace() -> None:
    sql = _sql(
        build_batched_top_values_query(
            "sales", "orders", ["amt", "qty"], 5, "main", DefaultDialect()
        )
    )
    assert sql.count("from main.sales.orders") == 2


def test_batched_top_values_query_rejects_unsafe_identifiers() -> None:
    for bad in ("amount; --", 'a"b', "a b", "a.b", "amount) union select"):
        with pytest.raises(ProfileIdentifierInvalidError):
            build_batched_top_values_query("public", "orders", ["ok", bad], 5)
    with pytest.raises(ProfileIdentifierInvalidError):
        build_batched_top_values_query("public", "orders; DROP TABLE x", ["amount"], 5)


def test_batched_top_values_query_needs_at_least_one_column() -> None:
    # Both are caller bugs the profiler short-circuits before it gets here, so a bare ValueError
    # rather than the profiler's 422 shape.
    with pytest.raises(ValueError, match="at least one column"):
        build_batched_top_values_query("public", "orders", [], 5)
    with pytest.raises(ValueError, match="positive top_n"):
        build_batched_top_values_query("public", "orders", ["amount"], 0)


def test_collect_batched_top_values_unpivots_rank_rows_into_columns() -> None:
    rows: list[Mapping[str, Any]] = [
        # deliberately shuffled: a joined result has no inherent order, so the
        # reader must sort on `rn` rather than trust arrival order.
        {"rn": 2, "v_0": 1, "f_0": 4, "v_1": "z", "f_1": 3},
        {"rn": 1, "v_0": 9, "f_0": 40, "v_1": "a", "f_1": 9},
    ]
    assert collect_batched_top_values(rows, ["amount", "status"]) == {
        "amount": [{"value": 9, "freq": 40}, {"value": 1, "freq": 4}],
        "status": [{"value": "a", "freq": 9}, {"value": "z", "freq": 3}],
    }


def test_collect_batched_top_values_keeps_native_types_per_column() -> None:
    # The whole point of the join: an int column stays int and a text column
    # stays text, instead of both arriving as a union's coerced VARCHAR.
    rows: list[Mapping[str, Any]] = [{"rn": 1, "v_0": 9, "f_0": 2, "v_1": "9", "f_1": 2}]
    collected = collect_batched_top_values(rows, ["amount", "code"])
    assert collected["amount"][0]["value"] == 9
    assert isinstance(collected["amount"][0]["value"], int)
    assert collected["code"][0]["value"] == "9"


def test_collect_batched_top_values_omits_a_column_with_no_rows() -> None:
    # An all-null column matches no rank; `assemble_profile` renders a missing key
    # as [], the same as the per-column path's empty result set.
    collected = collect_batched_top_values(
        [{"rn": 1, "v_0": 1, "f_0": 1, "v_1": None, "f_1": None}], ["amount", "all_null"]
    )
    assert collected == {"amount": [{"value": 1, "freq": 1}]}


def test_collect_batched_top_values_stops_a_short_column_at_its_own_length() -> None:
    # Columns run out of distinct values at different ranks — the LEFT JOIN pads
    # the shorter one with NULLs, which must not become entries.
    rows: list[Mapping[str, Any]] = [
        {"rn": 1, "v_0": 9, "f_0": 4, "v_1": "a", "f_1": 6},
        {"rn": 2, "v_0": 1, "f_0": 2, "v_1": None, "f_1": None},
    ]
    assert collect_batched_top_values(rows, ["amount", "status"]) == {
        "amount": [{"value": 9, "freq": 4}, {"value": 1, "freq": 2}],
        "status": [{"value": "a", "freq": 6}],
    }


# ── _fetch_top_values guard rails (#327) ──


class _RecordingConn:
    """Records the statements a top-values path issues, answering each with no rows."""

    def __init__(self) -> None:
        self.executed: list[str] = []

    def execute(self, clause: Any) -> Any:
        self.executed.append(str(clause))

        class _Result:
            def mappings(self) -> list[Any]:
                return []

        return _Result()


def _fetch(conn: Any, columns: list[str], top_n: int) -> dict[str, Any]:
    from backend.app.services.profile_service import _fetch_top_values

    return _fetch_top_values(
        conn,
        schema="public",
        table="orders",
        columns=columns,
        top_n=top_n,
        catalog=None,
        dialect=None,
    )


def test_fetch_top_values_issues_nothing_for_an_empty_column_list() -> None:
    conn = _RecordingConn()
    assert _fetch(conn, [], 5) == {}
    assert conn.executed == []


def test_fetch_top_values_answers_a_non_positive_top_n_without_querying() -> None:
    # "no top values" needs no warehouse at all (#327 review, m1).
    conn = _RecordingConn()
    assert _fetch(conn, ["amount", "status"], 0) == {"amount": [], "status": []}
    assert conn.executed == []


def test_fetch_top_values_does_not_swallow_a_reader_bug_into_the_fallback() -> None:
    """#327 review, P3: only a *driver* rejection may trigger the fallback."""
    conn = _RecordingConn()

    def broken_reader(rows: Any, columns: Any) -> Any:
        raise KeyError("v_0")

    with pytest.MonkeyPatch.context() as mp:
        from backend.app.services import profile_service

        mp.setattr(profile_service, "collect_batched_top_values", broken_reader)
        with pytest.raises(KeyError):
            _fetch(conn, ["amount"], 5)
    # The batched query ran; nothing was retried per column behind the bug.
    assert len(conn.executed) == 1


def test_fetch_top_values_falls_back_even_when_the_rollback_itself_fails() -> None:
    """`_recover_transaction` is best-effort: it must not upgrade a recoverable
    batch failure into a hard one.
    """

    class _RefusesRollback(_RecordingConn):
        def execute(self, clause: Any) -> Any:
            result = super().execute(clause)
            if "dq_ranks" in str(clause):
                raise OperationalError("nope", {}, Exception("nope"))
            return result

        def rollback(self) -> None:
            raise RuntimeError("this driver has no transaction to roll back")

    conn = _RefusesRollback()
    assert _fetch(conn, ["amount"], 5) == {"amount": []}
    assert len(conn.executed) == 2  # the refused batch, then the per-column retry


def test_fetch_top_values_does_not_fall_back_for_a_non_driver_exception() -> None:
    """The other half of P3: the fallback is for a *dialect*, not for any error."""

    class _Exploding(_RecordingConn):
        def execute(self, clause: Any) -> Any:
            super().execute(clause)
            raise TypeError("not a driver rejection")

    conn = _Exploding()
    with pytest.raises(TypeError):
        _fetch(conn, ["amount"], 5)
    assert len(conn.executed) == 1  # no per-column retry


def test_fetch_top_values_does_not_retry_a_rejected_identifier() -> None:
    """A 422 from the builder must surface, not be re-run per column."""
    conn = _RecordingConn()
    with pytest.raises(ProfileIdentifierInvalidError):
        _fetch(conn, ["amount; DROP TABLE x"], 5)
    assert conn.executed == []


def test_builders_reject_unsafe_identifiers() -> None:
    with pytest.raises(ProfileIdentifierInvalidError):
        build_aggregate_query("public", "orders; DROP TABLE x", ["amount"])
    with pytest.raises(ProfileIdentifierInvalidError):
        build_top_values_query("public", "orders", "amount; --", 5)


def test_builders_with_catalog_qualify_three_part_namespace() -> None:
    # Unity Catalog: catalog.schema.table, allowlist-validated.
    dialect = DefaultDialect()
    agg = _sql(build_aggregate_query("sales", "orders", ["amt"], "main", dialect))
    assert "from main.sales.orders" in agg
    top = _sql(build_top_values_query("sales", "orders", "amt", 5, "main", dialect))
    assert "from main.sales.orders" in top


def test_builders_with_mixed_case_catalog_quote_it_too() -> None:
    """#936: the 3-part form used to leave the catalog/schema unquoted no matter
    their case — only the table got the #476 treatment. A mixed-case catalog or
    schema is now quoted too, via the DIALECT's own `identifier_preparer` (never
    a hardcoded `"`).
    """
    dialect = DefaultDialect()
    agg = _sql(build_aggregate_query("Sales", "orders", ["amt"], "Main", dialect))
    assert 'from "main"."sales".orders' in agg


def test_builder_with_catalog_requires_a_dialect() -> None:
    # A live dialect is required to quote the pre-assembled catalog.schema.table string (#936) —
    # omitting it while a catalog is given is a caller bug, not user config.
    with pytest.raises(ValueError, match="no dialect"):
        build_aggregate_query("sales", "orders", ["amt"], "main")


def test_builder_rejects_unsafe_catalog() -> None:
    with pytest.raises(ProfileIdentifierInvalidError):
        build_aggregate_query("sales", "orders", ["amt"], "main; DROP")


# ── build_columns_query (column-listing introspection, #474) ──


def test_columns_query_selects_star_with_limit_zero() -> None:
    sql = _sql(build_columns_query("public", "orders"))
    assert "select *" in sql
    assert "from public.orders" in sql
    assert "limit 0" in sql  # no rows scanned — only the cursor's column names


def test_columns_query_with_catalog_qualifies_three_part_namespace() -> None:
    sql = _sql(build_columns_query("sales", "orders", "main", DefaultDialect()))
    assert "from main.sales.orders" in sql


def test_columns_query_rejects_unsafe_identifiers() -> None:
    with pytest.raises(ProfileIdentifierInvalidError):
        build_columns_query("public", "orders; DROP TABLE x")
    with pytest.raises(ProfileIdentifierInvalidError):
        build_columns_query("public", "orders", "main; DROP")


# ── _engine_args (SQL dialect dispatch) ──


def test_engine_args_databricks_url() -> None:
    from types import SimpleNamespace

    from backend.app.services.profile_service import _engine_args

    conn = SimpleNamespace(
        type="unity_catalog",
        config={"workspace_url": "https://adb-1.2.azuredatabricks.net", "warehouse_id": "w1"},
    )
    url, connect_args = _engine_args(conn, "tok")  # type: ignore[arg-type]
    assert url.startswith("databricks://token:tok@adb-1.2.azuredatabricks.net")
    assert "http_path=" in url and "warehouses" in url
    assert connect_args == {}


def test_engine_args_snowflake_url() -> None:
    from types import SimpleNamespace

    from backend.app.services.profile_service import _engine_args

    conn = SimpleNamespace(
        type="snowflake",
        config={
            "account": "ab1",
            "user": "u",
            "database": "d",
            "schema": "s",
            "warehouse": "wh",
            # role is required for every Snowflake config (#1067)
            "role": "r",
        },
    )
    url, connect_args = _engine_args(conn, "pw")  # type: ignore[arg-type]
    assert url.startswith("snowflake://")
    assert "login_timeout" in connect_args


def test_engine_args_snowflake_key_pair_threads_private_key() -> None:
    from types import SimpleNamespace

    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    from backend.app.services.profile_service import _engine_args

    pem = (
        rsa.generate_private_key(public_exponent=65537, key_size=2048)
        .private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
        .decode()
    )
    conn = SimpleNamespace(
        type="snowflake",
        config={
            "account": "ab1",
            "user": "u",
            "database": "d",
            "schema": "s",
            "warehouse": "wh",
            "role": "r",  # key-pair configs require a role (#195)
            "auth_type": "key_pair",
        },
    )
    url, connect_args = _engine_args(conn, pem)  # type: ignore[arg-type]
    assert isinstance(connect_args.get("private_key"), bytes)  # DER key threaded in
    assert "u:" not in url  # no password in the DSN


# ── assemble_profile ──


def test_assemble_computes_null_fraction_and_maps_top_values() -> None:
    aggregate = {
        "row_count": 100,
        "nulls_0": 25,
        "distinct_0": 4,
        "min_0": 1,
        "max_0": 9,
    }
    top_values: dict[str, list[Mapping[str, Any]]] = {
        "amount": [{"value": 9, "freq": 40}, {"value": 1, "freq": 35}]
    }
    profile = assemble_profile(
        table="orders",
        schema="public",
        columns=["amount"],
        aggregate=aggregate,
        top_values=top_values,
    )
    assert profile.row_count == 100
    col = profile.columns[0]
    assert col.null_count == 25
    assert col.null_fraction == 0.25
    assert col.distinct_count == 4
    assert col.min_value == 1 and col.max_value == 9
    assert col.top_values == [{"value": 9, "count": 40}, {"value": 1, "count": 35}]


def test_assemble_empty_table_has_zero_null_fraction_not_div_by_zero() -> None:
    aggregate = {"row_count": 0, "nulls_0": 0, "distinct_0": 0, "min_0": None, "max_0": None}
    profile = assemble_profile(
        table="t", schema="s", columns=["c"], aggregate=aggregate, top_values={}
    )
    assert profile.row_count == 0
    assert profile.columns[0].null_fraction == 0.0
    assert profile.columns[0].top_values == []


def test_assemble_sanitizes_nan_min_max() -> None:
    aggregate = {
        "row_count": 3,
        "nulls_0": 0,
        "distinct_0": 3,
        "min_0": float("nan"),
        "max_0": 9.0,
    }
    profile = assemble_profile(
        table="t", schema="s", columns=["c"], aggregate=aggregate, top_values={}
    )
    # NaN → None (JSON-safe); a real number is untouched
    assert profile.columns[0].min_value is None
    assert profile.columns[0].max_value == 9.0
    assert not isinstance(profile.columns[0].min_value, float) or not math.isnan(
        profile.columns[0].min_value
    )


def test_assemble_profiles_an_array_column() -> None:
    # A UC ARRAY<INT> column: the connector returns MIN/MAX and top values as ndarrays (#2858).
    aggregate = {
        "row_count": 2,
        "nulls_0": 0,
        "distinct_0": 2,
        "min_0": np.array([1, 2], dtype=np.int64),
        "max_0": np.array([3], dtype=np.int64),
    }
    profile = assemble_profile(
        table="t",
        schema="s",
        columns=["int_list"],
        aggregate=aggregate,
        top_values={"int_list": [{"value": np.array([1, 2], dtype=np.int64), "freq": 5}]},
    )
    column = profile.columns[0]
    assert column.min_value == [1, 2]
    assert column.max_value == [3]
    assert column.top_values == [{"value": [1, 2], "count": 5}]


def test_assemble_sanitizes_binary_min_max_and_top_values() -> None:
    """A Snowflake/Databricks BINARY column's MIN/MAX/top-value returns raw
    `bytes` — not JSON-serializable, and the #1719 review found the LLM
    check-suggestion prompt would have embedded a Python bytes-repr straight
    into model context if this weren't sanitized at the source.
    """
    aggregate = {
        "row_count": 2,
        "nulls_0": 0,
        "distinct_0": 2,
        "min_0": b"\x01\x02",
        "max_0": b"\xff\x00",
    }
    top_values: dict[str, list[Mapping[str, Any]]] = {"c": [{"value": b"\x01\x02", "freq": 1}]}
    profile = assemble_profile(
        table="t", schema="s", columns=["c"], aggregate=aggregate, top_values=top_values
    )
    col = profile.columns[0]
    assert col.min_value == "0102"
    assert col.max_value == "ff00"
    assert col.top_values == [{"value": "0102", "count": 1}]
    json.dumps({"min": col.min_value, "max": col.max_value}, allow_nan=False)


# ── infer_file_format ──


@pytest.mark.parametrize(
    ("path", "explicit", "expected"),
    [
        ("data/orders.csv", None, "csv"),
        ("DATA/ORDERS.CSV", None, "csv"),
        ("x.parquet", None, "parquet"),
        ("x.pq", None, "parquet"),
        ("data/blob", "csv", "csv"),
        ("data/orders.csv", "parquet", "parquet"),  # explicit overrides extension
        ("x.jsonl", None, "json"),
        ("x.ndjson", None, "json"),
        ("x.json", None, "json"),
        ("data/blob", "json", "json"),
    ],
)
def test_infer_file_format(path: str, explicit: str | None, expected: str) -> None:
    assert infer_file_format(path, explicit) == expected


@pytest.mark.parametrize("path", ["data/orders.xml", "data/blob", "noext"])
def test_infer_file_format_unknown_raises(path: str) -> None:
    with pytest.raises(ProfileTargetInvalidError):
        infer_file_format(path, None)


# ── profile_dataframe ──


def test_profile_dataframe_computes_stats() -> None:
    df = pd.DataFrame({"amount": [10, 20, 20, 20], "city": ["x", "x", "y", None]})
    result = profile_dataframe(
        df, columns=["amount", "city"], top_n=5, path="f.csv", file_format="csv"
    )
    assert result.row_count == 4 and result.path == "f.csv" and result.file_format == "csv"
    amount = result.columns[0]
    assert amount.null_count == 0 and amount.distinct_count == 2
    assert amount.min_value == 10 and amount.max_value == 20
    assert amount.top_values[0] == {"value": 20, "count": 3}
    city = result.columns[1]
    assert city.null_count == 1 and city.null_fraction == 0.25
    assert city.min_value == "x" and city.max_value == "y"


def test_profile_dataframe_missing_column_raises() -> None:
    df = pd.DataFrame({"a": [1]})
    with pytest.raises(ProfileColumnNotFoundError):
        profile_dataframe(df, columns=["a", "missing"], top_n=5, path="f.csv", file_format="csv")


def test_profile_dataframe_all_null_column_has_none_min_max() -> None:
    df = pd.DataFrame({"a": [None, None]})
    result = profile_dataframe(df, columns=["a"], top_n=5, path="f.csv", file_format="csv")
    col = result.columns[0]
    assert col.null_count == 2 and col.null_fraction == 1.0
    assert col.distinct_count == 0
    assert col.min_value is None and col.max_value is None
    assert col.top_values == []


def test_profile_dataframe_coerces_timestamps_to_iso() -> None:
    df = pd.DataFrame({"ts": pd.to_datetime(["2026-01-01", "2026-06-06"])})
    result = profile_dataframe(df, columns=["ts"], top_n=5, path="f.parquet", file_format="parquet")
    col = result.columns[0]
    assert col.min_value == "2026-01-01T00:00:00"
    assert col.max_value == "2026-06-06T00:00:00"
    assert col.top_values[0]["value"].startswith("2026-")


# ── _read_dataframe column projection (real parse, mocked download) ──


def _flatfile_conn() -> Any:
    from types import SimpleNamespace

    return SimpleNamespace(
        id=uuid.uuid4(), type="s3", config={"bucket": "b", "region": "r"}, secret_ref="ref"
    )


def _conn(*, conn_type: str, config: dict[str, Any], secret_ref: str | None = "ref") -> Any:
    """A duck-typed Connection stand-in (returns Any) for dispatch-only tests."""
    from types import SimpleNamespace

    return SimpleNamespace(id=uuid.uuid4(), type=conn_type, config=config, secret_ref=secret_ref)


@dataclasses.dataclass
class _ObjectSeam:
    """What was asked of the store while a `_read_dataframe` call ran (#2000
    review) — one fixture for both the projection tests (which only care about
    the returned frame) and the bounded-read tests (which assert on the seam:
    bytes/ranges actually fetched, and that the whole-object route was never
    reached at all).
    """

    ranges: list[tuple[int, int]]
    download_calls: list[int]

    @property
    def bytes_read(self) -> int:
        return sum(length for _, length in self.ranges)


def _patch_object(monkeypatch: pytest.MonkeyPatch, content: bytes) -> _ObjectSeam:
    """Serve ``content`` over the BOUNDED read seam (#882) and record what was
    asked for, on both the whole-object and the ranged path.
    """
    from backend.app.datasources import flatfile
    from backend.app.services import profile_service as svc

    seam = _ObjectSeam(ranges=[], download_calls=[])

    def _read_range(*, start: int, length: int, **_k: object) -> bytes:
        seam.ranges.append((start, length))
        return content[start : start + length]

    def _download_whole_object(**_k: object) -> bytes:
        seam.download_calls.append(1)
        return content

    monkeypatch.setattr(flatfile, "object_pin", lambda **k: flatfile.ObjectPin(len(content)))
    monkeypatch.setattr(flatfile, "read_range", _read_range)
    # Only reached by an unbounded (whole-object) read — present on both bindings so a
    # regression back to it produces a clean, seam-visible failure (however it's imported)
    # rather than a real network call erroring out on a missing credential. A no-op on the
    # fixed CSV path (which no longer imports `download_bytes` at all), kept for whichever
    # binding a future regression calls through.
    monkeypatch.setattr(flatfile, "download_bytes", _download_whole_object)
    monkeypatch.setattr(svc, "download_bytes", _download_whole_object, raising=False)
    return seam


def test_read_dataframe_csv_projects_only_requested_columns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from backend.app.services import profile_service as svc

    _patch_object(monkeypatch, b"a,b,c\n1,2,3\n4,5,6\n")
    df = svc._read_dataframe(
        _flatfile_conn(),
        path="x.csv",
        file_format="csv",
        columns=["a", "c"],
        secret_store=FakeSecretStore(default="secret", raise_on_write=True),
    )
    assert list(df.columns) == ["a", "c"]  # 'b' is never parsed
    assert len(df) == 2


def test_read_dataframe_csv_projects_columns_from_a_semicolon_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#476: projection is by column NAME, so a mis-sniffed delimiter doesn't just
    mangle the frame — it selects nothing and the profile reports every requested
    column as missing.
    """
    from backend.app.services import profile_service as svc

    _patch_object(monkeypatch, b"a;b;c\n1;2;3\n4;5;6\n")
    df = svc._read_dataframe(
        _flatfile_conn(),
        path="x.csv",
        file_format="csv",
        columns=["a", "c"],
        secret_store=FakeSecretStore(default="secret", raise_on_write=True),
    )
    assert list(df.columns) == ["a", "c"]
    assert len(df) == 2


def test_read_dataframe_csv_does_not_download_the_whole_object(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#2000: `_read_dataframe`'s CSV branch used to `download_bytes` the whole
    object before applying `nrows`/`usecols`. Proven on the SEAM — bytes
    actually fetched via `read_range`, and that the whole-object `download_bytes`
    route is never called at all — not on the returned frame, which the old
    whole-object read would satisfy just as well.
    """
    from backend.app.services import profile_service as svc

    header = ",".join(f"c{i}" for i in range(20)) + "\n"
    body = "".join(",".join(str(r) for _ in range(20)) + "\n" for r in range(300_000))
    content = (header + body).encode()
    seam = _patch_object(monkeypatch, content)

    df = svc._read_dataframe(
        _flatfile_conn(),
        path="x.csv",
        file_format="csv",
        columns=["c0", "c1"],
        secret_store=FakeSecretStore(default="secret", raise_on_write=True),
    )

    assert list(df.columns) == ["c0", "c1"]
    assert len(df) == svc._SAMPLE_ROWS
    assert not seam.download_calls, "must never fetch the whole object"
    assert len(seam.ranges) > 1, "the window never grew — this test would pass trivially"
    assert seam.bytes_read < len(content) * 0.7, "bounded read must not approach the full object"


def test_read_dataframe_json_projects_from_a_bounded_head_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1677: the profiler's JSON read is the first `_SAMPLE_ROWS` objects off a stream —
    never the whole-object download — projected to the requested columns.
    """
    from backend.app.services import profile_service as svc

    body = "".join(
        json.dumps({"a": i, "b": f"x{i}", "c": "2026-01-01T00:00:00Z"}) + "\n"
        for i in range(svc._SAMPLE_ROWS + 50_000)
    )
    content = body.encode()
    seam = _patch_object(monkeypatch, content)
    df = svc._read_dataframe(
        _flatfile_conn(),
        path="x.jsonl",
        file_format="json",
        columns=["c", "a", "missing"],
        secret_store=FakeSecretStore(default="secret", raise_on_write=True),
    )
    assert list(df.columns) == ["c", "a"]
    assert len(df) == svc._SAMPLE_ROWS
    assert str(df["c"].dtype) == "string[pyarrow]"  # text, not pyarrow's timestamp guess
    assert not seam.download_calls, "must stream, never fetch the whole object"


def test_profile_file_json_reports_the_nested_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    from backend.app.services.profile_service import ProfileFailedError, profile_file

    _patch_object(monkeypatch, b'[{"id": 1, "meta": {"k": "v"}}]')
    with pytest.raises(ProfileFailedError) as info:
        profile_file(
            _flatfile_conn(),
            path="x.json",
            file_format=None,
            columns=["id"],
            top_n=5,
            secret_store=FakeSecretStore(default="secret", raise_on_write=True),
        )
    assert "'meta' hold nested" in info.value.message


def test_profile_file_json_profiles_a_real_array(monkeypatch: pytest.MonkeyPatch) -> None:
    from backend.app.services.profile_service import profile_file

    rows = [{"id": i, "city": "x" if i % 2 else None} for i in range(10)]
    _patch_object(monkeypatch, json.dumps(rows, indent=2).encode())
    result = profile_file(
        _flatfile_conn(),
        path="x.json",
        file_format=None,
        columns=["id", "city"],
        top_n=5,
        secret_store=FakeSecretStore(default="secret", raise_on_write=True),
    )
    by_name = {c.column: c for c in result.columns}
    assert result.row_count == 10 and result.file_format == "json"
    assert by_name["id"].min_value == 0 and by_name["id"].max_value == 9
    assert by_name["city"].null_count == 5


def test_read_dataframe_parquet_projects_only_requested_columns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1001: Parquet sampling reads via `RangeReader`, not `download_bytes` — the
    projection/dtype correctness this test pins holds over the range-read path
    the same way it held over the old whole-object one.
    """
    import io

    from backend.app.services import profile_service as svc

    buf = io.BytesIO()
    pd.DataFrame({"a": [1, 2], "b": [3, 4], "c": [5, 6]}).to_parquet(buf)
    _patch_object(monkeypatch, buf.getvalue())
    df = svc._read_dataframe(
        _flatfile_conn(),
        path="x.parquet",
        file_format="parquet",
        columns=["a", "c"],
        secret_store=FakeSecretStore(default="secret", raise_on_write=True),
    )
    assert set(df.columns) == {"a", "c"}  # 'b' is never read
    assert len(df) == 2
    # Arrow-backed (zero-copy) dtypes, not numpy
    assert all("pyarrow" in str(dt) for dt in df.dtypes)


def test_read_dataframe_parquet_samples_do_not_download_the_whole_object(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1001: the profiler's Parquet SAMPLER must stop paying for the whole object."""
    import io

    from backend.app.services import profile_service as svc

    buf = io.BytesIO()
    pd.DataFrame(
        {
            "a": range(200_000),
            "b": range(200_000),
            "c": [f"row-{i}" for i in range(200_000)],
        }
    ).to_parquet(buf, row_group_size=50_000)
    content = buf.getvalue()
    seam = _patch_object(monkeypatch, content)

    df = svc._read_dataframe(
        _flatfile_conn(),
        path="x.parquet",
        file_format="parquet",
        columns=["a", "c"],
        secret_store=FakeSecretStore(default="secret", raise_on_write=True),
    )
    assert set(df.columns) == {"a", "c"}
    assert len(df) == svc._SAMPLE_ROWS  # capped, not the file's 200,000 rows
    # The property under test: real range GETs were issued, and there were only a handful of them
    # (`STREAM_CHUNK`'s few-large-requests shape) — not "some stats came back correct".
    assert seam.ranges
    assert len(seam.ranges) <= 5
    # Bytes land close to parity with the object's own size, not a multiple of it.
    assert seam.bytes_read < len(content) * 1.5


def test_read_dataframe_parquet_sample_uses_the_streaming_chunk_on_many_small_row_groups(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Code-review finding on #1222: `RangeReader`'s *default* window (256 KiB, sized for a seeking
    access pattern like landing on a footer) turns `iter_batches` walking many small row groups
    into a storm of small range requests — on this 200-row-group fixture it measured **6.8x**
    the object's own size across **92** requests, i.e.
    """
    import io

    from backend.app.services import profile_service as svc

    n_row_groups = 200
    rows_per_group = 1_000
    total_rows = n_row_groups * rows_per_group
    buf = io.BytesIO()
    pd.DataFrame(
        {
            "a": range(total_rows),
            "b": range(total_rows),
            "c": [f"row-{i}" for i in range(total_rows)],
        }
    ).to_parquet(buf, row_group_size=rows_per_group)
    content = buf.getvalue()
    seam = _patch_object(monkeypatch, content)

    df = svc._read_dataframe(
        _flatfile_conn(),
        path="many_groups.parquet",
        file_format="parquet",
        columns=["a", "c"],
        secret_store=FakeSecretStore(default="secret", raise_on_write=True),
    )
    assert set(df.columns) == {"a", "c"}
    assert len(df) == svc._SAMPLE_ROWS

    # The regression this pins: with the seeking-sized default window, this fixture measured ~6.8x
    # the object's size across 92 requests.
    assert seam.bytes_read < len(content) * 1.5
    # Request COUNT, not just bytes — a large window that still issued one request per row group
    # would also fail this even if coincidentally under the byte bound.
    assert len(seam.ranges) < 10


def test_read_dataframe_parquet_sample_of_an_empty_file_returns_typed_empty_frame(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Code-review finding on #1222: the header-only/zero-row fallback in `_read_parquet_sample` (a
    real, correctly-typed empty `pa.Table` built off the footer's own field types) had no
    automated test — the PR description said it was checked "by hand" only.
    """
    import io

    from backend.app.services import profile_service as svc

    buf = io.BytesIO()
    pd.DataFrame({"a": pd.array([], dtype="int64"), "b": pd.array([], dtype="int64")}).to_parquet(
        buf
    )
    content = buf.getvalue()
    _patch_object(monkeypatch, content)

    df = svc._read_dataframe(
        _flatfile_conn(),
        path="empty.parquet",
        file_format="parquet",
        columns=["a"],
        secret_store=FakeSecretStore(default="secret", raise_on_write=True),
    )
    assert list(df.columns) == ["a"]
    assert len(df) == 0
    assert "pyarrow" in str(df.dtypes["a"])


# ── list_file_columns (header/footer-only introspection, #474) ── `_patch_object` (defined above,
# alongside the `_read_dataframe` tests it now shares with the #1001 Parquet-sampling tests) covers
# this section too.


def test_list_file_columns_on_an_anonymous_gcs_bucket_needs_no_secret(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_object(monkeypatch, b"a,b\n1,2\n")
    cols = list_file_columns(
        _conn(
            conn_type="gcs",
            config={"bucket": "public-data", "auth_type": "anonymous"},
            secret_ref=None,
        ),
        path="x.csv",
        file_format="csv",
        secret_store=FakeSecretStore(raise_on_write=True),
    )
    assert cols == ["a", "b"]


def test_list_file_columns_csv_reads_header_only(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_object(monkeypatch, b"a,b,c\n1,2,3\n4,5,6\n")
    cols = list_file_columns(
        _flatfile_conn(),
        path="x.csv",
        file_format="csv",
        secret_store=FakeSecretStore(default="secret", raise_on_write=True),
    )
    assert cols == ["a", "b", "c"]  # all columns, names only


def test_list_file_columns_csv_sniffs_a_semicolon_delimiter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#476: the column dropdown used to offer one bogus column ('a;b;c') for a
    `;`-delimited file, which defeats the picker for that file entirely.
    """
    _patch_object(monkeypatch, b"a;b;c\n1;2;3\n4;5;6\n")
    cols = list_file_columns(
        _flatfile_conn(),
        path="x.csv",
        file_format="csv",
        secret_store=FakeSecretStore(default="secret", raise_on_write=True),
    )
    assert cols == ["a", "b", "c"]


def test_list_file_columns_json_reads_the_first_block_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    body = "".join(json.dumps({"b": i, "a": "t" * 90}) + "\n" for i in range(100_000)).encode()
    seam = _patch_object(monkeypatch, body)
    cols = list_file_columns(
        _flatfile_conn(),
        path="x.ndjson",
        file_format=None,
        secret_store=FakeSecretStore(default="secret", raise_on_write=True),
    )
    assert cols == ["b", "a"]  # file order
    assert not seam.download_calls
    assert seam.bytes_read < len(body) / 3  # about one parse block, not the object


def test_list_file_columns_parquet_reads_schema_names(monkeypatch: pytest.MonkeyPatch) -> None:
    import io

    buf = io.BytesIO()
    # Big enough that "read the footer" and "read the object" are distinguishable.
    pd.DataFrame({"a": range(50_000), "b": range(50_000), "c": range(50_000)}).to_parquet(buf)
    seam = _patch_object(monkeypatch, buf.getvalue())
    cols = list_file_columns(
        _flatfile_conn(),
        path="x.parquet",
        file_format="parquet",
        secret_store=FakeSecretStore(default="secret", raise_on_write=True),
    )
    assert set(cols) == {"a", "b", "c"}
    # #882: listing columns must not pay for the whole object. The names were
    # always right — reading only the footer is the property under test.
    assert seam.ranges and seam.bytes_read < len(buf.getvalue())


def test_list_file_columns_says_the_file_changed_mid_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """The reader's own refusal reaches the author: "re-run once it settles" is actionable,
    "could not read the file" is not."""
    from backend.app.datasources import flatfile
    from backend.app.services.profile_service import ProfileFailedError

    def _changed(**_k: object) -> bytes:
        raise flatfile.ObjectChangedError("x.parquet")

    monkeypatch.setattr(flatfile, "object_pin", lambda **k: flatfile.ObjectPin(1 << 20, '"e1"'))
    monkeypatch.setattr(flatfile, "read_range", _changed)
    with pytest.raises(ProfileFailedError) as info:
        list_file_columns(
            _flatfile_conn(),
            path="x.parquet",
            file_format="parquet",
            secret_store=FakeSecretStore(default="secret", raise_on_write=True),
        )
    assert "changed while it was being read" in str(info.value)


# ── list_columns dispatch (target/type validation, no I/O) ──


def test_list_columns_unsupported_type_raises(db_session: Any) -> None:
    conn = _conn(conn_type="adf", config={})
    with pytest.raises(ProfileUnsupportedError):
        list_columns(
            conn,
            session=db_session,
            table="orders",
            secret_store=FakeSecretStore(default="secret", raise_on_write=True),
        )


def test_list_columns_sql_without_table_raises(db_session: Any) -> None:
    conn = _conn(conn_type="snowflake", config={"schema": "public"})
    with pytest.raises(ProfileTargetInvalidError):
        list_columns(
            conn,
            session=db_session,
            secret_store=FakeSecretStore(default="secret", raise_on_write=True),
        )


def test_list_columns_unity_catalog_without_catalog_raises(db_session: Any) -> None:
    conn = _conn(conn_type="unity_catalog", config={"schema": "s"})
    with pytest.raises(ProfileTargetInvalidError):
        list_columns(
            conn,
            session=db_session,
            table="orders",
            secret_store=FakeSecretStore(default="secret", raise_on_write=True),
        )


def test_list_columns_flatfile_without_path_raises(db_session: Any) -> None:
    with pytest.raises(ProfileTargetInvalidError):
        list_columns(
            _flatfile_conn(),
            session=db_session,
            secret_store=FakeSecretStore(default="secret", raise_on_write=True),
        )


def test_list_columns_without_credential_raises(db_session: Any) -> None:
    conn = _conn(conn_type="snowflake", config={"schema": "public"}, secret_ref=None)
    with pytest.raises(ProfileTargetInvalidError):
        list_columns(
            conn,
            session=db_session,
            table="orders",
            secret_store=FakeSecretStore(default="secret", raise_on_write=True),
        )


def test_profile_dataframe_handles_arrow_backed_dtypes_with_na() -> None:
    # Parquet reads come back Arrow-backed; stats + _to_native must stay correct
    # across int / string / timestamp columns that contain pd.NA.
    df = pd.DataFrame(
        {
            "amt": pd.array([10, 20, 20, None], dtype="int64[pyarrow]"),
            "city": pd.array(["x", "x", "y", None], dtype="string[pyarrow]"),
            "ts": pd.array(
                pd.to_datetime(["2026-01-01", "2026-06-06", "2026-06-06", None]),
                dtype="timestamp[ns][pyarrow]",
            ),
        }
    )
    result = profile_dataframe(
        df, columns=["amt", "city", "ts"], top_n=5, path="f.parquet", file_format="parquet"
    )
    amt, city, ts = result.columns
    assert amt.null_count == 1 and amt.distinct_count == 2
    assert amt.min_value == 10 and amt.max_value == 20  # clean Python ints, not NA
    assert amt.top_values[0] == {"value": 20, "count": 2}
    assert city.min_value == "x" and city.max_value == "y"
    assert ts.min_value == "2026-01-01T00:00:00" and ts.max_value == "2026-06-06T00:00:00"


def test_to_native_handles_none_and_nan() -> None:
    from backend.app.services.profile_service import _to_native

    assert _to_native(None) is None
    assert _to_native(float("nan")) is None
    assert _to_native(5) == 5


@pytest.mark.parametrize(
    "raw",
    [
        pytest.param(np.datetime64("2026-01-01T00:00:00.000000000"), id="datetime64-ns"),
        pytest.param(np.datetime64("2026-01-01T00:00:00.123456789"), id="datetime64-ns-sub"),
        pytest.param(np.datetime64("2026-01-01"), id="datetime64-D"),
        pytest.param(np.datetime64("NaT", "ns"), id="datetime64-nat"),
        pytest.param(np.int64(7), id="int64"),
        pytest.param(np.float64("nan"), id="float64-nan"),
        pytest.param(np.bool_(True), id="bool"),
        pytest.param(np.bytes_(b"\x01"), id="bytes"),
    ],
)
def test_to_native_renders_numpy_scalars_identically_to_sanitize_json(raw: object) -> None:
    # #1803 (review): `_to_native` had its own bare `.item()`, so a `datetime64[ns]` became
    # the int `1767225600000000000` and short-circuited at the int check — the same bug
    # `sanitize_json` fixed at its root, in a second root. One root now.
    from backend.app.core.jsonsafe import sanitize_json
    from backend.app.services.profile_service import _to_native

    flat_file = _to_native(raw)
    sql_path = sanitize_json(raw)
    assert flat_file == sql_path
    assert type(flat_file) is type(sql_path)
    json.dumps(flat_file, allow_nan=False)


def test_to_native_datetime64_ns_is_an_iso_string() -> None:
    from backend.app.services.profile_service import _to_native

    assert _to_native(np.datetime64("2026-01-01T00:00:00.000000000")) == "2026-01-01T00:00:00"


@pytest.mark.parametrize(
    "raw",
    [
        pytest.param(b"\x01\x02\x8f", id="bytes"),
        pytest.param(bytearray(b"\xff\x00"), id="bytearray"),
        pytest.param(memoryview(b"\x0a\x0b"), id="memoryview"),
        pytest.param(b"", id="empty"),
    ],
)
def test_to_native_renders_binary_identically_to_sanitize_json(
    raw: bytes | bytearray | memoryview,
) -> None:
    # #1721: the flat-file profiler (`_to_native`) and the SQL/warehouse path (`sanitize_json`)
    # must render the same BINARY value the same way — `str(b"\x01")` gave the Python repr
    # `"b'\\x01'"` while the SQL path gave hex `"01"`.
    from backend.app.core.jsonsafe import sanitize_json
    from backend.app.services.profile_service import _to_native

    flat_file = _to_native(raw)
    sql_path = sanitize_json(raw)
    assert flat_file == sql_path
    assert flat_file == bytes(raw).hex()
    assert not flat_file.startswith("b'")


def test_profile_series_binary_column_renders_hex() -> None:
    # End-to-end through the flat-file profiler: min/max/top of a bytes column are hex,
    # and identical to what the SQL path would persist for the same values.
    from backend.app.core.jsonsafe import sanitize_json
    from backend.app.services.profile_service import _profile_series

    series = pd.Series([b"\x00\x01", b"\xff", b"\x00\x01"], dtype=object)
    profile = _profile_series("blob", series, row_count=3, top_n=2)
    assert profile.min_value == sanitize_json(b"\x00\x01") == "0001"
    assert profile.max_value == sanitize_json(b"\xff") == "ff"
    assert profile.top_values[0] == {"value": "0001", "count": 2}
    json.dumps(dataclasses.asdict(profile), allow_nan=False)


# ── profile_dataframe robustness (messy columns must not raise) ──


def test_profile_dataframe_mixed_type_column_nulls_minmax_not_raise() -> None:
    df = pd.DataFrame({"amount": [10, "N/A", 20, "N/A"]})  # uncomparable object column
    col = profile_dataframe(
        df, columns=["amount"], top_n=5, path="x.csv", file_format="csv"
    ).columns[0]
    assert col.min_value is None and col.max_value is None  # min/max can't compare → null
    assert col.distinct_count == 3  # hashable → computed
    assert col.top_values[0] == {"value": "N/A", "count": 2}
    assert col.null_count == 0


def test_profile_dataframe_unhashable_object_column_nulls_distinct() -> None:
    df = pd.DataFrame({"tags": [[1], [2], [1]]})  # numpy object column, unhashable cells
    col = profile_dataframe(df, columns=["tags"], top_n=5, path="x.csv", file_format="csv").columns[
        0
    ]
    assert col.distinct_count is None  # nunique can't hash → null, no crash
    assert col.null_count == 0


def test_profile_dataframe_pyarrow_list_column_degrades_not_500() -> None:
    # the profiler reads Parquet with dtype_backend="pyarrow"; a list/struct column raises
    # ArrowNotImplementedError (not TypeError) from nunique/value_counts.
    import io

    buf = io.BytesIO()
    pd.DataFrame({"tags": [[1, 2], [3], [1, 2]]}).to_parquet(buf)
    buf.seek(0)
    df = pd.read_parquet(buf, dtype_backend="pyarrow")
    assert "pyarrow" in str(df["tags"].dtype)  # guard: actually Arrow-backed
    col = profile_dataframe(
        df, columns=["tags"], top_n=5, path="x.parquet", file_format="parquet"
    ).columns[0]
    assert col.distinct_count is None and col.top_values == []
    assert col.min_value is None and col.null_count == 0


# ── adversarial-input contract (shared hostile-data battery) ──

from backend.tests.support.adversarial import (  # noqa: E402
    ADVERSARIAL_FRAMES,
    assert_json_safe,
)


@pytest.mark.parametrize(
    ("name", "frame"), ADVERSARIAL_FRAMES, ids=[n for n, _ in ADVERSARIAL_FRAMES]
)
def test_profile_dataframe_survives_adversarial_input(name: str, frame: pd.DataFrame) -> None:
    # contract for any data-ingesting function: never raise on hostile data, and
    # emit plain JSON (no NaN/Inf, no exotic scalars) with well-formed shapes.
    result = profile_dataframe(
        frame, columns=list(frame.columns), top_n=5, path="x.parquet", file_format="parquet"
    )
    assert result.row_count == len(frame)
    for col in result.columns:
        assert col.distinct_count is None or isinstance(col.distinct_count, int)
        assert isinstance(col.null_count, int) and 0.0 <= col.null_fraction <= 1.0
        assert_json_safe(col.min_value)
        assert_json_safe(col.max_value)
        assert_json_safe(col.top_values)


def test_profile_dataframe_empty_frame_null_fraction_is_zero() -> None:
    # pandas-path parity with assemble_profile (which pins this): a 0-row frame must report
    # null_fraction 0.0, not 1.0.
    df = pd.DataFrame({"x": pd.Series([], dtype="object")})
    result = profile_dataframe(df, columns=["x"], top_n=5, path="x.csv", file_format="csv")
    assert result.row_count == 0
    assert result.columns[0].null_fraction == 0.0
    assert result.columns[0].null_count == 0


# ── derive_column_policy (#415) ───────────────────────────────────────────────


def _prof(column: str, *, distinct: int = 5, top: list[Any] | None = None) -> ColumnProfile:
    return ColumnProfile(
        column=column,
        null_count=0,
        null_fraction=0.0,
        distinct_count=distinct,
        min_value=None,
        max_value=None,
        top_values=[{"value": v, "count": 1} for v in (top or [])],
    )


def test_derive_policy_picks_identifier_and_pii() -> None:
    policy = derive_column_policy(
        [
            _prof("ORDER_NUMBER", distinct=100),
            _prof("CUSTOMER_EMAIL", top=["a@x.com", "b@x.com"]),
            _prof("LINE_TOTAL"),
            _prof("CUSTOMER_ID", distinct=80),
        ]
    )
    # highest-cardinality identifier wins the locator slot; PII collected; safe omitted
    assert policy["identifier_column"] == "ORDER_NUMBER"
    assert policy["pii_columns"] == ["CUSTOMER_EMAIL"]


def test_derive_policy_no_identifier_when_none_look_like_one() -> None:
    policy = derive_column_policy([_prof("LINE_TOTAL"), _prof("STATUS")])
    assert "identifier_column" not in policy
    assert policy["pii_columns"] == []


def test_derive_policy_natural_key_of_emails_is_pii_not_identifier() -> None:
    # A `user_id` column whose sampled values are emails → PII (value signal), so it is
    # NOT chosen as the identifier.
    policy = derive_column_policy(
        [_prof("USER_ID", distinct=90, top=["a@x.com", "b@x.com", "c@x.com"])]
    )
    assert "identifier_column" not in policy
    assert policy["pii_columns"] == ["USER_ID"]


# ── Iceberg profiler + list-columns (native read, #721) ── The iceberg load seam
# (`load_iceberg_table`) is monkeypatched with a fake Table exposing `.schema()` (the pre-scan
# column-validation fold, #721 code review) and a call-tracking `.scan()` (the projected/limited
# read) — never live pyiceberg.


class _FakeIcebergSchemaField:
    def __init__(self, name: str) -> None:
        self.name = name


class _FakeIcebergSchema:
    def __init__(self, names: list[str]) -> None:
        self.fields = [_FakeIcebergSchemaField(n) for n in names]


class _FakeIcebergScan:
    def __init__(self, df: pd.DataFrame, selected: tuple[str, ...], limit: int | None) -> None:
        self._df = df
        self._selected = selected
        self._limit = limit

    def to_arrow(self) -> Any:
        import pyarrow as pa

        frame = self._df if self._selected == ("*",) else self._df[list(self._selected)]
        if self._limit is not None:
            frame = frame.head(self._limit)
        return pa.Table.from_pandas(frame, preserve_index=False)


class _FakeIcebergTable:
    """A fake ``pyiceberg`` Table: `.schema()` for the pre-scan column-validation
    fold, and a `.scan()` that records every call — so a test can assert a
    request rejected at validation never reaches a scan (#721 code review).
    """

    def __init__(self, df: pd.DataFrame) -> None:
        self._df = df
        self.scan_calls: list[dict[str, Any]] = []

    def schema(self) -> _FakeIcebergSchema:
        return _FakeIcebergSchema(list(self._df.columns))

    def scan(
        self, *, selected_fields: tuple[str, ...] = ("*",), limit: int | None = None
    ) -> _FakeIcebergScan:
        self.scan_calls.append({"selected_fields": selected_fields, "limit": limit})
        return _FakeIcebergScan(self._df, selected_fields, limit)


def _iceberg_conn(*, secret_ref: str | None = "ref") -> Any:
    return _conn(
        conn_type="iceberg",
        config={"catalog_type": "sql", "catalog_uri": "sqlite:///w"},
        secret_ref=secret_ref,
    )


def test_profile_iceberg_computes_stats(db_session: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from backend.app.services import profile_service as svc

    table = _FakeIcebergTable(
        pd.DataFrame({"amount": [10, 20, 20, 20], "city": ["x", "x", "y", None]})
    )
    monkeypatch.setattr(
        svc, "load_iceberg_table", lambda config, secret, identifier, catalog_secret=None: table
    )
    result = svc.profile_connection(
        _iceberg_conn(),
        session=db_session,
        columns=["amount", "city"],
        top_n=5,
        table="orders",
        namespace="sales",
        secret_store=FakeSecretStore(default="secret", raise_on_write=True),
    )
    # identity is the folded namespace.table (SQL/flat-file identity absent)
    assert result.table == "sales.orders"
    assert result.path is None and result.schema is None and result.catalog is None
    assert result.row_count == 4
    amount = result.columns[0]
    assert amount.null_count == 0 and amount.distinct_count == 2
    assert amount.top_values[0] == {"value": 20, "count": 3}
    city = result.columns[1]
    assert city.null_count == 1 and city.null_fraction == 0.25


def test_profile_iceberg_bare_table_without_namespace(
    db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from backend.app.services import profile_service as svc

    table = _FakeIcebergTable(pd.DataFrame({"a": [1]}))
    captured: dict[str, Any] = {}

    def fake_load(
        config: Any, secret: Any, identifier: str, catalog_secret: Any = None
    ) -> _FakeIcebergTable:
        captured["identifier"] = identifier
        return table

    monkeypatch.setattr(svc, "load_iceberg_table", fake_load)
    result = svc.profile_connection(
        _iceberg_conn(),
        session=db_session,
        columns=["a"],
        top_n=5,
        table="orders",
        secret_store=FakeSecretStore(default="secret", raise_on_write=True),
    )
    assert captured["identifier"] == "orders"  # no namespace → bare table
    assert result.table == "orders"


def test_profile_iceberg_folds_multilevel_namespace(
    db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from backend.app.services import profile_service as svc

    table = _FakeIcebergTable(pd.DataFrame({"a": [1]}))
    captured: dict[str, Any] = {}

    def fake_load(
        config: Any, secret: Any, identifier: str, catalog_secret: Any = None
    ) -> _FakeIcebergTable:
        captured["identifier"] = identifier
        return table

    monkeypatch.setattr(svc, "load_iceberg_table", fake_load)
    svc.profile_connection(
        _iceberg_conn(),
        session=db_session,
        columns=["a"],
        top_n=5,
        table="orders",
        namespace="db.sales",
        secret_store=FakeSecretStore(default="secret", raise_on_write=True),
    )
    assert captured["identifier"] == "db.sales.orders"


@pytest.mark.parametrize("blank_namespace", ["  ", "", "\t\n"])
def test_profile_iceberg_blank_namespace_folds_to_bare_table(
    db_session: Any, monkeypatch: pytest.MonkeyPatch, blank_namespace: str
) -> None:
    # A whitespace-only or empty-string namespace is not a real namespace — it must fold to the bare
    # table.
    from backend.app.services import profile_service as svc

    table = _FakeIcebergTable(pd.DataFrame({"a": [1]}))
    captured: dict[str, Any] = {}

    def fake_load(
        config: Any, secret: Any, identifier: str, catalog_secret: Any = None
    ) -> _FakeIcebergTable:
        captured["identifier"] = identifier
        return table

    monkeypatch.setattr(svc, "load_iceberg_table", fake_load)
    result = svc.profile_connection(
        _iceberg_conn(),
        session=db_session,
        columns=["a"],
        top_n=5,
        table="orders",
        namespace=blank_namespace,
        secret_store=FakeSecretStore(default="secret", raise_on_write=True),
    )
    assert captured["identifier"] == "orders"
    assert result.table == "orders"


def test_profile_iceberg_credential_less_connection_does_not_422(
    db_session: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The acceptance criterion: an iceberg connection with NO stored credential must
    # profile (not 422) — unlike every other type. The resolved secret is None.
    from backend.app.services import profile_service as svc

    table = _FakeIcebergTable(pd.DataFrame({"a": [1, 2]}))
    captured: dict[str, Any] = {}

    def fake_load(
        config: Any, secret: Any, identifier: str, catalog_secret: Any = None
    ) -> _FakeIcebergTable:
        captured["secret"] = secret
        return table

    monkeypatch.setattr(svc, "load_iceberg_table", fake_load)
    result = svc.profile_connection(
        _iceberg_conn(secret_ref=None),
        session=db_session,
        columns=["a"],
        top_n=5,
        table="orders",
        secret_store=FakeSecretStore(default="secret", raise_on_write=True),
    )
    assert captured["secret"] is None  # no secret_ref → no credential resolved
    assert result.row_count == 2


def test_profile_iceberg_missing_table_returns_422(db_session: Any) -> None:
    from backend.app.services import profile_service as svc

    with pytest.raises(ProfileTargetInvalidError):
        svc.profile_connection(
            _iceberg_conn(),
            session=db_session,
            columns=["a"],
            top_n=5,
            secret_store=FakeSecretStore(default="secret", raise_on_write=True),
        )


def test_profile_iceberg_missing_column_returns_422_without_scanning(
    db_session: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Pre-scan validation (#721 code review): an all-invalid column list must 422 straight from the
    # table's schema — never falling back to a `("*",)` full scan first (the old behaviour,
    # scanning every column before the 422).
    from backend.app.services import profile_service as svc

    table = _FakeIcebergTable(pd.DataFrame({"a": [1]}))
    monkeypatch.setattr(
        svc, "load_iceberg_table", lambda config, secret, identifier, catalog_secret=None: table
    )
    with pytest.raises(ProfileColumnNotFoundError) as exc:
        svc.profile_connection(
            _iceberg_conn(),
            session=db_session,
            columns=["missing"],
            top_n=5,
            table="orders",
            secret_store=FakeSecretStore(default="secret", raise_on_write=True),
        )
    assert exc.value.detail == {"missing": ["missing"], "available": ["a"]}
    assert table.scan_calls == []  # rejected before any scan


def test_profile_iceberg_partially_missing_columns_returns_422_without_scanning(
    db_session: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Same guard when only some requested columns are invalid — every column is
    # validated before any is scanned.
    from backend.app.services import profile_service as svc

    table = _FakeIcebergTable(pd.DataFrame({"a": [1], "b": [2]}))
    monkeypatch.setattr(
        svc, "load_iceberg_table", lambda config, secret, identifier, catalog_secret=None: table
    )
    with pytest.raises(ProfileColumnNotFoundError):
        svc.profile_connection(
            _iceberg_conn(),
            session=db_session,
            columns=["a", "missing"],
            top_n=5,
            table="orders",
            secret_store=FakeSecretStore(default="secret", raise_on_write=True),
        )
    assert table.scan_calls == []


def test_profile_iceberg_valid_columns_load_once_and_scan_the_projection(
    db_session: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The happy path loads the table exactly once (reused for both the schema
    # check and the scan) and scans exactly the validated projection.
    from backend.app.services import profile_service as svc

    table = _FakeIcebergTable(pd.DataFrame({"a": [1, 2], "b": [3, 4], "c": [5, 6]}))
    loads: list[str] = []

    def fake_load(
        config: Any, secret: Any, identifier: str, catalog_secret: Any = None
    ) -> _FakeIcebergTable:
        loads.append(identifier)
        return table

    monkeypatch.setattr(svc, "load_iceberg_table", fake_load)
    result = svc.profile_connection(
        _iceberg_conn(),
        session=db_session,
        columns=["a", "c"],
        top_n=5,
        table="orders",
        secret_store=FakeSecretStore(default="secret", raise_on_write=True),
    )
    assert loads == ["orders"]  # loaded exactly once
    assert len(table.scan_calls) == 1
    assert set(table.scan_calls[0]["selected_fields"]) == {"a", "c"}
    assert result.row_count == 2


def test_profile_iceberg_columns_none_reads_every_column() -> None:
    # `read_iceberg_dataframe`'s `("*",)` full-read fallback still applies to its own `columns=None`
    # contract (list-every-column) — the profiler always passes a concrete list.
    from backend.app.datasources.iceberg import read_iceberg_dataframe

    table = _FakeIcebergTable(pd.DataFrame({"a": [1, 2], "b": [3, 4]}))
    out = read_iceberg_dataframe(
        IcebergConfig.model_validate({"catalog_type": "sql", "catalog_uri": "sqlite:///w"}),
        None,
        "orders",
        columns=None,
        table=table,
    )
    assert set(out.columns) == {"a", "b"}
    assert table.scan_calls == [{"selected_fields": ("*",), "limit": None}]


def test_profile_iceberg_read_failure_returns_502(
    db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from backend.app.services import profile_service as svc

    def boom(config: Any, secret: Any, identifier: str) -> Any:
        raise RuntimeError("catalog unreachable")

    monkeypatch.setattr(svc, "load_iceberg_table", boom)
    with pytest.raises(svc.ProfileFailedError) as exc:
        svc.profile_connection(
            _iceberg_conn(),
            session=db_session,
            columns=["a"],
            top_n=5,
            table="orders",
            namespace="sales",
            secret_store=FakeSecretStore(default="secret", raise_on_write=True),
        )
    # the identifier (not the adapter exception) is what surfaces in the detail
    assert exc.value.detail == {"table": "sales.orders"}


def test_profile_iceberg_arrow_backed_frame_matches_numpy_stats(
    db_session: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Arrow-backed dtypes (#721 code review) must profile identically to the numpy-backed frame in
    # `test_profile_iceberg_computes_stats`.
    from backend.app.services import profile_service as svc

    numpy_df = pd.DataFrame({"amount": [10, 20, 20, 20], "city": ["x", "x", "y", None]})
    arrow_df = numpy_df.convert_dtypes(dtype_backend="pyarrow")
    assert all("pyarrow" in str(dt) for dt in arrow_df.dtypes)  # guard: actually Arrow-backed

    table = _FakeIcebergTable(arrow_df)
    monkeypatch.setattr(
        svc, "load_iceberg_table", lambda config, secret, identifier, catalog_secret=None: table
    )
    result = svc.profile_connection(
        _iceberg_conn(),
        session=db_session,
        columns=["amount", "city"],
        top_n=5,
        table="orders",
        secret_store=FakeSecretStore(default="secret", raise_on_write=True),
    )
    amount, city = result.columns
    assert amount.null_count == 0 and amount.distinct_count == 2
    assert amount.min_value == 10 and amount.max_value == 20
    assert amount.top_values[0] == {"value": 20, "count": 3}
    assert city.null_count == 1 and city.null_fraction == 0.25
    assert city.min_value == "x" and city.max_value == "y"


def test_list_columns_iceberg_returns_schema_names(
    db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from backend.app.services import profile_service as svc

    captured: dict[str, Any] = {}

    def fake(config: Any, secret: Any, identifier: str, catalog_secret: Any = None) -> Any:
        captured["identifier"] = identifier
        return _FakeIcebergTable(pd.DataFrame(columns=["id", "amount", "city"]))

    monkeypatch.setattr(svc, "load_iceberg_table", fake)
    cols = svc.list_columns(
        _iceberg_conn(),
        session=db_session,
        table="orders",
        namespace="sales",
        secret_store=FakeSecretStore(default="secret", raise_on_write=True),
    )
    assert cols == ["id", "amount", "city"]
    assert captured["identifier"] == "sales.orders"


def test_list_columns_iceberg_without_table_returns_422(db_session: Any) -> None:
    from backend.app.services import profile_service as svc

    with pytest.raises(ProfileTargetInvalidError):
        svc.list_columns(
            _iceberg_conn(),
            session=db_session,
            secret_store=FakeSecretStore(default="secret", raise_on_write=True),
        )


def test_list_columns_iceberg_read_failure_returns_502(
    db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from backend.app.services import profile_service as svc

    def boom(config: Any, secret: Any, identifier: str, catalog_secret: Any = None) -> Any:
        raise RuntimeError("catalog unreachable")

    monkeypatch.setattr(svc, "load_iceberg_table", boom)
    with pytest.raises(svc.ProfileFailedError):
        svc.list_columns(
            _iceberg_conn(),
            session=db_session,
            table="orders",
            secret_store=FakeSecretStore(default="secret", raise_on_write=True),
        )


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        pytest.param(decimal.Decimal("100"), 100.0, id="integral"),
        pytest.param(decimal.Decimal("1.50"), 1.5, id="fractional"),
        pytest.param(decimal.Decimal("-0.001"), -0.001, id="negative"),
        pytest.param(decimal.Decimal("NaN"), None, id="nan"),
        pytest.param(decimal.Decimal("Infinity"), None, id="inf"),
    ],
)
def test_to_native_renders_decimal_identically_to_sanitize_json(
    raw: decimal.Decimal, expected: float | None
) -> None:
    # #1804: a Parquet DECIMAL arrives as `decimal.Decimal` in an object column; the flat-file
    # profiler used to render it as the string "100" while the SQL path rendered the number 100.0.
    from backend.app.core.jsonsafe import sanitize_json
    from backend.app.services.profile_service import _to_native

    flat_file = _to_native(raw)
    assert flat_file == sanitize_json(raw) == expected
    assert not isinstance(flat_file, str)


# ── one catalog + table load per suggest (#2105) ──


def _real_iceberg_catalog(tmp_path: Any) -> dict[str, Any]:
    """A real pyiceberg SQL catalog (sqlite + local warehouse) holding `sales.orders`."""
    import pyarrow as pa
    from pyiceberg.catalog.sql import SqlCatalog

    uri = f"sqlite:///{tmp_path}/catalog.db"
    catalog = SqlCatalog("t", uri=uri, warehouse=f"file://{tmp_path}/wh")
    catalog.create_namespace("sales")
    data = pa.table({"id": pa.array([1, 2, 3], pa.int64()), "email": ["a@x.io", "b@x.io", None]})
    catalog.create_table("sales.orders", schema=data.schema).append(data)
    return {
        "catalog_name": "t",
        "catalog_type": "sql",
        "catalog_uri": uri,
        "warehouse": f"file://{tmp_path}/wh",
    }


@pytest.fixture
def catalog_loads(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every `load_table` the real SQL catalog serves: the catalog round trip #2105 counts."""
    from pyiceberg.catalog.sql import SqlCatalog

    real = SqlCatalog.load_table
    loads: list[str] = []

    def counting(self: Any, identifier: Any) -> Any:
        loads.append(str(identifier))
        return real(self, identifier)

    monkeypatch.setattr(SqlCatalog, "load_table", counting)
    return loads


def test_suggest_loads_an_iceberg_table_once_for_list_and_profile(
    db_session: Any, tmp_path: Any, catalog_loads: list[str]
) -> None:
    from backend.app.services import profile_service as svc

    conn = _conn(conn_type="iceberg", config=_real_iceberg_catalog(tmp_path), secret_ref=None)
    catalog_loads.clear()  # pyiceberg's own loads while writing the fixture

    suggestion = svc.suggest_policy_for_target(
        conn, session=db_session, table="orders", namespace="sales", secret_store=FakeSecretStore()
    )

    assert catalog_loads == ["sales.orders"]
    assert suggestion  # listed and profiled from the one loaded table


def test_outside_a_suggest_each_iceberg_call_loads_its_own_table(
    db_session: Any, tmp_path: Any, catalog_loads: list[str]
) -> None:
    # The memo is scoped: a later request must see a table's new snapshot, not a stale one.
    from backend.app.services import profile_service as svc

    conn = _conn(conn_type="iceberg", config=_real_iceberg_catalog(tmp_path), secret_ref=None)
    catalog_loads.clear()  # pyiceberg's own loads while writing the fixture
    for _ in range(2):
        svc.list_columns(
            conn,
            session=db_session,
            table="orders",
            namespace="sales",
            secret_store=FakeSecretStore(),
        )

    assert catalog_loads == ["sales.orders", "sales.orders"]
