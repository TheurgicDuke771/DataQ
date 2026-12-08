"""Tests for the shared SQL-identifier allowlist (#428) and the deduped
monitor-over-engine execution loop it enabled (now in `monitors.py`)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import StatementError

from backend.app.datasources import monitors as monitors_module
from backend.app.datasources import sql
from backend.app.datasources.base import MonitorSpec
from backend.app.datasources.monitors import run_monitors_over_engine
from backend.app.datasources.sql import (
    OBJECT_TYPES,
    is_sql_identifier,
    object_type,
    strip_statement_echo,
)
from backend.app.services import profile_service

# ───────────────────────── identifier allowlist ─────────────────────────


@pytest.mark.parametrize("name", ["orders", "_private", "COL$1", "a1_b2", "T"])
def test_valid_identifiers_pass(name: str) -> None:
    assert is_sql_identifier(name)


@pytest.mark.parametrize(
    "name",
    [
        "",
        "1abc",
        "a b",
        'a"b',
        "a;drop table t",
        "a.b",
        "col-name",
        "col\n",  # fullmatch: the `$`-anchor loophole (one trailing \n) is closed
        None,
        42,
        ["orders"],
    ],
)
def test_invalid_identifiers_and_non_strings_fail(name: object) -> None:
    assert not is_sql_identifier(name)


def test_monitors_ident_routes_through_shared_allowlist(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Pin the ROUTING, not just behavioral agreement (#428's whole point): with the shared predicate
    # forced to False, the consumer must reject a name it would otherwise accept.
    from backend.app.datasources.monitors import MonitorConfigError, _ident

    assert _ident("fine_col", what="column") == "fine_col"
    monkeypatch.setattr(monitors_module, "is_sql_identifier", lambda name: False)
    with pytest.raises(MonitorConfigError):
        _ident("fine_col", what="column")


def test_profiler_validate_identifier_routes_through_shared_allowlist(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from backend.app.services.profile_service import (
        ProfileIdentifierInvalidError,
        validate_identifier,
    )

    assert validate_identifier("fine_col") == "fine_col"
    monkeypatch.setattr(profile_service, "is_sql_identifier", lambda name: False)
    with pytest.raises(ProfileIdentifierInvalidError):
        validate_identifier("fine_col")


def test_uc_custom_sql_target_routes_through_shared_allowlist(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The third consumer (#1179): the UC custom-SQL path interpolates
    table/schema/catalog into GX's connection URL, so it validates them here.
    """
    from backend.app.datasources import unity_catalog as unity_catalog_module
    from backend.app.datasources.unity_catalog import UnityCatalogCheckRunner, UnityCatalogConfig

    runner = UnityCatalogCheckRunner(
        config=UnityCatalogConfig.model_validate(
            {"workspace_url": "https://adb-1.azuredatabricks.net", "warehouse_id": "w"}
        ),
        token="t",
        catalog="main",
    )
    assert runner._sql_target_problem(table="fine_table", schema="gold") is None
    monkeypatch.setattr(unity_catalog_module, "is_sql_identifier", lambda name: False)
    assert runner._sql_target_problem(table="fine_table", schema="gold") is not None


# ───────────────────────── folding_identifier (#476) ─────────────────────────


@pytest.mark.parametrize(
    ("name", "quoted"),
    [
        ("order_ts", False),  # lower-case → bare, so the warehouse folds it
        ("load_ts_2", False),
        ("copy", False),  # reserved in SQLAlchemy's dialect, NOT in Snowflake
        ("select", False),  # genuinely reserved: broken either way, but consistent
        ("Amount", True),  # mixed → quoted; the #476 fix
        ("ORDER_TS", True),  # upper → quoted (resolves identically after folding)
        ("A", True),
    ],
)
def test_folding_identifier_decides_on_case_alone(name: str, quoted: bool) -> None:
    """The quote decision must depend on CASE ONLY — never on the dialect's
    reserved-word set, which is not the set the warehouse reserves (SQLAlchemy
    reserves `copy`, Snowflake doesn't). Delegating to the compiler's default
    would silently unresolve a column stored COPY.
    """
    from backend.app.datasources.sql import folding_identifier

    assert folding_identifier(name).quote is quoted


