"""incident owner-routing cap count (ADR 0056 §5, #2978)

`incidents.owner_notifications_capped`: how many people owner routing did not notify when the
incident opened, because of the downstream-asset or recipient cap. NULL means the incident was
not routed (opened before this column, or the suite's alert policy did not alert on it); 0 means
nobody was left out.

Additive and nullable, so PostgreSQL adds it without a rewrite and code before this change
reads and writes `incidents` as before. Re-runnable: `IF NOT EXISTS`.

Rollback: `alembic downgrade -1` drops the column; the cap counts are lost.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "82095b409568"
down_revision: str | None = "84d03ba37c54"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("ALTER TABLE incidents ADD COLUMN IF NOT EXISTS owner_notifications_capped INTEGER")


def downgrade() -> None:
    op.execute("ALTER TABLE incidents DROP COLUMN IF EXISTS owner_notifications_capped")
