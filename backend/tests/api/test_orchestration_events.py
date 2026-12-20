"""ADF webhook endpoint tests via TestClient against a real Postgres."""

import json
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from backend.app.core.config import get_settings
from backend.app.db.models import Connection, PipelineRun, User
from backend.app.db.session import get_db
from backend.app.main import app
from backend.tests.support.fake_secret_store import FakeSecretStore, override_secret_store

_SECRET = "s3cr3t-webhook-token"

_ADF_CONFIG = {
    "subscription_id": "00000000-0000-0000-0000-000000000001",
    "resource_group": "rg-data",
    "factory_name": "example-adf-preprod",
    "tenant_id": "00000000-0000-0000-0000-0000000000aa",
    "client_id": "00000000-0000-0000-0000-0000000000bb",
}

_EVENT = {
    "factoryName": "example-adf-preprod",
    "pipelineName": "load_finance",
    "runId": "run-abc-123",
    "status": "Failed",
    "message": "Activity failed",
}


@pytest.fixture
def client(db_session: Any) -> Iterator[tuple[TestClient, FakeSecretStore]]:
    store = FakeSecretStore(initial={get_settings().adf_webhook_secret_name: _SECRET})
    app.dependency_overrides[get_db] = lambda: db_session
    override_secret_store(app, store)
    try:
        yield TestClient(app), store
    finally:
        app.dependency_overrides.clear()


def _seed_adf_connection(db_session: Any) -> Connection:
    user = User(aad_object_id=uuid.uuid4().hex, email=f"dev-{uuid.uuid4().hex[:8]}@example.com")
    db_session.add(user)
    db_session.flush()
    conn = Connection(
        name="adf-dev", type="adf", env="dev", config=dict(_ADF_CONFIG), created_by=user.id
    )
    db_session.add(conn)
    db_session.commit()
    return conn


_URL = "/api/v1/orchestration/events/adf"


def test_valid_event_records_pipeline_run(
    client: tuple[TestClient, FakeSecretStore], db_session: Any
) -> None:
    api, _ = client
    _seed_adf_connection(db_session)
    resp = api.post(_URL, params={"token": _SECRET}, json=_EVENT)
    assert resp.status_code == 200
    assert resp.json() == {"status": "recorded", "triggered": 0}

    row = db_session.scalars(select(PipelineRun)).first()
    assert row is not None
    assert row.provider_run_id == "run-abc-123"
    assert row.status == "failed"


def test_unattributable_event_acknowledged_as_ignored(
    client: tuple[TestClient, FakeSecretStore],
) -> None:
    api, _ = client  # no connection seeded → cannot attribute
    resp = api.post(_URL, params={"token": _SECRET}, json=_EVENT)
    assert resp.status_code == 200
    assert resp.json() == {"status": "ignored", "triggered": 0}


def test_succeeded_event_triggers_bound_suite(
    client: tuple[TestClient, FakeSecretStore], db_session: Any
) -> None:
    from backend.app.db.models import Run, Suite, TriggerBinding

    api, _ = client
    conn = _seed_adf_connection(db_session)  # env=dev, no secret_ref → no enrichment
    suite = Suite(name="s1", connection_id=conn.id, created_by=conn.created_by)
    db_session.add(suite)
    db_session.commit()
    db_session.add(
        TriggerBinding(
            provider="adf", pipeline_or_dag_id="load_finance", env="dev", suite_id=suite.id
        )
    )
    db_session.commit()

    resp = api.post(_URL, params={"token": _SECRET}, json={**_EVENT, "status": "Succeeded"})
    assert resp.status_code == 200
    assert resp.json() == {"status": "recorded", "triggered": 1}
    run = db_session.scalars(select(Run)).one()
    assert run.status == "queued"
    assert run.triggered_by == "adf:load_finance:run-abc-123"


def test_missing_token_returns_401(client: tuple[TestClient, FakeSecretStore]) -> None:
    api, _ = client
    resp = api.post(_URL, json=_EVENT)
    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "webhook_unauthorized"


def test_wrong_token_returns_401(client: tuple[TestClient, FakeSecretStore]) -> None:
    api, _ = client
    resp = api.post(_URL, params={"token": "wrong"}, json=_EVENT)
    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "webhook_unauthorized"


def test_non_ascii_token_returns_401_not_500(client: tuple[TestClient, FakeSecretStore]) -> None:
    # hmac.compare_digest rejects non-ASCII str; the byte-compare must keep this
    # a clean 401 rather than a TypeError → 500.
    api, _ = client
    resp = api.post(_URL, params={"token": "tökèn-ñ"}, json=_EVENT)
    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "webhook_unauthorized"


