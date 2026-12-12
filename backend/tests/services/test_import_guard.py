"""Imported suites are never executed (ADR 0057 §5): every run-creating path refuses them."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from fastmcp.exceptions import ToolError
from sqlalchemy import func, select

from backend.app.core.auth import get_current_user
from backend.app.db.models import (
    EXTERNAL_ENGINE,
    IMPORTED_KIND,
    IMPORTED_ORIGIN,
    Check,
    Connection,
    Run,
    Schedule,
    Suite,
    TriggerBinding,
    User,
)
from backend.app.db.session import get_db
from backend.app.main import app
from backend.app.mcp import server
from backend.app.services import (
    gate_service,
    import_guard,
    orchestration_service,
    run_dispatch,
    run_service,
    schedule_dispatch,
)

_PIPELINE = "nightly"


def _user(db: Any) -> User:
    user = User(aad_object_id=uuid.uuid4().hex, email=f"g-{uuid.uuid4().hex[:8]}@example.com")
    db.add(user)
    db.flush()
    return user


def _suite(
    db: Any, owner: User, *, origin: str = IMPORTED_ORIGIN, target: dict[str, Any] | None = None
) -> Suite:
    conn = Connection(
        name=f"sf-{uuid.uuid4().hex[:8]}",
        type="snowflake",
        env="dev",
        config={"account": "a", "database": "D", "schema": "S"},
        secret_ref="kv-sf",
        created_by=owner.id,
    )
    db.add(conn)
    db.flush()
    suite = Suite(
        name=f"s-{uuid.uuid4().hex[:6]}",
        connection_id=conn.id,
        created_by=owner.id,
        target=target if target is not None else {"table": "ORDERS"},
        origin=origin,
    )
    db.add(suite)
    db.commit()
    return suite


def _runs(db: Any, suite: Suite) -> int:
    return int(db.scalar(select(func.count()).where(Run.suite_id == suite.id)) or 0)


def _bind(db: Any, suite: Suite) -> None:
    db.add(
        TriggerBinding(provider="adf", pipeline_or_dag_id=_PIPELINE, env="dev", suite_id=suite.id)
    )
    db.commit()


@pytest.fixture
def client(db_session: Any) -> Iterator[TestClient]:
    app.dependency_overrides[get_db] = lambda: db_session
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


def test_new_queued_run_refuses_an_imported_suite(db_session: Any) -> None:
    suite = _suite(db_session, _user(db_session))
    with pytest.raises(import_guard.SuiteNotRunnableError) as exc:
        run_dispatch.new_queued_run(suite, triggered_by="manual:x")
    assert exc.value.status_code == 409
    assert run_dispatch.new_queued_run(
        _suite(db_session, _user(db_session), origin="user"), triggered_by="manual:x"
    )


def test_run_now_refuses_an_imported_suite(client: TestClient, db_session: Any) -> None:
    owner = _user(db_session)
    # Without a target too: the refusal comes before a target error the user cannot fix.
    suite = _suite(db_session, owner, target={})
    app.dependency_overrides[get_current_user] = lambda: owner

    response = client.post(f"/api/v1/suites/{suite.id}/run")

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "suite_imported_not_runnable"
    assert _runs(db_session, suite) == 0


def test_the_mcp_run_tool_refuses_an_imported_suite(
    db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = _user(db_session)
    suite = _suite(db_session, owner, target={})
    monkeypatch.setattr(server, "get_session", lambda: db_session)
    monkeypatch.setattr(db_session, "close", lambda: None)
    monkeypatch.setattr(server, "resolve_current_user", lambda _session: owner)

    with pytest.raises(ToolError, match="never run by DataQ"):
        server.trigger_suite_run(str(suite.id))
    assert _runs(db_session, suite) == 0
    # Visible before the call, so an assistant need not learn it from the refusal.
    assert [s["origin"] for s in server.list_suites()] == [IMPORTED_ORIGIN]


def test_a_triggered_run_is_never_queued_for_an_imported_suite(db_session: Any) -> None:
    owner = _user(db_session)
    imported, user_made = _suite(db_session, owner), _suite(db_session, owner, origin="user")

    assert (
        orchestration_service.insert_triggered_run(
            db_session, suite_id=imported.id, marker="adf:nightly:r1"
        )
        is None
    )
    run = orchestration_service.insert_triggered_run(
        db_session, suite_id=user_made.id, marker="adf:nightly:r1"
    )
    assert run is not None and run.asset_id == user_made.asset_id
    assert (run.status, run.triggered_by) == ("queued", "adf:nightly:r1")
    assert _runs(db_session, imported) == 0


def test_a_gate_leaves_an_imported_bound_suite_out(db_session: Any) -> None:
    owner = _user(db_session)
    imported, user_made = _suite(db_session, owner), _suite(db_session, owner, origin="user")
    _bind(db_session, imported)
    _bind(db_session, user_made)

    outcome = gate_service.evaluate_gate(
        db_session,
        user_id=owner.id,
        provider="adf",
        pipeline_or_dag_id=_PIPELINE,
        env="dev",
        provider_run_id="r1",
    )

    assert [s.suite_id for s in outcome.suites] == [user_made.id]
    assert outcome.created_runs == 1
    assert _runs(db_session, imported) == 0


def test_a_due_schedule_on_an_imported_suite_is_skipped(db_session: Any) -> None:
    owner = _user(db_session)
    suite = _suite(db_session, owner)
    now = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
    db_session.add(
        Schedule(
            suite_id=suite.id,
            cron="0 * * * *",
            timezone="UTC",
            next_run_at=now - timedelta(minutes=1),
            created_by=owner.id,
        )
    )
    db_session.commit()

    summary = schedule_dispatch.dispatch_due_schedules(db_session, now=now)

    assert (summary["dispatched"], summary["skipped_imported"]) == (0, 1)
    assert _runs(db_session, suite) == 0


def test_a_run_never_executes_an_imported_check(db_session: Any) -> None:
    owner = _user(db_session)
    suite = _suite(db_session, owner, origin="user")
    kept = Check(suite_id=suite.id, name="kept", expectation_type="expect_x", config={})
    imported = Check(
        suite_id=suite.id,
        name="dbt test",
        kind=IMPORTED_KIND,
        engine=EXTERNAL_ENGINE,
        origin=IMPORTED_ORIGIN,
        expectation_type="external:dbt",
        config={},
        external_ref={"provider": "dbt", "unique_id": "test.shop.x"},
    )
    db_session.add_all([kept, imported])
    db_session.commit()

    assert [c.id for c in run_service.runnable_checks(db_session, suite.id)] == [kept.id]
