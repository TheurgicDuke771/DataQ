"""The MCP notification reads state each destination's last delivery (#2639)."""

from __future__ import annotations

import uuid
from typing import Any

from backend.app.alerting import delivery
from backend.app.alerting.delivery import DeliveryReason, Destination
from backend.app.db.models import (
    Connection,
    NotificationChannel,
    Suite,
    SuiteNotification,
    SuiteNotificationChannel,
    User,
)
from backend.app.mcp import server
from backend.app.services import delivery_service


def _setup(db: Any, monkeypatch: Any) -> tuple[Suite, NotificationChannel]:
    user = User(aad_object_id=uuid.uuid4().hex, email=f"u-{uuid.uuid4().hex[:6]}@x.io")
    db.add(user)
    db.flush()
    conn = Connection(
        name=f"c-{uuid.uuid4().hex[:8]}",
        type="snowflake",
        env="dev",
        config={"account": "a"},
        secret_ref="kv",
        created_by=user.id,
    )
    db.add(conn)
    db.flush()
    suite = Suite(name="Orders", connection_id=conn.id, created_by=user.id, target={"t": "T"})
    db.add(suite)
    db.flush()
    db.add(SuiteNotification(suite_id=suite.id, webhook_secret_ref="suite-teams-ref"))
    channel = NotificationChannel(name="Ops Slack", type="slack", webhook_secret_ref="ref")
    db.add(channel)
    db.flush()
    db.add(SuiteNotificationChannel(suite_id=suite.id, channel_id=channel.id))
    db.commit()
    monkeypatch.setattr(server, "get_session", lambda: db)
    monkeypatch.setattr(db, "close", lambda: None)
    monkeypatch.setattr(server, "resolve_current_user", lambda _session: user)
    return suite, channel


def _entry(out: dict[str, Any], channel_type: str, destination: str) -> dict[str, Any]:
    [entry] = [
        d
        for d in out["deliveries"]
        if d["channel_type"] == channel_type and d["destination"] == destination
    ]
    return dict(entry)


def test_get_notification_config_names_a_destination_never_attempted(
    db_session: Any, monkeypatch: Any
) -> None:
    suite, channel = _setup(db_session, monkeypatch)

    out = server.get_notification_config(str(suite.id))

    teams = _entry(out, "teams", "suite_own")
    assert (teams["state"], teams["channel_id"], teams["last_attempted_at"]) == (
        "never_attempted",
        None,
        None,
    )
    slack = _entry(out, "slack", "channel")
    assert (slack["channel_id"], slack["channel_name"]) == (str(channel.id), "Ops Slack")
    assert slack["state"] == "never_attempted"


def test_get_notification_config_reports_a_failed_delivery_with_its_code(
    db_session: Any, monkeypatch: Any
) -> None:
    suite, channel = _setup(db_session, monkeypatch)
    delivery_service.record_outcomes(
        db_session,
        suite_id=suite.id,
        run_id=None,
        outcomes=[
            delivery.delivered(Destination("teams")),
            delivery.failed(Destination("slack", channel.id), DeliveryReason.SECRET_MISSING),
        ],
    )

    out = server.get_notification_config(str(suite.id))

    teams = _entry(out, "teams", "suite_own")
    assert teams["state"] == "delivered"
    assert isinstance(teams["last_delivered_at"], str)
    slack = _entry(out, "slack", "channel")
    assert (slack["state"], slack["last_failure_reason"]) == ("failed", "secret_missing")
    assert "secret store" in slack["last_failure_reason_text"]


def test_channel_reads_carry_the_standing_and_its_scope(db_session: Any, monkeypatch: Any) -> None:
    suite, channel = _setup(db_session, monkeypatch)
    delivery_service.record_outcomes(
        db_session,
        suite_id=suite.id,
        run_id=None,
        outcomes=[delivery.failed(Destination("slack", channel.id), DeliveryReason.TIMEOUT)],
    )

    [listed] = [c for c in server.list_notification_channels() if c["id"] == str(channel.id)]
    [linked] = server.list_suite_channels(str(suite.id))

    assert (listed["delivery"]["scope"], listed["delivery"]["state"]) == ("workspace", "failed")
    assert listed["delivery"]["failed_suite_count"] == 1
    assert (linked["delivery"]["scope"], linked["delivery"]["state"]) == ("suite", "failed")
    assert linked["delivery"]["last_failure_reason"] == "timeout"