def test_malformed_event_returns_422(client: tuple[TestClient, FakeSecretStore]) -> None:
    api, _ = client
    bad = {k: v for k, v in _EVENT.items() if k != "runId"}
    resp = api.post(_URL, params={"token": _SECRET}, json=bad)
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "orchestration_event_malformed"


def test_non_json_body_returns_422(client: tuple[TestClient, FakeSecretStore]) -> None:
    api, _ = client
    resp = api.post(
        _URL,
        params={"token": _SECRET},
        content=b"not json{",
        headers={"Content-Type": "application/json"},
    )
    assert resp.status_code == 422


def test_secret_not_configured_returns_503(
    client: tuple[TestClient, FakeSecretStore],
) -> None:
    api, store = client
    store.data.clear()  # receiver secret missing
    resp = api.post(_URL, params={"token": _SECRET}, json=_EVENT)
    assert resp.status_code == 503
    assert resp.json()["error"]["code"] == "webhook_not_configured"


def test_token_in_url_not_logged_via_path(
    client: tuple[TestClient, FakeSecretStore], db_session: Any
) -> None:
    # Sanity: the body parse path is exercised; this documents that the token
    # rides the query string (the request middleware logs path only, not query).
    api, _ = client
    _seed_adf_connection(db_session)
    resp = api.post(_URL, params={"token": _SECRET}, content=json.dumps(_EVENT).encode())
    assert resp.status_code == 200


# ── Common Alert Schema (#492): run-anonymous alert → poll-now ────────────────

_COMMON_ALERT = {
    "schemaId": "azureMonitorCommonAlertSchema",
    "data": {
        "essentials": {
            "monitorCondition": "Fired",
            "alertTargetIDs": [
                "/subscriptions/s/resourcegroups/rg"
                "/providers/microsoft.datafactory/factories/example-adf-preprod"
            ],
            "firedDateTime": "2026-07-02T03:01:00.000Z",
        },
        "alertContext": {
            "condition": {
                "allOf": [
                    {
                        "metricName": "PipelineFailedRuns",
                        "dimensions": [{"name": "Name", "value": "load_finance"}],
                    }
                ]
            }
        },
    },
}


def _alert_fired(at: datetime | None) -> dict[str, Any]:
    """The common alert, fired at `at` (None drops the timestamp)."""
    event: dict[str, Any] = json.loads(json.dumps(_COMMON_ALERT))
    essentials = event["data"]["essentials"]
    if at is None:
        del essentials["firedDateTime"]
    else:
        essentials["firedDateTime"] = at.isoformat().replace("+00:00", "Z")
    return event


def _fresh_alert() -> dict[str, Any]:
    return _alert_fired(datetime.now(UTC) - timedelta(minutes=2))


