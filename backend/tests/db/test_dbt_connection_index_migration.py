"""Up/down test for the two-step move to one dbt connection per project (#2860).

Step 1 (`1bb3f2bbbbe4`) adds the per-provider indexes; step 2 (`0a85495a3852`) drops the old
one-per-env index. The schema this fixture builds is the model's, so it starts at the head.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import text

from backend.app.db.models import Connection, User
from backend.tests.support.migrations import run_migration

_STEP_1 = "1bb3f2bbbbe4_dbt_connection_per_project_index.py"
_STEP_2 = "0a85495a3852_drop_orchestrator_type_env_index.py"


def _unique_indexes(db: Any) -> set[str]:
    return set(
        db.scalars(
            text(
                "SELECT indexname FROM pg_indexes WHERE tablename = 'connections' "
                "AND indexname LIKE 'uq_connections_%'"
            )
        )
    )


def _dbt(db: Any, *, name: str, project: str, env: str = "dev") -> None:
    owner = User(aad_object_id=uuid.uuid4().hex, email=f"m-{uuid.uuid4().hex[:8]}@example.com")
    db.add(owner)
    db.flush()
    db.add(
        Connection(
            name=name,
            type="dbt",
            env=env,
            config={"project_name": project, "artifacts_uri": "file:///dbt", "jobs": [name]},
            created_by=owner.id,
        )
    )
    db.flush()


def test_revision_chain() -> None:
    from backend.tests.support.migrations import load_migration

    step_1, step_2 = load_migration(_STEP_1), load_migration(_STEP_2)
    assert (step_1.revision, step_1.down_revision) == ("1bb3f2bbbbe4", "c41f7a2d9e10")
    assert (step_2.revision, step_2.down_revision) == ("0a85495a3852", "1bb3f2bbbbe4")


def test_downgrade_restores_the_old_index_and_upgrade_replaces_it(db_session: Any) -> None:
    db = db_session
    head = {
        "uq_connections_name_env",
        "uq_connections_orchestrator_single_type_env",
        "uq_connections_dbt_env_project",
    }
    assert _unique_indexes(db) == head
    _dbt(db, name="dbt-dev", project="shop")
    _dbt(db, name="dbt-qa", project="shop", env="qa")

    run_migration(db, _STEP_2, "downgrade")
    assert _unique_indexes(db) == head | {"uq_connections_orchestrator_type_env"}
    run_migration(db, _STEP_1, "downgrade")
    assert _unique_indexes(db) == {
        "uq_connections_name_env",
        "uq_connections_orchestrator_type_env",
    }

    run_migration(db, _STEP_1, "upgrade")
    run_migration(db, _STEP_2, "upgrade")
    assert _unique_indexes(db) == head


def test_downgrade_refuses_while_an_env_holds_several_dbt_connections(db_session: Any) -> None:
    db = db_session
    _dbt(db, name="dbt-shop", project="shop")
    _dbt(db, name="dbt-fin", project="fin")

    with pytest.raises(RuntimeError, match=r"dev: dbt-fin, dbt-shop"):
        run_migration(db, _STEP_2, "downgrade")
    assert "uq_connections_orchestrator_type_env" not in _unique_indexes(db)