def test_folding_identifier_preserves_the_name_itself() -> None:
    """It changes the quoting flag, never the spelling — a fold applied to the
    TEXT would resolve a different object.
    """
    from backend.app.datasources.sql import folding_identifier

    assert str(folding_identifier("Amount")) == "Amount"
    assert str(folding_identifier("order_ts")) == "order_ts"


def _dialect(name: str) -> Any:
    import importlib

    module, attr = {
        "postgresql": ("sqlalchemy.dialects.postgresql", "dialect"),
        "mysql": ("sqlalchemy.dialects.mysql", "dialect"),
        "mssql": ("sqlalchemy.dialects.mssql", "dialect"),
        "bigquery": ("sqlalchemy_bigquery", "BigQueryDialect"),
        "trino": ("trino.sqlalchemy.dialect", "TrinoDialect"),
        "redshift": ("sqlalchemy_redshift.dialect", "RedshiftDialect_psycopg2"),
        "athena": ("pyathena.sqlalchemy.rest", "AthenaRestDialect"),
        "databricks": ("databricks.sqlalchemy", "DatabricksDialect"),
        "snowflake": ("snowflake.sqlalchemy", "dialect"),
    }[name]
    return getattr(importlib.import_module(module), attr)()


_LOWER_CASE_FOLDING = ["postgresql", "mysql", "mssql", "bigquery", "trino", "redshift", "athena"]


@pytest.mark.parametrize("name", [*_LOWER_CASE_FOLDING, "databricks"])
def test_a_reserved_word_is_quoted_where_quoting_cannot_change_what_it_names(name: str) -> None:
    """#2830: `order` passes the allowlist; sent bare it is a syntax error."""
    from sqlalchemy import column, func, select

    dialect = _dialect(name)
    target = sql.core_table(table="order", schema="select", catalog=None, dialect=dialect)
    statement: Any = select(func.max(column(sql.folding_identifier("from", dialect)))).select_from(
        target
    )
    rendered = str(statement.compile(dialect=dialect))
    quote = dialect.identifier_preparer.initial_quote
    for word in ("order", "select", "from"):
        assert f"{quote}{word}" in rendered, rendered
    # An ordinary lower-case name stays bare, except on BigQuery, whose dialect quotes every name.
    assert sql.folding_identifier("order_ts", dialect).quote is (name == "bigquery")


def test_snowflake_keeps_a_lower_case_name_bare_even_when_sqlalchemy_reserves_it() -> None:
    """Quoting a lower-case name on Snowflake changes it (`"copy"` is not COPY), and
    SQLAlchemy's list reserves words Snowflake does not (#476)."""
    snowflake = _dialect("snowflake")
    assert sql.folding_identifier("copy", snowflake).quote is False
    assert sql.folding_identifier("order", snowflake).quote is False
    assert sql.quotes_reserved("order", None) is False


@pytest.mark.parametrize("name", [*_LOWER_CASE_FOLDING, "snowflake"])
def test_the_three_part_form_quotes_a_reserved_part_the_same_way(name: str) -> None:
    dialect = _dialect(name)
    rendered = sql.qualified_sql_name(
        table="order", schema="sales", catalog="main", dialect=dialect
    )
    if name == "snowflake":
        assert rendered == "main.sales.order"
    elif name == "bigquery":
        assert rendered == "`main`.`sales`.`order`"
    else:
        quoted = dialect.identifier_preparer.quote_identifier("order")
        assert rendered == f"main.sales.{quoted}"