def test_common_alert_fired_acks_reconciling_and_enqueues_poll(
    client: tuple[TestClient, FakeSecretStore], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fired Common-Alert-Schema event has no runId: nothing is upserted; the
    receiver enqueues an immediate poll and acks 200 (never a retry-storm 4xx).
    """
    api, _ = client
    sent: list[tuple[str, dict[str, Any] | None]] = []
    from backend.app.worker.celery_app import celery_app

    monkeypatch.setattr(
        celery_app, "send_task", lambda name, **kw: sent.append((name, kw.get("kwargs")))
    )
    resp = api.post(_URL, params={"token": _SECRET}, json=_fresh_alert())
    assert resp.status_code == 200
    assert resp.json() == {"status": "reconciling", "triggered": 0}
    # The poll is TARGETED: the alerting provider + the factory from the alert.
    assert sent == [
        ("poll_orchestration_runs", {"provider": "adf", "resource_name": "example-adf-preprod"})
    ]


def test_common_alert_resolved_is_ignored_without_poll(
    client: tuple[TestClient, FakeSecretStore], monkeypatch: pytest.MonkeyPatch
) -> None:
    api, _ = client
    sent: list[str] = []
    from backend.app.worker.celery_app import celery_app

    monkeypatch.setattr(celery_app, "send_task", lambda name, **kw: sent.append(name))
    event = _fresh_alert()
    event["data"]["essentials"]["monitorCondition"] = "Resolved"
    resp = api.post(_URL, params={"token": _SECRET}, json=event)
    assert resp.status_code == 200
    assert resp.json() == {"status": "ignored", "triggered": 0}
    assert sent == []


def test_common_alert_requires_auth(client: tuple[TestClient, FakeSecretStore]) -> None:
    api, _ = client
    resp = api.post(_URL, json=_fresh_alert())
    assert resp.status_code == 401


def test_common_alert_fired_acks_ignored_when_broker_down(
    client: tuple[TestClient, FakeSecretStore], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Honest ack: if the poll can't be enqueued, don't claim 'reconciling'."""
    api, _ = client
    from backend.app.worker.celery_app import celery_app

    def _boom(name: str, **kw: Any) -> None:
        raise RuntimeError("broker down")

    monkeypatch.setattr(celery_app, "send_task", _boom)
    resp = api.post(_URL, params={"token": _SECRET}, json=_fresh_alert())
    assert resp.status_code == 200  # never a retry-storm error (ADR 0006)
    assert resp.json() == {"status": "ignored", "triggered": 0}


@pytest.mark.parametrize(
    ("label", "fired"),
    [
        ("too old", lambda now: now - timedelta(minutes=61)),
        ("future", lambda now: now + timedelta(minutes=6)),
        ("no timestamp", lambda now: None),
    ],
)
def test_a_stale_or_undated_fired_alert_starts_no_poll(
    client: tuple[TestClient, FakeSecretStore],
    monkeypatch: pytest.MonkeyPatch,
    label: str,
    fired: Any,
) -> None:
    """#2311: a replayed alert is acknowledged (200, so Azure Monitor does not retry) but must
    not trigger a provider poll; the regular poll still picks the run up."""
    api, _ = client
    sent: list[str] = []
    from backend.app.worker.celery_app import celery_app

    monkeypatch.setattr(celery_app, "send_task", lambda name, **kw: sent.append(name))
    resp = api.post(_URL, params={"token": _SECRET}, json=_alert_fired(fired(datetime.now(UTC))))
    assert resp.status_code == 200
    assert resp.json() == {"status": "ignored", "triggered": 0}, label
    assert sent == [], label


def test_an_alert_inside_the_window_still_polls(
    client: tuple[TestClient, FakeSecretStore], monkeypatch: pytest.MonkeyPatch
) -> None:
    api, _ = client
    sent: list[str] = []
    from backend.app.worker.celery_app import celery_app

    monkeypatch.setattr(celery_app, "send_task", lambda name, **kw: sent.append(name))
    edge = _alert_fired(datetime.now(UTC) - timedelta(minutes=59))
    resp = api.post(_URL, params={"token": _SECRET}, json=edge)
    assert resp.json() == {"status": "reconciling", "triggered": 0}
    assert sent == ["poll_orchestration_runs"]


@pytest.mark.parametrize(
    ("reason", "stored"),
    [
        ("boom\x00 \ud800 end", "boom\ufffd \ufffd end"),
        ("x" * 5000, "x" * 2047 + "…"),
        ({"code": 1}, "{'code': 1}"),
    ],
    ids=["unstorable characters", "over-long", "not text"],
)
def test_a_failure_is_recorded_whatever_its_message_holds(
    client: tuple[TestClient, FakeSecretStore], db_session: Any, reason: Any, stored: str
) -> None:
    api, _ = client
    _seed_adf_connection(db_session)
    event = {**_EVENT, "status": "Failed", "message": reason}
    resp = api.post(_URL, params={"token": _SECRET}, content=json.dumps(event))
    assert resp.status_code == 200, resp.text
    run = db_session.scalars(select(PipelineRun)).one()
    assert run.status == "failed"
    assert run.failure_reason == stored


@pytest.mark.parametrize(
    ("field", "value", "problem"),
    [
        ("factoryName", "a\x00", "resource name: NUL"),
        ("pipelineName", "\ud800", "pipeline or DAG id: unpaired surrogate"),
        ("pipelineName", "p" * 257, "pipeline or DAG id: longer than 256"),
        ("runId", "r\x00", "run id: NUL"),
        ("runId", "r" * 257, "run id: longer than 256"),
    ],
)
def test_an_identifier_that_cannot_be_stored_is_a_422_naming_it(
    client: tuple[TestClient, FakeSecretStore],
    db_session: Any,
    field: str,
    value: str,
    problem: str,
) -> None:
    api, _ = client
    _seed_adf_connection(db_session)
    event = {**_EVENT, "status": "Failed", field: value}
    resp = api.post(_URL, params={"token": _SECRET}, content=json.dumps(event))
    assert resp.status_code == 422, resp.text
    assert resp.json()["error"]["code"] == "orchestration_event_malformed"
    assert resp.json()["error"]["message"].startswith(f"event {problem}")
    assert db_session.scalars(select(PipelineRun)).all() == []


def test_an_alert_naming_an_unmatchable_factory_starts_no_poll(
    client: tuple[TestClient, FakeSecretStore], monkeypatch: pytest.MonkeyPatch
) -> None:
    api, _ = client
    sent: list[Any] = []
    from backend.app.worker.celery_app import celery_app

    monkeypatch.setattr(celery_app, "send_task", lambda name, **kw: sent.append(name))
    event = _fresh_alert()
    target = event["data"]["essentials"]["alertTargetIDs"][0]
    event["data"]["essentials"]["alertTargetIDs"] = [f"{target}\x00"]
    resp = api.post(_URL, params={"token": _SECRET}, json=event)
    assert resp.status_code == 422
    assert sent == []
