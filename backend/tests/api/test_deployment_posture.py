"""The declared residency posture — G4 / #434, GDPR Ch. V."""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

from backend.app.core.auth import get_current_user
from backend.app.core.config import get_settings
from backend.app.db.models import User
from backend.app.db.session import get_db
from backend.app.main import app


@pytest.fixture
def client(db_session: Any) -> Iterator[TestClient]:
    app.dependency_overrides[get_db] = lambda: db_session
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()
        get_settings.cache_clear()


def _user(db_session: Any, role: str) -> User:
    user = User(
        aad_object_id=uuid.uuid4().hex,
        email=f"{role}-{uuid.uuid4().hex[:8]}@example.com",
        role=role,
    )
    db_session.add(user)
    db_session.commit()
    return user


@pytest.mark.parametrize("role", ["member", "viewer"])
def test_a_non_admin_is_refused(client: TestClient, db_session: Any, role: str) -> None:
    """Gated, and asserted rather than inherited from the router decorator."""
    app.dependency_overrides[get_current_user] = lambda: _user(db_session, role)
    resp = client.get("/api/v1/admin/deployment")
    assert resp.status_code == 403


def test_an_undeclared_region_reads_as_undeclared(client: TestClient, monkeypatch: Any) -> None:
    """`null`, never a default."""
    monkeypatch.setenv("DEPLOYMENT_REGION", "")
    get_settings.cache_clear()
    body = client.get("/api/v1/admin/deployment").json()
    assert body["region"] is None


def test_a_declared_region_is_surfaced(client: TestClient, monkeypatch: Any) -> None:
    """The point of the endpoint: readable without shell access to the deployment."""
    monkeypatch.setenv("DEPLOYMENT_REGION", "westeurope")
    get_settings.cache_clear()
    body = client.get("/api/v1/admin/deployment").json()
    assert body["region"] == "westeurope"


def test_a_disabled_transfer_vector_is_still_listed(client: TestClient) -> None:
    """Enumerated, not derived."""
    body = client.get("/api/v1/admin/deployment").json()
    names = {t["name"] for t in body["external_transfers"]}
    assert {"alert_delivery", "llm_intelligence", "telemetry"} <= names

    llm = next(t for t in body["external_transfers"] if t["name"] == "llm_intelligence")
    assert llm["enabled"] is False
    assert len(llm["detail"]) > 40, "a vector with no explanation is a row, not a disclosure"


def test_every_transfer_vector_explains_itself(client: TestClient) -> None:
    """A name and a boolean tell an auditor nothing about what actually leaves."""
    body = client.get("/api/v1/admin/deployment").json()
    thin = [t["name"] for t in body["external_transfers"] if len(t["detail"].strip()) < 40]
    assert not thin, f"transfer vectors with no substantive detail: {thin}"


def test_the_live_mcp_transfer_vector_is_listed(client: TestClient) -> None:
    """Two distinct LLM vectors, and conflating them was a real omission."""
    body = client.get("/api/v1/admin/deployment").json()
    names = {t["name"] for t in body["external_transfers"]}
    assert "mcp_ai_clients" in names
    assert "signin_email" in names
    assert "secret_store" in names


def test_zero_sample_mode_is_reported_off_by_default(client: TestClient) -> None:
    """The default posture: samples flow, and the alert/mcp details say so."""
    body = client.get("/api/v1/admin/deployment").json()
    assert body["zero_sample_mode"] is False
    alert = next(t for t in body["external_transfers"] if t["name"] == "alert_delivery")
    assert "Zero-sample" not in alert["detail"]


def test_zero_sample_mode_on_is_surfaced_in_posture_and_transfer_details(
    client: TestClient, monkeypatch: Any
) -> None:
    """An auditor reading this endpoint must see the switch AND its effect on the
    two vectors that would otherwise carry a failing-row sample (#1676).
    """
    monkeypatch.setenv("PRIVACY_ZERO_SAMPLE_MODE", "true")
    get_settings.cache_clear()
    body = client.get("/api/v1/admin/deployment").json()
    assert body["zero_sample_mode"] is True
    alert = next(t for t in body["external_transfers"] if t["name"] == "alert_delivery")
    mcp = next(t for t in body["external_transfers"] if t["name"] == "mcp_ai_clients")
    assert "Zero-sample" in alert["detail"]
    assert "Zero-sample" in mcp["detail"]