def test_gx_gets_a_reserved_table_name_bracketed_so_it_is_quoted() -> None:
    """GX renders an unbracketed name with `quote=False`; a bracketed one it re-quotes in the
    dialect's own style."""
    from backend.app.datasources.generic_sql import gx_table_name

    mysql = _dialect("mysql")
    assert gx_table_name("order", mysql) == '"order"'
    assert gx_table_name("orders", mysql) == "orders"
    assert gx_table_name("Orders", mysql) == '"Orders"'
    assert gx_table_name("order") == "order"  # no dialect, no reserved-word decision


# ───────────────────────── run_monitors_over_engine ─────────────────────────


def _seeded_engine(tmp_path: Path) -> Engine:
    # A file-backed DB (not sqlite:// in-memory, whose SingletonThreadPool hands
    # every connect() the same DBAPI connection and would mask an extra open).
    eng = create_engine(f"sqlite:///{tmp_path}/monitors.sqlite")
    with eng.begin() as conn:
        conn.execute(text("CREATE TABLE orders (id INTEGER)"))
        conn.execute(text("INSERT INTO orders (id) VALUES (1), (2), (3)"))
    eng.dispose()  # drop the seeding connection so the test counts from zero
    return eng


def test_monitors_share_exactly_one_connection(tmp_path) -> None:  # type: ignore[no-untyped-def]
    # The helper's contract (and #427's cost story): ONE DBAPI connect per call, however many
    # monitors run.
    eng = _seeded_engine(tmp_path)
    connects: list[object] = []
    event.listen(eng, "connect", lambda dbapi_conn, rec: connects.append(dbapi_conn))
    try:
        outcomes = run_monitors_over_engine(
            eng,
            table="orders",
            schema=None,
            catalog=None,
            monitors=[
                MonitorSpec(kind="volume", config={"min_rows": 1, "max_rows": 10}),
                MonitorSpec(kind="volume", config={"min_rows": 5, "max_rows": 10}),
            ],
        )
    finally:
        eng.dispose()
    assert len(connects) == 1
    assert len(outcomes) == 2
    assert outcomes[0].success
    assert outcomes[0].metric_value == 0.0
    assert outcomes[0].observed_value == {"row_count": 3, "deviation_pct": 0.0}
    assert not outcomes[1].success  # 3 rows < floor 5 → volume deviation


def test_bad_monitor_errors_only_itself(tmp_path) -> None:  # type: ignore[no-untyped-def]
    # First monitor queries a nonexistent column (SQL error at fetch time); the
    # sibling volume monitor on the same connection must still produce a result.
    eng = _seeded_engine(tmp_path)
    try:
        outcomes = run_monitors_over_engine(
            eng,
            table="orders",
            schema=None,
            catalog=None,
            monitors=[
                MonitorSpec(kind="freshness", config={"column": "no_such_col"}),
                MonitorSpec(kind="volume", config={"min_rows": 1, "max_rows": 10}),
            ],
        )
    finally:
        eng.dispose()
    assert [o.errored for o in outcomes] == [True, False]
    assert outcomes[1].success


def test_connection_failure_propagates(tmp_path) -> None:  # type: ignore[no-untyped-def]
    # A datasource-establishment failure must fail the whole run (raise), never
    # degrade into per-monitor errors — the connect happens before the loop.
    eng = create_engine(f"sqlite:///{tmp_path}/no_such_dir/db.sqlite")
    with pytest.raises(Exception, match="unable to open database file"):
        run_monitors_over_engine(
            eng,
            table="orders",
            schema=None,
            catalog=None,
            monitors=[MonitorSpec(kind="volume", config={"min_rows": 0, "max_rows": 1})],
        )


# ───────────────────────── LazyEngine (#427) ─────────────────────────


def test_lazy_engine_builds_once_and_rebuilds_after_close() -> None:
    from backend.app.datasources.sql import LazyEngine

    built: list[object] = []

    class _FakeEngine:
        def __init__(self) -> None:
            self.disposed = 0

        def dispose(self) -> None:
            self.disposed += 1

    def factory() -> _FakeEngine:
        eng = _FakeEngine()
        built.append(eng)
        return eng

    lazy = LazyEngine(factory)
    first = lazy.get()
    assert lazy.get() is first  # one build, shared
    assert len(built) == 1

    lazy.close()
    lazy.close()  # idempotent — dispose exactly once
    assert first.disposed == 1

    second = lazy.get()  # a closed holder lazily rebuilds
    assert second is not first
    assert len(built) == 2
    lazy.close()


