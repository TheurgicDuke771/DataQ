"""Connection endpoint tests against a real Postgres (db_session) via TestClient."""

import json
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import select

from backend.app.core.auth import get_current_user
from backend.app.core.secret_names import connection_secret_ref
from backend.app.core.secrets import SecretWriteError
from backend.app.db.models import (
    AuditEvent,
    Check,
    Connection,
    Result,
    Run,
    Suite,
    TriggerBinding,
    User,
)
from backend.app.db.session import get_db
from backend.app.main import app
from backend.app.services import connection_service as svc
from backend.app.services import credential_health
from backend.app.services.failure_classifier import AUTH_FAILURE_REASON
from backend.tests.support.fake_secret_store import FakeSecretStore, override_secret_store

pytestmark = pytest.mark.usefixtures("reachable_stores")

_SF_CONFIG = {
    "account": "ab12345.eu-west-1",
    "user": "svc_dataq",
    "database": "ANALYTICS",
    "schema": "FINANCE",
    "warehouse": "WH_DQ",
    "role": "DQ_ROLE",
}

_ADF_CONFIG = {
    "subscription_id": "00000000-0000-0000-0000-000000000001",
    "resource_group": "rg-data",
    "factory_name": "example-adf-preprod",
    "tenant_id": "00000000-0000-0000-0000-0000000000aa",
    "client_id": "00000000-0000-0000-0000-0000000000bb",
}


def _adf_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "name": "adf-pre-prod",
        "type": "adf",
        "env": "dev",
        "config": dict(_ADF_CONFIG),
        "secret": "sp-secret",
    }
    payload.update(overrides)
    return payload


class _WriteFailStore(FakeSecretStore):
    """SecretStore whose set() fails — simulates Key Vault unreachable (#87)."""

    def set(self, name: str, value: str) -> None:
        raise SecretWriteError("key vault unreachable")


class _PassAdapter:
    def validate_config(self, raw: dict[str, Any]) -> Any:
        return None

    def test(self, raw: dict[str, Any], secret: str) -> None:
        return None


class _FailAdapter(_PassAdapter):
    def test(self, raw: dict[str, Any], secret: str) -> None:
        raise RuntimeError("warehouse unreachable")


class _OptionalSecretAdapter(_PassAdapter):
    """A `secret_optional=True` stand-in (the Iceberg/dbt shape, #351) — proves
    the route hands a credential-less adapter a real `None`, never "" or a
    placeholder, and never 502s for the missing secret.
    """

    secret_optional = True

    def __init__(self) -> None:
        self.received_secret: str | object | None = "UNSET"

    def test(self, raw: dict[str, Any], secret: str | None) -> None:
        self.received_secret = secret


@pytest.fixture
def client(db_session: Any) -> Iterator[tuple[TestClient, FakeSecretStore]]:
    store = FakeSecretStore()
    app.dependency_overrides[get_db] = lambda: db_session
    override_secret_store(app, store)
    try:
        yield TestClient(app), store
    finally:
        app.dependency_overrides.clear()


def _create_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "name": "finance-dev",
        "type": "snowflake",
        "env": "dev",
        "config": dict(_SF_CONFIG),
        "secret": "p@ss",
    }
    payload.update(overrides)
    return payload


# ───────────────────────── create ──────────────────────────────────


def test_create_returns_201_and_hides_secret(
    client: tuple[TestClient, FakeSecretStore], db_session: Any
) -> None:
    api, store = client
    resp = api.post("/api/v1/connections", json=_create_payload())

    assert resp.status_code == 201
    body = resp.json()
    assert body["type"] == "snowflake"
    assert body["has_secret"] is True
    # secret material must never appear in the response
    assert "secret" not in body
    assert "secret_ref" not in body
    # persisted + written through to the store
    conn = db_session.get(Connection, uuid.UUID(body["id"]))
    assert conn is not None
    assert store.data[conn.secret_ref] == "p@ss"


def test_a_blank_secret_is_rejected_rather_than_written(
    client: tuple[TestClient, FakeSecretStore], db_session: Any
) -> None:
    """`None` means "not supplied"; `""` is not a credential. Without a
    `min_length`, the service wrote the empty string straight through to the
    SecretStore and returned 200/201 — the connection then had no visible state
    until a run failed (the #954 blindness).
    """
    api, store = client
    blank_create = api.post("/api/v1/connections", json=_create_payload(secret=""))
    assert blank_create.status_code == 422

    created = api.post("/api/v1/connections", json=_create_payload())
    conn_id = created.json()["id"]
    ref = db_session.get(Connection, uuid.UUID(conn_id)).secret_ref

    resp = api.patch(f"/api/v1/connections/{conn_id}", json={"secret": ""})

    assert resp.status_code == 422
    # The stake: the working credential is still there, not blanked.
    assert store.data[ref] == "p@ss"


def test_create_unknown_type_returns_422(client: tuple[TestClient, FakeSecretStore]) -> None:
    api, _ = client
    resp = api.post("/api/v1/connections", json=_create_payload(type="oracle"))
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "connection_config_invalid"


def test_create_secret_write_failure_returns_502(db_session: Any) -> None:
    # Key Vault write failure must surface as a 502 envelope, not a generic 500 (#87).
    app.dependency_overrides[get_db] = lambda: db_session
    # override_secret_store, not a bare `app.dependency_overrides[...] = _WriteFailStore()`
    # assignment — see its docstring / the module docstring on fake_secret_store.py (#1251).
    override_secret_store(app, _WriteFailStore())
    try:
        resp = TestClient(app).post("/api/v1/connections", json=_create_payload())
        assert resp.status_code == 502
        assert resp.json()["error"]["code"] == "connection_secret_write_failed"
        # the half-inserted row must not survive
        assert db_session.scalars(select(Connection)).all() == []
    finally:
        app.dependency_overrides.clear()


def test_create_invalid_config_returns_422(client: tuple[TestClient, FakeSecretStore]) -> None:
    api, _ = client
    bad = {k: v for k, v in _SF_CONFIG.items() if k != "account"}
    resp = api.post("/api/v1/connections", json=_create_payload(config=bad))
    assert resp.status_code == 422


def test_create_invalid_env_returns_422(client: tuple[TestClient, FakeSecretStore]) -> None:
    api, _ = client
    resp = api.post("/api/v1/connections", json=_create_payload(env="staging"))
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "connection_config_invalid"


def test_create_duplicate_returns_409(client: tuple[TestClient, FakeSecretStore]) -> None:
    api, _ = client
    first = api.post("/api/v1/connections", json=_create_payload(name="dup"))
    assert first.status_code == 201
    resp = api.post("/api/v1/connections", json=_create_payload(name="dup"))
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "connection_conflict"


# ───────────────────────── ADF connection (#72) ────────────────────


