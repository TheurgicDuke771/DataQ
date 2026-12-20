"""dbt webhook endpoint tests via TestClient against a real Postgres."""

import hashlib
import hmac
import json
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from backend.app.core.config import get_settings
from backend.app.db.models import Connection, PipelineRun, Run, Suite, TriggerBinding, User
from backend.app.db.session import get_db
from backend.app.main import app
from backend.tests.support.fake_secret_store import FakeSecretStore, override_secret_store

_SIGNING_KEY = "dbt-hmac-signing-key-abc"
_PROJECT = "dataq_lineage"

_CALLBACK = {
    "project_name": _PROJECT,
    "job_name": "lineage_build",
    "invocation_id": "522104cf-f67a-463f-bc5b-b6057cc93a62",
    "status": "success",
}

_URL = "/api/v1/orchestration/events/dbt"


@pytest.fixture
def client(db_session: Any) -> Iterator[tuple[TestClient, FakeSecretStore]]:
    store = FakeSecretStore(initial={get_settings().dbt_webhook_secret_name: _SIGNING_KEY})
    app.dependency_overrides[get_db] = lambda: db_session
    override_secret_store(app, store)
    try:
        yield TestClient(app), store
    finally:
        app.dependency_overrides.clear()


def _sign(body: bytes, key: str = _SIGNING_KEY) -> str:
    return hmac.new(key.encode("utf-8"), body, hashlib.sha256).hexdigest()


def _post(api: TestClient, body: bytes, signature: str | None) -> Any:
    headers = {"Content-Type": "application/json"}
    if signature is not None:
        headers["X-DataQ-Signature"] = signature
    return api.post(_URL, content=body, headers=headers)


def _seed_dbt_connection(db_session: Any, *, project: str = _PROJECT) -> Connection:
    user = User(aad_object_id=uuid.uuid4().hex, email=f"dev-{uuid.uuid4().hex[:8]}@example.com")
    db_session.add(user)
    db_session.flush()
    conn = Connection(
        name="dbt-dev",
        type="dbt",
        env="dev",
        config={
            "project_name": project,
            "artifacts_uri": "adls://acct/raw/dbt",
            "jobs": ["lineage_build"],
        },
        created_by=user.id,
    )
    db_session.add(conn)
    db_session.commit()
    return conn


def test_valid_signed_event_records_run(
    client: tuple[TestClient, FakeSecretStore], db_session: Any
) -> None:
    api, _ = client
    _seed_dbt_connection(db_session)
    body = json.dumps(_CALLBACK).encode()
    resp = _post(api, body, _sign(body))
    assert resp.status_code == 200
    assert resp.json() == {"status": "recorded", "triggered": 0}

    row = db_session.scalars(select(PipelineRun)).first()
    assert row is not None
    assert row.provider == "dbt"
    assert row.provider_run_id == "522104cf-f67a-463f-bc5b-b6057cc93a62"
    assert row.status == "succeeded"
    assert row.env == "dev"  # resolved via project_name


def test_succeeded_event_triggers_bound_suite(
    client: tuple[TestClient, FakeSecretStore], db_session: Any
) -> None:
    api, _ = client
    conn = _seed_dbt_connection(db_session)
    suite = Suite(name="s1", connection_id=conn.id, created_by=conn.created_by)
    db_session.add(suite)
    db_session.commit()
    db_session.add(
        TriggerBinding(
            provider="dbt", pipeline_or_dag_id="lineage_build", env="dev", suite_id=suite.id
        )
    )
    db_session.commit()

    body = json.dumps(_CALLBACK).encode()
    resp = _post(api, body, _sign(body))
    assert resp.json() == {"status": "recorded", "triggered": 1}
    run = db_session.scalars(select(Run)).one()
    assert run.triggered_by == "dbt:lineage_build:522104cf-f67a-463f-bc5b-b6057cc93a62"


def test_invalid_signature_returns_401(client: tuple[TestClient, FakeSecretStore]) -> None:
    api, _ = client
    body = json.dumps(_CALLBACK).encode()
    resp = _post(api, body, _sign(body, key="wrong-key"))
    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "webhook_unauthorized"


