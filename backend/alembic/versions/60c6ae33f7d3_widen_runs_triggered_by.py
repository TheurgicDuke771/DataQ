"""Room in `runs.triggered_by` for the longest trigger marker (#3164).

A marker joins a prefix, a pipeline or DAG id and a run id, each id up to 256 characters, so
it did not fit in 256. The longest today, the import's, is 528. 576 is also the widest the
column can be while every value it accepts fits a btree entry (2,704 bytes) beside the dedup
index's suite id, at four bytes a character.

Widening a `varchar` does not rewrite the table, but Postgres rebuilds the two partial indexes
on the column, holding ACCESS EXCLUSIVE on `runs` for about 1.5 s per million rows (accepted
by the owner). The previous release writes markers that still fit. Rollback: downgrade
narrows the column again and refuses while a longer marker exists.
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "60c6ae33f7d3"
down_revision: str | None = "7893a2fb1e60"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_BEFORE = 256
_AFTER = 576

_REFUSE_LONGER = """
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM runs WHERE length(triggered_by) > 256) THEN
        RAISE EXCEPTION 'runs.triggered_by holds markers longer than 256 characters: '
            'delete those runs before downgrading';
    END IF;
END
$$
"""


def upgrade() -> None:
    op.alter_column(
        "runs", "triggered_by", existing_type=sa.String(_BEFORE), type_=sa.String(_AFTER)
    )


def downgrade() -> None:
    op.execute(_REFUSE_LONGER)
    op.alter_column(
        "runs", "triggered_by", existing_type=sa.String(_AFTER), type_=sa.String(_BEFORE)
    )