def test_per_suite_alerting_counts_as_an_alert_transfer(
    client: TestClient, db_session: Any
) -> None:
    """Reading only the WORKSPACE settings reported "no alert transfer" for a
    deployment that alerts entirely through per-suite webhooks.
    """
    from backend.app.db.models import Connection, Suite, SuiteNotification

    before = next(
        t
        for t in client.get("/api/v1/admin/deployment").json()["external_transfers"]
        if t["name"] == "alert_delivery"
    )
    assert before["enabled"] is False, "precondition: no workspace-level alerting configured"

    owner = _user(db_session, "admin")
    conn = Connection(
        name=f"c-{uuid.uuid4().hex[:8]}",
        type="snowflake",
        env="dev",
        config={"account": "x"},
        created_by=owner.id,
    )
    db_session.add(conn)
    db_session.flush()
    suite = Suite(name=f"s-{uuid.uuid4().hex[:8]}", connection_id=conn.id, created_by=owner.id)
    db_session.add(suite)
    db_session.flush()
    db_session.add(
        SuiteNotification(suite_id=suite.id, enabled=True, webhook_secret_ref="suite-notif-x")
    )
    db_session.commit()

    after = next(
        t
        for t in client.get("/api/v1/admin/deployment").json()["external_transfers"]
        if t["name"] == "alert_delivery"
    )
    assert (
        after["enabled"] is True
    ), "a suite-level webhook is an outbound transfer and must be reported as one"


def test_a_linked_channel_counts_as_an_alert_transfer(client: TestClient, db_session: Any) -> None:
    """A suite that alerts only through a linked channel has no inline value to count."""
    from backend.app.db.models import (
        Connection,
        NotificationChannel,
        Suite,
        SuiteNotificationChannel,
    )

    owner = _user(db_session, "admin")
    conn = Connection(
        name=f"c-{uuid.uuid4().hex[:8]}",
        type="snowflake",
        env="dev",
        config={"account": "x"},
        created_by=owner.id,
    )
    db_session.add(conn)
    db_session.flush()
    suite = Suite(name=f"s-{uuid.uuid4().hex[:8]}", connection_id=conn.id, created_by=owner.id)
    channel = NotificationChannel(name="ops", type="teams", webhook_secret_ref="channel-x")
    db_session.add_all([suite, channel])
    db_session.flush()
    db_session.add(SuiteNotificationChannel(suite_id=suite.id, channel_id=channel.id))
    db_session.commit()

    alert = next(
        t
        for t in client.get("/api/v1/admin/deployment").json()["external_transfers"]
        if t["name"] == "alert_delivery"
    )
    assert alert["enabled"] is True


# ───────────────── the two vectors #2397 found missing ─────────────────


def _names(detail: str, text: str) -> bool:
    """The detail names `text` as a whole token (not a URL-sanitising substring test)."""
    return re.search(rf"(?<![\w/.:-]){re.escape(text)}(?![\w/:-]|\.\w)", detail) is not None


def _transfer(client: TestClient, name: str) -> dict[str, Any]:
    payload: dict[str, Any] = client.get("/api/v1/admin/deployment").json()
    transfers: list[dict[str, Any]] = payload["external_transfers"]
    return next(t for t in transfers if t["name"] == name)


def test_an_unconfigured_tamper_anchor_is_listed_as_off(
    client: TestClient, monkeypatch: Any
) -> None:
    monkeypatch.setenv("TAMPER_ANCHOR", "none")
    get_settings.cache_clear()
    row = _transfer(client, "tamper_anchor")
    assert row["enabled"] is False
    assert "never leaves the database" in row["detail"]


def test_a_webhook_tamper_anchor_names_its_destination(
    client: TestClient, monkeypatch: Any
) -> None:
    monkeypatch.setenv("TAMPER_ANCHOR", "webhook")
    monkeypatch.setenv("TAMPER_ANCHOR_WEBHOOK_URL", "https://sink.example/ingest")
    monkeypatch.setenv("TAMPER_ANCHOR_WEBHOOK_SECRET", "hmac-signing-secret-value")
    get_settings.cache_clear()
    row = _transfer(client, "tamper_anchor")
    assert row["enabled"] is True
    assert _names(row["detail"], "https://sink.example/ingest")
    assert "never an audit event" in row["detail"]
    assert "hmac-signing-secret-value" not in row["detail"]


