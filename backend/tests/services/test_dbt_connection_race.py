"""Two dbt connections saved at once in one env (real sessions, real commits).

The job-overlap check reads the env's other dbt connections, so without a lock two saves can
each pass it before either commits, leaving one job listed on two projects. The project-name
half is the unique index's to hold. The shared-transaction `db_session` fixture cannot show
either: both need two connections.
"""

from __future__ import annotations

import threading
import uuid
from typing import Any

import pytest
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from backend.app.db.models import AuditEvent, Connection, ConnectionVersion, User
from backend.app.services import audit_service, connection_service
from backend.app.services.connection_service import ConnectionConflictError
from backend.tests.support.fake_secret_store import FakeSecretStore


@pytest.fixture
def admin_id(_db_engine: Any) -> Any:
    with Session(_db_engine) as s:
        admin = User(
            aad_object_id=uuid.uuid4().hex, email=f"{uuid.uuid4().hex[:8]}@x.io", role="admin"
        )
        s.add(admin)
        s.commit()
        uid = admin.id
    yield uid
    with Session(_db_engine) as s:
        ids = list(s.scalars(select(Connection.id).where(Connection.created_by == uid)))
        s.execute(delete(ConnectionVersion).where(ConnectionVersion.connection_id.in_(ids)))
        s.execute(delete(Connection).where(Connection.id.in_(ids)))
        s.execute(delete(AuditEvent).where(AuditEvent.actor_user_id == uid))
        s.execute(delete(User).where(User.id == uid))
        s.commit()


def _race(
    _db_engine: Any, monkeypatch: pytest.MonkeyPatch, admin_id: Any, configs: list[dict[str, Any]]
) -> tuple[list[str], list[Exception]]:
    """Save ``configs[0]`` and hold it before its commit; save ``configs[1]`` meanwhile."""
    first_flushed = threading.Event()
    release_first = threading.Event()
    real_record = audit_service.record_entity_change

    def slow_record(session: Session, **kwargs: Any) -> Any:
        result = real_record(session, **kwargs)
        # The first save's row is flushed and its lock taken; nothing has committed.
        if threading.current_thread().name == "first":
            first_flushed.set()
            release_first.wait(timeout=10)
        return result

    monkeypatch.setattr(audit_service, "record_entity_change", slow_record)
    created: list[str] = []
    errors: list[Exception] = []

    def save(name: str, config: dict[str, Any]) -> None:
        with Session(_db_engine) as s:
            try:
                conn = connection_service.create_connection(
                    s,
                    name=name,
                    conn_type="dbt",
                    env="dev",
                    config=config,
                    secret=None,
                    created_by=admin_id,
                    secret_store=FakeSecretStore(),
                    skip_test=True,
                )
                created.append(conn.name)
            except Exception as exc:
                errors.append(exc)

    first = threading.Thread(target=save, args=("dbt-first", configs[0]), name="first")
    second = threading.Thread(target=save, args=("dbt-second", configs[1]), name="second")
    first.start()
    assert first_flushed.wait(timeout=10)
    second.start()
    # Long enough for the second save to reach its check or its insert while the first holds.
    second.join(timeout=1.0)
    release_first.set()
    first.join(timeout=10)
    second.join(timeout=10)
    return created, errors


def _config(project: str, jobs: list[str]) -> dict[str, Any]:
    return {"project_name": project, "artifacts_uri": "file:///dbt", "jobs": jobs}


@pytest.mark.commits_for_real
def test_concurrent_saves_cannot_list_one_job_on_two_projects(
    _db_engine: Any, monkeypatch: pytest.MonkeyPatch, admin_id: Any
) -> None:
    created, errors = _race(
        _db_engine,
        monkeypatch,
        admin_id,
        [_config("shop", ["nightly"]), _config("fin", ["nightly"])],
    )
    assert created == ["dbt-first"]
    assert len(errors) == 1 and isinstance(errors[0], ConnectionConflictError)
    assert errors[0].detail["values"] == ["nightly"]


@pytest.mark.commits_for_real
def test_concurrent_saves_of_one_project_keep_one_connection(
    _db_engine: Any, monkeypatch: pytest.MonkeyPatch, admin_id: Any
) -> None:
    created, errors = _race(
        _db_engine,
        monkeypatch,
        admin_id,
        [_config("shop", ["a"]), _config("shop", ["b"])],
    )
    assert created == ["dbt-first"]
    assert len(errors) == 1 and isinstance(errors[0], ConnectionConflictError)
    assert errors[0].detail["field"] == "project_name"


@pytest.mark.commits_for_real
def test_concurrent_saves_of_distinct_projects_and_jobs_both_land(
    _db_engine: Any, monkeypatch: pytest.MonkeyPatch, admin_id: Any
) -> None:
    created, errors = _race(
        _db_engine,
        monkeypatch,
        admin_id,
        [_config("shop", ["shop_daily"]), _config("fin", ["fin_daily"])],
    )
    assert errors == []
    assert sorted(created) == ["dbt-first", "dbt-second"]
