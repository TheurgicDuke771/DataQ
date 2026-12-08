"""Suite endpoint tests against a real Postgres (db_session) via TestClient."""

import re
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, get_args

import pandas as pd
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, update
from sqlalchemy.engine.default import DefaultDialect
from sqlalchemy.exc import OperationalError

from backend.app.core.auth import get_current_user
from backend.app.db.models import (
    Asset,
    Check,
    CheckVersion,
    Connection,
    NotificationChannel,
    PipelineRun,
    Result,
    Run,
    Schedule,
    Suite,
    SuiteNotificationChannel,
    TriggerBinding,
    User,
)
from backend.app.db.session import get_db
from backend.app.main import app
from backend.app.services import profile_service, run_dispatch
from backend.tests.support.fake_secret_store import FakeSecretStore, override_secret_store


@pytest.fixture
def client(db_session: Any) -> Iterator[TestClient]:
    app.dependency_overrides[get_db] = lambda: db_session
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


# A snowflake config that only carries `account` — no database/schema, so a
# target does NOT resolve to an asset identity (the fail-soft NULL-asset path).
_PARTIAL_SF_CONFIG = {"account": "ab12345.eu-west-1"}
# A fully-configured snowflake config whose target resolves to an asset identity.
_FULL_SF_CONFIG = {"account": "ab12345.eu-west-1", "database": "ANALYTICS", "schema": "PUBLIC"}


def _connection(
    db_session: Any, *, config: dict[str, Any] | None = None, conn_type: str = "snowflake"
) -> Connection:
    """Insert a connection (with its own owner) for suites to bind to."""
    owner = User(aad_object_id=uuid.uuid4().hex, email=f"owner-{uuid.uuid4().hex[:8]}@example.com")
    db_session.add(owner)
    db_session.flush()
    default_config = _PARTIAL_SF_CONFIG if conn_type == "snowflake" else {"bucket": "b"}
    conn = Connection(
        name=f"{conn_type}-{uuid.uuid4().hex[:8]}",
        type=conn_type,
        env="dev",
        config=default_config if config is None else config,
        secret_ref="kv-sf",
        created_by=owner.id,
    )
    db_session.add(conn)
    db_session.commit()
    return conn


def _orchestration_connection(db_session: Any, provider: str = "adf") -> Connection:
    """Insert an ADF/Airflow connection — an orchestration provider, never a
    suite datasource (CLAUDE.md §4).
    """
    owner = User(aad_object_id=uuid.uuid4().hex, email=f"orch-{uuid.uuid4().hex[:8]}@example.com")
    db_session.add(owner)
    db_session.flush()
    conn = Connection(
        name=f"{provider}-{uuid.uuid4().hex[:8]}",
        type=provider,
        env="prod",
        config={},
        secret_ref=f"kv-{provider}",
        created_by=owner.id,
    )
    db_session.add(conn)
    db_session.commit()
    return conn


def _payload(connection_id: uuid.UUID, **overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "name": "finance-checks",
        "description": "row + null checks for finance tables",
        "connection_id": str(connection_id),
    }
    body.update(overrides)
    return body


# ───────────────────────── create ──────────────────────────────────


def test_create_returns_201(client: TestClient, db_session: Any) -> None:
    conn = _connection(db_session)
    resp = client.post("/api/v1/suites", json=_payload(conn.id))
    assert resp.status_code == 201
    body = resp.json()
    assert body["name"] == "finance-checks"
    assert body["connection_id"] == str(conn.id)
    assert body["created_by"] is not None  # the dev-bypass user
    # persisted
    assert db_session.get(Suite, uuid.UUID(body["id"])) is not None


def test_create_unknown_connection_returns_422(client: TestClient) -> None:
    resp = client.post("/api/v1/suites", json=_payload(uuid.uuid4()))
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "suite_connection_invalid"


def test_create_on_orchestration_connection_rejected(client: TestClient, db_session: Any) -> None:
    # ADF/Airflow are orchestration providers, never suite datasources (#242).
    for provider in ("adf", "airflow"):
        conn = _orchestration_connection(db_session, provider)
        resp = client.post("/api/v1/suites", json=_payload(conn.id))
        assert resp.status_code == 422
        assert resp.json()["error"]["code"] == "suite_connection_invalid"


def test_create_blank_name_returns_422(client: TestClient, db_session: Any) -> None:
    conn = _connection(db_session)
    resp = client.post("/api/v1/suites", json=_payload(conn.id, name=""))
    assert resp.status_code == 422


def test_create_allows_null_description(client: TestClient, db_session: Any) -> None:
    conn = _connection(db_session)
    resp = client.post("/api/v1/suites", json=_payload(conn.id, description=None))
    assert resp.status_code == 201
    assert resp.json()["description"] is None


# ───────────────────────── run target (#215) ───────────────────────


def test_create_with_target_persists_storage_shape(client: TestClient, db_session: Any) -> None:
    conn = _connection(db_session)  # snowflake
    resp = client.post(
        "/api/v1/suites",
        json=_payload(conn.id, target={"table": "ORDERS", "schema": "SALES"}),
    )
    assert resp.status_code == 201
    # Stored with the canonical `schema` key (not the `schema_` alias), no nulls.
    assert resp.json()["target"] == {"table": "ORDERS", "schema": "SALES"}


