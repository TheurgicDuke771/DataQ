"""A schedule's most recent skipped tick: when, and why (#2954).

Additive and nullable: the previous release neither reads nor writes the columns. Rollback:
downgrade drops them, which loses only the last-skip facts.
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "7893a2fb1e60"
down_revision: str | None = "6dd9f2659104"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("schedules", sa.Column("last_skipped_at", sa.DateTime(timezone=True)))
    op.add_column("schedules", sa.Column("last_skip_reason", sa.String(32)))
    op.create_check_constraint(
        op.f("ck_schedules_last_skip_reason_valid"),
        "schedules",
        "last_skip_reason IN ('run_in_flight', 'invalid_target', 'imported_suite')",
    )


def downgrade() -> None:
    op.drop_constraint(op.f("ck_schedules_last_skip_reason_valid"), "schedules", type_="check")
    op.drop_column("schedules", "last_skip_reason")
    op.drop_column("schedules", "last_skipped_at")
