"""add channel_deliveries: the last alert delivery outcome per suite destination (#2639)

One row per (suite, channel type, destination), overwritten on every delivery attempt, so the
table is bounded by suites x destinations; rows go with their suite or channel (cascade).

Additive: a new table, nothing existing changes. Code before this change never reads it; the
code that writes it treats an empty table as "never attempted", so the image can deploy before
or with the migration.

Rollback: `alembic downgrade -1` drops the table. Only the record of past deliveries is lost;
alerts keep flowing, and until the table is back a failed delivery is again deduplicated like
a delivered one.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

from alembic import op

revision: str = "82013ebfcd89"
down_revision: str | None = "0a85495a3852"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "channel_deliveries",
        sa.Column(
            "id", UUID(as_uuid=True), server_default=sa.text("gen_random_uuid()"), nullable=False
        ),
        sa.Column("suite_id", UUID(as_uuid=True), nullable=False),
        sa.Column("channel_type", sa.String(length=16), nullable=False),
        sa.Column("channel_id", UUID(as_uuid=True), nullable=True),
        sa.Column("destination_key", sa.String(length=36), nullable=False),
        sa.Column("run_id", UUID(as_uuid=True), nullable=True),
        sa.Column("outcome", sa.String(length=16), nullable=False),
        sa.Column("reason", sa.String(length=32), nullable=True),
        sa.Column("http_status", sa.SmallInteger(), nullable=True),
        sa.Column("attempted_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("delivered_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "outcome IN ('delivered', 'failed', 'skipped')",
            name="channel_delivery_outcome_valid",
        ),
        sa.CheckConstraint(
            "channel_type IN ('teams', 'slack', 'email', 'webhook')",
            name="channel_delivery_type_valid",
        ),
        sa.ForeignKeyConstraint(["suite_id"], ["suites.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["channel_id"], ["notification_channels.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["run_id"], ["runs.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "suite_id", "channel_type", "destination_key", name="uq_channel_deliveries_destination"
        ),
    )
    op.create_index("ix_channel_deliveries_channel_id", "channel_deliveries", ["channel_id"])


def downgrade() -> None:
    op.drop_index("ix_channel_deliveries_channel_id", table_name="channel_deliveries")
    op.drop_table("channel_deliveries")