def test_create_with_target_dispatches_auto_classify(
    client: TestClient, db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#634: creating a suite WITH a target fires the best-effort auto-classify;
    creating one WITHOUT a target does not.
    """
    calls: list[uuid.UUID] = []
    monkeypatch.setattr(run_dispatch, "dispatch_auto_classify", calls.append)

    conn = _connection(db_session)
    resp = client.post("/api/v1/suites", json=_payload(conn.id, target={"table": "ORDERS"}))
    assert resp.status_code == 201
    assert len(calls) == 1  # dispatched once for the targeted suite

    calls.clear()
    resp = client.post("/api/v1/suites", json=_payload(conn.id))
    assert resp.status_code == 201
    assert calls == []  # no target → no auto-classify


def test_update_setting_a_target_dispatches_auto_classify(
    client: TestClient, db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#634: a target-setting PATCH on a policy-less suite dispatches; a PATCH on a
    suite that already has a policy does not (never re-derive over a choice).
    """
    calls: list[uuid.UUID] = []
    monkeypatch.setattr(run_dispatch, "dispatch_auto_classify", calls.append)

    conn = _connection(db_session)
    # Created target-less (no dispatch), then given a target via PATCH.
    sid = client.post("/api/v1/suites", json=_payload(conn.id)).json()["id"]
    assert calls == []
    resp = client.patch(f"/api/v1/suites/{sid}", json={"target": {"table": "ORDERS"}})
    assert resp.status_code == 200
    assert calls == [uuid.UUID(sid)]  # dispatched on the target-set

    # Give it a policy, then PATCH the target again — must NOT re-derive.
    db_session.query(Suite).filter(Suite.id == uuid.UUID(sid)).update(
        {"column_policy": {"pii_columns": ["EMAIL"]}}
    )
    db_session.commit()
    calls.clear()
    resp = client.patch(f"/api/v1/suites/{sid}", json={"target": {"table": "CUSTOMERS"}})
    assert resp.status_code == 200
    assert calls == []  # existing policy → no re-derive


def test_update_repointing_policied_suite_target_logs_possibly_stale(
    client: TestClient, db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#643: repointing a *policied* suite to a different target doesn't re-derive
    (don't clobber a choice), but must emit an observable `suite_policy_possibly_
    stale` event so the previously-invisible staleness is surfaced — and only when
    the target actually changes.
    """
    from structlog.testing import capture_logs

    calls: list[uuid.UUID] = []
    monkeypatch.setattr(run_dispatch, "dispatch_auto_classify", calls.append)
    conn = _connection(db_session)
    sid = client.post("/api/v1/suites", json=_payload(conn.id, target={"table": "ORDERS"})).json()[
        "id"
    ]
    db_session.query(Suite).filter(Suite.id == uuid.UUID(sid)).update(
        {"column_policy": {"pii_columns": ["EMAIL"]}}
    )
    db_session.commit()
    calls.clear()

    with capture_logs() as logs:
        resp = client.patch(f"/api/v1/suites/{sid}", json={"target": {"table": "CUSTOMERS"}})
        assert resp.status_code == 200
    stale = [e for e in logs if e.get("event") == "suite_policy_possibly_stale"]
    assert calls == []  # no re-derive over an existing policy
    assert len(stale) == 1 and stale[0]["reason"] == "target_changed_on_policied_suite"

    # Re-PATCH with the SAME target → unchanged, so no stale event this time.
    with capture_logs() as logs2:
        client.patch(f"/api/v1/suites/{sid}", json={"target": {"table": "CUSTOMERS"}})
    assert [e for e in logs2 if e.get("event") == "suite_policy_possibly_stale"] == []


def test_create_with_flatfile_batch_target_persists(client: TestClient, db_session: Any) -> None:
    """A flat-file batch target (pattern/strategy/prefix) round-trips through the
    API — the SuiteTarget model must carry the batch keys, else the batch run path
    (A4) is unreachable (the keys would be stripped before persistence).
    """
    owner = User(aad_object_id=uuid.uuid4().hex, email="ff@example.com")
    db_session.add(owner)
    db_session.flush()
    conn = Connection(
        name=f"s3-{uuid.uuid4().hex[:8]}",
        type="s3",
        env="dev",
        config={"bucket": "b", "region": "r"},
        secret_ref="kv-s3",
        created_by=owner.id,
    )
    db_session.add(conn)
    db_session.commit()
    target = {
        "prefix": "orders/",
        "pattern": r"orders_(\d{4}-\d{2}-\d{2})\.csv",
        "strategy": "latest",
    }
    resp = client.post("/api/v1/suites", json=_payload(conn.id, target=target))
    assert resp.status_code == 201
    assert resp.json()["target"] == target  # batch keys survived to storage


def test_create_without_target_is_null(client: TestClient, db_session: Any) -> None:
    conn = _connection(db_session)
    resp = client.post("/api/v1/suites", json=_payload(conn.id))
    assert resp.status_code == 201
    assert resp.json()["target"] is None


def test_create_with_wrong_datasource_target_returns_422(
    client: TestClient, db_session: Any
) -> None:
    conn = _connection(db_session)  # snowflake needs `table`, not `path`
    resp = client.post("/api/v1/suites", json=_payload(conn.id, target={"path": "data/o.csv"}))
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "suite_target_invalid"


def test_patch_sets_target(client: TestClient, db_session: Any) -> None:
    conn = _connection(db_session)
    sid = client.post("/api/v1/suites", json=_payload(conn.id)).json()["id"]
    resp = client.patch(f"/api/v1/suites/{sid}", json={"target": {"table": "T2"}})
    assert resp.status_code == 200
    assert resp.json()["target"] == {"table": "T2"}


# ───────────────────────── asset resolution (ADR 0034, #757) ─────────


def test_create_with_target_resolves_and_links_asset(client: TestClient, db_session: Any) -> None:
    conn = _connection(db_session, config=_FULL_SF_CONFIG)
    sid = client.post(
        "/api/v1/suites", json=_payload(conn.id, target={"table": "orders", "schema": "sales"})
    ).json()["id"]

    suite = db_session.get(Suite, uuid.UUID(sid))
    assert suite.asset_id is not None
    asset = db_session.get(Asset, suite.asset_id)
    # locator.region → OL appends `.aws` (region legitimately hyphenated)
    assert asset.namespace == "snowflake://ab12345.eu-west-1.aws"
    assert asset.name == "ANALYTICS.SALES.ORDERS"
    assert asset.env == "dev"


def test_update_target_repoints_to_new_asset(client: TestClient, db_session: Any) -> None:
    conn = _connection(db_session, config=_FULL_SF_CONFIG)
    sid = client.post(
        "/api/v1/suites", json=_payload(conn.id, target={"table": "orders", "schema": "sales"})
    ).json()["id"]
    first_asset = db_session.get(Suite, uuid.UUID(sid)).asset_id
    assert first_asset is not None

    resp = client.patch(
        f"/api/v1/suites/{sid}", json={"target": {"table": "customers", "schema": "sales"}}
    )
    assert resp.status_code == 200
    db_session.expire_all()
    second_asset = db_session.get(Suite, uuid.UUID(sid)).asset_id
    assert second_asset is not None and second_asset != first_asset
    assert db_session.get(Asset, second_asset).name == "ANALYTICS.SALES.CUSTOMERS"


def test_create_with_unresolvable_config_succeeds_asset_null(
    client: TestClient, db_session: Any
) -> None:
    """Fail-soft: a suite whose connection config lacks the keys the resolver needs
    still saves (201) — the asset link is simply left NULL, never a 500.
    """
    conn = _connection(db_session)  # config has `account` only — no database/schema
    resp = client.post(
        "/api/v1/suites", json=_payload(conn.id, target={"table": "orders", "schema": "sales"})
    )
    assert resp.status_code == 201
    suite = db_session.get(Suite, uuid.UUID(resp.json()["id"]))
    assert suite.target is not None  # the target still persisted
    assert suite.asset_id is None  # but resolution failed soft
    assert db_session.scalar(select(func.count()).select_from(Asset)) == 0


# ───────────────────────── read / list ─────────────────────────────


def test_get_returns_suite(client: TestClient, db_session: Any) -> None:
    conn = _connection(db_session)
    sid = client.post("/api/v1/suites", json=_payload(conn.id)).json()["id"]
    resp = client.get(f"/api/v1/suites/{sid}")
    assert resp.status_code == 200
    assert resp.json()["id"] == sid


def test_get_unknown_returns_404(client: TestClient) -> None:
    resp = client.get(f"/api/v1/suites/{uuid.uuid4()}")
    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "suite_not_found"


def test_list_filters_by_connection(client: TestClient, db_session: Any) -> None:
    conn_a = _connection(db_session)
    conn_b = _connection(db_session)
    client.post("/api/v1/suites", json=_payload(conn_a.id, name="a1"))
    client.post("/api/v1/suites", json=_payload(conn_a.id, name="a2"))
    client.post("/api/v1/suites", json=_payload(conn_b.id, name="b1"))

    all_a = client.get(f"/api/v1/suites?connection_id={conn_a.id}").json()
    assert {s["name"] for s in all_a} == {"a1", "a2"}
    resp = client.get("/api/v1/suites")
    assert len(resp.json()) == 3  # unfiltered


# ───────────────────────── update / delete ─────────────────────────


def test_patch_updates_name_and_description(client: TestClient, db_session: Any) -> None:
    conn = _connection(db_session)
    sid = client.post("/api/v1/suites", json=_payload(conn.id)).json()["id"]
    resp = client.patch(f"/api/v1/suites/{sid}", json={"name": "renamed", "description": "new"})
    assert resp.status_code == 200
    assert resp.json()["name"] == "renamed"
    assert resp.json()["description"] == "new"


def test_patch_unknown_returns_404(client: TestClient) -> None:
    resp = client.patch(f"/api/v1/suites/{uuid.uuid4()}", json={"name": "x"})
    assert resp.status_code == 404


def test_delete_returns_204_then_404(client: TestClient, db_session: Any) -> None:
    conn = _connection(db_session)
    sid = client.post("/api/v1/suites", json=_payload(conn.id)).json()["id"]
    deleted = client.delete(f"/api/v1/suites/{sid}")
    assert deleted.status_code == 204
    resp = client.get(f"/api/v1/suites/{sid}")
    assert resp.status_code == 404


def test_delete_cascades_to_checks(client: TestClient, db_session: Any) -> None:
    conn = _connection(db_session)
    sid = client.post("/api/v1/suites", json=_payload(conn.id)).json()["id"]
    # attach a check directly (check CRUD lands in the next PR)
    db_session.add(
        Check(suite_id=uuid.UUID(sid), name="row_count", expectation_type="expect_table_row_count")
    )
    db_session.commit()

    deleted = client.delete(f"/api/v1/suites/{sid}")
    assert deleted.status_code == 204
    remaining = db_session.scalars(select(Check).where(Check.suite_id == uuid.UUID(sid))).all()
    assert remaining == []  # cascade removed the child check


def test_delete_succeeds_after_a_run_with_results(client: TestClient, db_session: Any) -> None:
    """#540: results.check_id was the only FK without an ondelete, so deleting
    a suite whose checks had RESULT rows hit fk_results_check_id_checks and
    500'd — any suite that had ever run was undeletable. Found live (W7 smoke).
    """
    conn = _connection(db_session)
    sid = client.post("/api/v1/suites", json=_payload(conn.id)).json()["id"]
    check = Check(
        suite_id=uuid.UUID(sid), name="row_count", expectation_type="expect_table_row_count"
    )
    db_session.add(check)
    db_session.flush()
    run = Run(suite_id=uuid.UUID(sid), status="succeeded", triggered_by="test:540")
    db_session.add(run)
    db_session.flush()
    db_session.add(Result(run_id=run.id, check_id=check.id, status="pass"))
    db_session.commit()
    run_id = run.id  # capture before the cascade detaches the instance

    # Call hoisted out of the assert (CodeQL py/side-effect-in-assert): the
    # delete must run unconditionally, not live inside an assert expression.
    resp = client.delete(f"/api/v1/suites/{sid}")
    assert resp.status_code == 204
    db_session.expire_all()
    assert db_session.scalars(select(Result).where(Result.run_id == run_id)).all() == []


# ───────────────────────── delete blast radius (#1320) ──────────────


def test_deletion_impact_is_zero_for_a_bare_suite(client: TestClient, db_session: Any) -> None:
    """A never-run suite shows zeros, not a scary-but-empty warning."""
    conn = _connection(db_session)
    sid = client.post("/api/v1/suites", json=_payload(conn.id)).json()["id"]
    resp = client.get(f"/api/v1/suites/{sid}/deletion_impact")
    assert resp.status_code == 200
    assert resp.json() == {
        "checks": 0,
        "runs": 0,
        "results": 0,
        "trigger_bindings": 0,
        "schedules": 0,
        "notification_channel_links": 0,
    }


def test_deletion_impact_counts_every_dependent_kind(client: TestClient, db_session: Any) -> None:
    """Exact counts — checks, runs, results (joined through runs), trigger
    bindings and schedules — never estimated.
    """
    conn = _connection(db_session)
    sid = client.post("/api/v1/suites", json=_payload(conn.id)).json()["id"]
    suite_id = uuid.UUID(sid)

    check_a = Check(suite_id=suite_id, name="a", expectation_type="expect_table_row_count")
    check_b = Check(suite_id=suite_id, name="b", expectation_type="expect_table_row_count")
    db_session.add_all([check_a, check_b])
    db_session.flush()

    run = Run(suite_id=suite_id, status="succeeded", triggered_by="test:1320")
    db_session.add(run)
    db_session.flush()
    db_session.add_all(
        [
            Result(run_id=run.id, check_id=check_a.id, status="pass"),
            Result(run_id=run.id, check_id=check_b.id, status="fail"),
            Result(run_id=run.id, check_id=check_b.id, status="pass"),
        ]
    )
    db_session.add(
        TriggerBinding(provider="adf", pipeline_or_dag_id="pl_1320", env="dev", suite_id=suite_id)
    )
    db_session.add_all(
        [
            Schedule(
                suite_id=suite_id,
                cron="0 * * * *",
                next_run_at=datetime.now(UTC) + timedelta(hours=1),
            ),
            Schedule(
                suite_id=suite_id,
                cron="0 0 * * *",
                next_run_at=datetime.now(UTC) + timedelta(days=1),
            ),
        ]
    )
    channel = NotificationChannel(name="c", type="email", email_recipients="a@x.io")
    db_session.add(channel)
    db_session.flush()
    db_session.add(SuiteNotificationChannel(suite_id=suite_id, channel_id=channel.id))
    db_session.commit()

    resp = client.get(f"/api/v1/suites/{sid}/deletion_impact")
    assert resp.status_code == 200
    assert resp.json() == {
        "checks": 2,
        "runs": 1,
        "results": 3,
        "trigger_bindings": 1,
        "schedules": 2,
        "notification_channel_links": 1,
    }


def test_deletion_impact_unknown_suite_returns_404(client: TestClient) -> None:
    resp = client.get(f"/api/v1/suites/{uuid.uuid4()}/deletion_impact")
    assert resp.status_code == 404


# ───────────────────────── access enforcement (PR-E2) ──────────────


def _owner_b_e_suite(db_session: Any) -> tuple[User, User, User, str]:
    owner = User(aad_object_id=uuid.uuid4().hex, email="owner@ex")
    b = User(aad_object_id=uuid.uuid4().hex, email="b@ex")
    e = User(aad_object_id=uuid.uuid4().hex, email="e@ex")  # no access
    db_session.add_all([owner, b, e])
    db_session.flush()
    conn = Connection(
        name=f"sf-{uuid.uuid4().hex[:8]}",
        type="snowflake",
        env="dev",
        config={"account": "x"},
        created_by=owner.id,
    )
    db_session.add(conn)
    db_session.flush()
    suite = Suite(name="s", connection_id=conn.id, created_by=owner.id)
    db_session.add(suite)
    db_session.commit()
    return owner, b, e, str(suite.id)


def _as(user: User) -> None:
    app.dependency_overrides[get_current_user] = lambda: user


def _share(client: TestClient, owner: User, sid: str, target: User, perm: str) -> None:
    _as(owner)
    granted = client.post(
        f"/api/v1/suites/{sid}/shares", json={"user_id": str(target.id), "permission": perm}
    )
    assert granted.status_code == 201


def test_viewer_reads_but_cannot_write(client: TestClient, db_session: Any) -> None:
    owner, b, _e, sid = _owner_b_e_suite(db_session)
    _share(client, owner, sid, b, "view")
    _as(b)
    got = client.get(f"/api/v1/suites/{sid}")
    assert got.status_code == 200
    # The read stamps the caller's effective level so the UI can gate actions.
    assert got.json()["my_permission"] == "view"
    patched = client.patch(f"/api/v1/suites/{sid}", json={"name": "x"})
    assert patched.status_code == 403
    deleted = client.delete(f"/api/v1/suites/{sid}")
    assert deleted.status_code == 403
    # Deletion-impact counts follow the same grant as delete itself (#1320) — a
    # view-only user must not get them either.
    impact = client.get(f"/api/v1/suites/{sid}/deletion_impact")
    assert impact.status_code == 403


def test_editor_updates_but_cannot_delete(client: TestClient, db_session: Any) -> None:
    owner, b, _e, sid = _owner_b_e_suite(db_session)
    _share(client, owner, sid, b, "edit")
    _as(b)
    edited = client.patch(f"/api/v1/suites/{sid}", json={"name": "x"})
    assert edited.status_code == 200
    deleted = client.delete(f"/api/v1/suites/{sid}")
    assert deleted.status_code == 403
    # An editor is below the delete's 'admin' minimum, so the counts are denied too.
    impact = client.get(f"/api/v1/suites/{sid}/deletion_impact")
    assert impact.status_code == 403


def test_workspace_admin_can_delete(
    client: TestClient, db_session: Any, make_workspace_admin: Callable[..., None]
) -> None:
    # The non-owner admin is now the workspace-admin (ADR 0027), implicit on every
    # suite — they see `admin` and can delete a suite they don't own.
    _owner, b, _e, sid = _owner_b_e_suite(db_session)
    make_workspace_admin(b.email)
    _as(b)  # b owns nothing, has no share — only the allowlist makes them admin
    resp = client.get(f"/api/v1/suites/{sid}")
    assert resp.json()["my_permission"] == "admin"
    impact = client.get(f"/api/v1/suites/{sid}/deletion_impact")
    assert impact.status_code == 200
    deleted = client.delete(f"/api/v1/suites/{sid}")
    assert deleted.status_code == 204


def test_workspace_admin_sees_all_suites(
    client: TestClient, db_session: Any, make_workspace_admin: Callable[..., None]
) -> None:
    # A workspace-admin's list spans every suite (ADR 0027 option a), each stamped
    # `admin` — even a suite they neither own nor are shared on.
    _owner, b, _e, sid = _owner_b_e_suite(db_session)
    make_workspace_admin(b.email)
    _as(b)
    listed = {s["id"]: s["my_permission"] for s in client.get("/api/v1/suites").json()}
    assert sid in listed and listed[sid] == "admin"


def test_owner_sees_owner_permission(client: TestClient, db_session: Any) -> None:
    owner, _b, _e, sid = _owner_b_e_suite(db_session)
    _as(owner)
    got = client.get(f"/api/v1/suites/{sid}")
    assert got.json()["my_permission"] == "owner"
    # And the list stamps it too (batch path).
    listed = {s["id"]: s["my_permission"] for s in client.get("/api/v1/suites").json()}
    assert listed[sid] == "owner"


def test_outsider_sees_404_everywhere(client: TestClient, db_session: Any) -> None:
    _owner, _b, e, sid = _owner_b_e_suite(db_session)
    _as(e)
    resp = client.get(f"/api/v1/suites/{sid}")
    assert resp.status_code == 404
    patched = client.patch(f"/api/v1/suites/{sid}", json={"name": "x"})
    assert patched.status_code == 404
    deleted = client.delete(f"/api/v1/suites/{sid}")
    assert deleted.status_code == 404
    # No-access is indistinguishable from not-existing (404-no-leak), same as delete.
    impact = client.get(f"/api/v1/suites/{sid}/deletion_impact")
    assert impact.status_code == 404


def test_list_is_scoped_to_accessible_suites(client: TestClient, db_session: Any) -> None:
    owner, b, _e, owner_sid = _owner_b_e_suite(db_session)
    # B owns their own suite on the same connection (connections aren't access-gated)
    conn_id = db_session.get(Suite, uuid.UUID(owner_sid)).connection_id
    _as(b)
    b_sid = client.post(
        "/api/v1/suites", json={"name": "b-suite", "connection_id": str(conn_id)}
    ).json()["id"]
    # B sees only their own suite, not the owner's
    resp = client.get("/api/v1/suites")
    assert {s["id"] for s in resp.json()} == {b_sid}
    # once shared, the owner's suite appears for B too
    _share(client, owner, owner_sid, b, "view")
    _as(b)
    resp = client.get("/api/v1/suites")
    assert {s["id"] for s in resp.json()} == {b_sid, owner_sid}


# ───────────────────────── export / import ─────────────────────────


def _suite_with_checks(client: TestClient, db_session: Any) -> str:
    """A dev-owned suite with two checks (one thresholded, one plain)."""
    conn = _connection(db_session)
    sid = client.post("/api/v1/suites", json=_payload(conn.id, name="src")).json()["id"]
    db_session.add_all(
        [
            Check(
                suite_id=uuid.UUID(sid),
                name="rowcount",
                expectation_type="expect_table_row_count_to_be_between",
                kind="expectation",
                config={"min_value": 1},
                warn_threshold=Decimal("5"),
                fail_threshold=Decimal("7.5"),
            ),
            Check(
                suite_id=uuid.UUID(sid),
                name="notnull",
                expectation_type="expect_column_values_to_not_be_null",
                config={"column": "id"},
            ),
        ]
    )
    db_session.commit()
    return str(sid)


def _check_set(checks: list[dict[str, Any]]) -> set[tuple[Any, ...]]:
    """Order-independent, representation-independent view of a document's checks."""
    return {
        (
            c["name"],
            c["kind"],
            c["expectation_type"],
            tuple(sorted(c["config"].items())),
            None if c["warn_threshold"] is None else Decimal(str(c["warn_threshold"])),
            None if c["fail_threshold"] is None else Decimal(str(c["fail_threshold"])),
            None if c["critical_threshold"] is None else Decimal(str(c["critical_threshold"])),
        )
        for c in checks
    }


def test_export_returns_document_without_db_identity(client: TestClient, db_session: Any) -> None:
    sid = _suite_with_checks(client, db_session)
    doc = client.get(f"/api/v1/suites/{sid}/export")
    assert doc.status_code == 200
    body = doc.json()
    assert body["version"] == 1
    assert body["name"] == "src"
    # no DB identity leaks into the portable document
    assert "id" not in body and "connection_id" not in body and "created_by" not in body
    assert len(body["checks"]) == 2
    for c in body["checks"]:
        assert "id" not in c and "suite_id" not in c
    # thresholds survive the trip (exact, regardless of number/string encoding)
    rowcount = next(c for c in body["checks"] if c["name"] == "rowcount")
    assert Decimal(str(rowcount["fail_threshold"])) == Decimal("7.5")


def test_export_requires_view_access(client: TestClient, db_session: Any) -> None:
    _owner, _b, e, sid = _owner_b_e_suite(db_session)
    _as(e)
    resp = client.get(f"/api/v1/suites/{sid}/export")
    assert resp.status_code == 404


def test_import_creates_owned_suite_with_checks(client: TestClient, db_session: Any) -> None:
    src = _suite_with_checks(client, db_session)
    document = client.get(f"/api/v1/suites/{src}/export").json()
    target = _connection(db_session)

    resp = client.post(
        "/api/v1/suites/import",
        json={"connection_id": str(target.id), "document": document},
    )
    assert resp.status_code == 201
    new = resp.json()
    assert new["id"] != src  # a fresh suite, not the source
    assert new["connection_id"] == str(target.id)  # bound to the chosen connection
    assert new["created_by"] is not None  # owned by the importer (dev user)
    # checks were recreated
    persisted = db_session.scalars(
        select(Check).where(Check.suite_id == uuid.UUID(new["id"]))
    ).all()
    assert {c.name for c in persisted} == {"rowcount", "notnull"}


def test_export_import_round_trips(client: TestClient, db_session: Any) -> None:
    src = _suite_with_checks(client, db_session)
    document = client.get(f"/api/v1/suites/{src}/export").json()
    target = _connection(db_session)

    new_id = client.post(
        "/api/v1/suites/import",
        json={"connection_id": str(target.id), "document": document},
    ).json()["id"]
    reexported = client.get(f"/api/v1/suites/{new_id}/export").json()

    assert reexported["name"] == document["name"]
    assert reexported["description"] == document["description"]
    assert _check_set(reexported["checks"]) == _check_set(document["checks"])


def test_export_carries_the_dq_dimension(client: TestClient, db_session: Any) -> None:
    """ADR 0038 §6 — a document that dropped the dimension would silently
    reclassify every check on import.
    """
    src = _suite_with_checks(client, db_session)
    document = client.get(f"/api/v1/suites/{src}/export").json()
    assert all("dimension" in c for c in document["checks"])


def test_import_derives_the_dimension_when_a_document_omits_it(
    client: TestClient, db_session: Any
) -> None:
    """An OLDER export has no `dimension` key at all. It must derive, exactly as if
    freshly authored — importing a whole suite as unclassified would poison the
    #889 coverage view with a gap that isn't real.
    """
    src = _suite_with_checks(client, db_session)
    document = client.get(f"/api/v1/suites/{src}/export").json()
    for c in document["checks"]:
        c.pop("dimension", None)  # simulate a pre-ADR-0038 document
    target = _connection(db_session)

    new_id = client.post(
        "/api/v1/suites/import",
        json={"connection_id": str(target.id), "document": document},
    ).json()["id"]

    checks = client.get(f"/api/v1/suites/{new_id}/checks").json()
    assert checks, "fixture must have checks for this to mean anything"
    derived = {c["expectation_type"]: c["dimension"] for c in checks}
    assert derived.get("expect_column_values_to_not_be_null") == "completeness"


def test_import_preserves_an_overridden_dimension(client: TestClient, db_session: Any) -> None:
    """A user's override must survive the round trip — otherwise export/import
    silently reverts every deliberate reclassification to the derived guess.
    """
    src = _suite_with_checks(client, db_session)
    document = client.get(f"/api/v1/suites/{src}/export").json()
    for c in document["checks"]:
        c["dimension"] = "accuracy"  # never a derived value for these types
    target = _connection(db_session)

    new_id = client.post(
        "/api/v1/suites/import",
        json={"connection_id": str(target.id), "document": document},
    ).json()["id"]

    checks = client.get(f"/api/v1/suites/{new_id}/checks").json()
    assert {c["dimension"] for c in checks} == {"accuracy"}


def test_import_preserves_an_explicitly_unclassified_check(
    client: TestClient, db_session: Any
) -> None:
    """The null must round-trip, not derive."""
    src = _suite_with_checks(client, db_session)
    document = client.get(f"/api/v1/suites/{src}/export").json()
    for c in document["checks"]:
        c["dimension"] = None  # a derivable type, explicitly unclassified
    target = _connection(db_session)

    new_id = client.post(
        "/api/v1/suites/import",
        json={"connection_id": str(target.id), "document": document},
    ).json()["id"]

    checks = client.get(f"/api/v1/suites/{new_id}/checks").json()
    assert checks
    assert {c["dimension"] for c in checks} == {None}


def _suite_with_anomaly_check(client: TestClient, db_session: Any) -> str:
    conn = _connection(db_session)
    sid = client.post("/api/v1/suites", json=_payload(conn.id, name="anom")).json()["id"]
    db_session.add(
        Check(
            suite_id=uuid.UUID(sid),
            name="volume anomaly",
            kind="anomaly",
            expectation_type="monitor:anomaly",
            config={"target_metric": "row_count", "window": 21, "seasonality": True},
            fail_threshold=Decimal("3"),
        )
    )
    db_session.commit()
    return str(sid)


def test_import_leaves_an_anomaly_check_unclassified_when_the_key_is_absent(
    client: TestClient, db_session: Any
) -> None:
    """ADR 0038: `anomaly` is deliberately NOT in the derivation map — its honest dimension depends
    on the target metric (completeness for row_count, timeliness for freshness age), which
    derivation keys (expectation_type, kind) cannot see. So an import that omits the key must
    still land NULL — a coverage gap, not a confident guess.
    """
    src = _suite_with_anomaly_check(client, db_session)
    document = client.get(f"/api/v1/suites/{src}/export").json()
    assert document["checks"][0]["dimension"] is None  # nothing was derived on create
    for c in document["checks"]:
        c.pop("dimension", None)
    target = _connection(db_session)
    new_id = client.post(
        "/api/v1/suites/import",
        json={"connection_id": str(target.id), "document": document},
    ).json()["id"]
    checks = client.get(f"/api/v1/suites/{new_id}/checks").json()
    assert [c["dimension"] for c in checks] == [None]


def test_import_preserves_an_anomaly_checks_explicit_dimension(
    client: TestClient, db_session: Any
) -> None:
    """Underivable is not unclassifiable — an author's choice must survive."""
    src = _suite_with_anomaly_check(client, db_session)
    document = client.get(f"/api/v1/suites/{src}/export").json()
    document["checks"][0]["dimension"] = "completeness"
    target = _connection(db_session)
    new_id = client.post(
        "/api/v1/suites/import",
        json={"connection_id": str(target.id), "document": document},
    ).json()["id"]
    checks = client.get(f"/api/v1/suites/{new_id}/checks").json()
    assert [c["dimension"] for c in checks] == ["completeness"]


def test_import_round_trips_an_anomaly_checks_config(client: TestClient, db_session: Any) -> None:
    src = _suite_with_anomaly_check(client, db_session)
    document = client.get(f"/api/v1/suites/{src}/export").json()
    target = _connection(db_session)
    new_id = client.post(
        "/api/v1/suites/import",
        json={"connection_id": str(target.id), "document": document},
    ).json()["id"]
    (check,) = client.get(f"/api/v1/suites/{new_id}/checks").json()
    assert check["kind"] == "anomaly"
    assert check["config"] == {"target_metric": "row_count", "window": 21, "seasonality": True}


def test_import_validates_an_anomaly_checks_config(client: TestClient, db_session: Any) -> None:
    """Import routes every monitor kind through the SAME author-time gate, so a
    document can't smuggle in a config the editor would refuse — validation is
    atomic, so nothing is written.
    """
    src = _suite_with_anomaly_check(client, db_session)
    document = client.get(f"/api/v1/suites/{src}/export").json()
    document["checks"][0]["config"] = {"target_metric": "not_a_metric"}
    target = _connection(db_session)
    resp = client.post(
        "/api/v1/suites/import",
        json={"connection_id": str(target.id), "document": document},
    )
    assert resp.status_code == 422


def test_import_rejects_an_anomaly_check_without_a_threshold(
    client: TestClient, db_session: Any
) -> None:
    """The silent-green guard applies on import too — otherwise a document is a way around it."""
    src = _suite_with_anomaly_check(client, db_session)
    document = client.get(f"/api/v1/suites/{src}/export").json()
    document["checks"][0]["fail_threshold"] = None
    document["checks"][0]["critical_threshold"] = None
    target = _connection(db_session)
    resp = client.post(
        "/api/v1/suites/import",
        json={"connection_id": str(target.id), "document": document},
    )
    assert resp.status_code == 422


def test_import_rejects_a_non_canonical_dimension(client: TestClient, db_session: Any) -> None:
    src = _suite_with_checks(client, db_session)
    document = client.get(f"/api/v1/suites/{src}/export").json()
    document["checks"][0]["dimension"] = "not_a_dimension"
    target = _connection(db_session)
    resp = client.post(
        "/api/v1/suites/import",
        json={"connection_id": str(target.id), "document": document},
    )
    assert resp.status_code == 422


def test_import_unknown_connection_returns_422(client: TestClient, db_session: Any) -> None:
    src = _suite_with_checks(client, db_session)
    document = client.get(f"/api/v1/suites/{src}/export").json()
    resp = client.post(
        "/api/v1/suites/import",
        json={"connection_id": str(uuid.uuid4()), "document": document},
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "suite_import_connection_invalid"


def test_import_onto_orchestration_connection_rejected(client: TestClient, db_session: Any) -> None:
    # A suite document can't be imported onto an ADF/Airflow connection (#242).
    src = _suite_with_checks(client, db_session)
    document = client.get(f"/api/v1/suites/{src}/export").json()
    target = _orchestration_connection(db_session, "airflow")
    resp = client.post(
        "/api/v1/suites/import",
        json={"connection_id": str(target.id), "document": document},
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "suite_import_connection_invalid"


def test_import_unknown_version_returns_422(client: TestClient, db_session: Any) -> None:
    target = _connection(db_session)
    resp = client.post(
        "/api/v1/suites/import",
        json={
            "connection_id": str(target.id),
            "document": {"version": 999, "name": "x", "description": None, "checks": []},
        },
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "suite_import_invalid"


def test_import_unsupported_kind_is_atomic(client: TestClient, db_session: Any) -> None:
    target = _connection(db_session)
    before = db_session.scalar(select(func.count()).select_from(Suite))
    resp = client.post(
        "/api/v1/suites/import",
        json={
            "connection_id": str(target.id),
            "document": {
                "name": "x",
                "checks": [
                    {"name": "ok", "expectation_type": "expect_table_row_count_to_be_between"},
                    {
                        "name": "bad",
                        "kind": "freshness",
                        "expectation_type": "expect_column_max_to_be_between",
                    },
                ],
            },
        },
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "check_config_invalid"
    # the valid check + suite must NOT have been written (validated before any write)
    after = db_session.scalar(select(func.count()).select_from(Suite))
    assert after == before


def test_import_rejects_inverted_thresholds_and_is_atomic(
    client: TestClient, db_session: Any
) -> None:
    # #568: import must not persist what a direct POST would reject — the same validator
    # (`check_service.validate_threshold_ordering`) is wired into `suite_io_service.import_suite`.
    target = _connection(db_session)
    before = db_session.scalar(select(func.count()).select_from(Suite))
    resp = client.post(
        "/api/v1/suites/import",
        json={
            "connection_id": str(target.id),
            "document": {
                "name": "smuggled-thresholds",
                "checks": [
                    {
                        "name": "inverted",
                        "expectation_type": "expect_column_values_to_not_be_null",
                        "config": {"column": "id"},
                        "warn_threshold": 90,
                        "fail_threshold": 50,
                        "critical_threshold": 10,
                    }
                ],
            },
        },
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "check_config_invalid"
    after = db_session.scalar(select(func.count()).select_from(Suite))
    assert after == before
    names = [s["name"] for s in client.get("/api/v1/suites").json()]
    assert "smuggled-thresholds" not in names


def test_import_rejects_thresholds_on_an_unbanded_set_relation(
    client: TestClient, db_session: Any
) -> None:
    # A document must not smuggle in a threshold a direct POST refuses.
    target = _connection(db_session)
    resp = client.post(
        "/api/v1/suites/import",
        json={
            "connection_id": str(target.id),
            "document": {
                "name": "smuggled-unbanded-threshold",
                "checks": [
                    {
                        "name": "distinct set",
                        "expectation_type": "expect_column_distinct_values_to_be_in_set",
                        "config": {"column": "status", "value_set": ["a"]},
                        "warn_threshold": 5,
                        "fail_threshold": None,
                        "critical_threshold": None,
                    }
                ],
            },
        },
    )
    assert resp.status_code == 422
    assert "can never fire" in resp.json()["error"]["message"]
    names = [s["name"] for s in client.get("/api/v1/suites").json()]
    assert "smuggled-unbanded-threshold" not in names


# ───────────────────────── column profiler ─────────────────────────


class _FakeMappings:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    def one(self) -> dict[str, Any]:
        return self._rows[0]

    def __iter__(self) -> Iterator[dict[str, Any]]:
        return iter(self._rows)


class _FakeResult:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    def mappings(self) -> _FakeMappings:
        return _FakeMappings(self._rows)


_BATCH_SUBQUERY_RE = re.compile(r"WHERE (\S+) IS NOT NULL.*?\) AS dq_top_(\d+)", re.S)
_FILTERED_COLUMN_RE = re.compile(r"WHERE (\S+) IS NOT NULL")


class _FakeConn:
    """Routes the aggregate query vs the top-values query by SQL text."""

    # A real Connection exposes `.dialect` (the engine's) — `_table`/`core_table` need it whenever
    # `catalog` is given (#936), so the fake carries a stand-in too.
    dialect = DefaultDialect()

    def __init__(self, aggregate: dict[str, Any], tops: dict[str, list[dict[str, Any]]]) -> None:
        self._aggregate = aggregate
        self._tops = tops
        self.executed: list[str] = []
        self.rollbacks = 0

    def rollback(self) -> None:
        # A real Connection exposes this; `_recover_transaction` calls it before
        # any per-column retry (#327 review, P1) and the count is what proves it.
        self.rollbacks += 1

    def execute(self, clause: Any) -> _FakeResult:
        # Core statements render the column unquoted in str(); route the
        # aggregate query by its row_count label, top-values by column name.
        sql = str(clause)
        self.executed.append(sql)
        if "row_count" in sql:
            return _FakeResult([self._aggregate])
        if "dq_ranks" in sql:
            return _FakeResult(self._batched_rows(sql))
        for col in _FILTERED_COLUMN_RE.findall(sql):
            rows = self._tops.get(col.strip('"`'))
            if rows is not None:
                # The per-column query labels its output dq_value/dq_freq (#327
                # review, P2); `_top_values_per_column` maps those back.
                return _FakeResult([{"dq_value": r["value"], "dq_freq": r["freq"]} for r in rows])
        return _FakeResult([])

    def _batched_rows(self, sql: str) -> list[dict[str, Any]]:
        """Emulate the batched rank-join: read each ``dq_top_<i>`` derived table's
        column out of the rendered SQL, then emit one row per rank with every
        column's value at that rank — NULL past a column's own length, which is
        what the LEFT JOIN produces and what the reader must not mistake for data.
        """
        slots = {
            int(index): rendered.strip('"`') for rendered, index in _BATCH_SUBQUERY_RE.findall(sql)
        }
        entries = {slot: self._tops.get(name, []) for slot, name in slots.items()}
        rows: list[dict[str, Any]] = []
        for rank in range(1, max((len(e) for e in entries.values()), default=0) + 1):
            row: dict[str, Any] = {"rn": rank}
            for slot, column_entries in entries.items():
                entry = column_entries[rank - 1] if rank <= len(column_entries) else None
                row[f"v_{slot}"] = entry["value"] if entry else None
                row[f"f_{slot}"] = entry["freq"] if entry else None
            rows.append(row)
        return rows


def _patch_conn(
    monkeypatch: pytest.MonkeyPatch,
    aggregate: dict[str, Any],
    tops: dict[str, list[dict[str, Any]]],
) -> _FakeConn:
    """Patch the connection seam and hand back the fake, so a caller can assert
    on `executed` (how many round-trips the profile actually cost — #327).
    """
    conn = _FakeConn(aggregate, tops)

    @contextmanager
    def fake_open(connection: Any, secret_store: Any) -> Iterator[_FakeConn]:
        yield conn

    monkeypatch.setattr(profile_service, "_open_connection", fake_open)
    return conn


def _typed_connection(
    db_session: Any, ctype: str, config: dict[str, Any], *, secret_ref: str | None = "kv-test"
) -> Connection:
    owner = User(aad_object_id=uuid.uuid4().hex, email=f"{ctype}-{uuid.uuid4().hex[:8]}@ex")
    db_session.add(owner)
    db_session.flush()
    conn = Connection(
        name=f"{ctype}-{uuid.uuid4().hex[:8]}",
        type=ctype,
        env="dev",
        config=config,
        secret_ref=secret_ref,
        created_by=owner.id,
    )
    db_session.add(conn)
    db_session.commit()
    return conn


def _patch_dataframe(monkeypatch: pytest.MonkeyPatch, frame: pd.DataFrame) -> None:
    def fake_read(
        connection: Any, *, path: str, file_format: str, columns: list[str], secret_store: Any
    ) -> pd.DataFrame:
        return frame

    monkeypatch.setattr(profile_service, "_read_dataframe", fake_read)


def test_profile_returns_column_stats(
    client: TestClient, db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = _connection(db_session)
    sid = client.post("/api/v1/suites", json=_payload(conn.id)).json()["id"]
    _patch_conn(
        monkeypatch,
        aggregate={
            "row_count": 100,
            "nulls_0": 25,
            "distinct_0": 4,
            "min_0": 1,
            "max_0": 9,
            "nulls_1": 0,
            "distinct_1": 2,
            "min_1": "a",
            "max_1": "z",
        },
        tops={
            "amount": [{"value": 9, "freq": 40}],
            "status": [{"value": "a", "freq": 60}, {"value": "z", "freq": 40}],
        },
    )
    resp = client.post(
        f"/api/v1/suites/{sid}/profile",
        json={"table": "orders", "schema": "public", "columns": ["amount", "status"], "top_n": 5},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["table"] == "orders" and body["schema"] == "public"
    assert body["row_count"] == 100
    amount = next(c for c in body["columns"] if c["column"] == "amount")
    assert amount["null_count"] == 25 and amount["null_fraction"] == 0.25
    assert amount["distinct_count"] == 4 and amount["min_value"] == 1 and amount["max_value"] == 9
    assert amount["top_values"] == [{"value": 9, "count": 40}]
    status = next(c for c in body["columns"] if c["column"] == "status")
    assert status["top_values"][0] == {"value": "a", "count": 60}


def test_profile_costs_two_round_trips_regardless_of_column_count(
    client: TestClient, db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#327: the profile is 1 aggregate + 1 batched top-values query, not 1 + N."""
    columns = [f"c{i}" for i in range(12)]
    aggregate: dict[str, Any] = {"row_count": 10}
    for i in range(len(columns)):
        aggregate |= {f"nulls_{i}": 0, f"distinct_{i}": 1, f"min_{i}": i, f"max_{i}": i}
    conn = _connection(db_session)
    sid = client.post("/api/v1/suites", json=_payload(conn.id)).json()["id"]
    fake = _patch_conn(
        monkeypatch,
        aggregate=aggregate,
        tops={col: [{"value": col, "freq": 1}] for col in columns},
    )
    resp = client.post(
        f"/api/v1/suites/{sid}/profile",
        json={"table": "orders", "schema": "public", "columns": columns, "top_n": 5},
    )
    assert resp.status_code == 200
    assert [c["top_values"] for c in resp.json()["columns"]] == [
        [{"value": col, "count": 1}] for col in columns
    ]
    assert len(fake.executed) == 2


def test_profile_chunks_the_batch_beyond_the_column_cap(
    client: TestClient, db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Past `_TOP_VALUES_BATCH` columns the batch splits — still O(columns/batch)
    round-trips, not O(columns), and every column still comes back.
    """
    monkeypatch.setattr(profile_service, "_TOP_VALUES_BATCH", 2)
    columns = [f"c{i}" for i in range(5)]
    aggregate: dict[str, Any] = {"row_count": 10}
    for i in range(len(columns)):
        aggregate |= {f"nulls_{i}": 0, f"distinct_{i}": 1, f"min_{i}": i, f"max_{i}": i}
    conn = _connection(db_session)
    sid = client.post("/api/v1/suites", json=_payload(conn.id)).json()["id"]
    fake = _patch_conn(
        monkeypatch,
        aggregate=aggregate,
        tops={col: [{"value": col, "freq": 1}] for col in columns},
    )
    resp = client.post(
        f"/api/v1/suites/{sid}/profile",
        json={"table": "orders", "schema": "public", "columns": columns, "top_n": 5},
    )
    assert resp.status_code == 200
    assert [c["top_values"] for c in resp.json()["columns"]] == [
        [{"value": col, "count": 1}] for col in columns
    ]
    # 1 aggregate + ceil(5 / 2) batches
    assert len(fake.executed) == 1 + 3


def test_profile_falls_back_to_per_column_when_the_batched_query_fails(
    client: TestClient, db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The mandated fallback (#327): a dialect that refuses the batched form must
    degrade to the pre-#327 per-column path, not fail the profile.
    """
    columns = ["amount", "status"]
    fake = _patch_conn(
        monkeypatch,
        aggregate={
            "row_count": 100,
            "nulls_0": 0,
            "distinct_0": 1,
            "min_0": 1,
            "max_0": 9,
            "nulls_1": 0,
            "distinct_1": 1,
            "min_1": "a",
            "max_1": "z",
        },
        tops={"amount": [{"value": 9, "freq": 40}], "status": [{"value": "a", "freq": 60}]},
    )
    inner = fake.execute

    def refuse_batched(clause: Any) -> Any:
        result = inner(clause)
        if "dq_ranks" in str(clause):
            raise OperationalError(
                "this dialect will not LIMIT inside a derived table", {}, Exception("nope")
            )
        return result

    monkeypatch.setattr(fake, "execute", refuse_batched)
    conn = _connection(db_session)
    sid = client.post("/api/v1/suites", json=_payload(conn.id)).json()["id"]
    resp = client.post(
        f"/api/v1/suites/{sid}/profile",
        json={"table": "orders", "schema": "public", "columns": columns, "top_n": 5},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["columns"][0]["top_values"] == [{"value": 9, "count": 40}]
    assert body["columns"][1]["top_values"] == [{"value": "a", "count": 60}]
    # aggregate + the refused batch + one query per column
    assert len(fake.executed) == 2 + len(columns)
    # The aborted-transaction guard fired before the retry (#327 review, P1) —
    # without it the per-column queries run on a dead transaction on Postgres.
    assert fake.rollbacks == 1


def test_profile_falls_back_only_for_the_chunk_that_failed(
    client: TestClient, db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#327 review, P5: one bad chunk must not discard the chunks that worked."""
    monkeypatch.setattr(profile_service, "_TOP_VALUES_BATCH", 2)
    columns = [f"c{i}" for i in range(6)]
    aggregate: dict[str, Any] = {"row_count": 10}
    for i in range(len(columns)):
        aggregate |= {f"nulls_{i}": 0, f"distinct_{i}": 1, f"min_{i}": i, f"max_{i}": i}
    fake = _patch_conn(
        monkeypatch,
        aggregate=aggregate,
        tops={col: [{"value": col, "freq": 1}] for col in columns},
    )
    inner = fake.execute
    seen_batches = 0

    def refuse_second_batch(clause: Any) -> Any:
        nonlocal seen_batches
        if "dq_ranks" in str(clause):
            seen_batches += 1
            if seen_batches == 2:
                fake.executed.append(str(clause))
                raise OperationalError("chunk 2 upset the planner", {}, Exception("nope"))
        return inner(clause)

    monkeypatch.setattr(fake, "execute", refuse_second_batch)
    conn = _connection(db_session)
    sid = client.post("/api/v1/suites", json=_payload(conn.id)).json()["id"]
    resp = client.post(
        f"/api/v1/suites/{sid}/profile",
        json={"table": "orders", "schema": "public", "columns": columns, "top_n": 5},
    )
    assert resp.status_code == 200
    # Every column still profiled — the failed chunk's via the per-column path.
    assert [c["top_values"] for c in resp.json()["columns"]] == [
        [{"value": col, "count": 1}] for col in columns
    ]
    # 1 aggregate + 3 batched attempts + 2 per-column retries for the failed
    # chunk only. All-or-nothing recovery would be 1 + 3 + 6.
    assert len(fake.executed) == 1 + 3 + 2
    assert fake.rollbacks == 1


def test_profile_invalid_column_returns_422(client: TestClient, db_session: Any) -> None:
    conn = _connection(db_session)
    sid = client.post("/api/v1/suites", json=_payload(conn.id)).json()["id"]
    resp = client.post(
        f"/api/v1/suites/{sid}/profile",
        json={"table": "orders", "schema": "public", "columns": ["amount; DROP TABLE x"]},
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "profile_identifier_invalid"


def test_profile_unsupported_connection_type_returns_422(
    client: TestClient, db_session: Any
) -> None:
    # all four datasources are profilable now; an orchestration type (ADF) is not.
    conn = _typed_connection(db_session, "adf", {"subscription_id": "s", "factory_name": "f"})
    owner = db_session.get(User, conn.created_by)
    suite = Suite(name="adf-suite", connection_id=conn.id, created_by=conn.created_by)
    db_session.add(suite)
    db_session.commit()
    _as(owner)
    resp = client.post(
        f"/api/v1/suites/{suite.id}/profile",
        json={"table": "orders", "schema": "public", "columns": ["amount"]},
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "profile_unsupported"


def test_profile_execution_failure_returns_502(
    client: TestClient, db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = _connection(db_session)
    sid = client.post("/api/v1/suites", json=_payload(conn.id)).json()["id"]

    @contextmanager
    def boom(connection: Any, secret_store: Any) -> Iterator[Any]:
        raise RuntimeError("warehouse unreachable")
        yield  # pragma: no cover

    monkeypatch.setattr(profile_service, "_open_connection", boom)
    resp = client.post(
        f"/api/v1/suites/{sid}/profile",
        json={"table": "orders", "schema": "public", "columns": ["amount"]},
    )
    assert resp.status_code == 502
    assert resp.json()["error"]["code"] == "profile_failed"
    # the adapter exception is not echoed to the client
    assert "warehouse unreachable" not in resp.text


def test_profile_requires_edit_access(client: TestClient, db_session: Any) -> None:
    owner, b, _e, sid = _owner_b_e_suite(db_session)
    _share(client, owner, sid, b, "view")
    _as(b)
    resp = client.post(
        f"/api/v1/suites/{sid}/profile",
        json={"table": "orders", "schema": "public", "columns": ["amount"]},
    )
    assert resp.status_code == 403


def test_profile_without_schema_when_connection_has_none_returns_422(
    client: TestClient, db_session: Any
) -> None:
    # the _connection helper's config carries no "schema"; omitting it in the
    # body leaves the profiler with no schema to qualify the table → 422.
    conn = _connection(db_session)
    sid = client.post("/api/v1/suites", json=_payload(conn.id)).json()["id"]
    resp = client.post(f"/api/v1/suites/{sid}/profile", json={"table": "orders", "columns": ["c"]})
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "profile_identifier_invalid"


# ── column listing (dropdown introspection, #474) ──


class _ColumnsResult:
    """A cursor result that only exposes column names (SELECT * LIMIT 0)."""

    def __init__(self, names: list[str]) -> None:
        self._names = names

    def keys(self) -> list[str]:
        return self._names


def test_list_columns_returns_target_columns(
    client: TestClient, db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = _connection(db_session)
    sid = client.post("/api/v1/suites", json=_payload(conn.id)).json()["id"]

    class _Conn:
        dialect = DefaultDialect()

        def execute(self, clause: Any) -> _ColumnsResult:
            return _ColumnsResult(["amount", "status", "created_at"])

    @contextmanager
    def fake_open(connection: Any, secret_store: Any) -> Iterator[_Conn]:
        yield _Conn()

    monkeypatch.setattr(profile_service, "_open_connection", fake_open)
    resp = client.get(
        f"/api/v1/suites/{sid}/columns", params={"table": "orders", "schema": "public"}
    )
    assert resp.status_code == 200
    assert resp.json()["columns"] == ["amount", "status", "created_at"]


def test_list_columns_invalid_table_returns_422(client: TestClient, db_session: Any) -> None:
    conn = _connection(db_session)
    sid = client.post("/api/v1/suites", json=_payload(conn.id)).json()["id"]
    resp = client.get(
        f"/api/v1/suites/{sid}/columns",
        params={"table": "orders; DROP TABLE x", "schema": "public"},
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "profile_identifier_invalid"


def test_list_columns_requires_edit_access(client: TestClient, db_session: Any) -> None:
    owner, b, _e, sid = _owner_b_e_suite(db_session)
    _share(client, owner, sid, b, "view")
    _as(b)
    resp = client.get(f"/api/v1/suites/{sid}/columns", params={"table": "orders", "schema": "s"})
    assert resp.status_code == 403


# ── flat-file (ADLS Gen2 / S3) profiling ──


def _s3_suite(client: TestClient, db_session: Any) -> str:
    conn = _typed_connection(db_session, "s3", {"bucket": "b", "region": "us-east-1"})
    return str(client.post("/api/v1/suites", json=_payload(conn.id, name="s3-suite")).json()["id"])


def test_profile_flat_file_returns_column_stats(
    client: TestClient, db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    sid = _s3_suite(client, db_session)
    _patch_dataframe(
        monkeypatch,
        pd.DataFrame({"amount": [10, 20, 20, 20], "city": ["x", "x", "y", None]}),
    )
    resp = client.post(
        f"/api/v1/suites/{sid}/profile",
        json={"path": "data/orders.csv", "columns": ["amount", "city"], "top_n": 5},
    )
    assert resp.status_code == 200
    body = resp.json()
    # flat-file identity in the response; SQL identity absent
    assert body["path"] == "data/orders.csv" and body["file_format"] == "csv"
    assert body["table"] is None and body["schema"] is None
    assert body["row_count"] == 4
    amount = next(c for c in body["columns"] if c["column"] == "amount")
    assert amount["null_count"] == 0 and amount["distinct_count"] == 2
    assert amount["min_value"] == 10 and amount["max_value"] == 20
    assert amount["top_values"][0] == {"value": 20, "count": 3}
    city = next(c for c in body["columns"] if c["column"] == "city")
    assert city["null_count"] == 1 and city["null_fraction"] == 0.25
    assert city["min_value"] == "x" and city["max_value"] == "y"


def test_profile_flat_file_explicit_format_overrides_extension(
    client: TestClient, db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    sid = _s3_suite(client, db_session)
    _patch_dataframe(monkeypatch, pd.DataFrame({"a": [1, 2]}))
    resp = client.post(
        f"/api/v1/suites/{sid}/profile",
        json={"path": "data/blob", "file_format": "parquet", "columns": ["a"]},
    )
    assert resp.status_code == 200
    assert resp.json()["file_format"] == "parquet"


@pytest.mark.parametrize(("file_format", "status"), [("json", 201), ("xlsx", 422)])
def test_a_flat_file_target_accepts_json_and_nothing_unlisted(
    client: TestClient, db_session: Any, file_format: str, status: int
) -> None:
    conn = _typed_connection(db_session, "s3", {"bucket": "b", "region": "us-east-1"})
    resp = client.post(
        "/api/v1/suites",
        json=_payload(conn.id, target={"path": "raw/events.jsonl", "file_format": file_format}),
    )
    assert resp.status_code == status, resp.json()
    if status == 201:
        assert resp.json()["target"]["file_format"] == "json"


def test_profile_flat_file_explicit_json_format_is_accepted(
    client: TestClient, db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    sid = _s3_suite(client, db_session)
    _patch_dataframe(monkeypatch, pd.DataFrame({"a": [1, 2]}))
    resp = client.post(
        f"/api/v1/suites/{sid}/profile",
        json={"path": "data/blob", "file_format": "json", "columns": ["a"]},
    )
    assert resp.status_code == 200
    assert resp.json()["file_format"] == "json"


def test_profile_flat_file_missing_path_returns_422(client: TestClient, db_session: Any) -> None:
    sid = _s3_suite(client, db_session)
    resp = client.post(f"/api/v1/suites/{sid}/profile", json={"columns": ["a"]})
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "profile_target_invalid"


def test_profile_sql_missing_table_returns_422(client: TestClient, db_session: Any) -> None:
    # a SQL (Snowflake) connection profiled without a table → target invalid.
    conn = _connection(db_session)
    sid = client.post("/api/v1/suites", json=_payload(conn.id)).json()["id"]
    resp = client.post(f"/api/v1/suites/{sid}/profile", json={"columns": ["a"]})
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "profile_target_invalid"


# ── Unity Catalog (Databricks) profiling ──


def _uc_suite(client: TestClient, db_session: Any) -> str:
    conn = _typed_connection(
        db_session,
        "unity_catalog",
        {"workspace_url": "https://adb-1.2.azuredatabricks.net", "warehouse_id": "w1"},
    )
    return str(client.post("/api/v1/suites", json=_payload(conn.id, name="uc-suite")).json()["id"])


def test_profile_unity_catalog_returns_stats(
    client: TestClient, db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    sid = _uc_suite(client, db_session)
    # same fake conn as the Snowflake path — profile_table runs through _open_connection
    _patch_conn(
        monkeypatch,
        aggregate={"row_count": 50, "nulls_0": 5, "distinct_0": 3, "min_0": 1, "max_0": 9},
        tops={"amt": [{"value": 9, "freq": 20}]},
    )
    resp = client.post(
        f"/api/v1/suites/{sid}/profile",
        json={"catalog": "main", "schema": "sales", "table": "orders", "columns": ["amt"]},
    )
    assert resp.status_code == 200
    body = resp.json()
    # 3-level identity echoed back; flat-file identity absent
    assert body["catalog"] == "main" and body["schema"] == "sales" and body["table"] == "orders"
    assert body["path"] is None
    assert body["row_count"] == 50
    amt = body["columns"][0]
    assert amt["null_count"] == 5 and amt["min_value"] == 1
    assert amt["top_values"][0] == {"value": 9, "count": 20}


def test_profile_unity_catalog_missing_catalog_returns_422(
    client: TestClient, db_session: Any
) -> None:
    sid = _uc_suite(client, db_session)
    resp = client.post(
        f"/api/v1/suites/{sid}/profile",
        json={"schema": "sales", "table": "orders", "columns": ["amt"]},
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "profile_target_invalid"


def test_profile_unity_catalog_bad_catalog_identifier_returns_422(
    client: TestClient, db_session: Any
) -> None:
    sid = _uc_suite(client, db_session)
    resp = client.post(
        f"/api/v1/suites/{sid}/profile",
        json={"catalog": "main; DROP", "schema": "sales", "table": "orders", "columns": ["amt"]},
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "profile_identifier_invalid"


def test_profile_flat_file_unknown_format_returns_422(client: TestClient, db_session: Any) -> None:
    sid = _s3_suite(client, db_session)
    resp = client.post(
        f"/api/v1/suites/{sid}/profile", json={"path": "data/orders.xml", "columns": ["a"]}
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "profile_target_invalid"


def test_profile_flat_file_missing_column_returns_422(
    client: TestClient, db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    sid = _s3_suite(client, db_session)
    _patch_dataframe(monkeypatch, pd.DataFrame({"amount": [1, 2]}))
    resp = client.post(
        f"/api/v1/suites/{sid}/profile",
        json={"path": "data/orders.csv", "columns": ["nonexistent"]},
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "profile_column_not_found"


def test_profile_flat_file_read_failure_returns_502(
    client: TestClient, db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    sid = _s3_suite(client, db_session)

    def boom(
        connection: Any, *, path: str, file_format: str, columns: list[str], secret_store: Any
    ) -> Any:
        raise RuntimeError("bucket credentials rejected")

    monkeypatch.setattr(profile_service, "_read_dataframe", boom)
    resp = client.post(
        f"/api/v1/suites/{sid}/profile", json={"path": "data/orders.csv", "columns": ["a"]}
    )
    assert resp.status_code == 502
    assert resp.json()["error"]["code"] == "profile_failed"
    assert "bucket credentials rejected" not in resp.text


def test_profile_secret_less_connection_returns_422(client: TestClient, db_session: Any) -> None:
    # a supported connection with no stored credential is a config 422, not a 502
    conn = _typed_connection(
        db_session, "s3", {"bucket": "b", "region": "us-east-1"}, secret_ref=None
    )
    sid = client.post("/api/v1/suites", json=_payload(conn.id, name="nosec")).json()["id"]
    resp = client.post(
        f"/api/v1/suites/{sid}/profile", json={"path": "data/orders.csv", "columns": ["a"]}
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "profile_target_invalid"


def test_profile_flat_file_messy_column_degrades_not_500(
    client: TestClient, db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # an object column mixing numbers and strings (common in real CSVs) must not
    # 500 the profile — min/max degrade to null, hashable stats still computed.
    sid = _s3_suite(client, db_session)
    _patch_dataframe(monkeypatch, pd.DataFrame({"amount": [10, "N/A", 20, "N/A"]}))
    resp = client.post(
        f"/api/v1/suites/{sid}/profile",
        json={"path": "data/orders.csv", "columns": ["amount"], "top_n": 2},
    )
    assert resp.status_code == 200
    col = resp.json()["columns"][0]
    assert col["min_value"] is None and col["max_value"] is None  # uncomparable → null
    assert col["distinct_count"] == 3  # hashable → still computed
    assert col["top_values"][0] == {"value": "N/A", "count": 2}


# ── Iceberg (native pyiceberg read) profiling (#721) ──


def _iceberg_suite(
    client: TestClient, db_session: Any, *, secret_ref: str | None = "kv-test"
) -> str:
    conn = _typed_connection(
        db_session,
        "iceberg",
        {"catalog_type": "sql", "catalog_uri": "sqlite:///w"},
        secret_ref=secret_ref,
    )
    return str(
        client.post("/api/v1/suites", json=_payload(conn.id, name="iceberg-suite")).json()["id"]
    )


def _patch_iceberg_read(
    monkeypatch: pytest.MonkeyPatch, frame: pd.DataFrame, captured: dict[str, Any] | None = None
) -> None:
    # Patch the profile-service read seam (which resolves config+secret), mirroring
    # the flat-file `_read_dataframe` patch — so the test never touches a live store.
    def fake(
        connection: Any, *, identifier: str, columns: list[str], secret_store: Any
    ) -> pd.DataFrame:
        if captured is not None:
            captured["identifier"] = identifier
        return frame

    monkeypatch.setattr(profile_service, "_read_iceberg_dataframe", fake)


def test_profile_iceberg_returns_stats(
    client: TestClient, db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    sid = _iceberg_suite(client, db_session)
    captured: dict[str, Any] = {}
    _patch_iceberg_read(
        monkeypatch,
        pd.DataFrame({"amount": [10, 20, 20, 20], "city": ["x", "x", "y", None]}),
        captured,
    )
    resp = client.post(
        f"/api/v1/suites/{sid}/profile",
        json={"table": "orders", "namespace": "sales", "columns": ["amount", "city"], "top_n": 5},
    )
    assert resp.status_code == 200
    body = resp.json()
    # identity is the folded namespace.table; SQL/flat-file identity absent
    assert body["table"] == "sales.orders"
    assert body["path"] is None and body["catalog"] is None and body["schema"] is None
    assert body["row_count"] == 4
    assert captured["identifier"] == "sales.orders"  # namespace round-trips to the read seam
    amount = next(c for c in body["columns"] if c["column"] == "amount")
    assert amount["distinct_count"] == 2 and amount["top_values"][0] == {"value": 20, "count": 3}
    city = next(c for c in body["columns"] if c["column"] == "city")
    assert city["null_count"] == 1 and city["null_fraction"] == 0.25


def test_profile_iceberg_missing_table_returns_422(client: TestClient, db_session: Any) -> None:
    sid = _iceberg_suite(client, db_session)
    resp = client.post(f"/api/v1/suites/{sid}/profile", json={"columns": ["a"]})
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "profile_target_invalid"


def test_profile_iceberg_credential_less_connection_profiles(
    client: TestClient, db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # ACCEPTANCE (#721): an iceberg connection with NO stored credential profiles successfully (no
    # 422) — the secret-less guard that 422s every other type is relaxed for iceberg.
    sid = _iceberg_suite(client, db_session, secret_ref=None)
    _patch_iceberg_read(monkeypatch, pd.DataFrame({"amount": [1, 2, 3]}))
    resp = client.post(
        f"/api/v1/suites/{sid}/profile", json={"table": "orders", "columns": ["amount"]}
    )
    # No 422 despite the missing credential — resolve_profiler exempts iceberg.
    assert resp.status_code == 200
    assert resp.json()["table"] == "orders" and resp.json()["row_count"] == 3


def test_profile_iceberg_read_failure_returns_502(
    client: TestClient, db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    sid = _iceberg_suite(client, db_session)

    def boom(connection: Any, *, identifier: str, columns: list[str], secret_store: Any) -> Any:
        raise RuntimeError("catalog credentials rejected")

    monkeypatch.setattr(profile_service, "_read_iceberg_dataframe", boom)
    resp = client.post(f"/api/v1/suites/{sid}/profile", json={"table": "orders", "columns": ["a"]})
    assert resp.status_code == 502
    assert resp.json()["error"]["code"] == "profile_failed"
    assert "catalog credentials rejected" not in resp.text  # adapter exception not echoed


def test_list_columns_iceberg_returns_schema_names(
    client: TestClient, db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    sid = _iceberg_suite(client, db_session)
    captured: dict[str, Any] = {}

    def fake(connection: Any, *, identifier: str, secret_store: Any) -> list[str]:
        captured["identifier"] = identifier
        return ["id", "amount", "city"]

    monkeypatch.setattr(profile_service, "_list_iceberg_columns", fake)
    resp = client.get(
        f"/api/v1/suites/{sid}/columns", params={"table": "orders", "namespace": "sales"}
    )
    assert resp.status_code == 200
    assert resp.json()["columns"] == ["id", "amount", "city"]
    assert captured["identifier"] == "sales.orders"  # namespace round-trips


# ───────────────────────── column policy (#415) ────────────────────


def _new_suite(client: TestClient, db_session: Any) -> str:
    conn = _connection(db_session)
    return str(client.post("/api/v1/suites", json=_payload(conn.id)).json()["id"])


def test_column_policy_defaults_empty(client: TestClient, db_session: Any) -> None:
    sid = _new_suite(client, db_session)
    body = client.get(f"/api/v1/suites/{sid}/column-policy").json()
    assert body == {
        "identifier_column": None,
        "pii_columns": [],
        # Fail-closed is off unless asked for (G3 / #433) — the default must stay
        # visible in the payload so an operator can see which mode they are in.
        "require_classification": False,
    }


def test_column_policy_put_sets_and_reads_back(client: TestClient, db_session: Any) -> None:
    sid = _new_suite(client, db_session)
    resp = client.put(
        f"/api/v1/suites/{sid}/column-policy",
        json={"identifier_column": "ORDER_NUMBER", "pii_columns": ["EMAIL", "EMAIL", ""]},
    )
    assert resp.status_code == 200
    # de-duped + blanks dropped
    assert resp.json() == {
        "identifier_column": "ORDER_NUMBER",
        "pii_columns": ["EMAIL"],
        "require_classification": False,
    }
    # reflected on GET and on the suite read
    resp = client.get(f"/api/v1/suites/{sid}/column-policy")
    assert resp.json()["identifier_column"] == ("ORDER_NUMBER")
    resp = client.get(f"/api/v1/suites/{sid}")
    assert resp.json()["column_policy"]["identifier_column"] == ("ORDER_NUMBER")


def test_column_policy_identifier_cannot_be_pii_422(client: TestClient, db_session: Any) -> None:
    sid = _new_suite(client, db_session)
    resp = client.put(
        f"/api/v1/suites/{sid}/column-policy",
        json={"identifier_column": "EMAIL", "pii_columns": ["EMAIL"]},
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "column_policy_invalid"


def test_column_policy_rejects_pii_identifier_422(client: TestClient, db_session: Any) -> None:
    # A shown locator must be non-PII: an email/account_number identifier is rejected.
    sid = _new_suite(client, db_session)
    for bad in ("EMAIL", "account_number"):
        resp = client.put(
            f"/api/v1/suites/{sid}/column-policy",
            json={"identifier_column": bad, "pii_columns": []},
        )
        assert resp.status_code == 422
        assert resp.json()["error"]["code"] == "column_policy_invalid"


def test_column_policy_suggest_profiles_and_classifies(
    client: TestClient, db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from backend.app.services import profile_service
    from backend.app.services.profile_service import ColumnProfile, ProfileResult

    # Patch the profile_service module the suites router calls (imported there as
    # `profile`); patching the module attribute reaches the same object.
    sid = _new_suite(client, db_session)
    monkeypatch.setattr(profile_service, "list_columns", lambda *a, **k: ["ORDER_NUMBER", "EMAIL"])

    def _fake_profile(*a: Any, **k: Any) -> ProfileResult:
        return ProfileResult(
            row_count=2,
            columns=[
                ColumnProfile(
                    "ORDER_NUMBER", 0, 0.0, 2, None, None, [{"value": "O-1", "count": 1}]
                ),
                ColumnProfile("EMAIL", 0, 0.0, 2, None, None, [{"value": "a@x.com", "count": 1}]),
            ],
        )

    monkeypatch.setattr(profile_service, "profile_connection", _fake_profile)
    body = client.post(
        f"/api/v1/suites/{sid}/column-policy/suggest", json={"table": "ORDERS", "schema": "RETAIL"}
    ).json()
    assert body == {
        "identifier_column": "ORDER_NUMBER",
        "pii_columns": ["EMAIL"],
        "require_classification": False,
    }


# ── batch-target preview (#1193) ─────────────────────────────────────


def _patch_resolve_batch_file_preview(monkeypatch: pytest.MonkeyPatch, fn: Any) -> None:
    # `run_target.preview_batch` lazy-imports `flatfile` on every call (to keep the write-time
    # path GX-free) and reads `resolve_batch_file_preview` off the module at call time (#1243).
    monkeypatch.setattr("backend.app.datasources.flatfile.resolve_batch_file_preview", fn)
    override_secret_store(app, FakeSecretStore(default="test-secret"))


def _preview_result(**kwargs: Any) -> Any:
    from backend.app.datasources.flatfile import BatchPreviewResult

    kwargs.setdefault("scanned", 1)
    kwargs.setdefault("truncated", False)
    return BatchPreviewResult(**kwargs)


def test_batch_preview_returns_resolved_path(
    client: TestClient, db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    sid = _s3_suite(client, db_session)
    _patch_resolve_batch_file_preview(
        monkeypatch, lambda **_: _preview_result(path="orders/orders_20260601.csv", scanned=3)
    )
    resp = client.get(
        f"/api/v1/suites/{sid}/batch-preview",
        params={"prefix": "orders/", "pattern": r"orders_(\d+)\.csv", "strategy": "latest"},
    )
    assert resp.status_code == 200
    assert resp.json() == {"path": "orders/orders_20260601.csv", "scanned": 3, "truncated": False}


def test_batch_preview_no_match_returns_422(
    client: TestClient, db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    sid = _s3_suite(client, db_session)
    _patch_resolve_batch_file_preview(
        monkeypatch, lambda **_: _preview_result(path=None, scanned=4, truncated=False)
    )
    resp = client.get(
        f"/api/v1/suites/{sid}/batch-preview", params={"pattern": r"orders_(\d+)\.csv"}
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "batch_preview_no_data"


def test_batch_preview_truncated_scan_returns_an_honest_partial_not_422(
    client: TestClient, db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The preview budget (#1243) cut the scan short before it could finish — this
    must come back 200 with `truncated: true`, never the 422 "no data" that would
    falsely claim the pattern matches nothing anywhere under the prefix.
    """
    sid = _s3_suite(client, db_session)
    _patch_resolve_batch_file_preview(
        monkeypatch, lambda **_: _preview_result(path=None, scanned=2000, truncated=True)
    )
    resp = client.get(
        f"/api/v1/suites/{sid}/batch-preview", params={"pattern": r"orders_(\d+)\.csv"}
    )
    assert resp.status_code == 200
    assert resp.json() == {"path": None, "scanned": 2000, "truncated": True}


def test_batch_preview_truncated_scan_with_a_provisional_match(
    client: TestClient, db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    sid = _s3_suite(client, db_session)
    _patch_resolve_batch_file_preview(
        monkeypatch,
        lambda **_: _preview_result(
            path="orders/orders_2026-06-01.csv", scanned=2000, truncated=True
        ),
    )
    resp = client.get(
        f"/api/v1/suites/{sid}/batch-preview", params={"pattern": r"orders_(\d+)\.csv"}
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["path"] == "orders/orders_2026-06-01.csv"
    assert body["truncated"] is True


def test_batch_preview_connectivity_failure_returns_502(
    client: TestClient, db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    sid = _s3_suite(client, db_session)

    def _raise(**_: Any) -> Any:
        raise RuntimeError("boom")

    _patch_resolve_batch_file_preview(monkeypatch, _raise)
    resp = client.get(
        f"/api/v1/suites/{sid}/batch-preview", params={"pattern": r"orders_(\d+)\.csv"}
    )
    assert resp.status_code == 502
    assert resp.json()["error"]["code"] == "batch_preview_failed"


def test_batch_preview_never_echoes_an_adapter_message(
    client: TestClient, db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # End-to-end proof for the whole envelope, not just the exception: the frontend hint renders
    # `error.message` verbatim for every code except `batch_preview_no_data`.
    sid = _s3_suite(client, db_session)
    leaky = "invalid credentials for https://acct.blob.core.windows.net/c?sig=SECRETTOKEN"

    def _raise(**_: Any) -> Any:
        raise ValueError(leaky)

    _patch_resolve_batch_file_preview(monkeypatch, _raise)
    resp = client.get(
        f"/api/v1/suites/{sid}/batch-preview", params={"pattern": r"orders_(\d+)\.csv"}
    )
    assert resp.status_code == 502
    assert resp.json()["error"]["code"] == "batch_preview_failed"
    assert "SECRETTOKEN" not in resp.text
    assert "blob.core.windows.net" not in resp.text


def test_batch_preview_invalid_regex_returns_422_before_listing(
    client: TestClient, db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    sid = _s3_suite(client, db_session)

    def _boom(**_: Any) -> Any:  # pragma: no cover - must never be reached
        raise AssertionError("resolve_batch_file_preview must not be called for a bad pattern")

    _patch_resolve_batch_file_preview(monkeypatch, _boom)
    resp = client.get(
        f"/api/v1/suites/{sid}/batch-preview",
        params={"pattern": r"orders_([0-9.csv"},  # unbalanced group
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "suite_target_invalid"


def test_batch_preview_over_length_pattern_returns_422_before_listing(
    client: TestClient, db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    sid = _s3_suite(client, db_session)

    def _boom(**_: Any) -> Any:  # pragma: no cover - must never be reached
        raise AssertionError(
            "resolve_batch_file_preview must not be called for an over-long pattern"
        )

    _patch_resolve_batch_file_preview(monkeypatch, _boom)
    resp = client.get(f"/api/v1/suites/{sid}/batch-preview", params={"pattern": "a" * 201})
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "suite_target_invalid"


def test_batch_preview_nested_quantifier_pattern_returns_422_before_listing(
    client: TestClient, db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ReDoS-shape guard (#1243) applies at the SAME seam as save-time
    validation — a catastrophic-backtracking pattern is refused here too, never
    reaching a live match attempt.
    """
    sid = _s3_suite(client, db_session)

    def _boom(**_: Any) -> Any:  # pragma: no cover - must never be reached
        raise AssertionError("resolve_batch_file_preview must not be called for this pattern")

    _patch_resolve_batch_file_preview(monkeypatch, _boom)
    resp = client.get(f"/api/v1/suites/{sid}/batch-preview", params={"pattern": r"(a+)+$"})
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "suite_target_invalid"


def test_batch_preview_non_flatfile_connection_returns_422(
    client: TestClient, db_session: Any
) -> None:
    conn = _connection(db_session)  # snowflake
    sid = client.post("/api/v1/suites", json=_payload(conn.id)).json()["id"]
    resp = client.get(
        f"/api/v1/suites/{sid}/batch-preview", params={"pattern": r"orders_(\d+)\.csv"}
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "suite_target_invalid"


def test_batch_preview_missing_pattern_returns_422(client: TestClient, db_session: Any) -> None:
    sid = _s3_suite(client, db_session)
    resp = client.get(f"/api/v1/suites/{sid}/batch-preview")
    assert resp.status_code == 422


def test_batch_preview_requires_edit_access(client: TestClient, db_session: Any) -> None:
    owner, b, _e, sid = _owner_b_e_suite(db_session)
    _share(client, owner, sid, b, "view")
    _as(b)
    resp = client.get(
        f"/api/v1/suites/{sid}/batch-preview", params={"pattern": r"orders_(\d+)\.csv"}
    )
    assert resp.status_code == 403


def test_batch_preview_default_strategy_is_latest(
    client: TestClient, db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    sid = _s3_suite(client, db_session)
    captured: dict[str, Any] = {}

    def _fake(**kwargs: Any) -> Any:
        captured.update(kwargs)
        return _preview_result(path="orders/orders_2.csv")

    _patch_resolve_batch_file_preview(monkeypatch, _fake)
    resp = client.get(
        f"/api/v1/suites/{sid}/batch-preview", params={"pattern": r"orders_(\d+)\.csv"}
    )
    assert resp.status_code == 200
    assert captured["strategy"] == "latest" and captured["prefix"] == ""


# ── #595: the sampling block must survive the API boundary ───────────────────


def test_the_api_declares_the_same_sampling_strategies_the_core_does() -> None:
    """`SuiteSampling.strategy` has to be spelled literally (`Literal[...]` takes
    constants, not names), so this canary keeps the duplication from drifting —
    a renamed strategy would otherwise 422 every valid request.
    """
    from backend.app.api.v1.suites import SuiteSampling
    from backend.app.datasources.base import SAMPLING_STRATEGIES

    declared = SuiteSampling.model_fields["strategy"].annotation
    assert set(get_args(declared)) == set(SAMPLING_STRATEGIES)


def test_a_sampling_block_survives_the_api_and_reaches_storage(
    client: TestClient, db_session: Any
) -> None:
    """`SuiteTarget` is a CLOSED pydantic model: a key it does not declare is dropped on the way
    in, silently. Before `sampling` was declared there, the whole feature was unreachable
    through REST — a suite could only be sampled by writing `suites.target` directly in the
    database, and every save looked successful.
    """
    conn = _connection(db_session, conn_type="s3")
    resp = client.post(
        "/api/v1/suites",
        json={
            "name": "sampled",
            "connection_id": str(conn.id),
            "target": {
                "path": "raw/orders.csv",
                "sampling": {"strategy": "random", "rows": 1000, "seed": 7},
            },
        },
    )
    assert resp.status_code == 201
    stored = resp.json()["target"]
    assert stored["sampling"] == {"strategy": "random", "rows": 1000, "seed": 7}


def test_a_seedless_sampling_block_stores_without_a_null_seed(
    client: TestClient, db_session: Any
) -> None:
    """`exclude_none` drops the unset seed rather than storing `seed: null`, so the
    document matches what `parse_sample_spec` treats as "no seed".
    """
    conn = _connection(db_session, conn_type="s3")
    resp = client.post(
        "/api/v1/suites",
        json={
            "name": "sampled",
            "connection_id": str(conn.id),
            "target": {
                "path": "raw/orders.csv",
                "sampling": {"strategy": "head", "rows": 50},
            },
        },
    )
    assert resp.status_code == 201
    assert resp.json()["target"]["sampling"] == {"strategy": "head", "rows": 50}


@pytest.mark.parametrize(
    "sampling",
    [
        {"strategy": "tail", "rows": 10},
        {"strategy": "head", "rows": 0},
        {"strategy": "head"},
        {"rows": 10},
    ],
)
def test_a_malformed_sampling_block_is_a_422_at_the_boundary(
    client: TestClient, db_session: Any, sampling: dict[str, Any]
) -> None:
    conn = _connection(db_session, conn_type="s3")
    resp = client.post(
        "/api/v1/suites",
        json={
            "name": "bad",
            "connection_id": str(conn.id),
            "target": {"path": "raw/orders.csv", "sampling": sampling},
        },
    )
    assert resp.status_code == 422


def test_sampling_on_a_pushdown_datasource_is_refused_through_the_api(
    client: TestClient, db_session: Any
) -> None:
    """The registry gate, reached the way a user reaches it. Snowflake pushes every
    expectation down and never materialises rows, so a sample there would change
    nothing while stamping "sampled" on every result.
    """
    conn = _connection(db_session, conn_type="snowflake")
    resp = client.post(
        "/api/v1/suites",
        json={
            "name": "nope",
            "connection_id": str(conn.id),
            "target": {"table": "ORDERS", "sampling": {"strategy": "head", "rows": 10}},
        },
    )
    assert resp.status_code == 422
    assert "sampling" in resp.json()["error"]["message"]


def test_a_policy_save_without_the_flag_does_not_disable_fail_closed(
    client: TestClient, db_session: Any
) -> None:
    """The highest-severity finding on #1463: a security control that turns itself off."""
    sid = _new_suite(client, db_session)

    enabled = client.put(
        f"/api/v1/suites/{sid}/column-policy",
        json={
            "identifier_column": "ORDER_ID",
            "pii_columns": ["EMAIL"],
            "require_classification": True,
        },
    )
    assert enabled.status_code == 200
    assert enabled.json()["require_classification"] is True

    # A pre-flag client's Save: identifier + pii only.
    resaved = client.put(
        f"/api/v1/suites/{sid}/column-policy",
        json={"identifier_column": "ORDER_ID", "pii_columns": ["EMAIL", "PHONE"]},
    )
    assert resaved.status_code == 200
    assert resaved.json()["pii_columns"] == ["EMAIL", "PHONE"], "the edit still applies"
    assert (
        resaved.json()["require_classification"] is True
    ), "an unrelated edit must not disable fail-closed mode"

    # …and an explicit false still turns it off.
    disabled = client.put(
        f"/api/v1/suites/{sid}/column-policy",
        json={
            "identifier_column": "ORDER_ID",
            "pii_columns": ["EMAIL"],
            "require_classification": False,
        },
    )
    assert disabled.status_code == 200
    assert disabled.json()["require_classification"] is False


# ───────────────────── engine in the portable document (ADR 0036) ──────────


def test_rest_import_rejects_a_native_engine_document(client: TestClient, db_session: Any) -> None:
    # The REST door must apply the same engine gate as authoring: before CheckDocument carried
    # `engine`, extra='ignore' dropped the key and this document imported silently as 'gx'.
    src = _suite_with_checks(client, db_session)
    document = client.get(f"/api/v1/suites/{src}/export").json()
    document["checks"][0]["engine"] = "dmf"
    target = _connection(db_session)

    resp = client.post(
        "/api/v1/suites/import",
        json={"connection_id": str(target.id), "document": document},
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["detail"]["engine"] == "dmf"


def test_rest_export_carries_the_engine_and_reimports(client: TestClient, db_session: Any) -> None:
    src = _suite_with_checks(client, db_session)
    document = client.get(f"/api/v1/suites/{src}/export").json()
    assert all(c["engine"] == "gx" for c in document["checks"])
    # And a pre-engine document (no key) still imports as gx.
    for c in document["checks"]:
        del c["engine"]
    target = _connection(db_session)
    resp = client.post(
        "/api/v1/suites/import",
        json={"connection_id": str(target.id), "document": document},
    )
    assert resp.status_code == 201


# ─────── import is the third door onto a DataFrame-only expectation (#1509) ───────


def _strftime_document() -> dict[str, Any]:
    return {
        "version": 1,
        "name": "imported",
        "description": None,
        "checks": [
            {
                "name": "order date format",
                "kind": "expectation",
                "expectation_type": "expect_column_values_to_match_strftime_format",
                "config": {"column": "order_ts", "strftime_format": "%Y-%m-%d"},
                "warn_threshold": None,
                "fail_threshold": None,
                "critical_threshold": None,
            }
        ],
    }


def test_import_refuses_a_dataframe_only_expectation_onto_a_sql_connection(
    client: TestClient, db_session: Any
) -> None:
    """Import builds its Checks directly rather than through `create_check`, so the create-path
    gate does not cover it — and a suite imported this way runs, errors on every check, and
    then cannot even be PATCHed back into shape.
    """
    target = _connection(db_session, conn_type="snowflake")
    resp = client.post(
        "/api/v1/suites/import",
        json={"connection_id": str(target.id), "document": _strftime_document()},
    )
    assert resp.status_code == 422
    assert "no SQL implementation" in resp.json()["error"]["message"]
    assert not db_session.scalars(select(Suite).where(Suite.name == "imported")).all()


def test_import_accepts_it_onto_a_dataframe_connection(client: TestClient, db_session: Any) -> None:
    target = _connection(db_session, conn_type="s3")
    resp = client.post(
        "/api/v1/suites/import",
        json={"connection_id": str(target.id), "document": _strftime_document()},
    )
    assert resp.status_code == 201


# ─────── import is the third door onto an unallowlisted expectation (#1510) ───────


def _unvetted_document() -> dict[str, Any]:
    return {
        "version": 1,
        "name": "imported",
        "description": None,
        "checks": [
            {
                "name": "amount ceiling",
                "kind": "expectation",
                # A genuine GX built-in that DataQ does not enable (#1602).
                "expectation_type": "expect_column_max_to_be_between",
                "config": {"column": "amount", "min_value": 1, "max_value": 100},
                "warn_threshold": None,
                "fail_threshold": None,
                "critical_threshold": None,
            }
        ],
    }


def test_import_refuses_an_expectation_outside_the_allowlist(
    client: TestClient, db_session: Any
) -> None:
    """A document is the door that bypasses `create_check` entirely, so it is also the door an
    exported-elsewhere or LLM-written suite arrives through.
    """
    target = _connection(db_session, conn_type="snowflake")
    resp = client.post(
        "/api/v1/suites/import",
        json={"connection_id": str(target.id), "document": _unvetted_document()},
    )
    assert resp.status_code == 422
    assert "not in DataQ's vetted set" in resp.json()["error"]["message"]


# ─────────────────────────── GET /suites/{id}/cadence (#1648) ──────────────


def _succeeded_run(
    db_session: Any, conn: Connection, *, hours_ago: float, env: str = "dev"
) -> None:
    started = datetime.now(UTC) - timedelta(hours=hours_ago)
    db_session.add(
        PipelineRun(
            provider="airflow",
            connection_id=conn.id,
            provider_run_id=f"run-{uuid.uuid4().hex[:8]}",
            pipeline_or_dag_id="load_orders",
            env=env,
            status="succeeded",
            started_at=started,
            finished_at=started + timedelta(minutes=2),
            created_at=started,
        )
    )


def test_cadence_with_no_binding(client: TestClient, db_session: Any) -> None:
    owner, _b, _e, sid = _owner_b_e_suite(db_session)
    _as(owner)
    resp = client.get(f"/api/v1/suites/{sid}/cadence")
    assert resp.status_code == 200
    assert resp.json() == {
        "bound": False,
        "provider": None,
        "pipeline_or_dag_id": None,
        "env": None,
        "sample_count": 0,
        "insufficient_history": True,
        "median_gap_hours": None,
        "max_gap_hours": None,
        "suggested_fail_threshold_hours": None,
    }


def test_cadence_with_a_bound_pipeline_and_regular_history(
    client: TestClient, db_session: Any
) -> None:
    owner, _b, _e, sid = _owner_b_e_suite(db_session)
    orch_conn = _orchestration_connection(db_session, "airflow")
    db_session.add(
        TriggerBinding(
            provider="airflow", pipeline_or_dag_id="load_orders", env="dev", suite_id=uuid.UUID(sid)
        )
    )
    for hours_ago in (12, 8, 4, 0):
        _succeeded_run(db_session, orch_conn, hours_ago=hours_ago)
    db_session.commit()
    _as(owner)

    resp = client.get(f"/api/v1/suites/{sid}/cadence")

    assert resp.status_code == 200
    body = resp.json()
    assert body["bound"] is True
    assert body["provider"] == "airflow"
    assert body["pipeline_or_dag_id"] == "load_orders"
    assert body["insufficient_history"] is False
    assert body["sample_count"] == 4
    assert body["median_gap_hours"] == 4.0
    assert body["max_gap_hours"] == 4.0
    assert body["suggested_fail_threshold_hours"] == 5.0


def test_cadence_requires_edit_access(client: TestClient, db_session: Any) -> None:
    owner, b, _e, sid = _owner_b_e_suite(db_session)
    _share(client, owner, sid, b, "view")
    _as(b)
    resp = client.get(f"/api/v1/suites/{sid}/cadence")
    assert resp.status_code == 403
    assert not db_session.scalars(select(Suite).where(Suite.name == "imported")).all()


# ── YAML documents + validate (#1688) ────────────────────────────────────────


def test_export_as_yaml_then_import_it_round_trips(client: TestClient, db_session: Any) -> None:
    src = _suite_with_checks(client, db_session)
    as_json = client.get(f"/api/v1/suites/{src}/export").json()
    as_yaml = client.get(f"/api/v1/suites/{src}/export", params={"format": "yaml"})
    target = _connection(db_session)

    assert as_yaml.status_code == 200
    assert as_yaml.headers["content-type"].startswith("application/yaml")
    resp = client.post(
        "/api/v1/suites/import",
        json={"connection_id": str(target.id), "document_yaml": as_yaml.text},
    )
    assert resp.status_code == 201, resp.text
    reexported = client.get(f"/api/v1/suites/{resp.json()['id']}/export").json()
    assert _check_set(reexported["checks"]) == _check_set(as_json["checks"])


def test_import_a_hand_written_yaml_document(client: TestClient, db_session: Any) -> None:
    target = _connection(db_session)
    document = """
version: 1
name: Orders quality
checks:
  - name: country is allowed
    expectation_type: expect_column_values_to_be_in_set
    config:
      column: COUNTRY
      value_set: [NO, SE, DK]
    fail_threshold: 5
"""
    resp = client.post(
        "/api/v1/suites/import", json={"connection_id": str(target.id), "document_yaml": document}
    )
    assert resp.status_code == 201, resp.text
    check = db_session.scalars(
        select(Check).where(Check.suite_id == uuid.UUID(resp.json()["id"]))
    ).one()
    # `NO` stays Norway, not the boolean false YAML 1.1 would read.
    assert check.config["value_set"] == ["NO", "SE", "DK"]
    assert check.fail_threshold == Decimal("5")


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"document": {"name": "x", "checks": []}, "document_yaml": "name: x"},
    ],
)
def test_import_needs_exactly_one_document_form(
    client: TestClient, db_session: Any, body: dict[str, Any]
) -> None:
    target = _connection(db_session)
    resp = client.post("/api/v1/suites/import", json={"connection_id": str(target.id), **body})
    assert resp.status_code == 422


def test_import_refuses_a_misshapen_yaml_document_and_writes_nothing(
    client: TestClient, db_session: Any
) -> None:
    target = _connection(db_session)
    before = db_session.scalar(select(func.count()).select_from(Suite))
    resp = client.post(
        "/api/v1/suites/import",
        json={
            "connection_id": str(target.id),
            "document_yaml": "name: x\nchecks:\n  - name: no type\n    surprise: 1\n",
        },
    )
    assert resp.status_code == 422
    error = resp.json()["error"]
    assert error["code"] == "suite_import_invalid"
    locations = {p["location"] for p in error["detail"]["problems"]}
    assert locations == {"checks[0].expectation_type", "checks[0].surprise"}
    assert db_session.scalar(select(func.count()).select_from(Suite)) == before


def test_import_refuses_a_nul_smuggled_through_a_yaml_escape(
    client: TestClient, db_session: Any
) -> None:
    """The request body carries a backslash and a zero — no NUL for the body check to
    see. It only becomes one once the YAML is parsed."""
    target = _connection(db_session)
    resp = client.post(
        "/api/v1/suites/import",
        json={"connection_id": str(target.id), "document_yaml": 'name: "x\\0y"\nchecks: []\n'},
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "suite_document_yaml_invalid"


_VALIDATE_DOC: dict[str, Any] = {
    "name": "x",
    "checks": [
        {
            "name": "ok",
            "expectation_type": "expect_column_values_to_not_be_null",
            "config": {"column": "id"},
        },
        {
            "name": "inverted",
            "expectation_type": "expect_table_row_count_to_be_between",
            "config": {"min_value": 1},
            "warn_threshold": 9,
            "fail_threshold": 2,
        },
        {"name": "unknown type", "expectation_type": "expect_the_impossible", "config": {}},
    ],
}


def test_validate_reports_every_problem_and_creates_nothing(
    client: TestClient, db_session: Any
) -> None:
    target = _connection(db_session)
    before = db_session.scalar(select(func.count()).select_from(Suite))

    resp = client.post(
        "/api/v1/suites/validate", json={"connection_id": str(target.id), "document": _VALIDATE_DOC}
    )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["valid"] is False
    assert body["check_count"] == 3
    # Both bad checks are reported — import would have stopped at the first.
    assert [(p["location"], p["check_name"]) for p in body["problems"]] == [
        ("checks[1]", "inverted"),
        ("checks[2]", "unknown type"),
    ]
    assert db_session.scalar(select(func.count()).select_from(Suite)) == before
    # And import refuses the same document.
    refused = client.post(
        "/api/v1/suites/import", json={"connection_id": str(target.id), "document": _VALIDATE_DOC}
    )
    assert refused.status_code == 422


def test_validate_passes_a_document_import_then_accepts(
    client: TestClient, db_session: Any
) -> None:
    target = _connection(db_session)
    document = {**_VALIDATE_DOC, "checks": _VALIDATE_DOC["checks"][:1]}
    before = db_session.scalar(select(func.count()).select_from(Suite))

    resp = client.post(
        "/api/v1/suites/validate", json={"connection_id": str(target.id), "document": document}
    )

    assert resp.json() == {"valid": True, "check_count": 1, "problems": []}
    assert db_session.scalar(select(func.count()).select_from(Suite)) == before
    created = client.post(
        "/api/v1/suites/import", json={"connection_id": str(target.id), "document": document}
    )
    assert created.status_code == 201


def test_validate_reports_a_wrong_shape_instead_of_refusing_the_request(
    client: TestClient, db_session: Any
) -> None:
    target = _connection(db_session)
    resp = client.post(
        "/api/v1/suites/validate",
        json={
            "connection_id": str(target.id),
            "document_yaml": "checks:\n  - name: no type\n    surprise: 1\n",
        },
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["valid"] is False
    assert body["check_count"] == 1
    assert {p["location"] for p in body["problems"]} == {
        "name",
        "checks[0].expectation_type",
        "checks[0].surprise",
    }
    assert {p["code"] for p in body["problems"]} == {"document_shape_invalid"}


def test_validate_reports_a_document_level_problem_once(
    client: TestClient, db_session: Any
) -> None:
    resp = client.post(
        "/api/v1/suites/validate",
        json={"connection_id": str(uuid.uuid4()), "document": _VALIDATE_DOC},
    )
    assert resp.json()["problems"] == [
        {
            "location": "document",
            "check_name": None,
            "code": "suite_import_connection_invalid",
            "message": "connection not found",
        }
    ]


def test_validate_refuses_unreadable_yaml(client: TestClient, db_session: Any) -> None:
    target = _connection(db_session)
    resp = client.post(
        "/api/v1/suites/validate",
        json={"connection_id": str(target.id), "document_yaml": "name: [unclosed"},
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "suite_document_yaml_invalid"


def test_validate_is_closed_to_a_viewer(client: TestClient, db_session: Any) -> None:
    target = _connection(db_session)
    viewer = User(aad_object_id=uuid.uuid4().hex, email="viewer@ex.com", role="viewer")
    db_session.add(viewer)
    db_session.commit()
    _as(viewer)
    resp = client.post(
        "/api/v1/suites/validate", json={"connection_id": str(target.id), "document": _VALIDATE_DOC}
    )
    assert resp.status_code == 403


# ── apply a document onto an existing suite; drift (#1688 phase 2) ───────────


def _doc_check(name: str, **over: Any) -> dict[str, Any]:
    return {
        "name": name,
        "expectation_type": "expect_column_values_to_not_be_null",
        "config": {"column": "id"},
        **over,
    }


def _apply(client: TestClient, sid: str, checks: list[dict[str, Any]], **body: Any) -> Any:
    return client.post(
        f"/api/v1/suites/{sid}/apply",
        json={"document": {"name": "src", "checks": checks}, **body},
    )


def _actions(body: dict[str, Any]) -> dict[str, str]:
    return {c["name"]: c["action"] for c in body["checks"]}


def test_apply_creates_updates_and_leaves_unmanaged_checks_alone(
    client: TestClient, db_session: Any
) -> None:
    sid = _suite_with_checks(client, db_session)  # has "rowcount" and "notnull"
    document = [
        _doc_check("notnull", config={"column": "order_id"}, fail_threshold=5),  # differs
        _doc_check("brand new"),
    ]

    resp = _apply(client, sid, document)

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert (body["dry_run"], body["changed"]) == (False, True)
    assert _actions(body) == {"notnull": "update", "brand new": "create"}
    changed_fields = next(c["fields"] for c in body["checks"] if c["name"] == "notnull")
    assert sorted(changed_fields) == ["config", "fail_threshold"]
    # Not named by the document and prune is off: reported, not deleted.
    assert body["unmanaged"] == ["rowcount"]
    stored = {
        c.name: c for c in db_session.scalars(select(Check).where(Check.suite_id == uuid.UUID(sid)))
    }
    assert set(stored) == {"rowcount", "notnull", "brand new"}
    assert stored["notnull"].config == {"column": "order_id"}
    assert stored["notnull"].fail_threshold == Decimal("5")


def test_apply_is_idempotent(client: TestClient, db_session: Any) -> None:
    sid = _suite_with_checks(client, db_session)
    document = [_doc_check("notnull", config={"column": "order_id"}), _doc_check("extra")]
    first = _apply(client, sid, document)
    assert first.json()["changed"] is True
    checks = client.get(f"/api/v1/suites/{sid}/checks").json()
    notnull = next(c["id"] for c in checks if c["name"] == "notnull")
    versions_before = len(client.get(f"/api/v1/suites/{sid}/checks/{notnull}/versions").json())

    second = _apply(client, sid, document)

    body = second.json()
    assert body["changed"] is False
    assert set(_actions(body).values()) == {"unchanged"}
    versions_after = len(client.get(f"/api/v1/suites/{sid}/checks/{notnull}/versions").json())
    assert versions_after == versions_before  # no version churn from a no-op apply


def test_dry_run_reports_drift_and_writes_nothing(client: TestClient, db_session: Any) -> None:
    sid = _suite_with_checks(client, db_session)
    before = client.get(f"/api/v1/suites/{sid}/export").json()

    resp = _apply(
        client,
        sid,
        [_doc_check("notnull", fail_threshold=9), _doc_check("new")],
        dry_run=True,
        prune=True,
    )

    body = resp.json()
    assert (body["dry_run"], body["changed"]) == (True, True)
    assert _actions(body) == {"notnull": "update", "new": "create", "rowcount": "delete"}
    after = client.get(f"/api/v1/suites/{sid}/export").json()
    assert after == before


def test_dry_run_of_the_suites_own_export_reports_no_drift(
    client: TestClient, db_session: Any
) -> None:
    sid = _suite_with_checks(client, db_session)
    exported = client.get(f"/api/v1/suites/{sid}/export", params={"format": "yaml"}).text

    resp = client.post(
        f"/api/v1/suites/{sid}/apply", json={"document_yaml": exported, "dry_run": True}
    )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["changed"] is False
    assert body["unmanaged"] == []


def test_apply_with_prune_deletes_checks_the_document_does_not_name(
    client: TestClient, db_session: Any
) -> None:
    sid = _suite_with_checks(client, db_session)

    resp = _apply(client, sid, [_doc_check("notnull")], prune=True)

    assert _actions(resp.json()) == {"notnull": "unchanged", "rowcount": "delete"}
    assert resp.json()["unmanaged"] == []
    remaining = [c["name"] for c in client.get(f"/api/v1/suites/{sid}/checks").json()]
    assert remaining == ["notnull"]


def test_apply_clears_a_threshold_the_document_dropped(client: TestClient, db_session: Any) -> None:
    sid = _suite_with_checks(client, db_session)  # rowcount has warn 5, fail 7.5

    resp = _apply(
        client,
        sid,
        [
            {
                "name": "rowcount",
                "expectation_type": "expect_table_row_count_to_be_between",
                "config": {"min_value": 1},
                "fail_threshold": 7.5,
            }
        ],
    )

    assert _actions(resp.json()) == {"rowcount": "update"}
    rowcount = next(
        c for c in client.get(f"/api/v1/suites/{sid}/checks").json() if c["name"] == "rowcount"
    )
    assert (rowcount["warn_threshold"], rowcount["fail_threshold"]) == (None, 7.5)


def test_apply_refuses_an_invalid_document_and_changes_nothing(
    client: TestClient, db_session: Any
) -> None:
    sid = _suite_with_checks(client, db_session)
    before = client.get(f"/api/v1/suites/{sid}/export").json()

    resp = _apply(
        client,
        sid,
        [
            _doc_check("would be created"),
            _doc_check("bad", expectation_type="expect_the_impossible"),
        ],
        prune=True,
    )

    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "suite_import_invalid"
    after = client.get(f"/api/v1/suites/{sid}/export").json()
    assert after == before


@pytest.mark.parametrize("where", ["document", "suite"])
def test_apply_refuses_ambiguous_names(client: TestClient, db_session: Any, where: str) -> None:
    sid = _suite_with_checks(client, db_session)
    if where == "suite":
        db_session.add(
            Check(
                suite_id=uuid.UUID(sid),
                name="notnull",
                expectation_type="expect_column_values_to_not_be_null",
                config={"column": "other"},
            )
        )
        db_session.commit()
        document = [_doc_check("notnull")]
    else:
        document = [_doc_check("twice"), _doc_check("twice")]

    resp = _apply(client, sid, document)

    assert resp.status_code == 422
    assert "matched by name" in resp.json()["error"]["message"]


def test_apply_refuses_to_change_a_checks_kind(client: TestClient, db_session: Any) -> None:
    sid = _suite_with_checks(client, db_session)

    resp = _apply(
        client,
        sid,
        [
            {
                "name": "notnull",
                "kind": "freshness",
                "expectation_type": "monitor:freshness",
                "config": {"column": "updated_at"},
                "fail_threshold": 48,
            }
        ],
    )

    assert resp.status_code == 422
    assert "kind cannot be changed" in resp.json()["error"]["message"]


def test_apply_requires_edit_permission(client: TestClient, db_session: Any) -> None:
    owner, b, _e, sid = _owner_b_e_suite(db_session)
    _share(client, owner, sid, b, "view")
    _as(b)

    for dry_run in (True, False):
        resp = _apply(client, sid, [_doc_check("x")], dry_run=dry_run)
        assert resp.status_code == 403


def test_apply_on_a_sampled_suite_refuses_a_row_count_check_before_writing_anything(
    client: TestClient, db_session: Any
) -> None:
    """The rule create_check applies must also be in the up-front validation: otherwise
    the rename and the first check are committed before the row-count check is refused."""
    conn = _connection(db_session, conn_type="s3")
    created = client.post(
        "/api/v1/suites",
        json={
            "name": "sampled",
            "connection_id": str(conn.id),
            "target": {
                "path": "raw/orders.csv",
                "sampling": {"strategy": "random", "rows": 1000, "seed": 7},
            },
        },
    )
    assert created.status_code == 201, created.text
    sid = created.json()["id"]
    document = {
        "name": "renamed by apply",
        "checks": [
            _doc_check("fine"),
            {
                "name": "row count",
                "expectation_type": "expect_table_row_count_to_be_between",
                "config": {"min_value": 1},
            },
        ],
    }

    dry = client.post(f"/api/v1/suites/{sid}/apply", json={"document": document, "dry_run": True})
    real = client.post(f"/api/v1/suites/{sid}/apply", json={"document": document})

    # The dry run and the real apply agree: both refuse.
    assert (dry.status_code, real.status_code) == (422, 422)
    suite = client.get(f"/api/v1/suites/{sid}").json()
    assert suite["name"] == "sampled"
    remaining = client.get(f"/api/v1/suites/{sid}/checks").json()
    assert remaining == []


def test_drift_of_a_suite_holding_a_legacy_check_type_is_not_refused(
    client: TestClient, db_session: Any
) -> None:
    """A stored check of a type today's allowlist would not accept is not being written
    by an apply that leaves it alone, so it must not fail validation."""
    sid = _suite_with_checks(client, db_session)
    db_session.add(
        Check(
            suite_id=uuid.UUID(sid),
            name="legacy",
            expectation_type="expect_something_no_longer_vetted",
            config={"column": "id"},
        )
    )
    db_session.commit()
    exported = client.get(f"/api/v1/suites/{sid}/export").json()

    resp = client.post(f"/api/v1/suites/{sid}/apply", json={"document": exported, "dry_run": True})

    assert resp.status_code == 200, resp.text
    assert resp.json()["changed"] is False


def test_prune_deletes_every_unmanaged_check_even_when_two_share_a_name(
    client: TestClient, db_session: Any
) -> None:
    sid = _suite_with_checks(client, db_session)
    for column in ("a", "b"):
        db_session.add(
            Check(
                suite_id=uuid.UUID(sid),
                name="twin",
                expectation_type="expect_column_values_to_not_be_null",
                config={"column": column},
            )
        )
    db_session.commit()

    resp = _apply(client, sid, [_doc_check("notnull")], prune=True)

    assert resp.status_code == 200, resp.text
    deleted = sorted(c["name"] for c in resp.json()["checks"] if c["action"] == "delete")
    assert deleted == ["rowcount", "twin", "twin"]
    remaining = [c["name"] for c in client.get(f"/api/v1/suites/{sid}/checks").json()]
    assert remaining == ["notnull"]


def test_apply_creates_an_explicitly_unclassified_check_and_derives_an_omitted_one(
    client: TestClient, db_session: Any
) -> None:
    sid = _suite_with_checks(client, db_session)

    resp = _apply(
        client, sid, [_doc_check("left unclassified", dimension=None), _doc_check("derived")]
    )

    assert resp.status_code == 200, resp.text
    stored = {
        c.name: c.dimension
        for c in db_session.scalars(select(Check).where(Check.suite_id == uuid.UUID(sid)))
    }
    assert stored["left unclassified"] is None
    assert stored["derived"] == "completeness"


# ── authoring order (#1334) ──────────────────────────────────────────────────


def test_an_imported_suite_lists_its_checks_in_document_order(
    client: TestClient, db_session: Any
) -> None:
    """An import inserts every check in ONE transaction, so they share a `created_at`
    and only the ordinal can say which came first. Six checks: the `id` tie-break would
    land on document order by chance once in 720.
    """
    src = _suite_with_checks(client, db_session)
    document = client.get(f"/api/v1/suites/{src}/export").json()
    template = document["checks"][0]
    names = ["zeta", "alpha", "mid", "omega", "beta", "last"]
    document["checks"] = [{**template, "name": name} for name in names]
    target = _connection(db_session)

    new_id = client.post(
        "/api/v1/suites/import",
        json={"connection_id": str(target.id), "document": document},
    ).json()["id"]
    listed = client.get(f"/api/v1/suites/{new_id}/checks").json()
    exported = client.get(f"/api/v1/suites/{new_id}/export").json()

    assert [c["name"] for c in listed] == names
    assert [c["name"] for c in exported["checks"]] == names


def test_a_check_added_later_goes_after_the_imported_ones(
    client: TestClient, db_session: Any
) -> None:
    src = _suite_with_checks(client, db_session)
    document = client.get(f"/api/v1/suites/{src}/export").json()
    template = document["checks"][0]
    document["checks"] = [{**template, "name": name} for name in ["b", "a"]]
    target = _connection(db_session)
    new_id = client.post(
        "/api/v1/suites/import",
        json={"connection_id": str(target.id), "document": document},
    ).json()["id"]

    created = client.post(
        f"/api/v1/suites/{new_id}/checks",
        json={
            "name": "0-first-by-name",
            "expectation_type": template["expectation_type"],
            "config": template["config"],
        },
    )
    listed = client.get(f"/api/v1/suites/{new_id}/checks").json()

    assert created.status_code == 201, created.text
    assert [c["name"] for c in listed] == ["b", "a", "0-first-by-name"]
    ordinals = db_session.scalars(
        select(Check.ordinal).where(Check.suite_id == uuid.UUID(new_id)).order_by(Check.ordinal)
    ).all()
    assert ordinals == [1, 2, 3]


def test_an_export_follows_the_listing_order_after_a_check_is_edited(
    client: TestClient, db_session: Any
) -> None:
    """Editing a check moves it in the ORM relationship's load order but not in the list."""
    src = _suite_with_checks(client, db_session)
    document = client.get(f"/api/v1/suites/{src}/export").json()
    template = document["checks"][0]
    names = ["zeta", "alpha", "mid", "omega", "beta", "last"]
    document["checks"] = [{**template, "name": name} for name in names]
    new_id = client.post(
        "/api/v1/suites/import",
        json={"connection_id": str(_connection(db_session).id), "document": document},
    ).json()["id"]
    # Reverse the stored ordinals: only a sort on the ordinal can produce this order.
    for check in db_session.scalars(select(Check).where(Check.suite_id == uuid.UUID(new_id))):
        check.ordinal = len(names) + 1 - check.ordinal
    db_session.commit()
    db_session.expire_all()

    exported = client.get(f"/api/v1/suites/{new_id}/export").json()

    assert [c["name"] for c in exported["checks"]] == list(reversed(names))


def test_a_check_with_no_ordinal_is_numbered_before_a_new_one_is_added(
    client: TestClient, db_session: Any
) -> None:
    """A check written by a release that predates the column has no ordinal. The next
    check added must go after it, not ahead of it."""
    sid = _suite_with_checks(client, db_session)
    suite_id = uuid.UUID(sid)
    before = [c["name"] for c in client.get(f"/api/v1/suites/{sid}/checks").json()]
    template = client.get(f"/api/v1/suites/{sid}/export").json()["checks"][0]
    db_session.add(
        Check(
            suite_id=suite_id,
            name="unnumbered",
            expectation_type="e",
            config={},
            # The test session is one transaction, so `now()` would tie with the rest.
            created_at=datetime.now(UTC) + timedelta(hours=1),
        )
    )
    db_session.commit()

    created = client.post(
        f"/api/v1/suites/{sid}/checks",
        json={
            "name": "added-after",
            "expectation_type": template["expectation_type"],
            "config": template["config"],
        },
    )
    listed = [c["name"] for c in client.get(f"/api/v1/suites/{sid}/checks").json()]

    assert created.status_code == 201, created.text
    assert listed == [*before, "unnumbered", "added-after"]


# ── a switched-off check in a suite document (#2369) ─────────────────────────


def _disable(db_session: Any, sid: str, name: str) -> None:
    db_session.execute(
        update(Check)
        .where(Check.suite_id == uuid.UUID(sid), Check.name == name)
        .values(enabled=False)
    )
    db_session.commit()


def _stored_enabled(db_session: Any, sid: str) -> dict[str, bool]:
    db_session.expire_all()
    rows = db_session.scalars(select(Check).where(Check.suite_id == uuid.UUID(sid)))
    return {c.name: c.enabled for c in rows}


def test_export_names_only_the_checks_that_are_switched_off(
    client: TestClient, db_session: Any
) -> None:
    sid = _suite_with_checks(client, db_session)
    _disable(db_session, sid, "notnull")

    exported = {c["name"]: c for c in client.get(f"/api/v1/suites/{sid}/export").json()["checks"]}

    assert exported["notnull"]["enabled"] is False
    assert exported["rowcount"]["enabled"] is True  # the schema default, for an older reader


def test_a_switched_off_check_survives_an_export_import_round_trip(
    client: TestClient, db_session: Any
) -> None:
    sid = _suite_with_checks(client, db_session)
    _disable(db_session, sid, "notnull")
    document = client.get(f"/api/v1/suites/{sid}/export").json()

    imported = client.post(
        "/api/v1/suites/import",
        json={"connection_id": str(_connection(db_session).id), "document": document},
    )

    assert imported.status_code == 201, imported.text
    new_id = imported.json()["id"]
    assert _stored_enabled(db_session, new_id) == {"rowcount": True, "notnull": False}
    versions = db_session.execute(
        select(Check.name, CheckVersion.enabled)
        .join(CheckVersion)
        .where(Check.suite_id == uuid.UUID(new_id))
    ).all()
    assert dict(versions) == {"rowcount": True, "notnull": False}


def test_a_document_that_predates_the_field_imports_every_check_switched_on(
    client: TestClient, db_session: Any
) -> None:
    resp = client.post(
        "/api/v1/suites/import",
        json={
            "connection_id": str(_connection(db_session).id),
            "document": {"name": "old doc", "checks": [_doc_check("a")]},
        },
    )

    assert resp.status_code == 201, resp.text
    assert _stored_enabled(db_session, resp.json()["id"]) == {"a": True}


def test_apply_switches_a_check_off_and_back_on_as_the_document_says(
    client: TestClient, db_session: Any
) -> None:
    sid = _suite_with_checks(client, db_session)

    off = _apply(client, sid, [_doc_check("notnull", enabled=False)])

    assert off.status_code == 200, off.text
    changed = next(c for c in off.json()["checks"] if c["name"] == "notnull")
    assert (changed["action"], changed["fields"]) == ("update", ["enabled"])
    assert _stored_enabled(db_session, sid)["notnull"] is False

    # A file that does not mention `enabled` leaves the switch alone: re-applying one
    # written before the field existed must not start the check running again.
    silent = _apply(client, sid, [_doc_check("notnull")])

    assert _actions(silent.json())["notnull"] == "unchanged"
    assert _stored_enabled(db_session, sid)["notnull"] is False

    on = _apply(client, sid, [_doc_check("notnull", enabled=True)])

    assert next(c for c in on.json()["checks"] if c["name"] == "notnull")["fields"] == ["enabled"]
    assert _stored_enabled(db_session, sid)["notnull"] is True


def test_apply_creates_a_check_switched_off_when_the_document_says_so(
    client: TestClient, db_session: Any
) -> None:
    sid = _suite_with_checks(client, db_session)

    resp = _apply(client, sid, [_doc_check("parked", enabled=False)])

    assert resp.status_code == 200, resp.text
    assert _stored_enabled(db_session, sid)["parked"] is False


# ── the profile feeds the profiler classification source only on the suite's own target ──────
# (ADR 0049)


def _capture_profile(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    from backend.app.services.profile_service import ProfileResult

    seen: dict[str, Any] = {}

    def _fake(connection: Any, **kwargs: Any) -> ProfileResult:
        seen.update(kwargs)
        return ProfileResult(row_count=0, table=kwargs.get("table"), columns=[])

    monkeypatch.setattr(profile_service, "profile_connection", _fake)
    return seen


def _suite_with_asset(client: TestClient, db_session: Any) -> tuple[str, Asset]:
    conn = _connection(db_session)
    sid = client.post(
        "/api/v1/suites", json=_payload(conn.id, target={"table": "ORDERS", "schema": "SALES"})
    ).json()["id"]
    asset = Asset(namespace="snowflake://a", name="SALES.ORDERS")
    db_session.add(asset)
    db_session.flush()
    suite = db_session.get(Suite, uuid.UUID(sid))
    suite.asset_id = asset.id
    db_session.flush()
    return sid, asset


def test_profiling_the_suites_own_target_hands_the_profiler_its_asset(
    client: TestClient, db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = _capture_profile(monkeypatch)
    sid, asset = _suite_with_asset(client, db_session)
    resp = client.post(
        f"/api/v1/suites/{sid}/profile",
        json={"table": "orders", "schema": "sales", "columns": ["amount"]},
    )
    assert resp.status_code == 200
    assert seen["asset"] is not None and seen["asset"].id == asset.id


def test_suggesting_a_policy_on_the_suites_own_target_is_a_full_profile_for_the_source(
    client: TestClient, db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The second door to the same profile: it must feed the source like the worker's
    auto-classify does, and as a FULL profile (every column is listed)."""
    seen = _capture_profile(monkeypatch)
    monkeypatch.setattr(profile_service, "list_columns", lambda *a, **k: ["amount"])
    sid, asset = _suite_with_asset(client, db_session)
    resp = client.post(
        f"/api/v1/suites/{sid}/column-policy/suggest", json={"table": "orders", "schema": "sales"}
    )
    assert resp.status_code == 200
    assert seen["asset"] is not None and seen["asset"].id == asset.id
    assert seen["full_profile"] is True


def test_profiling_another_table_hands_the_profiler_no_asset(
    client: TestClient, db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another table's `email` column must never be persisted against THIS asset."""
    seen = _capture_profile(monkeypatch)
    sid, _asset = _suite_with_asset(client, db_session)
    resp = client.post(
        f"/api/v1/suites/{sid}/profile",
        json={"table": "returns", "schema": "sales", "columns": ["amount"]},
    )
    assert resp.status_code == 200
    assert seen["asset"] is None
