"""Delivery standing on the channel reads and the admin health feed (#2639)."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

from backend.app.alerting import delivery
from backend.app.alerting.delivery import DeliveryOutcome, DeliveryReason, Destination
from backend.app.db.models import (
    Connection,
    NotificationChannel,
    Suite,
    SuiteNotificationChannel,
    User,
)
from backend.app.db.session import get_db
from backend.app.main import app
from backend.app.services import delivery_service
from backend.tests.support.fake_secret_store import FakeSecretStore, override_secret_store


@pytest.fixture
def client(db_session: Any) -> Iterator[TestClient]:
    app.dependency_overrides[get_db] = lambda: db_session
    override_secret_store(app, FakeSecretStore())
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


def _suite(db: Any, owner: User, name: str) -> Suite:
    conn = Connection(
        name=f"c-{uuid.uuid4().hex[:8]}",
        type="snowflake",
        env="dev",
        config={"account": "a"},
        created_by=owner.id,
    )
    db.add(conn)
    db.flush()
    suite = Suite(name=name, connection_id=conn.id, created_by=owner.id, target={"table": "T"})
    db.add(suite)
    db.commit()
    return suite


def _channel(db: Any, *suites: Suite, name: str = "Ops Slack") -> NotificationChannel:
    channel = NotificationChannel(name=name, type="slack", webhook_secret_ref="ref")
    db.add(channel)
    db.flush()
    for suite in suites:
        db.add(SuiteNotificationChannel(suite_id=suite.id, channel_id=channel.id))
    db.commit()
    return channel


def _record(db: Any, suite: Suite, *outcomes: DeliveryOutcome) -> None:
    delivery_service.record_outcomes(db, suite_id=suite.id, run_id=None, outcomes=outcomes)


def _rejected(destination: Destination) -> DeliveryOutcome:
    return DeliveryOutcome(destination, "failed", DeliveryReason.REJECTED, 404)


def test_a_channel_no_alert_has_reached_reads_never_attempted(
    client: TestClient, db_session: Any, as_role: Any
) -> None:
    admin, headers = as_role("admin")
    channel = _channel(db_session, _suite(db_session, admin, "orders"))

    body = client.get(f"/api/v1/notification-channels/{channel.id}", headers=headers).json()

    assert body["delivery"]["state"] == "never_attempted"
    assert body["delivery"]["scope"] == "workspace"
    assert body["delivery"]["last_attempted_at"] is None


def test_the_workspace_list_flags_a_failure_without_naming_the_suite(
    client: TestClient, db_session: Any, as_role: Any
) -> None:
    admin, _ = as_role("admin")
    _, headers = as_role("viewer")
    orders, payments = _suite(db_session, admin, "orders"), _suite(db_session, admin, "payments")
    channel = _channel(db_session, orders, payments)
    _record(db_session, orders, _rejected(Destination("slack", channel.id)))
    _record(db_session, payments, delivery.delivered(Destination("slack", channel.id)))

    resp = client.get("/api/v1/notification-channels", headers=headers)

    [row] = [c for c in resp.json() if c["id"] == str(channel.id)]
    standing = row["delivery"]
    assert standing["state"] == "failed"
    assert standing["failed_suite_count"] == 1
    assert standing["last_failure_reason"] == "rejected"
    assert standing["last_failure_http_status"] == 404
    assert "refused" in standing["last_failure_reason_text"]
    assert standing["last_delivered_at"] is not None
    assert str(orders.id) not in resp.text and "orders" not in resp.text


def test_the_suite_list_reports_that_suites_own_delivery(
    client: TestClient, db_session: Any, as_role: Any
) -> None:
    admin, headers = as_role("admin")
    orders, payments = _suite(db_session, admin, "orders"), _suite(db_session, admin, "payments")
    channel = _channel(db_session, orders, payments)
    _record(db_session, orders, _rejected(Destination("slack", channel.id)))
    _record(db_session, payments, delivery.delivered(Destination("slack", channel.id)))

    def _standing(suite: Suite) -> dict[str, Any]:
        url = f"/api/v1/suites/{suite.id}/notification-channels"
        [row] = client.get(url, headers=headers).json()
        return dict(row["delivery"])

    assert (_standing(orders)["scope"], _standing(orders)["state"]) == ("suite", "failed")
    assert _standing(payments)["state"] == "delivered"
    assert _standing(payments)["last_failure_reason"] is None


def test_admin_health_lists_failed_destinations_grouped(
    client: TestClient, db_session: Any, as_role: Any
) -> None:
    admin, headers = as_role("admin")
    orders, payments = _suite(db_session, admin, "orders"), _suite(db_session, admin, "payments")
    channel = _channel(db_session, orders, payments)
    _record(
        db_session,
        orders,
        _rejected(Destination("slack", channel.id)),
        delivery.failed(Destination("teams"), DeliveryReason.TIMEOUT),
    )
    _record(
        db_session,
        payments,
        _rejected(Destination("slack", channel.id)),
        delivery.delivered(Destination("teams")),
    )

    rows = client.get("/api/v1/admin/health", headers=headers).json()["failed_deliveries"]

    by_key = {(r["channel_type"], r["channel_id"]): r for r in rows}
    linked = by_key[("slack", str(channel.id))]
    assert linked["channel_name"] == "Ops Slack"
    assert linked["failed_suite_count"] == 2
    assert linked["reason"] == "rejected" and linked["http_status"] == 404
    own = by_key[("teams", None)]
    assert own["channel_name"] is None
    assert (own["failed_suite_count"], own["suite_name"]) == (1, "orders")
    assert own["reason_text"] == delivery.REASON_TEXT[DeliveryReason.TIMEOUT]


def test_admin_health_drops_a_destination_once_it_delivers(
    client: TestClient, db_session: Any, as_role: Any
) -> None:
    admin, headers = as_role("admin")
    orders = _suite(db_session, admin, "orders")
    _record(db_session, orders, delivery.failed(Destination("email"), DeliveryReason.SMTP_AUTH))
    _record(db_session, orders, delivery.delivered(Destination("email")))

    rows = client.get("/api/v1/admin/health", headers=headers).json()["failed_deliveries"]

    assert [r for r in rows if r["suite_id"] == str(orders.id)] == []


def _own_deliveries(client: TestClient, suite: Suite, headers: dict[str, str]) -> list[Any]:
    body = client.get(f"/api/v1/suites/{suite.id}/notifications", headers=headers).json()
    return [
        (row["channel_type"], row["source"], row["delivery"]["scope"], row["delivery"]["state"])
        for row in body["deliveries"]
    ]


def test_the_suite_notification_read_reports_each_own_destination(
    client: TestClient, db_session: Any, as_role: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A non-admin editor sees the suite's own Teams/Slack/email delivery, not only Admin."""
    from backend.app.core.config import get_settings
    from backend.app.db.models import SuiteNotification

    settings = get_settings()
    monkeypatch.setattr(settings, "teams_webhook_secret_name", None)
    monkeypatch.setattr(settings, "slack_webhook_secret_name", "ws-slack")
    monkeypatch.setattr(settings, "email_to", "ops@example.com")
    member, headers = as_role("member")
    suite = _suite(db_session, member, "orders")
    db_session.add(SuiteNotification(suite_id=suite.id, webhook_secret_ref="suite-teams"))
    db_session.commit()
    _record(db_session, suite, _rejected(Destination("teams")))
    _record(db_session, suite, delivery.delivered(Destination("email")))

    assert _own_deliveries(client, suite, headers) == [
        ("teams", "suite", "suite", "failed"),
        ("slack", "workspace", "suite", "never_attempted"),
        ("email", "workspace", "suite", "delivered"),
    ]


def test_a_suite_with_no_own_destination_lists_none(
    client: TestClient, db_session: Any, as_role: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from backend.app.core.config import get_settings

    settings = get_settings()
    for name in ("teams_webhook_secret_name", "slack_webhook_secret_name", "email_to"):
        monkeypatch.setattr(settings, name, None)
    member, headers = as_role("member")
    suite = _suite(db_session, member, "orders")
    # A linked channel's failure belongs to the channel list, never to the suite's own.
    channel = _channel(db_session, suite)
    _record(db_session, suite, _rejected(Destination("slack", channel.id)))

    assert _own_deliveries(client, suite, headers) == []