def test_lazy_engine_close_before_use_never_builds() -> None:
    from backend.app.datasources.sql import LazyEngine

    built: list[object] = []

    def factory() -> object:
        built.append(object())
        return built[-1]

    lazy = LazyEngine(factory)
    lazy.close()
    assert built == []


# ───────────────── statement-echo strip (#1203) ─────────────────


def _statement_error(*, message: str, statement: str, params: dict[str, object]) -> StatementError:
    """A real SQLAlchemy `StatementError`, so the tests read its ACTUAL rendering."""
    return StatementError(message, statement, params, Exception("orig"))


def test_strip_statement_echo_removes_the_statement_and_its_bound_parameters() -> None:
    exc = _statement_error(
        message=(
            "(snowflake.connector.errors.ProgrammingError) 100038 (22018): "
            "Numeric value 'ORD-9' is not recognized"
        ),
        statement="SELECT * FROM RETAIL.ORDERS WHERE CUSTOMER_REF = %(ref)s",
        params={"ref": "alice@example.com"},
    )
    rendered = str(exc)
    # Guard the premise: SQLAlchemy really does echo both, so a green assertion
    # below cannot be an artefact of nothing having been there.
    assert "[SQL:" in rendered and "[parameters:" in rendered
    assert "alice@example.com" in rendered

    stripped = strip_statement_echo(rendered)

    assert stripped is not None
    assert "[SQL:" not in stripped
    assert "[parameters:" not in stripped
    assert "alice@example.com" not in stripped
    assert "RETAIL.ORDERS" not in stripped
    # …and the driver's own diagnostic, the reason we don't blanket-classify, stays.
    assert stripped == (
        "(snowflake.connector.errors.ProgrammingError) 100038 (22018): "
        "Numeric value 'ORD-9' is not recognized"
    )


def test_strip_statement_echo_keeps_a_multi_line_driver_message() -> None:
    # `_message()` is joined into the same string as the echo, so the cut must be at the marker, not
    # "the first line" — a driver that wraps its message would otherwise lose half its diagnostic.
    exc = _statement_error(
        message="(databricks.sql.exc.ServerOperationError) [CAST_INVALID_INPUT]\ncannot cast 'x'",
        statement="SELECT 1",
        params={"p": "secret-cell"},
    )
    stripped = strip_statement_echo(str(exc))
    assert (
        stripped
        == "(databricks.sql.exc.ServerOperationError) [CAST_INVALID_INPUT]\ncannot cast 'x'"
    )
    assert "secret-cell" not in stripped


def test_strip_statement_echo_is_idempotent_and_passes_other_messages_through() -> None:
    exc = _statement_error(message="(x.Error) boom", statement="SELECT 1", params={"p": "cell"})
    once = strip_statement_echo(str(exc))
    assert strip_statement_echo(once) == once
    # A non-SQL runner's message, a DataQ-authored one, and the empty cases are
    # untouched — the strip must never edit a message it does not recognise.
    assert strip_statement_echo("unknown freshness column 'nope'") == (
        "unknown freshness column 'nope'"
    )
    assert strip_statement_echo("[SQL: not a marker without the newline]") == (
        "[SQL: not a marker without the newline]"
    )
    assert strip_statement_echo(None) is None
    assert strip_statement_echo("") == ""


# ── qualified_sql_name (#595) ──────────────────────────────────────────────── The one shape
# `core_table` cannot express: a dialect-specific clause that attaches to the FROM item itself
# (Databricks' `TABLESAMPLE (x PERCENT)`), which has to be interpolated into a `text()` statement.


def _databricks_dialect() -> Any:
    from sqlalchemy import create_engine

    return create_engine("databricks://token:t@host?http_path=/x").dialect