def test_create_adf_returns_201(client: tuple[TestClient, FakeSecretStore]) -> None:
    api, _ = client
    resp = api.post("/api/v1/connections", json=_adf_payload())
    assert resp.status_code == 201
    body = resp.json()
    assert body["type"] == "adf"
    assert body["config"]["factory_name"] == "example-adf-preprod"
    assert body["has_secret"] is True


def test_second_adf_same_env_returns_409(client: tuple[TestClient, FakeSecretStore]) -> None:
    api, _ = client
    first = api.post("/api/v1/connections", json=_adf_payload(name="adf-a"))
    assert first.status_code == 201
    # different name, same (type, env): the orchestrator singleton guard fires.
    resp = api.post("/api/v1/connections", json=_adf_payload(name="adf-b"))
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "connection_conflict"
    assert "adf" in resp.json()["error"]["message"]


def test_adf_second_env_returns_201(client: tuple[TestClient, FakeSecretStore]) -> None:
    api, _ = client
    api.post("/api/v1/connections", json=_adf_payload(name="adf-dev", env="dev"))
    resp = api.post("/api/v1/connections", json=_adf_payload(name="adf-qa", env="qa"))
    assert resp.status_code == 201


# ───────────────────────── dbt: one connection per project ─────────


def _dbt_payload(name: str, project: str, jobs: list[str], env: str = "dev") -> dict[str, Any]:
    return {
        "name": name,
        "type": "dbt",
        "env": env,
        "config": {"project_name": project, "artifacts_uri": "file:///dbt", "jobs": jobs},
        "secret": None,
    }


def test_two_dbt_projects_share_an_env(client: tuple[TestClient, FakeSecretStore]) -> None:
    api, _ = client
    first = api.post("/api/v1/connections", json=_dbt_payload("dbt-shop", "shop", ["shop_daily"]))
    second = api.post("/api/v1/connections", json=_dbt_payload("dbt-fin", "fin", ["fin_daily"]))
    assert (first.status_code, second.status_code) == (201, 201)


def test_second_dbt_connection_for_one_project_in_an_env_returns_409(
    client: tuple[TestClient, FakeSecretStore],
) -> None:
    api, _ = client
    first = api.post("/api/v1/connections", json=_dbt_payload("dbt-a", "shop", ["a"]))
    assert first.status_code == 201
    resp = api.post("/api/v1/connections", json=_dbt_payload("dbt-b", "shop", ["b"]))
    assert resp.status_code == 409
    error = resp.json()["error"]
    assert error["code"] == "connection_conflict"
    assert error["detail"] == {
        "type": "dbt",
        "env": "dev",
        "field": "project_name",
        "value": "shop",
    }


def test_one_dbt_project_in_two_envs_is_allowed(
    client: tuple[TestClient, FakeSecretStore],
) -> None:
    api, _ = client
    first = api.post("/api/v1/connections", json=_dbt_payload("dbt-dev", "shop", ["d"]))
    assert first.status_code == 201
    resp = api.post("/api/v1/connections", json=_dbt_payload("dbt-qa", "shop", ["d"], env="qa"))
    assert resp.status_code == 201


def test_dbt_job_listed_on_another_project_in_the_env_returns_409(
    client: tuple[TestClient, FakeSecretStore],
) -> None:
    api, _ = client
    api.post("/api/v1/connections", json=_dbt_payload("dbt-shop", "shop", ["nightly", "hourly"]))
    resp = api.post("/api/v1/connections", json=_dbt_payload("dbt-fin", "fin", ["nightly", "x"]))
    assert resp.status_code == 409
    error = resp.json()["error"]
    assert error["code"] == "connection_conflict"
    assert error["detail"]["values"] == ["nightly"]
    assert error["detail"]["connection"] == "dbt-shop"


def test_dbt_update_that_takes_a_sibling_job_or_project_returns_409(
    client: tuple[TestClient, FakeSecretStore],
) -> None:
    api, _ = client
    api.post("/api/v1/connections", json=_dbt_payload("dbt-shop", "shop", ["nightly"]))
    fin = api.post("/api/v1/connections", json=_dbt_payload("dbt-fin", "fin", ["fin_daily"]))
    fin_id = fin.json()["id"]
    config = dict(fin.json()["config"])

    taken_job = api.patch(
        f"/api/v1/connections/{fin_id}",
        json={"config": {**config, "jobs": ["fin_daily", "nightly"]}, "skip_test": True},
    )
    assert taken_job.status_code == 409
    assert taken_job.json()["error"]["detail"]["values"] == ["nightly"]

    taken_project = api.patch(
        f"/api/v1/connections/{fin_id}",
        json={"config": {**config, "project_name": "shop"}, "skip_test": True},
    )
    assert taken_project.status_code == 409
    assert taken_project.json()["error"]["detail"]["field"] == "project_name"

    own_jobs = api.patch(
        f"/api/v1/connections/{fin_id}",
        json={"config": {**config, "jobs": ["fin_daily", "fin_hourly"]}, "skip_test": True},
    )
    assert own_jobs.status_code == 200


def test_dbt_blank_project_name_returns_422(client: tuple[TestClient, FakeSecretStore]) -> None:
    api, _ = client
    resp = api.post("/api/v1/connections", json=_dbt_payload("dbt-blank", "  ", ["a"]))
    assert resp.status_code == 422


def _bind(
    db_session: Any, job: str, *, env: str = "dev", enabled: bool = True, provider: str = "dbt"
) -> None:
    """An enabled-or-not trigger binding on ``job``, on a suite of a throwaway warehouse."""
    owner = User(aad_object_id=uuid.uuid4().hex, email=f"o-{uuid.uuid4().hex[:8]}@example.com")
    db_session.add(owner)
    db_session.flush()
    warehouse = Connection(
        name=f"pg-{uuid.uuid4().hex[:8]}",
        type="postgres",
        env=env,
        config={},
        created_by=owner.id,
    )
    db_session.add(warehouse)
    db_session.flush()
    suite = Suite(name=f"s-{uuid.uuid4().hex[:8]}", connection_id=warehouse.id, created_by=owner.id)
    db_session.add(suite)
    db_session.flush()
    db_session.add(
        TriggerBinding(
            provider=provider, pipeline_or_dag_id=job, env=env, suite_id=suite.id, enabled=enabled
        )
    )
    db_session.commit()


def _created(api: TestClient, payload: dict[str, Any]) -> dict[str, Any]:
    resp = api.post("/api/v1/connections", json=payload)
    assert resp.status_code == 201, resp.text
    return dict(resp.json())


def _assert_stranded(resp: Any, jobs: list[str]) -> None:
    assert resp.status_code == 409, resp.text
    error = resp.json()["error"]
    assert error["code"] == "connection_conflict"
    assert error["detail"]["reason"] == "bindings_stranded"
    assert error["detail"]["values"] == jobs


