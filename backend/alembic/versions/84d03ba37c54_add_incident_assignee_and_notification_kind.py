"""incident assignee and owner-routing feed columns (ADR 0056, #2978)

`incidents` gains `assignee_user_id`, `assigned_at` and `assigned_by`, with a partial index on
assigned incidents for the "assigned to" filter. `notifications` gains `kind` (`run`
for every existing row), `asset_id` (the upstream asset of a downstream-owner entry),
`occurrences` and `last_occurred_at` (the 6-hour fold), with an index for the fold's lookup.

Additive: every new column is nullable or has a constant server default, so PostgreSQL adds it
without a table rewrite and code before this change reads and writes both tables as before. The
foreign keys and the `kind` check are added NOT VALID and validated after the transaction, and
the indexes are built CONCURRENTLY, so no step holds an exclusive lock for a table scan.

Rollback: `alembic downgrade -1` drops the indexes and columns. Assignments and owner-routing
feed entries are lost; run alerts in the feed are untouched.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "84d03ba37c54"
down_revision: str | None = "82013ebfcd89"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_KINDS = ("run", "incident_owner", "incident_downstream", "incident_assigned")

_COLUMNS = (
    ("incidents", "assignee_user_id UUID"),
    ("incidents", "assigned_at TIMESTAMP WITH TIME ZONE"),
    ("incidents", "assigned_by UUID"),
    ("notifications", "kind VARCHAR(24) NOT NULL DEFAULT 'run'"),
    ("notifications", "asset_id UUID"),
    ("notifications", "occurrences INTEGER NOT NULL DEFAULT 1"),
    ("notifications", "last_occurred_at TIMESTAMP WITH TIME ZONE"),
)

#: (table, name, definition)
_CONSTRAINTS = (
    (
        "incidents",
        "fk_incidents_assignee_user_id_users",
        "FOREIGN KEY (assignee_user_id) REFERENCES users (id) ON DELETE SET NULL",
    ),
    (
        "incidents",
        "fk_incidents_assigned_by_users",
        "FOREIGN KEY (assigned_by) REFERENCES users (id) ON DELETE SET NULL",
    ),
    (
        "notifications",
        "fk_notifications_asset_id_assets",
        "FOREIGN KEY (asset_id) REFERENCES assets (id) ON DELETE CASCADE",
    ),
    (
        "notifications",
        "ck_notifications_notification_kind_valid",
        "CHECK (kind IN (" + ", ".join(f"'{k}'" for k in _KINDS) + "))",
    ),
)

#: (name, table, definition after the table name)
_INDEXES = (
    (
        "ix_incidents_active_assignee",
        "incidents",
        "(assignee_user_id, last_seen_at DESC, id DESC) WHERE assignee_user_id IS NOT NULL",
    ),
    ("ix_incidents_assigned_by", "incidents", "(assigned_by)"),
    (
        "ix_notifications_owner_fold",
        "notifications",
        "(user_id, kind, asset_id, last_occurred_at DESC)",
    ),
    ("ix_notifications_asset_id", "notifications", "(asset_id)"),
)


def _create_sql() -> list[str]:
    statements = []
    for name, table, definition in _INDEXES:
        # A failed CONCURRENTLY build leaves an INVALID index that IF NOT EXISTS would then skip.
        regclass = f"to_regclass('{name}')"
        invalid = f"SELECT 1 FROM pg_index WHERE indexrelid = {regclass} AND NOT indisvalid"  # noqa: S608  # nosec B608
        statements.append(
            f"DO $$ BEGIN IF EXISTS ({invalid}) THEN EXECUTE 'DROP INDEX {name}'; END IF; END $$"
        )
        statements.append(f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {name} ON {table} {definition}")
    return statements


def _drop_sql() -> list[str]:
    return [f"DROP INDEX CONCURRENTLY IF EXISTS {name}" for name, _, _ in reversed(_INDEXES)]


def upgrade() -> None:
    # Re-runnable throughout: the autocommit block below commits the columns and the unvalidated
    # constraints before the revision is recorded, so a timeout in VALIDATE or an index build
    # must not leave a migration that fails on "already exists" when retried.
    # Every interpolated value is a constant above.
    for table, column in _COLUMNS:
        op.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column}")
    for table, name, definition in _CONSTRAINTS:
        add = f"ALTER TABLE {table} ADD CONSTRAINT {name} {definition} NOT VALID"
        exists = f"SELECT 1 FROM pg_constraint WHERE conname = '{name}'"  # noqa: S608  # nosec B608
        op.execute(f"DO $$ BEGIN IF NOT EXISTS ({exists}) THEN {add}; END IF; END $$")

    # autocommit_block: VALIDATE scans under a lock that blocks neither reads nor writes once the
    # transaction that added the constraint has committed, and Postgres refuses CREATE INDEX
    # CONCURRENTLY inside a transaction block.
    with op.get_context().autocommit_block():
        for table, name, _ in _CONSTRAINTS:
            op.execute(f"ALTER TABLE {table} VALIDATE CONSTRAINT {name}")
        for sql in _create_sql():
            op.execute(sql)


def downgrade() -> None:
    with op.get_context().autocommit_block():
        for sql in _drop_sql():
            op.execute(sql)
    for table, name, _ in reversed(_CONSTRAINTS):
        op.execute(f"ALTER TABLE {table} DROP CONSTRAINT IF EXISTS {name}")
    for table, column in reversed(_COLUMNS):
        op.execute(f"ALTER TABLE {table} DROP COLUMN IF EXISTS {column.split()[0]}")
