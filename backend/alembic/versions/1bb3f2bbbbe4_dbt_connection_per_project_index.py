"""Add the per-project unique index for dbt connections (#2860, step 1 of 2)

`uq_connections_orchestrator_type_env` allows one orchestration connection per (type, env), so
a workspace with two dbt projects in one env could register only one of them. This step adds the
two indexes that replace it:

- `uq_connections_orchestrator_single_type_env`: ADF and Airflow stay one per (type, env).
- `uq_connections_dbt_env_project`: dbt is one connection per (type, env, project_name).

Additive: the old index stays until step 2 drops it, so nothing changes behaviour here, and every
row the old index admits satisfies both new ones. `connections` is a small table, so the
builds are plain `CREATE INDEX`.

Rollback: `alembic downgrade -1` drops the two new indexes.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "1bb3f2bbbbe4"
down_revision: str | None = "c41f7a2d9e10"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: (name, the rest of its CREATE UNIQUE INDEX statement).
_INDEXES = (
    (
        "uq_connections_orchestrator_single_type_env",
        "ON connections (type, env) WHERE type IN ('adf', 'airflow')",
    ),
    (
        "uq_connections_dbt_env_project",
        "ON connections (type, env, (config ->> 'project_name')) WHERE type = 'dbt'",
    ),
)


def upgrade() -> None:
    for name, rest in _INDEXES:
        op.execute(f"CREATE UNIQUE INDEX IF NOT EXISTS {name} {rest}")


def downgrade() -> None:
    for name, _ in reversed(_INDEXES):
        op.execute(f"DROP INDEX IF EXISTS {name}")
