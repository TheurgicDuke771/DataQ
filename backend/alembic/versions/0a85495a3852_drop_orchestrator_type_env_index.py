"""Drop the one-orchestration-connection-per-env index (#2860, step 2 of 2)

Step 1 added `uq_connections_orchestrator_single_type_env` (ADF, Airflow) and
`uq_connections_dbt_env_project` (dbt, per project). This drops
`uq_connections_orchestrator_type_env`, the index that still held dbt to one connection per env.

Backward-compatible: the code before this change creates connections the same way and maps any
unique violation to a 409; it never reads the index by name except to choose the 409's message.

Rollback: `alembic downgrade -1` recreates the old index. It refuses while any env holds more
than one dbt connection, naming them, because the old index cannot be built over them: delete
the extra dbt connections first, then downgrade. Nothing else is lost.
"""

from collections.abc import Sequence

from sqlalchemy import text

from alembic import op

revision: str = "0a85495a3852"
down_revision: str | None = "1bb3f2bbbbe4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_OLD_INDEX = "uq_connections_orchestrator_type_env"


def upgrade() -> None:
    op.execute(f"DROP INDEX IF EXISTS {_OLD_INDEX}")


def downgrade() -> None:
    crowded = (
        op.get_bind()
        .execute(
            text(
                "SELECT env, string_agg(name, ', ' ORDER BY name) FROM connections "
                "WHERE type = 'dbt' GROUP BY env HAVING count(*) > 1 ORDER BY env"
            )
        )
        .all()
    )
    if crowded:
        listed = "; ".join(f"{env}: {names}" for env, names in crowded)
        raise RuntimeError(
            "cannot restore one dbt connection per env while these envs hold several "
            f"({listed}); delete the extra dbt connections, then downgrade again"
        )
    op.execute(
        f"CREATE UNIQUE INDEX IF NOT EXISTS {_OLD_INDEX} "
        "ON connections (type, env) WHERE type IN ('adf', 'airflow', 'dbt')"
    )
