"""incident assignee and owner-routing feed columns (ADR 0056, #2978)

`incidents` gains `assignee_user_id`, `assigned_at` and `assigned_by`, with a partial index on
active incidents by assignee for the "assigned to" filter. `notifications` gains `kind` (`run`
for every existing row), `asset_id` (the upstream asset of a downstream-owner entry),
`occurrences` and `last_occurred_at` (the 6-hour fold), with an index for the fold's lookup.

Additive: every new column is nullable or has a server default, so code before this change
reads and writes both tables as before. The `kind` check is added NOT VALID and validated in a
second statement, so the scan does not hold the table's write lock; the indexes are built
CONCURRENTLY.

Rollback: `alembic downgrade -1` drops the indexes and columns. Assignments and owner-routing
feed entries are lost; run alerts in the feed are untouched.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

from alembic import op

revision: str = "84d03ba37c54"
down_revision: str | None = "82013ebfcd89"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_KINDS = ("run", "incident_owner", "incident_downstream", "incident_assigned")

#: (name, table, definition after the table name)
_INDEXES = (
    (
        "ix_incidents_active_assignee",
        "incidents",
        "(assignee_user_id, last_seen_at DESC, id DESC)"
        " WHERE status IN ('open', 'acknowledged') AND assignee_user_id IS NOT NULL",
    ),
    (
        "ix_notifications_owner_fold",
        "notifications",
        "(user_id, kind, asset_id, last_occurred_at DESC)",
    ),
    ("ix_notifications_asset_id", "notifications", "(asset_id)"),
)


def _create_sql() -> list[str]:
    return [
        f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {name} ON {table} {definition}"
        for name, table, definition in _INDEXES
    ]


def _drop_sql() -> list[str]:
    return [f"DROP INDEX CONCURRENTLY IF EXISTS {name}" for name, _, _ in reversed(_INDEXES)]


def upgrade() -> None:
    op.add_column("incidents", sa.Column("assignee_user_id", UUID(as_uuid=True), nullable=True))
    op.add_column("incidents", sa.Column("assigned_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("incidents", sa.Column("assigned_by", UUID(as_uuid=True), nullable=True))
    op.create_foreign_key(
        op.f("fk_incidents_assignee_user_id_users"),
        "incidents",
        "users",
        ["assignee_user_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_foreign_key(
        op.f("fk_incidents_assigned_by_users"),
        "incidents",
        "users",
        ["assigned_by"],
        ["id"],
        ondelete="SET NULL",
    )

    op.add_column(
        "notifications",
        sa.Column("kind", sa.String(length=24), server_default=sa.text("'run'"), nullable=False),
    )
    op.add_column("notifications", sa.Column("asset_id", UUID(as_uuid=True), nullable=True))
    op.add_column(
        "notifications",
        sa.Column("occurrences", sa.Integer(), server_default=sa.text("1"), nullable=False),
    )
    op.add_column(
        "notifications", sa.Column("last_occurred_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.create_foreign_key(
        op.f("fk_notifications_asset_id_assets"),
        "notifications",
        "assets",
        ["asset_id"],
        ["id"],
        ondelete="CASCADE",
    )
    kinds = ", ".join(f"'{k}'" for k in _KINDS)
    op.execute(
        "ALTER TABLE notifications ADD CONSTRAINT ck_notifications_notification_kind_valid"
        f" CHECK (kind IN ({kinds})) NOT VALID"
    )
    op.execute(
        "ALTER TABLE notifications VALIDATE CONSTRAINT ck_notifications_notification_kind_valid"
    )

    # autocommit_block: Postgres refuses CREATE INDEX CONCURRENTLY inside a transaction block.
    with op.get_context().autocommit_block():
        for sql in _create_sql():
            op.execute(sql)


def downgrade() -> None:
    with op.get_context().autocommit_block():
        for sql in _drop_sql():
            op.execute(sql)
    op.drop_constraint(
        op.f("ck_notifications_notification_kind_valid"), "notifications", type_="check"
    )
    op.drop_constraint(
        op.f("fk_notifications_asset_id_assets"), "notifications", type_="foreignkey"
    )
    for column in ("last_occurred_at", "occurrences", "asset_id", "kind"):
        op.drop_column("notifications", column)
    op.drop_constraint(op.f("fk_incidents_assigned_by_users"), "incidents", type_="foreignkey")
    op.drop_constraint(op.f("fk_incidents_assignee_user_id_users"), "incidents", type_="foreignkey")
    for column in ("assigned_by", "assigned_at", "assignee_user_id"):
        op.drop_column("incidents", column)