def test_missing_signature_returns_401(client: tuple[TestClient, FakeSecretStore]) -> None:
    api, _ = client
    resp = _post(api, json.dumps(_CALLBACK).encode(), None)
    assert resp.status_code == 401


def test_non_ascii_signature_is_clean_auth_error_not_typeerror() -> None:
    # A non-ASCII signature str must yield a clean WebhookAuthError, not a
    # TypeError → 500 (see the Airflow twin test for the ASGI/latin-1 rationale).
    from backend.app.api.v1.orchestration import WebhookAuthError, _authenticate_dbt

    store = FakeSecretStore(initial={get_settings().dbt_webhook_secret_name: _SIGNING_KEY})
    with pytest.raises(WebhookAuthError):
        _authenticate_dbt(b"{}", "sïgnatüre-ñ", store)


def test_tampered_body_fails_signature(client: tuple[TestClient, FakeSecretStore]) -> None:
    api, _ = client
    body = json.dumps(_CALLBACK).encode()
    sig = _sign(body)
    tampered = json.dumps({**_CALLBACK, "job_name": "evil"}).encode()
    resp = _post(api, tampered, sig)  # signature is for the original body
    assert resp.status_code == 401


def test_malformed_event_returns_422(client: tuple[TestClient, FakeSecretStore]) -> None:
    api, _ = client
    bad = {k: v for k, v in _CALLBACK.items() if k != "invocation_id"}
    body = json.dumps(bad).encode()
    resp = _post(api, body, _sign(body))  # correctly signed, but missing invocation_id
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "orchestration_event_malformed"


def test_signing_key_not_configured_returns_503(client: tuple[TestClient, FakeSecretStore]) -> None:
    api, store = client
    store.data.clear()  # signing key missing
    body = json.dumps(_CALLBACK).encode()
    resp = _post(api, body, _sign(body))
    assert resp.status_code == 503
    assert resp.json()["error"]["code"] == "webhook_not_configured"


# ───────────────────── several dbt projects in one env ─────────────────────


def _seed_project(
    db_session: Any, *, name: str, project: str, jobs: list[str], env: str = "dev"
) -> Connection:
    user = User(aad_object_id=uuid.uuid4().hex, email=f"dev-{uuid.uuid4().hex[:8]}@example.com")
    db_session.add(user)
    db_session.flush()
    conn = Connection(
        name=name,
        type="dbt",
        env=env,
        config={"project_name": project, "artifacts_uri": "file:///dbt", "jobs": jobs},
        created_by=user.id,
    )
    db_session.add(conn)
    db_session.commit()
    return conn


def _bind(db_session: Any, conn: Connection, job: str) -> Suite:
    suite = Suite(name=f"s-{job}", connection_id=conn.id, created_by=conn.created_by)
    db_session.add(suite)
    db_session.flush()
    db_session.add(
        TriggerBinding(provider="dbt", pipeline_or_dag_id=job, env=conn.env, suite_id=suite.id)
    )
    db_session.commit()
    return suite


def _callback(project: str, job: str) -> bytes:
    return json.dumps(
        {**_CALLBACK, "project_name": project, "job_name": job, "invocation_id": uuid.uuid4().hex}
    ).encode()


def test_callback_is_attributed_to_its_own_project_in_a_shared_env(
    client: tuple[TestClient, FakeSecretStore], db_session: Any
) -> None:
    api, _ = client
    _seed_project(db_session, name="dbt-shop", project="shop", jobs=["shop_daily"])
    fin = _seed_project(db_session, name="dbt-fin", project="fin", jobs=["fin_daily"])
    suite = _bind(db_session, fin, "fin_daily")

    body = _callback("fin", "fin_daily")
    resp = _post(api, body, _sign(body))

    assert resp.json() == {"status": "recorded", "triggered": 1}
    assert db_session.scalars(select(PipelineRun.connection_id)).one() == fin.id
    assert db_session.scalars(select(Run.suite_id)).one() == suite.id