def test_an_object_lock_tamper_anchor_names_bucket_endpoint_and_retention(
    client: TestClient, monkeypatch: Any
) -> None:
    monkeypatch.setenv("TAMPER_ANCHOR", "object_lock")
    monkeypatch.setenv("TAMPER_ANCHOR_OBJECT_LOCK_BUCKET", "audit-anchors")
    monkeypatch.setenv("TAMPER_ANCHOR_OBJECT_LOCK_SECRET_NAME", "anchor-key")
    monkeypatch.setenv("TAMPER_ANCHOR_OBJECT_LOCK_ACCESS_KEY_ID", "AKIA")
    monkeypatch.setenv("TAMPER_ANCHOR_OBJECT_LOCK_ENDPOINT_URL", "https://minio.internal:9000")
    monkeypatch.setenv("TAMPER_ANCHOR_OBJECT_LOCK_RETENTION_DAYS", "730")
    monkeypatch.setenv("TAMPER_ANCHOR_OBJECT_LOCK_MODE", "GOVERNANCE")
    get_settings.cache_clear()
    row = _transfer(client, "tamper_anchor")
    assert row["enabled"] is True
    for fragment in (
        "'audit-anchors'",
        "https://minio.internal:9000",
        "GOVERNANCE",
        "730 days",
    ):
        assert _names(row["detail"], fragment), fragment


def test_an_azure_object_lock_anchor_names_the_container(
    client: TestClient, monkeypatch: Any
) -> None:
    monkeypatch.setenv("TAMPER_ANCHOR", "object_lock")
    monkeypatch.setenv("TAMPER_ANCHOR_OBJECT_LOCK_PROVIDER", "azure")
    monkeypatch.setenv("TAMPER_ANCHOR_OBJECT_LOCK_BUCKET", "anchors")
    monkeypatch.setenv("TAMPER_ANCHOR_OBJECT_LOCK_SECRET_NAME", "anchor-sas")
    monkeypatch.setenv(
        "TAMPER_ANCHOR_OBJECT_LOCK_ACCOUNT_URL", "https://acct.blob.core.windows.net"
    )
    get_settings.cache_clear()
    row = _transfer(client, "tamper_anchor")
    assert row["enabled"] is True
    assert _names(row["detail"], "https://acct.blob.core.windows.net")
    assert "immutability policy" in row["detail"]


def test_openlineage_emission_is_listed_off_when_unconfigured(
    client: TestClient, monkeypatch: Any
) -> None:
    import backend.app.api.v1.admin as admin_module

    monkeypatch.setattr(admin_module, "is_emission_configured", lambda: False)
    row = _transfer(client, "openlineage_emission")
    assert row["enabled"] is False
    assert "no run event leaves" in row["detail"]


def test_openlineage_emission_is_listed_on_when_configured(
    client: TestClient, monkeypatch: Any
) -> None:
    import backend.app.api.v1.admin as admin_module

    monkeypatch.setattr(admin_module, "is_emission_configured", lambda: True)
    row = _transfer(client, "openlineage_emission")
    assert row["enabled"] is True
    assert "RunEvent" in row["detail"]
    assert "Never a failing-row sample" in row["detail"]


def test_the_webhook_destination_is_shown_without_userinfo_or_query(
    client: TestClient, monkeypatch: Any
) -> None:
    """A signed ingest URL carries a credential in its query or userinfo; this
    response is meant for auditors."""
    user, token, sig = (uuid.uuid4().hex for _ in range(3))
    monkeypatch.setenv("TAMPER_ANCHOR", "webhook")
    monkeypatch.setenv(
        "TAMPER_ANCHOR_WEBHOOK_URL", f"https://{user}:{token}@sink.example:8443/in?sig={sig}"
    )
    monkeypatch.setenv("TAMPER_ANCHOR_WEBHOOK_SECRET", "s")
    get_settings.cache_clear()
    detail = _transfer(client, "tamper_anchor")["detail"]
    assert _names(detail, "https://sink.example:8443/in")
    for leaked in (user, token, sig, "sig="):
        assert leaked not in detail, leaked