def test_a_second_dbt_connection_that_would_strand_a_bound_job_returns_409(
    client: tuple[TestClient, FakeSecretStore], db_session: Any
) -> None:
    api, _ = client
    _created(api, _dbt_payload("dbt-shop", "shop", ["nightly"]))
    # Alone in its env, dbt-shop takes runs of a job it does not list, so this binding fires.
    _bind(db_session, "adhoc")

    resp = api.post("/api/v1/connections", json=_dbt_payload("dbt-fin", "fin", ["fin_daily"]))
    _assert_stranded(resp, ["adhoc"])
    assert "adhoc" in resp.json()["error"]["message"]
    assert db_session.scalars(select(Connection.name).where(Connection.type == "dbt")).all() == [
        "dbt-shop"
    ]

    # Listing the job on the new project gives its runs a home.
    _created(api, _dbt_payload("dbt-fin", "fin", ["fin_daily", "adhoc"]))


def test_only_enabled_dbt_bindings_in_the_env_hold_a_second_connection_back(
    client: tuple[TestClient, FakeSecretStore], db_session: Any
) -> None:
    api, _ = client
    _created(api, _dbt_payload("dbt-shop", "shop", ["nightly"]))
    _bind(db_session, "paused", enabled=False)
    _bind(db_session, "other_env", env="qa")
    _bind(db_session, "adhoc", provider="adf")
    _created(api, _dbt_payload("dbt-fin", "fin", ["fin_daily"]))


def test_a_dbt_binding_already_stranded_does_not_hold_other_changes_back(
    client: tuple[TestClient, FakeSecretStore], db_session: Any
) -> None:
    api, _ = client
    _created(api, _dbt_payload("dbt-shop", "shop", ["nightly"]))
    fin = _created(api, _dbt_payload("dbt-fin", "fin", ["fin_daily"]))
    # Bound after the env had two connections: the binding's own warning already said so.
    _bind(db_session, "adhoc")

    _created(api, _dbt_payload("dbt-ops", "ops", ["ops_daily"]))
    edited = api.patch(
        f"/api/v1/connections/{fin['id']}",
        json={"config": {**fin["config"], "jobs": ["fin_daily", "fin_hourly"]}, "skip_test": True},
    )
    assert edited.status_code == 200, edited.text


def test_a_dbt_edit_that_unlists_a_bound_job_beside_a_sibling_returns_409(
    client: tuple[TestClient, FakeSecretStore], db_session: Any
) -> None:
    api, _ = client
    shop = _created(api, _dbt_payload("dbt-shop", "shop", ["nightly", "hourly"]))
    _created(api, _dbt_payload("dbt-fin", "fin", ["fin_daily"]))
    _bind(db_session, "hourly")

    resp = api.patch(
        f"/api/v1/connections/{shop['id']}",
        json={"config": {**shop["config"], "jobs": ["nightly"]}, "skip_test": True},
    )
    _assert_stranded(resp, ["hourly"])
    stored = db_session.get(Connection, uuid.UUID(shop["id"]))
    db_session.refresh(stored)
    assert stored.config["jobs"] == ["nightly", "hourly"]


def test_deleting_the_dbt_connection_that_lists_a_bound_job_returns_409(
    client: tuple[TestClient, FakeSecretStore], db_session: Any
) -> None:
    api, _ = client
    _created(api, _dbt_payload("dbt-shop", "shop", ["nightly"]))
    fin = _created(api, _dbt_payload("dbt-fin", "fin", ["fin_daily"]))
    ops = _created(api, _dbt_payload("dbt-ops", "ops", ["ops_daily"]))
    _bind(db_session, "fin_daily")

    _assert_stranded(api.delete(f"/api/v1/connections/{fin['id']}"), ["fin_daily"])
    assert db_session.get(Connection, uuid.UUID(fin["id"])) is not None

    # With one connection left it takes every run, so the binding still fires.
    ops_deleted = api.delete(f"/api/v1/connections/{ops['id']}")
    assert ops_deleted.status_code == 204
    fin_deleted = api.delete(f"/api/v1/connections/{fin['id']}")
    assert fin_deleted.status_code == 204


def test_list_filters_by_adf_type(client: tuple[TestClient, FakeSecretStore]) -> None:
    api, _ = client
    api.post("/api/v1/connections", json=_create_payload(name="sf"))
    api.post("/api/v1/connections", json=_adf_payload(name="adf"))
    adf_only = api.get("/api/v1/connections", params={"type": "adf"}).json()
    assert [c["name"] for c in adf_only] == ["adf"]
    assert all(c["type"] == "adf" for c in adf_only)


# ───────────────────────── read / list ─────────────────────────────


def test_list_returns_created(client: tuple[TestClient, FakeSecretStore]) -> None:
    api, _ = client
    api.post("/api/v1/connections", json=_create_payload(name="a"))
    api.post("/api/v1/connections", json=_create_payload(name="b", env="qa"))

    all_conns = api.get("/api/v1/connections").json()
    assert {c["name"] for c in all_conns} == {"a", "b"}
    qa = api.get("/api/v1/connections", params={"env": "qa"}).json()
    assert [c["name"] for c in qa] == ["b"]


def test_get_returns_connection(client: tuple[TestClient, FakeSecretStore]) -> None:
    api, _ = client
    cid = api.post("/api/v1/connections", json=_create_payload()).json()["id"]
    resp = api.get(f"/api/v1/connections/{cid}")
    assert resp.status_code == 200
    assert resp.json()["id"] == cid


def test_get_unknown_returns_404(client: tuple[TestClient, FakeSecretStore]) -> None:
    api, _ = client
    resp = api.get(f"/api/v1/connections/{uuid.uuid4()}")
    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "connection_not_found"


# ───────────────────────── update / delete ─────────────────────────


def test_patch_updates_name(client: tuple[TestClient, FakeSecretStore]) -> None:
    api, _ = client
    cid = api.post("/api/v1/connections", json=_create_payload()).json()["id"]
    resp = api.patch(f"/api/v1/connections/{cid}", json={"name": "renamed"})
    assert resp.status_code == 200
    assert resp.json()["name"] == "renamed"


def test_delete_returns_204_then_404(client: tuple[TestClient, FakeSecretStore]) -> None:
    api, _ = client
    cid = api.post("/api/v1/connections", json=_create_payload()).json()["id"]
    deleted = api.delete(f"/api/v1/connections/{cid}")
    assert deleted.status_code == 204
    gone = api.get(f"/api/v1/connections/{cid}")
    assert gone.status_code == 404