def test_callback_for_a_job_another_project_lists_is_not_attributed(
    client: tuple[TestClient, FakeSecretStore], db_session: Any
) -> None:
    api, _ = client
    _seed_project(db_session, name="dbt-shop", project="shop", jobs=["shop_daily"])
    fin = _seed_project(db_session, name="dbt-fin", project="fin", jobs=["fin_daily"])
    _bind(db_session, fin, "fin_daily")

    body = _callback("shop", "fin_daily")
    resp = _post(api, body, _sign(body))

    assert resp.json() == {"status": "ignored", "triggered": 0}
    assert db_session.scalars(select(PipelineRun)).all() == []
    assert db_session.scalars(select(Run)).all() == []


def test_unlisted_job_is_attributed_only_while_its_project_is_alone_in_the_env(
    client: tuple[TestClient, FakeSecretStore], db_session: Any
) -> None:
    api, _ = client
    shop = _seed_project(db_session, name="dbt-shop", project="shop", jobs=["shop_daily"])

    alone = _callback("shop", "adhoc")
    assert _post(api, alone, _sign(alone)).json()["status"] == "recorded"

    _seed_project(db_session, name="dbt-fin", project="fin", jobs=["fin_daily"])
    shared = _callback("shop", "adhoc")
    assert _post(api, shared, _sign(shared)).json()["status"] == "ignored"
    assert db_session.scalars(select(PipelineRun.connection_id)).all() == [shop.id]


def test_one_project_in_two_envs_resolves_to_the_env_that_lists_the_job(
    client: tuple[TestClient, FakeSecretStore], db_session: Any
) -> None:
    api, _ = client
    _seed_project(db_session, name="dbt-shop-dev", project="shop", jobs=["dev_build"])
    _seed_project(db_session, name="dbt-fin-dev", project="fin", jobs=["fin_daily"])
    qa = _seed_project(db_session, name="dbt-shop-qa", project="shop", jobs=["qa_build"], env="qa")

    body = _callback("shop", "qa_build")
    assert _post(api, body, _sign(body)).json()["status"] == "recorded"
    assert db_session.scalars(select(PipelineRun.connection_id)).one() == qa.id


def test_callback_for_an_unknown_project_is_ignored(
    client: tuple[TestClient, FakeSecretStore], db_session: Any
) -> None:
    api, _ = client
    _seed_project(db_session, name="dbt-shop", project="shop", jobs=["shop_daily"])

    body = _callback("marketing", "shop_daily")
    resp = _post(api, body, _sign(body))

    assert resp.status_code == 200
    assert resp.json() == {"status": "ignored", "triggered": 0}
    assert db_session.scalars(select(PipelineRun)).all() == []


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
    _seed_dbt_connection(db_session)
    event = {**_CALLBACK, "status": "error", "error": reason}
    resp = _post(api, json.dumps(event).encode(), _sign(json.dumps(event).encode()))
    assert resp.status_code == 200, resp.text
    run = db_session.scalars(select(PipelineRun)).one()
    assert run.status == "failed"
    assert run.failure_reason == stored


@pytest.mark.parametrize(
    ("field", "value", "problem"),
    [
        ("project_name", "a\x00", "resource name: NUL"),
        ("job_name", "\ud800", "pipeline or DAG id: unpaired surrogate"),
        ("job_name", "p" * 257, "pipeline or DAG id: longer than 256"),
        ("invocation_id", "r\x00", "run id: NUL"),
        ("invocation_id", "r" * 257, "run id: longer than 256"),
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
    _seed_dbt_connection(db_session)
    event = {**_CALLBACK, "status": "error", field: value}
    resp = _post(api, json.dumps(event).encode(), _sign(json.dumps(event).encode()))
    assert resp.status_code == 422, resp.text
    assert resp.json()["error"]["code"] == "orchestration_event_malformed"
    assert resp.json()["error"]["message"].startswith(f"event {problem}")
    assert db_session.scalars(select(PipelineRun)).all() == []
