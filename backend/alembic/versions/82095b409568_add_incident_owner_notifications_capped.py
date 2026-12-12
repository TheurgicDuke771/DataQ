"""incident owner-routing counts (ADR 0056 §5, #2978)

`incidents.owner_notifications_sent`: how many people owner routing notified when the incident
opened. `incidents.owner_notifications_capped`: how many it did not, because of the
downstream-asset or recipient cap. Both are NULL when the incident was not routed (it opened
before these columns, the alert policy or a snooze withheld it, or routing failed) and are set
together otherwise.

Additive and nullable, so PostgreSQL adds them without a rewrite and code before this change
reads and writes `incidents` as before. Re-runnable: `IF NOT EXISTS`.

Rollback: `alembic downgrade -1` drops the columns; the counts are lost.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "82095b409568"
down_revision: str | None = "84d03ba37c54"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


_COLUMNS = ("owner_notifications_sent", "owner_notifications_capped")


def upgrade() -> None:
    for column in _COLUMNS:
        op.execute(f"ALTER TABLE incidents ADD COLUMN IF NOT EXISTS {column} INTEGER")


def downgrade() -> None:
    for column in reversed(_COLUMNS):
        op.execute(f"ALTER TABLE incidents DROP COLUMN IF EXISTS {column}")