def test_delete_with_dependent_suite_is_409_envelope_not_500(
    client: tuple[TestClient, FakeSecretStore],
) -> None:
    """#753 at the wire: the FK conflict surfaces as the standard 409 error
    envelope naming the dependent suites — never an unhandled 500.
    """
    api, _ = client
    cid = api.post("/api/v1/connections", json=_create_payload()).json()["id"]
    suite = api.post("/api/v1/suites", json={"name": "uses-conn", "connection_id": cid})
    assert suite.status_code == 201

    resp = api.delete(f"/api/v1/connections/{cid}")
    assert resp.status_code == 409
    err = resp.json()["error"]
    assert err["code"] == "connection_in_use"
    assert err["detail"]["total"] == 1
    assert err["detail"]["suites"][0]["name"] == "uses-conn"

    # Removing the dependent unblocks the delete.
    suite_deleted = api.delete(f"/api/v1/suites/{suite.json()['id']}")
    assert suite_deleted.status_code == 204
    conn_deleted = api.delete(f"/api/v1/connections/{cid}")
    assert conn_deleted.status_code == 204


# ───────────────────────── test connectivity ───────────────────────


def test_test_endpoint_ok(
    client: tuple[TestClient, FakeSecretStore], monkeypatch: pytest.MonkeyPatch
) -> None:
    api, _ = client
    cid = api.post("/api/v1/connections", json=_create_payload()).json()["id"]
    monkeypatch.setattr(svc, "get_connection_adapter", lambda t: _PassAdapter())
    resp = api.post(f"/api/v1/connections/{cid}/test")
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}


def test_test_endpoint_failure_returns_502(
    client: tuple[TestClient, FakeSecretStore], monkeypatch: pytest.MonkeyPatch
) -> None:
    api, _ = client
    cid = api.post("/api/v1/connections", json=_create_payload()).json()["id"]
    monkeypatch.setattr(svc, "get_connection_adapter", lambda t: _FailAdapter())
    resp = api.post(f"/api/v1/connections/{cid}/test")
    assert resp.status_code == 502
    assert resp.json()["error"]["code"] == "connection_test_failed"


def _ref(cid: str, payload: dict[str, object] | None = None) -> str:
    """The vault key the service mints for a connection created from `_create_payload`."""
    body = payload or _create_payload()
    return connection_secret_ref(
        connection_id=cid,
        env=str(body["env"]),
        name=str(body["name"]),
        conn_type=str(body["type"]),
    )


# ───────────────────────── re-auth (rotate + verify) ───────────────


def test_reauth_rotates_credential_and_verifies(
    client: tuple[TestClient, FakeSecretStore], monkeypatch: pytest.MonkeyPatch
) -> None:
    api, store = client
    cid = api.post("/api/v1/connections", json=_create_payload()).json()["id"]
    assert store.data[_ref(cid)] == "p@ss"  # original credential

    monkeypatch.setattr(svc, "get_connection_adapter", lambda t: _PassAdapter())
    resp = api.post(f"/api/v1/connections/{cid}/reauth", json={"secret": "rotated"})
    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "tested": True}
    assert store.data[_ref(cid)] == "rotated"  # credential rotated in the store


def test_reauth_failed_verify_returns_422_and_keeps_the_old_credential(
    client: tuple[TestClient, FakeSecretStore], monkeypatch: pytest.MonkeyPatch
) -> None:
    api, store = client
    cid = api.post("/api/v1/connections", json=_create_payload()).json()["id"]

    # #1927: the new credential is tested BEFORE it is written, so a rejected one never
    # replaces the stored one.
    monkeypatch.setattr(svc, "get_connection_adapter", lambda t: _FailAdapter())
    resp = api.post(f"/api/v1/connections/{cid}/reauth", json={"secret": "still-bad"})
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "connection_test_failed_on_save"
    assert store.data[_ref(cid)] == "p@ss"


def test_reauth_secret_write_failure_returns_502(
    client: tuple[TestClient, FakeSecretStore],
) -> None:
    api, _ = client
    cid = api.post("/api/v1/connections", json=_create_payload()).json()["id"]
    # Swap in a store whose set() fails only for the re-auth call (Key Vault down).
    override_secret_store(app, _WriteFailStore())
    resp = api.post(f"/api/v1/connections/{cid}/reauth", json={"secret": "rotated"})
    assert resp.status_code == 502
    assert resp.json()["error"]["code"] == "connection_secret_write_failed"


def test_reauth_unknown_connection_returns_404(client: tuple[TestClient, FakeSecretStore]) -> None:
    api, _ = client
    resp = api.post(f"/api/v1/connections/{uuid.uuid4()}/reauth", json={"secret": "x"})
    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "connection_not_found"


def test_reauth_requires_a_secret(client: tuple[TestClient, FakeSecretStore]) -> None:
    api, _ = client
    cid = api.post("/api/v1/connections", json=_create_payload()).json()["id"]
    resp = api.post(f"/api/v1/connections/{cid}/reauth", json={})
    assert resp.status_code == 422
    resp = api.post(f"/api/v1/connections/{cid}/reauth", json={"secret": ""})
    assert resp.status_code == 422


# ───────────────────────── draft connection test (#351) ────────────


def _draft_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "type": "snowflake",
        "env": "dev",
        "config": dict(_SF_CONFIG),
        "secret": "p@ss",
    }
    payload.update(overrides)
    return payload


def test_draft_test_ok(
    client: tuple[TestClient, FakeSecretStore], monkeypatch: pytest.MonkeyPatch
) -> None:
    api, _ = client
    monkeypatch.setattr(svc, "get_connection_adapter", lambda t: _PassAdapter())
    resp = api.post("/api/v1/connections/test", json=_draft_payload())
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}


def test_draft_test_failure_returns_502(
    client: tuple[TestClient, FakeSecretStore], monkeypatch: pytest.MonkeyPatch
) -> None:
    api, _ = client
    monkeypatch.setattr(svc, "get_connection_adapter", lambda t: _FailAdapter())
    resp = api.post("/api/v1/connections/test", json=_draft_payload())
    assert resp.status_code == 502
    assert resp.json()["error"]["code"] == "connection_test_failed"


def test_draft_test_missing_secret_returns_502(
    client: tuple[TestClient, FakeSecretStore], monkeypatch: pytest.MonkeyPatch
) -> None:
    # An adapter that would happily pass never even runs — no credential means
    # nothing to probe with, same as the saved-connection contract.
    api, _ = client
    monkeypatch.setattr(svc, "get_connection_adapter", lambda t: _PassAdapter())
    resp = api.post("/api/v1/connections/test", json=_draft_payload(secret=None))
    assert resp.status_code == 502
    assert resp.json()["error"]["code"] == "connection_test_failed"


