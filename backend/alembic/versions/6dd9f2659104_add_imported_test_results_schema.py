"""imported external test results (ADR 0057, #2979): vocabularies, `external_ref`, import markers

- `imported` joins the suite origin, check origin and check kind vocabularies (the kind on
  `monitor_baselines` too), and `external` joins the check engines. The CHECK constraints are
  replaced by widened ones.
- `checks.external_ref` (JSONB) identifies an imported check's test, with a partial unique index
  on `(suite_id, external_ref->>'unique_id')`; `uq_suites_imported_per_asset` keeps one imported
  suite per asset.
- `pipeline_runs.test_results_pending_since` marks a finished run whose test artifacts have not
  arrived yet, with a partial index for the retry sweep; `pipeline_runs.test_results_import`
  records what the import did.
- The trigger-dedup index `uq_runs_suite_triggered_by` is widened to admit `import:%` runs.

Additive: every new column is nullable, and a widened CHECK admits every existing row. The
constraints go in NOT VALID and are validated after the transaction, and every index is built
CONCURRENTLY, so no step holds an exclusive lock for a table scan. Code before this change
never writes the new values, and its narrower ON CONFLICT predicate still implies the widened
dedup index, so it keeps working against the new schema.

Rollback: `alembic downgrade -1` restores the narrower index and constraints and drops the
columns. It refuses, before any change, while an imported suite or check exists; delete those
first, and roll the code back before the schema.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "6dd9f2659104"
down_revision: str | None = "82095b409568"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_KINDS = (
    "expectation",
    "freshness",
    "volume",
    "schema_drift",
    "anomaly",
    "comparison",
    "aggregate",
    "pii_drift",
)
_ENGINES = ("gx", "dmf", "dqx", "dataplex")
_SUITE_ORIGINS = ("user", "auto")
_CHECK_ORIGINS = ("user", "auto", "suggestion", "contract")


def _in(column: str, values: Sequence[str]) -> str:
    return f"{column} IN (" + ", ".join(f"'{v}'" for v in values) + ")"


#: (table, name, predicate before, predicate after)
_CONSTRAINTS = (
    (
        "suites",
        "ck_suites_suite_origin_valid",
        _in("origin", _SUITE_ORIGINS),
        _in("origin", (*_SUITE_ORIGINS, "imported")),
    ),
    (
        "checks",
        "ck_checks_check_origin_valid",
        _in("origin", _CHECK_ORIGINS),
        _in("origin", (*_CHECK_ORIGINS, "imported")),
    ),
    ("checks", "ck_checks_kind_valid", _in("kind", _KINDS), _in("kind", (*_KINDS, "imported"))),
    (
        "monitor_baselines",
        "ck_monitor_baselines_kind_valid",
        _in("kind", _KINDS),
        _in("kind", (*_KINDS, "imported")),
    ),
    (
        "checks",
        "ck_checks_engine_valid",
        _in("engine", _ENGINES),
        _in("engine", (*_ENGINES, "external")),
    ),
)

_COLUMNS = (
    ("checks", "external_ref JSONB"),
    ("pipeline_runs", "test_results_pending_since TIMESTAMP WITH TIME ZONE"),
    ("pipeline_runs", "test_results_import JSONB"),
)

#: (name, table, definition after the table name)
_INDEXES = (
    (
        "uq_checks_imported_external_ref",
        "checks",
        "(suite_id, (external_ref ->> 'unique_id')) WHERE external_ref IS NOT NULL",
    ),
    ("uq_suites_imported_per_asset", "suites", "(asset_id) WHERE origin = 'imported'"),
    (
        "ix_pipeline_runs_test_results_pending",
        "pipeline_runs",
        "(test_results_pending_since) WHERE test_results_pending_since IS NOT NULL",
    ),
)

_DEDUP_BEFORE = (
    "triggered_by LIKE 'adf:%' OR triggered_by LIKE 'airflow:%' OR triggered_by LIKE 'dbt:%' "
    "OR triggered_by LIKE 'suite:%'"
)
_DEDUP_AFTER = _DEDUP_BEFORE + " OR triggered_by LIKE 'import:%'"


def _drop_invalid(name: str) -> str:
    # A failed CONCURRENTLY build leaves an INVALID index that IF NOT EXISTS would then skip.
    invalid = f"SELECT 1 FROM pg_index WHERE indexrelid = to_regclass('{name}') AND NOT indisvalid"  # noqa: S608  # nosec B608
    return f"DO $$ BEGIN IF EXISTS ({invalid}) THEN EXECUTE 'DROP INDEX {name}'; END IF; END $$"


def _create_sql() -> list[str]:
    statements = []
    for name, table, definition in _INDEXES:
        unique = "UNIQUE " if name.startswith("uq_") else ""
        statements.append(_drop_invalid(name))
        statements.append(
            f"CREATE {unique}INDEX CONCURRENTLY IF NOT EXISTS {name} ON {table} {definition}"
        )
    return statements


def _drop_sql() -> list[str]:
    return [f"DROP INDEX CONCURRENTLY IF EXISTS {name}" for name, _, _ in reversed(_INDEXES)]


def _dedup_sql(predicate: str) -> tuple[list[str], str]:
    """The concurrent statements that rebuild the dedup index under a scratch name and drop the
    old one, then the rename that runs inside the transaction. Each step survives a retry."""
    return (
        [
            _drop_invalid("uq_runs_suite_triggered_by_next"),
            "CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS uq_runs_suite_triggered_by_next "
            f"ON runs (suite_id, triggered_by) WHERE {predicate}",
            "DROP INDEX CONCURRENTLY IF EXISTS uq_runs_suite_triggered_by",
        ],
        "ALTER INDEX uq_runs_suite_triggered_by_next RENAME TO uq_runs_suite_triggered_by",
    )


def _replace_constraints(after: bool) -> None:
    # Every interpolated value is a constant above. NOT VALID: the swap is metadata-only, and
    # the row scan happens in VALIDATE outside this transaction.
    for table, name, before_sql, after_sql in _CONSTRAINTS:
        predicate = after_sql if after else before_sql
        op.execute(f"ALTER TABLE {table} DROP CONSTRAINT IF EXISTS {name}")
        op.execute(f"ALTER TABLE {table} ADD CONSTRAINT {name} CHECK ({predicate}) NOT VALID")


def upgrade() -> None:
    for table, column in _COLUMNS:
        op.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column}")
    _replace_constraints(after=True)
    concurrent, rename = _dedup_sql(_DEDUP_AFTER)
    # autocommit_block: VALIDATE scans without blocking reads or writes once the constraint's
    # transaction has committed, and Postgres refuses CREATE INDEX CONCURRENTLY inside one.
    with op.get_context().autocommit_block():
        for table, name, _, _ in _CONSTRAINTS:
            op.execute(f"ALTER TABLE {table} VALIDATE CONSTRAINT {name}")
        for sql in _create_sql():
            op.execute(sql)
        for sql in concurrent:
            op.execute(sql)
    op.execute(rename)


_IMPORTED_ROWS = (
    "SELECT 1 FROM suites WHERE origin = 'imported' UNION ALL "
    "SELECT 1 FROM checks WHERE origin = 'imported' OR kind = 'imported' OR engine = 'external' "
    "UNION ALL SELECT 1 FROM monitor_baselines WHERE kind = 'imported'"
)


def downgrade() -> None:
    # Refuse before any DDL: the autocommit blocks below commit as they go, so a late failure
    # would leave a half-downgraded schema. Roll the code back before the schema.
    op.execute(
        f"DO $$ BEGIN IF EXISTS ({_IMPORTED_ROWS}) THEN RAISE EXCEPTION "
        "'imported suites or checks exist; delete them before downgrading'; END IF; END $$"
    )
    concurrent, rename = _dedup_sql(_DEDUP_BEFORE)
    with op.get_context().autocommit_block():
        for sql in [*_drop_sql(), *concurrent]:
            op.execute(sql)
    op.execute(rename)
    _replace_constraints(after=False)
    with op.get_context().autocommit_block():
        for table, name, _, _ in _CONSTRAINTS:
            op.execute(f"ALTER TABLE {table} VALIDATE CONSTRAINT {name}")
    for table, column in reversed(_COLUMNS):
        op.execute(f"ALTER TABLE {table} DROP COLUMN IF EXISTS {column.split()[0]}")