def _snowflake_dialect() -> Any:
    from sqlalchemy import create_engine

    return create_engine("snowflake://u:p@acct/db/sch?warehouse=w&role=r").dialect


def test_a_lower_case_namespace_stays_bare_so_the_warehouse_folds_it() -> None:
    """`folding_identifier`'s rule: an all-lower-case name is emitted unquoted so
    it folds exactly as it did before #476. Quoting everything would break every
    object created unquoted.
    """
    assert (
        sql.qualified_sql_name(
            table="orders",
            schema="sales",
            catalog="main",
            dialect=_databricks_dialect(),
        )
        == "main.sales.orders"
    )


def test_a_mixed_case_part_is_quoted_with_the_DIALECTS_quote_character() -> None:
    """Databricks reads `"..."` as a STRING LITERAL, so a hardcoded double quote
    would silently select a constant instead of a column. The quote character has
    to come from the dialect — the exact reason #476 rejected hand-rolled quoting.
    """
    assert (
        sql.qualified_sql_name(
            table="Orders",
            schema="Sales",
            catalog="main",
            dialect=_databricks_dialect(),
        )
        == "main.`Sales`.`Orders`"
    )


def test_the_same_name_quotes_differently_on_snowflake() -> None:
    """The property that makes this shared rather than per-datasource: one helper,
    two quote characters, decided by the connection.
    """
    assert (
        sql.qualified_sql_name(
            table="Orders", schema="Sales", catalog=None, dialect=_snowflake_dialect()
        )
        == '"Sales"."Orders"'
    )


def test_a_bare_table_needs_neither_schema_nor_catalog() -> None:
    assert (
        sql.qualified_sql_name(
            table="orders", schema=None, catalog=None, dialect=_databricks_dialect()
        )
        == "orders"
    )


def test_a_catalog_without_a_schema_is_refused() -> None:
    """A 2-part `catalog.table` is resolved by Unity Catalog as `schema.table` — a
    WRONG OBJECT, not an error. Same guard `core_table` keeps, for the same reason.
    """
    with pytest.raises(ValueError, match="catalog but no schema"):
        sql.qualified_sql_name(
            table="orders", schema=None, catalog="main", dialect=_databricks_dialect()
        )


@pytest.mark.parametrize(
    ("table", "schema", "catalog"),
    [
        ("orders; DROP TABLE x", "sales", "main"),
        ("orders", "sa les", "main"),
        ("orders", "sales", "ma`in"),
        ("orders`", "sales", "main"),
        ("", "sales", "main"),
    ],
)
def test_every_part_is_allowlist_checked_before_interpolation(
    table: str, schema: str, catalog: str
) -> None:
    """This string goes straight into SQL, so the injection guarantee has to
    survive a caller that forgot to validate first — the same reasoning
    `core_table` records for its own check.
    """
    with pytest.raises(ValueError, match="invalid"):
        sql.qualified_sql_name(
            table=table, schema=schema, catalog=catalog, dialect=_databricks_dialect()
        )


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        # information_schema (Postgres CASE, MySQL, Trino, SQL Server, Snowflake)
        ("BASE TABLE", "table"),
        ("SYSTEM VERSIONED", "table"),
        ("VIEW", "view"),
        ("MATERIALIZED VIEW", "materialized_view"),
        # Unity Catalog, live-verified
        ("MANAGED", "table"),
        ("EXTERNAL", "table"),
        ("MATERIALIZED_VIEW", "materialized_view"),
        ("STREAMING_TABLE", "streaming_table"),
        ("view", "view"),
        # Unlisted view kinds are never passed off as tables.
        ("SEMANTIC VIEW", "view"),
        ("METRIC_VIEW", "view"),
        ("EVENT TABLE", "table"),
        (None, "table"),
    ],
)
def test_object_type_normalizes_every_engines_label(raw: object, expected: str) -> None:
    assert object_type(raw) == expected
    assert object_type(raw) in OBJECT_TYPES