def test_draft_test_snowflake_without_secret_still_502s_with_clear_message(
    client: tuple[TestClient, FakeSecretStore],
) -> None:
    """Snowflake's credential is NOT optional (#351 review) — must still 502 with the clear "a
    credential is required" message rather than silently letting a `None` through to the
    adapter. No adapter monkeypatch: the REAL `SnowflakeConnectionAdapter` is used, and the 502
    fires before the adapter is ever invoked (so no network call happens either way).
    """
    api, _ = client
    resp = api.post("/api/v1/connections/test", json=_draft_payload(secret=None))
    assert resp.status_code == 502
    assert resp.json()["error"]["message"] == "a credential is required to test this connection"


# ──────── secret_optional — Iceberg/dbt credential-less configs (#351) ─────


def test_draft_test_secret_optional_adapter_allows_missing_secret(
    client: tuple[TestClient, FakeSecretStore], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Iceberg/dbt (`secret_optional`) — a legitimate credential-less draft
    must not 502 just because `secret` is absent, and the adapter must
    receive a real `None`, never "" or a placeholder.
    """
    api, _ = client
    adapter = _OptionalSecretAdapter()
    monkeypatch.setattr(svc, "get_connection_adapter", lambda t: adapter)
    resp = api.post(
        "/api/v1/connections/test",
        json=_draft_payload(type="iceberg", config={"catalog_type": "glue"}, secret=None),
    )
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}
    assert adapter.received_secret is None


@pytest.mark.real_adapter_test
def test_draft_test_iceberg_glue_catalog_with_no_secret_succeeds(
    client: tuple[TestClient, FakeSecretStore], monkeypatch: pytest.MonkeyPatch
) -> None:
    """End-to-end against the REAL `IcebergConnectionAdapter` (only the
    network-touching `pyiceberg.catalog.load_catalog` call mocked out, the
    same pattern `test_iceberg.py` uses) — a Glue catalog needs no
    credential, so a draft test with `secret=None` must pass.
    """
    api, _ = client

    class _FakeCatalog:
        def list_namespaces(self) -> list[str]:
            return []

    def fake_load_catalog(name: str, **props: Any) -> _FakeCatalog:
        # No credential was configured, so nothing should have been injected.
        assert "token" not in props
        return _FakeCatalog()

    monkeypatch.setattr("pyiceberg.catalog.load_catalog", fake_load_catalog)
    resp = api.post(
        "/api/v1/connections/test",
        json={"type": "iceberg", "env": "dev", "config": {"catalog_type": "glue"}, "secret": None},
    )
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}


def _draft_dbt_test(api: TestClient, artifacts_uri: str) -> Any:
    return api.post(
        "/api/v1/connections/test",
        json={
            "type": "dbt",
            "env": "dev",
            "config": {
                "project_name": "analytics",
                "artifacts_uri": artifacts_uri,
                "jobs": ["nightly"],
            },
            "secret": None,
        },
    )


@pytest.mark.real_adapter_test
def test_draft_test_dbt_file_scheme_with_no_secret_succeeds(
    client: tuple[TestClient, FakeSecretStore], tmp_path: Path
) -> None:
    """End-to-end against the REAL `DbtConnectionAdapter` — a local `file://`
    artifacts path needs no credential (the connection docstring).
    """
    api, _ = client
    latest = tmp_path / "nightly" / "latest"
    latest.mkdir(parents=True)
    (latest / "run_results.json").write_text('{"metadata": {}, "results": []}')

    resp = _draft_dbt_test(api, f"file://{tmp_path}")
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}


@pytest.mark.real_adapter_test
def test_draft_test_dbt_with_nothing_published_fails_naming_the_path(
    client: tuple[TestClient, FakeSecretStore], tmp_path: Path
) -> None:
    # A mistyped artifacts_uri used to test green while the poller found nothing (#2215).
    api, _ = client
    resp = _draft_dbt_test(api, f"file://{tmp_path}")
    assert resp.status_code == 502
    assert f"file://{tmp_path}/nightly/latest/run_results.json" in resp.json()["error"]["message"]


@pytest.mark.real_adapter_test
def test_test_endpoint_secret_optional_saved_connection_succeeds(
    client: tuple[TestClient, FakeSecretStore], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Saved-path parity: a connection saved with NO credential (a legitimate
    credential-less catalog) must still test green via `/connections/{id}/test`,
    not 502 "connection has no stored credential to test with".
    """
    api, _ = client

    class _FakeCatalog:
        def list_namespaces(self) -> list[str]:
            return []

    monkeypatch.setattr("pyiceberg.catalog.load_catalog", lambda name, **props: _FakeCatalog())
    created = api.post(
        "/api/v1/connections",
        json={
            "name": "iceberg-glue",
            "type": "iceberg",
            "env": "dev",
            "config": {"catalog_type": "glue"},
        },
    )
    assert created.status_code == 201
    assert created.json()["has_secret"] is False
    cid = created.json()["id"]

    resp = api.post(f"/api/v1/connections/{cid}/test")
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}


# ────────── a SECOND credential — the Iceberg catalog secret (#1181) ─────────

_ICEBERG_SQL_CONFIG = {"catalog_type": "sql", "catalog_uri": "sqlite:///w"}


def test_create_iceberg_with_catalog_secret_hides_both_secrets(
    client: tuple[TestClient, FakeSecretStore],
) -> None:
    api, store = client
    resp = api.post(
        "/api/v1/connections",
        json={
            "name": "harness-iceberg",
            "type": "iceberg",
            "env": "dev",
            "config": dict(_ICEBERG_SQL_CONFIG),
            "secret": "storage-key",
            "catalog_secret": "catalog-db-pw",
        },
    )
    assert resp.status_code == 201
    body = resp.json()
    assert "catalog_secret" not in body
    assert "catalog-db-pw" not in str(body)
    assert "storage-key" not in str(body)
    ref = body["config"]["catalog_secret_name"]
    assert ref != body["config"].get("secret_ref")  # distinct from the storage credential
    assert store.data[ref] == "catalog-db-pw"


def test_create_catalog_secret_unsupported_type_returns_422(
    client: tuple[TestClient, FakeSecretStore],
) -> None:
    """Snowflake's config model has no `catalog_secret_name` field to point at —
    the write must be rejected before anything is persisted.
    """
    api, store = client
    resp = api.post("/api/v1/connections", json=_create_payload(catalog_secret="nope"))
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "connection_config_invalid"
    assert store.data == {}


def test_patch_rotates_catalog_secret_reusing_the_same_ref(
    client: tuple[TestClient, FakeSecretStore],
) -> None:
    api, store = client
    created = api.post(
        "/api/v1/connections",
        json={
            "name": "harness-iceberg",
            "type": "iceberg",
            "env": "dev",
            "config": dict(_ICEBERG_SQL_CONFIG),
            "catalog_secret": "pw-v1",
        },
    )
    assert created.status_code == 201
    cid = created.json()["id"]
    ref = created.json()["config"]["catalog_secret_name"]

    resp = api.patch(f"/api/v1/connections/{cid}", json={"catalog_secret": "pw-v2"})
    assert resp.status_code == 200
    assert resp.json()["config"]["catalog_secret_name"] == ref
    assert store.data[ref] == "pw-v2"


