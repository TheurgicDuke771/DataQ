"""The model and the migrations must describe the same schema (#990)."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import CheckConstraint, create_engine, text
from sqlalchemy.engine import make_url

from backend.app.db import models
from backend.app.db.base import Base
from backend.tests.conftest import TEST_DATABASE_URL
from backend.tests.support.scratch_db import per_worker_name

# A database of its own, not a schema inside the test DB: migrations address
# unqualified names and `create_all` already owns the test database's `public`.
_SCRATCH_DB = per_worker_name("dataq_migration_parity")

_REPO_ROOT = Path(__file__).resolve().parents[3]


pytestmark = pytest.mark.skipif(
    not TEST_DATABASE_URL, reason="no TEST_DATABASE_URL — see conftest's resolution order"
)


def _admin_engine() -> Any:
    """A connection to `postgres` on the same server, for CREATE/DROP DATABASE."""
    return create_engine(
        make_url(str(TEST_DATABASE_URL)).set(database="postgres"), isolation_level="AUTOCOMMIT"
    )


@pytest.fixture(scope="session")
def migrated_url() -> Iterator[str]:
    """A scratch database built by `alembic upgrade head`, dropped afterwards."""
    admin = _admin_engine()
    try:
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{_SCRATCH_DB}" WITH (FORCE)'))
            conn.execute(text(f'CREATE DATABASE "{_SCRATCH_DB}"'))
    except Exception as exc:  # pragma: no cover — depends on the server's grants
        admin.dispose()
        pytest.skip(f"cannot create a scratch database for the parity check: {type(exc).__name__}")
    admin.dispose()

    target = make_url(str(TEST_DATABASE_URL)).set(database=_SCRATCH_DB)
    url = target.render_as_string(hide_password=False)
    # A subprocess, not an in-process alembic call: `alembic/env.py` reads the URL from
    # `get_settings()`, which is cached per process.
    proc = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=_REPO_ROOT / "backend",
        env={**os.environ, "DATABASE_URL": url},
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        pytest.fail(
            "`alembic upgrade head` failed on a fresh database — the migration chain "
            f"is broken:\n{proc.stdout[-4000:]}\n{proc.stderr[-4000:]}"
        )

    try:
        yield url
    finally:
        admin = _admin_engine()
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{_SCRATCH_DB}" WITH (FORCE)'))
        admin.dispose()


def test_the_migrations_build_the_schema_the_model_describes(migrated_url: str) -> None:
    """`alembic upgrade head` and `Base.metadata` must agree."""
    from alembic.autogenerate import compare_metadata
    from alembic.migration import MigrationContext

    engine = create_engine(migrated_url)
    try:
        with engine.connect() as conn:
            context = MigrationContext.configure(conn, opts={"compare_type": True})
            diffs = compare_metadata(context, Base.metadata)
    finally:
        engine.dispose()

    # `alembic_version` is alembic's own bookkeeping and is deliberately absent
    # from the model — it is the one expected difference, not drift.
    drift = [d for d in diffs if "alembic_version" not in repr(d)]
    # An EXPRESSION index (#1814) is one `compare_metadata` cannot compare: the model's
    # `text(...)` and the reflected definition are both opaque to it, so it always emits an
    # add/remove pair for the same name. Pair those up and compare the expressions ourselves.
    drift, textual = _split_textual_index_pairs(drift)
    for name, model_index in textual.items():
        _assert_expression_index_matches(model_index, _live_index_definition(migrated_url, name))

    assert not drift, "model and migrations disagree:\n" + "\n".join(repr(d) for d in drift)


def _split_textual_index_pairs(diffs: list[Any]) -> tuple[list[Any], dict[str, Any]]:
    """Pull out add_index/remove_index pairs on one name whose model side is a textual
    expression; everything else stays as drift."""
    by_name: dict[str, dict[str, Any]] = {}
    for d in diffs:
        if isinstance(d, tuple) and d[0] in ("add_index", "remove_index"):
            by_name.setdefault(str(d[1].name), {})[d[0]] = d[1]
    textual = {
        name: pair["add_index"]
        for name, pair in by_name.items()
        if set(pair) == {"add_index", "remove_index"}
        and any(type(e).__name__ == "_textual_index_element" for e in pair["add_index"].expressions)
    }
    rest = [
        d
        for d in diffs
        if not (
            isinstance(d, tuple) and d[0] in ("add_index", "remove_index") and d[1].name in textual
        )
    ]
    return rest, textual


def _live_index_definition(url: str, name: str) -> str:
    engine = create_engine(url)
    try:
        with engine.connect() as conn:
            definition = conn.execute(
                text("SELECT indexdef FROM pg_indexes WHERE indexname = :n"), {"n": name}
            ).scalar_one()
    finally:
        engine.dispose()
    return str(definition)


def _assert_expression_index_matches(model_index: Any, live_definition: str) -> None:
    """Postgres re-parenthesises and adds `::text` casts on read-back; compare the token
    stream that survives that rewrite."""

    def _tokens(sql: str) -> list[str]:
        return re.findall(r"[A-Za-z_][A-Za-z_0-9]*|'[^']*'|\|\|", sql.replace("::text", ""))

    model_expr = " ".join(_tokens(str(model_index.expressions[0])))
    live_expr = " ".join(_tokens(live_definition.partition(" USING btree ")[2] or live_definition))
    assert model_expr and model_expr in live_expr, (
        f"{model_index.name}: model expression `{model_expr}` is not what the migration built: "
        f"`{live_definition}`"
    )


# ── the drift `compare_metadata` cannot see ────────────────────────────────── Alembic's
# autogenerate comparison is thorough about columns, types and foreign keys.

_LITERAL = re.compile(r"'([^']*)'")


def _literals(sql: str) -> set[str]:
    return set(_LITERAL.findall(sql))


# `<column> IS [NOT] NULL` carries no string literal, so `_literals()` can't see a polarity flip
# (#1326). Postgres reformats predicates on read-back — `col IS NULL` -> `(col IS NULL)` — so
# tolerate surrounding parens; a `::type` cast is defensive (no live predicate hits it today), and
# a multi-word type name (e.g. `character varying`) must not swallow the column's own name. `NOT
# (col IS NULL)` is a human-authored inversion the reformatted side never produces, so an outer NOT
# is also unwrapped rather than silently flipping the polarity read off it.
_NULL_CLAUSE = re.compile(
    r"(?:\bNOT\b\s+)?\(*\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*\)*"
    r"(?:::\"?[a-zA-Z_][a-zA-Z_ ]*?\"?)?\s*\)*\s+IS\s+(NOT\s+)?NULL",
    re.IGNORECASE,
)


def _null_polarities(sql: str) -> set[tuple[str, bool]]:
    """`{(column, is_not_null)}` for every `IS [NOT] NULL` clause in `sql`.

    No quote-awareness: a string literal containing the text "x IS NULL" would false-positive,
    same accepted limitation as `_literals()` itself — no current predicate has one.
    """
    out: set[tuple[str, bool]] = set()
    for match in _NULL_CLAUSE.finditer(sql):
        not_wrapped = bool(re.match(r"\s*NOT\b", match.group(0), re.IGNORECASE))
        out.add((match.group(1).lower(), bool(match.group(2)) != not_wrapped))
    return out


# The other polarity flips no literal moves with (#1605): `IN` <-> `NOT IN`, `LIKE` <-> `NOT LIKE`,
# `IS [NOT] DISTINCT FROM`, `SIMILAR TO`. Postgres rewrites each on read-back: `NOT IN (...)` ->
# `<> ALL (...)`, a one-value `NOT IN` -> `<>`, `NOT LIKE` -> `!~~`, `NOT (s IN (...))` ->
# `NOT ((s)::text = ANY (...))`, `a IS NOT DISTINCT FROM b` -> `NOT (a IS DISTINCT FROM b)`,
# `NOT SIMILAR TO` -> `!~ similar_to_escape(...)`. The positive forms don't line up across the two
# sides (a one-value `IN` comes back as `=`), so the negations are compared, as (column, family)
# pairs so a negation that moves from one column to another is seen too. Not covered: `NOT
# BETWEEN`, which comes back as two comparisons; no predicate uses it.
_COLUMN = r"\(?\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*\)?(?:::[a-zA-Z_ ]+?(?:\[\])?)?\s*"
_NEGATED_OPERATOR = re.compile(
    _COLUMN + r"(?P<op>NOT\s+IN\s*\(|<>|!=|NOT\s+I?LIKE\b|!~~\*?|IS\s+NOT\s+DISTINCT\s+FROM\b"
    r"|NOT\s+SIMILAR\s+TO\b|!~\s+similar_to_escape)",
    re.IGNORECASE,
)
_NOT_WRAPPED = re.compile(
    r"\bNOT\s*\(\s*"
    + _COLUMN
    + r"(?P<op>=\s*ANY\b|IN\s*\(|=|~~\*?|I?LIKE\b|IS\s+DISTINCT\s+FROM\b|SIMILAR\s+TO\b"
    r"|~\s+similar_to_escape)",
    re.IGNORECASE,
)


def _family(op: str) -> str:
    op = " ".join(op.upper().split())
    if "DISTINCT" in op:
        return "IS NOT DISTINCT FROM"
    if "SIMILAR" in op or op.startswith(("!~ ", "~ ")):
        return "NOT SIMILAR TO"
    if "LIKE" in op or "~~" in op:
        return "NOT LIKE"
    return "NOT IN / <>"


def _negations(sql: str) -> dict[tuple[str, str], int]:
    """How many negated operators `sql` applies, per (column, family)."""
    counts: dict[tuple[str, str], int] = {}
    for pattern in (_NEGATED_OPERATOR, _NOT_WRAPPED):
        for match in pattern.finditer(sql):
            key = (match.group(1).lower(), _family(match.group("op")))
            counts[key] = counts.get(key, 0) + 1
    return counts


def _model_predicates() -> dict[str, str]:
    """`{object name: SQL text}` for every named CHECK and partial index in the model."""
    # `models` is imported for its side effect — defining the classes is what puts their tables on
    # `Base.metadata`.
    assert (
        models.Connection.__tablename__ in Base.metadata.tables
    ), "no model tables are registered — the comparison would have nothing to do"
    out: dict[str, str] = {}
    for table in Base.metadata.tables.values():
        for constraint in table.constraints:
            if isinstance(constraint, CheckConstraint) and constraint.name:
                out[str(constraint.name)] = str(constraint.sqltext)
        for index in table.indexes:
            # `dialect_kwargs` is the flat accessor — `dialect_options` is a
            # special mapping that does not type as a plain dict.
            where = index.dialect_kwargs.get("postgresql_where")
            if where is not None and index.name:
                out[str(index.name)] = str(where)
    return out


def _live_predicates(conn: Any) -> dict[str, str]:
    """`{object name: SQL text}` for the same objects, as the database has them."""
    live: dict[str, str] = {}
    for name, definition in conn.execute(
        text(
            "SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint "
            "WHERE contype = 'c' AND connamespace = 'public'::regnamespace"
        )
    ):
        live[name] = definition
    for name, definition in conn.execute(
        text("SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = 'public'")
    ):
        _, sep, predicate = definition.partition(" WHERE ")
        if sep:
            live[name] = predicate
    return live


def test_vocabularies_in_predicates_match_between_model_and_database(migrated_url: str) -> None:
    """Every literal, every IS [NOT] NULL clause and every negated operator a CHECK or
    partial-index predicate carries must match on both sides — literal-set alone is blind to a
    bare polarity flip (#1326, #1605).
    """
    engine = create_engine(migrated_url)
    try:
        with engine.connect() as conn:
            live = _live_predicates(conn)
    finally:
        engine.dispose()

    drift: list[str] = []
    for name, model_sql in _model_predicates().items():
        if name not in live:
            drift.append(f"{name}: declared in the model, absent from the migrated database")
            continue
        expected, actual = _literals(model_sql), _literals(live[name])
        if expected != actual:
            drift.append(
                f"{name}: model has {sorted(expected)}, database has {sorted(actual)}"
                f" (missing from the database: {sorted(expected - actual)};"
                f" extra: {sorted(actual - expected)})"
            )
        expected_negations, actual_negations = _negations(model_sql), _negations(live[name])
        if expected_negations != actual_negations:
            drift.append(
                f"{name}: model has negations {expected_negations}, database has {actual_negations}"
            )
        expected_nulls, actual_nulls = _null_polarities(model_sql), _null_polarities(live[name])
        if expected_nulls != actual_nulls:
            drift.append(
                f"{name}: model has IS [NOT] NULL clauses {sorted(expected_nulls)}, database has "
                f"{sorted(actual_nulls)}"
            )

    assert not drift, "predicate drift between the model and the migrations:\n" + "\n".join(drift)


def test_null_polarities_normalizes_model_and_database_predicate_forms() -> None:
    """Postgres reformats `col IS NULL` as `(col IS NULL)` — verified against a live
    `ix_results_unpurged_created` (#1326); the extractor must treat both forms as identical.
    """
    model_sql = (
        "sample_failures_purged_at IS NULL AND sample_failures IS NOT NULL "
        "AND jsonb_typeof(sample_failures) <> 'null'"
    )
    live_sql = (
        "(sample_failures_purged_at IS NULL) AND (sample_failures IS NOT NULL) "
        "AND (jsonb_typeof(sample_failures) <> 'null'::text)"
    )
    expected = {("sample_failures_purged_at", False), ("sample_failures", True)}
    assert _null_polarities(model_sql) == _null_polarities(live_sql) == expected


def test_null_polarities_catches_a_polarity_flip() -> None:
    """A bare `IS NULL` -> `IS NOT NULL` inversion on one side must break equality (#1326) — the
    exact regression `_literals()` cannot see, since neither side gains a string literal.
    """
    model_sql = "sample_failures_purged_at IS NULL"
    flipped_live_sql = "(sample_failures_purged_at IS NOT NULL)"
    assert _null_polarities(model_sql) == {("sample_failures_purged_at", False)}
    assert _null_polarities(flipped_live_sql) == {("sample_failures_purged_at", True)}
    assert _null_polarities(model_sql) != _null_polarities(flipped_live_sql)


def test_null_polarities_tolerates_a_multi_word_cast() -> None:
    """A single-word-only cast pattern re-anchors on the cast's trailing word, losing the real
    column and inventing a fake one from part of the type name — verified failing on the
    pre-fix regex: `(col)::character varying IS NULL` extracted `{('varying', False)}`.
    """
    assert _null_polarities("(col)::character varying IS NULL") == {("col", False)}


def test_null_polarities_unwraps_an_outer_not() -> None:
    """A human-authored `NOT (col IS NULL)` means `col IS NOT NULL` — read literally off the
    inner clause alone it is the opposite polarity, silently. Postgres itself never emits this
    form (it canonicalizes to `IS NOT NULL` directly), so only a hand-written model predicate can
    hit it, but the extractor must not misread one that does.
    """
    assert _null_polarities("NOT (col IS NULL)") == {("col", True)}
    assert _null_polarities("NOT (col IS NOT NULL)") == {("col", False)}


_FORMS = [
    "s NOT IN ('a', 'b')",
    "NOT (s IN ('a', 'b'))",
    "s NOT IN ('a')",
    "n != ''",
    "s NOT LIKE 'x%'",
    "s NOT ILIKE 'x%'",
    "NOT (s LIKE 'x%')",
    "a IS NOT DISTINCT FROM b",
    "s NOT SIMILAR TO 'x%'",
]
_FLIPS = [
    ("s IN ('a', 'b')", "s NOT IN ('a', 'b')"),
    ("s IN ('a')", "s NOT IN ('a')"),
    ("s LIKE 'x%'", "s NOT LIKE 'x%'"),
    ("a IS DISTINCT FROM b", "a IS NOT DISTINCT FROM b"),
    ("s SIMILAR TO 'x%'", "s NOT SIMILAR TO 'x%'"),
    # The negation moves from one column to another; both sides carry one.
    ("n <> 'a' AND s IN ('b', 'c')", "n = 'a' AND s NOT IN ('b', 'c')"),
]


def _as_postgres_returns_it(db_session: Any, predicate: str) -> str:
    """The predicate as Postgres stores and returns it: a real CHECK on a scratch table."""
    connection = db_session.connection()
    connection.execute(
        text("CREATE TEMP TABLE IF NOT EXISTS neg_t (s varchar(20), a int, b int, n text)")
    )
    connection.execute(text("ALTER TABLE neg_t DROP CONSTRAINT IF EXISTS neg_c"))
    connection.execute(text(f"ALTER TABLE neg_t ADD CONSTRAINT neg_c CHECK ({predicate})"))
    return str(
        connection.execute(
            text("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = 'neg_c'")
        ).scalar_one()
    )


@pytest.mark.parametrize("model_sql", _FORMS)
def test_negations_read_the_same_from_the_model_and_the_database(
    db_session: Any, model_sql: str
) -> None:
    live = _as_postgres_returns_it(db_session, model_sql)
    assert _negations(model_sql) == _negations(live) != {}, live


@pytest.mark.parametrize(("model_sql", "migrated_sql"), _FLIPS)
def test_a_negation_flip_breaks_equality(
    db_session: Any, model_sql: str, migrated_sql: str
) -> None:
    """Each pair keeps every literal, so `_literals()` alone passes it."""
    live = _as_postgres_returns_it(db_session, migrated_sql)
    assert _literals(model_sql) == _literals(live), live
    assert _negations(model_sql) != _negations(live), live