@pytest.mark.real_adapter_test
def test_draft_test_iceberg_sql_catalog_with_catalog_secret_injects_password(
    client: tuple[TestClient, FakeSecretStore], monkeypatch: pytest.MonkeyPatch
) -> None:
    """End-to-end against the REAL `IcebergConnectionAdapter` (only
    `pyiceberg.catalog.load_catalog` mocked out): a draft's `catalog_secret` —
    the raw value, since nothing is stored yet to name via `_secret_name` — must
    reach the adapter and get injected into the catalog URI's userinfo.
    """
    api, _ = client
    captured: dict[str, Any] = {}

    class _FakeCatalog:
        def list_namespaces(self) -> list[str]:
            return []

    def fake_load_catalog(name: str, **props: Any) -> _FakeCatalog:
        captured.update(props)
        return _FakeCatalog()

    monkeypatch.setattr("pyiceberg.catalog.load_catalog", fake_load_catalog)
    resp = api.post(
        "/api/v1/connections/test",
        json={
            "type": "iceberg",
            "env": "dev",
            "config": {
                "catalog_type": "sql",
                "catalog_uri": "postgresql://catalog_user@localhost:5432/catalog",
            },
            "secret": None,
            "catalog_secret": "db-pw",
        },
    )
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}
    assert captured["uri"] == "postgresql://catalog_user:db-pw@localhost:5432/catalog"
    assert "db-pw" not in resp.text


def test_draft_test_unknown_type_returns_422(client: tuple[TestClient, FakeSecretStore]) -> None:
    api, _ = client
    resp = api.post("/api/v1/connections/test", json=_draft_payload(type="oracle"))
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "connection_config_invalid"


def test_draft_test_invalid_config_returns_422(client: tuple[TestClient, FakeSecretStore]) -> None:
    api, _ = client
    bad = {k: v for k, v in _SF_CONFIG.items() if k != "account"}
    resp = api.post("/api/v1/connections/test", json=_draft_payload(config=bad))
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "connection_config_invalid"


def test_draft_test_env_is_optional(
    client: tuple[TestClient, FakeSecretStore], monkeypatch: pytest.MonkeyPatch
) -> None:
    # env plays no role in the probe itself — a caller that hasn't picked one
    # yet still gets a full connectivity check, not a 422.
    api, _ = client
    monkeypatch.setattr(svc, "get_connection_adapter", lambda t: _PassAdapter())
    payload = _draft_payload()
    del payload["env"]
    resp = api.post("/api/v1/connections/test", json=payload)
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}


def test_draft_test_invalid_env_returns_422(client: tuple[TestClient, FakeSecretStore]) -> None:
    api, _ = client
    resp = api.post("/api/v1/connections/test", json=_draft_payload(env="staging"))
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "connection_config_invalid"


def test_draft_test_persists_nothing(
    client: tuple[TestClient, FakeSecretStore], db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The whole point of the endpoint: no `connections` row, no SecretStore
    write — a failed OR a successful probe must leave both untouched.
    """
    api, store = client
    monkeypatch.setattr(svc, "get_connection_adapter", lambda t: _PassAdapter())
    ok = api.post("/api/v1/connections/test", json=_draft_payload())
    assert ok.status_code == 200

    monkeypatch.setattr(svc, "get_connection_adapter", lambda t: _FailAdapter())
    failed = api.post("/api/v1/connections/test", json=_draft_payload())
    assert failed.status_code == 502

    assert db_session.scalars(select(Connection)).all() == []
    assert store.data == {}


def test_draft_test_requires_auth(db_session: Any) -> None:
    store = FakeSecretStore()
    app.dependency_overrides[get_db] = lambda: db_session
    override_secret_store(app, store)

    def _reject() -> None:
        raise HTTPException(status_code=401, detail="unauthorized")

    app.dependency_overrides[get_current_user] = _reject
    try:
        resp = TestClient(app).post("/api/v1/connections/test", json=_draft_payload())
        assert resp.status_code == 401
    finally:
        app.dependency_overrides.clear()


def test_both_test_routes_resolve(
    client: tuple[TestClient, FakeSecretStore], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The static `/connections/test` and the parameterized
    `/connections/{connection_id}/test` are different path shapes (two segments
    vs three) — this pins down that both resolve to their own handler rather
    than one shadowing the other.
    """
    api, _ = client
    monkeypatch.setattr(svc, "get_connection_adapter", lambda t: _PassAdapter())
    cid = api.post("/api/v1/connections", json=_create_payload()).json()["id"]

    saved = api.post(f"/api/v1/connections/{cid}/test")
    assert saved.status_code == 200
    assert saved.json() == {"ok": True}

    draft = api.post("/api/v1/connections/test", json=_draft_payload())
    assert draft.status_code == 200
    assert draft.json() == {"ok": True}


# ───────────────────────── auth gating ─────────────────────────────


def test_create_requires_auth(db_session: Any) -> None:
    store = FakeSecretStore()
    app.dependency_overrides[get_db] = lambda: db_session
    override_secret_store(app, store)

    def _reject() -> None:
        raise HTTPException(status_code=401, detail="unauthorized")

    app.dependency_overrides[get_current_user] = _reject
    try:
        resp = TestClient(app).post("/api/v1/connections", json=_create_payload())
        assert resp.status_code == 401
        rows = db_session.scalars(select(Connection)).all()
        assert rows == []  # handler must not have created a row
    finally:
        app.dependency_overrides.clear()


# ───────────────────────── version history ─────────────────────────


def test_list_versions_returns_history_newest_first(
    client: tuple[TestClient, FakeSecretStore],
) -> None:
    api, _ = client
    cid = api.post("/api/v1/connections", json=_create_payload()).json()["id"]
    api.patch(f"/api/v1/connections/{cid}", json={"name": "renamed"})

    resp = api.get(f"/api/v1/connections/{cid}/versions")
    assert resp.status_code == 200
    body = resp.json()
    assert [v["version_no"] for v in body] == [2, 1]
    assert body[0]["name"] == "renamed"
    assert body[0]["changed_by_name"] is not None  # the dev-bypass author
    assert all("secret" not in v for v in body)  # credential never surfaced


def test_list_versions_unknown_connection_404(client: tuple[TestClient, FakeSecretStore]) -> None:
    api, _ = client
    resp = api.get(f"/api/v1/connections/{uuid.uuid4()}/versions")
    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "connection_not_found"


# ───────────────────────── version redaction (#685) ─────────────────


def _connection_with_history(api: TestClient) -> str:
    """v1 holds a value pasted by mistake, v2 edits it out (so v2 is current)."""
    cid = api.post(
        "/api/v1/connections",
        json=_create_payload(config={**_SF_CONFIG, "role": "PASTED_TOKEN"}),
    ).json()["id"]
    api.patch(f"/api/v1/connections/{cid}", json={"config": dict(_SF_CONFIG), "skip_test": True})
    return str(cid)


def test_admin_redacts_a_version_and_the_drawer_sees_a_tombstone(
    client: tuple[TestClient, FakeSecretStore], db_session: Any
) -> None:
    api, _ = client
    cid = _connection_with_history(api)

    resp = api.delete(f"/api/v1/connections/{cid}/versions/1")
    assert resp.status_code == 200
    body = resp.json()
    assert body["version_no"] == 1
    assert body["redacted"] is True and body["redacted_at"] is not None
    assert body["config"] == {} and body["redacted_by_name"] is not None

    versions = api.get(f"/api/v1/connections/{cid}/versions").json()
    assert [(v["version_no"], v["redacted"]) for v in versions] == [(2, False), (1, True)]
    assert "PASTED_TOKEN" not in json.dumps(versions)
    assert versions[0]["config"]["role"] == _SF_CONFIG["role"]

    events = db_session.scalars(
        select(AuditEvent).where(
            AuditEvent.action == "connection.version_redact",
            AuditEvent.entity_id == uuid.UUID(cid),
        )
    ).all()
    assert len(events) == 1
    assert events[0].after["version_nos"] == [1]
    assert "PASTED_TOKEN" not in json.dumps(events[0].after)


def test_redacting_the_current_version_is_refused(
    client: tuple[TestClient, FakeSecretStore],
) -> None:
    api, _ = client
    cid = _connection_with_history(api)
    resp = api.delete(f"/api/v1/connections/{cid}/versions/2")
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "connection_version_current"
    resp = api.delete(f"/api/v1/connections/{cid}/versions/9")
    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "connection_version_not_found"


def test_redact_all_versions_but_the_current(client: tuple[TestClient, FakeSecretStore]) -> None:
    api, _ = client
    cid = _connection_with_history(api)
    api.patch(f"/api/v1/connections/{cid}", json={"name": "renamed", "skip_test": True})  # v3

    resp = api.delete(f"/api/v1/connections/{cid}/versions")
    assert resp.status_code == 200
    assert resp.json() == {"redacted_version_nos": [1, 2]}
    versions = api.get(f"/api/v1/connections/{cid}/versions").json()
    assert [(v["version_no"], v["redacted"]) for v in versions] == [
        (3, False),
        (2, True),
        (1, True),
    ]
    # Idempotent: nothing left to redact.
    resp = api.delete(f"/api/v1/connections/{cid}/versions")
    assert resp.json() == {"redacted_version_nos": []}


@pytest.mark.parametrize("role", ["member", "viewer"])
def test_redaction_is_admin_only(
    client: tuple[TestClient, FakeSecretStore], as_role: Any, role: str
) -> None:
    """A connection mutation (ADR 0033): a Member who can read the history cannot erase it."""
    api, _ = client
    cid = _connection_with_history(api)
    _, headers = as_role(role)
    resp = api.get(f"/api/v1/connections/{cid}/versions", headers=headers)
    assert resp.status_code == 200
    resp = api.delete(f"/api/v1/connections/{cid}/versions/1", headers=headers)
    assert resp.status_code == 403
    resp = api.delete(f"/api/v1/connections/{cid}/versions", headers=headers)
    assert resp.status_code == 403
    resp = api.get(f"/api/v1/connections/{cid}/versions")
    assert not any(v["redacted"] for v in resp.json())


def test_list_versions_requires_auth(db_session: Any) -> None:
    app.dependency_overrides[get_db] = lambda: db_session

    def _reject() -> None:
        raise HTTPException(status_code=401, detail="unauthorized")

    app.dependency_overrides[get_current_user] = _reject
    try:
        resp = TestClient(app).get(f"/api/v1/connections/{uuid.uuid4()}/versions")
        assert resp.status_code == 401
    finally:
        app.dependency_overrides.clear()


# ─────────────────── credential expiry on the read API (#838) ────────────────


_ADLS_SAS = "sv=2022-11-02&ss=b&sp=rl&se=2026-07-29T05:59:59Z&sig=notarealsignature%3D"


def test_credential_expiry_is_served_on_create_and_list(
    client: tuple[TestClient, FakeSecretStore],
) -> None:
    """The date the UI badges on has to actually cross the API."""
    api, _ = client
    payload = {
        "name": "adls-lake",
        "type": "adls_gen2",
        "env": "dev",
        "config": {"account_url": "https://acct.blob.core.windows.net", "container": "data"},
        "secret": _ADLS_SAS,
    }
    created = api.post("/api/v1/connections", json=payload)
    assert created.status_code == 201
    assert created.json()["credential_expires_at"].startswith("2026-07-29T05:59:59")

    listed = api.get("/api/v1/connections", params={"type": "adls_gen2"})
    assert listed.json()[0]["credential_expires_at"].startswith("2026-07-29T05:59:59")


def test_a_credential_with_no_stated_expiry_serves_null_not_a_guess(
    client: tuple[TestClient, FakeSecretStore],
) -> None:
    # NULL is "unknown", and the UI renders unknown as silence. A fabricated date
    # here would be a reassurance the credential never gave us.
    api, _ = client
    resp = api.post("/api/v1/connections", json=_create_payload())
    assert resp.status_code == 201
    assert resp.json()["credential_expires_at"] is None


# ───────────── datasource credential health (#1697) ─────────────


def test_list_reports_a_never_used_credential_as_unknown_never_healthy(
    client: tuple[TestClient, FakeSecretStore],
) -> None:
    """A connection nothing has run against has been observed not at all — and the whole
    point of the signal is that silence must not read as a clean bill of health (#828)."""
    api, _ = client
    # Saved untested (#1927): a passing save-time test would itself be an observation.
    api.post("/api/v1/connections", json=_create_payload(name="fresh", skip_test=True))

    [row] = api.get("/api/v1/connections").json()

    health = row["credential_health"]
    assert health["status"] == "unknown"
    assert health["consecutive_auth_failures"] == 0
    assert health["last_auth_success_at"] is None
    assert health["last_auth_failure_at"] is None
    assert health["last_error"] is None


def test_list_reports_a_rejected_credential_as_failing(
    client: tuple[TestClient, FakeSecretStore], db_session: Any
) -> None:
    api, _ = client
    created = api.post("/api/v1/connections", json=_create_payload(name="rotten")).json()
    conn = db_session.get(Connection, uuid.UUID(created["id"]))
    credential_health.record_credential_failure(
        db_session,
        connection_id=conn.id,
        exc=RuntimeError("390100 (08004): Incorrect username or password was specified."),
    )

    [row] = api.get("/api/v1/connections").json()

    health = row["credential_health"]
    assert health["status"] == "failing"
    assert health["consecutive_auth_failures"] == 1
    # Classified, never the driver text — that can carry a DSN or token fragment.
    assert health["last_error"] == AUTH_FAILURE_REASON
    assert "390100" not in health["last_error"]


def test_list_reports_a_connection_that_needs_no_credential_as_not_applicable(
    client: tuple[TestClient, FakeSecretStore],
) -> None:
    """Nothing is stored and nothing is needed: a different fact from `unknown` (a credential
    exists and has not been used), derived from the auth mode rather than recorded."""
    api, _ = client
    gcs = {"bucket": "public-bucket", "auth_type": "anonymous"}
    trino = {"host": "trino.example.com", "catalog": "hive", "user": "dq", "auth_type": "none"}
    for name, conn_type, config in (("pub", "gcs", gcs), ("lake", "trino", trino)):
        resp = api.post(
            "/api/v1/connections",
            json={
                "name": name,
                "type": conn_type,
                "env": "dev",
                "config": config,
                "skip_test": True,
            },
        )
        assert resp.status_code == 201, resp.text

    rows = {r["name"]: r for r in api.get("/api/v1/connections").json()}

    for name in ("pub", "lake"):
        assert rows[name]["has_secret"] is False
        health = rows[name]["credential_health"]
        assert health["status"] == "not_applicable"
        assert health["consecutive_auth_failures"] == 0
        assert health["last_auth_success_at"] is None
        assert health["last_error"] is None


def test_list_reports_the_same_adapter_with_a_stored_credential_as_unknown_until_used(
    client: tuple[TestClient, FakeSecretStore],
) -> None:
    """The credential-requiring mode of an adapter that also has a no-credential mode keeps
    today's meaning: a credential exists and nothing has observed it."""
    api, _ = client
    resp = api.post(
        "/api/v1/connections",
        json={
            "name": "lake-pw",
            "type": "trino",
            "env": "dev",
            "config": {
                "host": "trino.example.com",
                "catalog": "hive",
                "user": "dq",
                "auth_type": "password",
            },
            "secret": "pw",
            "skip_test": True,
        },
    )
    assert resp.status_code == 201, resp.text

    [row] = api.get("/api/v1/connections").json()

    assert row["has_secret"] is True
    assert row["credential_health"]["status"] == "unknown"


def test_orchestration_connections_carry_no_credential_health(
    client: tuple[TestClient, FakeSecretStore],
) -> None:
    """Null, not "healthy": their health is the poll signal, and inventing a second
    reassuring one for them would let two surfaces disagree about one connection."""
    api, _ = client
    api.post("/api/v1/connections", json=_adf_payload())

    [row] = api.get("/api/v1/connections").json()

    assert row["type"] == "adf"
    assert row["credential_health"] is None


def test_a_passing_connection_test_stamps_success_immediately(
    client: tuple[TestClient, FakeSecretStore],
    db_session: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An admin who has just re-authenticated must see the badge clear on the same
    request, not wait for the next scheduled run."""
    api, _ = client
    created = api.post("/api/v1/connections", json=_create_payload(name="rotated")).json()
    conn = db_session.get(Connection, uuid.UUID(created["id"]))
    credential_health.record_credential_failure(
        db_session, connection_id=conn.id, exc=RuntimeError("http 401 unauthorized")
    )
    before = api.get("/api/v1/connections").json()[0]["credential_health"]
    assert before["status"] == "failing"

    monkeypatch.setattr(svc, "get_connection_adapter", lambda t: _PassAdapter())
    resp = api.post(f"/api/v1/connections/{conn.id}/test")

    assert resp.status_code == 200
    health = api.get("/api/v1/connections").json()[0]["credential_health"]
    assert health["status"] == "healthy"
    assert health["consecutive_auth_failures"] == 0
    assert health["last_error"] is None


# ── #1909: a custom-validator failure is a 422 with field detail, never a 500 ─────


def _no_role() -> dict[str, Any]:
    cfg = dict(_SF_CONFIG)
    del cfg["role"]
    return cfg


def test_create_without_role_is_a_422_with_the_field_named(client: Any) -> None:
    http, _ = client
    resp = http.post("/api/v1/connections", json=_create_payload(config=_no_role()))
    assert resp.status_code == 422
    body = resp.json()["error"]
    assert body["code"] == "connection_config_invalid"
    assert "role" in json.dumps(body["detail"]["errors"])


def test_update_without_role_is_a_422_with_the_field_named(client: Any) -> None:
    http, _ = client
    created = http.post("/api/v1/connections", json=_create_payload())
    assert created.status_code == 201
    resp = http.patch(f"/api/v1/connections/{created.json()['id']}", json={"config": _no_role()})
    assert resp.status_code == 422
    assert "role" in json.dumps(resp.json()["error"]["detail"]["errors"])


# ── data-quality score (#1557) ───────────────────────────────────────────────


def test_connections_carry_a_workspace_wide_health_score(
    client: tuple[TestClient, FakeSecretStore], db_session: Any
) -> None:
    """The score counts a suite the caller neither owns nor was shared, and a connection
    with nothing evaluated has none."""
    owner = User(aad_object_id=uuid.uuid4().hex, email="score-owner@ex.com")
    db_session.add(owner)
    db_session.flush()
    scored = Connection(
        name="scored", type="snowflake", env="dev", config={}, secret_ref="kv", created_by=owner.id
    )
    unscored = Connection(
        name="unscored", type="snowflake", env="qa", config={}, secret_ref="kv", created_by=owner.id
    )
    db_session.add_all([scored, unscored])
    db_session.flush()
    suite = Suite(name="s", connection_id=scored.id, created_by=owner.id)
    db_session.add(suite)
    db_session.flush()
    run = Run(suite_id=suite.id, status="succeeded", triggered_by="manual")
    db_session.add(run)
    db_session.flush()
    for status in ("pass", "fail"):
        check = Check(suite_id=suite.id, name=status, expectation_type="e", config={})
        db_session.add(check)
        db_session.flush()
        db_session.add(Result(run_id=run.id, check_id=check.id, status=status))
    db_session.commit()

    http, _store = client
    listed = {c["name"]: c for c in http.get("/api/v1/connections").json()}
    detail = http.get(f"/api/v1/connections/{scored.id}").json()

    assert listed["scored"]["health_score"] == 75.0
    assert listed["unscored"]["health_score"] is None
    assert detail["health_score"] == 75.0
