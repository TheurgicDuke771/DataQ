"""A failed delivery does not count as alerted (#2639): the repeat run re-sends to it.

Driven through `dispatch.publish_run_outcome` with the real composite and Teams publisher, so
the record each attempt writes is what the next run's dedup reads.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from backend.app.alerting import dispatch, registry
from backend.app.alerting.composite import CompositePublisher
from backend.app.alerting.teams import TeamsPublisher
from backend.app.db.models import (
    ChannelDelivery,
    Check,
    Connection,
    NotificationChannel,
    Result,
    Run,
    Suite,
    SuiteNotification,
    SuiteNotificationChannel,
    User,
)
from backend.tests.support.fake_secret_store import FakeSecretStore

_WS_NAME = "teams-webhook"
_WS_URL = "https://contoso.webhook.office.com/workspace"
_CHANNEL_REF = "teams-channel-ref"
_CHANNEL_URL = "https://contoso.webhook.office.com/channel"
_BASE = datetime(2026, 6, 26, 0, 0, tzinfo=UTC)


class _Post:
    """Answers each POST to a URL with that URL's next status (its last one repeats)."""

    def __init__(self, statuses: dict[str, list[int]]) -> None:
        self.calls: list[str] = []
        self._statuses = statuses

    def __call__(self, url: str, *, json: dict[str, Any], timeout: float) -> httpx.Response:
        self.calls.append(url)
        queue = self._statuses[url]
        status = queue.pop(0) if len(queue) > 1 else queue[0]
        return httpx.Response(status, request=httpx.Request("POST", url))


def _suite(db: Any) -> tuple[Suite, Check]:
    owner = User(aad_object_id=uuid.uuid4().hex, email=f"u-{uuid.uuid4().hex[:6]}@x.io")
    db.add(owner)
    db.flush()
    conn = Connection(
        name=f"c-{uuid.uuid4().hex[:8]}",
        type="snowflake",
        env="dev",
        config={"account": "a"},
        secret_ref="kv",
        created_by=owner.id,
    )
    db.add(conn)
    db.flush()
    suite = Suite(name="s", connection_id=conn.id, created_by=owner.id, target={"table": "T"})
    db.add(suite)
    db.flush()
    check = Check(suite_id=suite.id, name="c", expectation_type="e", config={})
    db.add(check)
    db.commit()
    return suite, check


def _link_teams_channel(db: Any, suite: Suite) -> uuid.UUID:
    channel = NotificationChannel(name="ops", type="teams", webhook_secret_ref=_CHANNEL_REF)
    db.add(channel)
    db.flush()
    db.add(SuiteNotificationChannel(suite_id=suite.id, channel_id=channel.id))
    db.commit()
    return channel.id


def _run(db: Any, suite: Suite, check: Check, *, seq: int, status: str = "fail") -> Run:
    run = Run(suite_id=suite.id, status="succeeded", created_at=_BASE + timedelta(minutes=seq))
    db.add(run)
    db.flush()
    db.add(Result(run_id=run.id, check_id=check.id, status=status))
    db.commit()
    return run


def _publish(db: Any, suite: Suite, check: Check, *, seq: int, status: str = "fail") -> bool:
    return dispatch.publish_run_outcome(
        db, run_id=_run(db, suite, check, seq=seq, status=status).id
    )


def _records(db: Any, suite: Suite) -> dict[str, ChannelDelivery]:
    db.expire_all()
    rows = db.scalars(select(ChannelDelivery).where(ChannelDelivery.suite_id == suite.id))
    return {row.destination_key: row for row in rows}


@pytest.fixture
def teams(monkeypatch: pytest.MonkeyPatch) -> None:
    store = FakeSecretStore({_WS_NAME: _WS_URL, _CHANNEL_REF: _CHANNEL_URL})
    publisher = CompositePublisher(
        [TeamsPublisher(secret_store=store, workspace_secret_name=_WS_NAME)]
    )
    monkeypatch.setattr(registry, "get_result_publisher", lambda: publisher)


def test_a_failed_first_delivery_does_not_suppress_the_repeat(
    db_session: Any, monkeypatch: pytest.MonkeyPatch, teams: None
) -> None:
    suite, check = _suite(db_session)
    post = _Post({_WS_URL: [503, 503, 200]})
    monkeypatch.setattr(httpx, "post", post)

    _publish(db_session, suite, check, seq=1)
    _publish(db_session, suite, check, seq=2)

    # The first alert was lost to a 503 and its retry; the unchanged repeat must try again.
    assert post.calls == [_WS_URL] * 3
    record = _records(db_session, suite)["suite"]
    assert (record.outcome, record.reason, record.http_status) == ("delivered", None, None)


def test_a_delivered_alert_still_suppresses_the_repeat(
    db_session: Any, monkeypatch: pytest.MonkeyPatch, teams: None
) -> None:
    suite, check = _suite(db_session)
    post = _Post({_WS_URL: [200]})
    monkeypatch.setattr(httpx, "post", post)

    _publish(db_session, suite, check, seq=1)
    delivered_at = _records(db_session, suite)["suite"].delivered_at
    assert _publish(db_session, suite, check, seq=2) is False

    assert post.calls == [_WS_URL]
    record = _records(db_session, suite)["suite"]
    assert (record.outcome, record.reason) == ("skipped", "repeat_alert")
    # The last successful delivery survives the skip.
    assert record.delivered_at == delivered_at


def test_the_repeat_goes_only_to_the_destination_that_failed(
    db_session: Any, monkeypatch: pytest.MonkeyPatch, teams: None
) -> None:
    suite, check = _suite(db_session)
    channel_id = _link_teams_channel(db_session, suite)
    post = _Post({_WS_URL: [200], _CHANNEL_URL: [404, 200]})
    monkeypatch.setattr(httpx, "post", post)

    _publish(db_session, suite, check, seq=1)
    first = _records(db_session, suite)
    assert first["suite"].outcome == "delivered"
    failed = first[str(channel_id)]
    assert (failed.outcome, failed.reason, failed.http_status) == ("failed", "rejected", 404)
    assert failed.channel_id == channel_id

    _publish(db_session, suite, check, seq=2)
    assert post.calls == [_WS_URL, _CHANNEL_URL, _CHANNEL_URL]
    second = _records(db_session, suite)
    assert second[str(channel_id)].outcome == "delivered"
    assert (second["suite"].outcome, second["suite"].reason) == ("skipped", "repeat_alert")

    # Both destinations have the alert now: the next repeat is suppressed everywhere.
    assert _publish(db_session, suite, check, seq=3) is False
    assert len(post.calls) == 3


def test_a_destination_that_keeps_failing_is_retried_on_every_repeat(
    db_session: Any, monkeypatch: pytest.MonkeyPatch, teams: None
) -> None:
    suite, check = _suite(db_session)
    post = _Post({_WS_URL: [500]})
    monkeypatch.setattr(httpx, "post", post)

    for seq in (1, 2, 3):
        _publish(db_session, suite, check, seq=seq)

    assert post.calls == [_WS_URL] * 6, "each publish sends, then retries once"
    record = _records(db_session, suite)["suite"]
    assert (record.outcome, record.reason, record.http_status) == ("failed", "receiver_error", 500)
    assert record.delivered_at is None


def test_a_new_failure_goes_to_every_destination(
    db_session: Any, monkeypatch: pytest.MonkeyPatch, teams: None
) -> None:
    suite, check = _suite(db_session)
    _link_teams_channel(db_session, suite)
    post = _Post({_WS_URL: [200], _CHANNEL_URL: [200]})
    monkeypatch.setattr(httpx, "post", post)

    _publish(db_session, suite, check, seq=1, status="warn")
    # Worse than the previous run: a new alert, not a repeat.
    _publish(db_session, suite, check, seq=2, status="fail")

    assert sorted(post.calls) == sorted([_WS_URL, _CHANNEL_URL] * 2)


def test_the_always_policy_sends_every_run_everywhere(
    db_session: Any, monkeypatch: pytest.MonkeyPatch, teams: None
) -> None:
    suite, check = _suite(db_session)
    db_session.add(SuiteNotification(suite_id=suite.id, alert_on="always"))
    db_session.commit()
    post = _Post({_WS_URL: [200]})
    monkeypatch.setattr(httpx, "post", post)

    _publish(db_session, suite, check, seq=1)
    _publish(db_session, suite, check, seq=2)

    assert post.calls == [_WS_URL, _WS_URL]
    assert _records(db_session, suite)["suite"].outcome == "delivered"


def test_a_disabled_suite_records_nothing(
    db_session: Any, monkeypatch: pytest.MonkeyPatch, teams: None
) -> None:
    suite, check = _suite(db_session)
    post = _Post({_WS_URL: [200]})
    monkeypatch.setattr(httpx, "post", post)
    _publish(db_session, suite, check, seq=1)
    db_session.add(SuiteNotification(suite_id=suite.id, enabled=False))
    db_session.commit()

    _publish(db_session, suite, check, seq=2)

    # Not a repeat the destination skipped: alerting is off, so the record stays as it was.
    assert _records(db_session, suite)["suite"].outcome == "delivered"


def test_a_failed_destination_the_suite_no_longer_has_stops_being_retried(
    db_session: Any, monkeypatch: pytest.MonkeyPatch, teams: None
) -> None:
    suite, check = _suite(db_session)
    post = _Post({_WS_URL: [500]})
    monkeypatch.setattr(httpx, "post", post)
    _publish(db_session, suite, check, seq=1)
    # The workspace default is removed: the suite has no Teams destination any more.
    unconfigured = CompositePublisher(
        [TeamsPublisher(secret_store=FakeSecretStore({}), workspace_secret_name=None)]
    )
    monkeypatch.setattr(registry, "get_result_publisher", lambda: unconfigured)

    _publish(db_session, suite, check, seq=2)
    record = _records(db_session, suite)["suite"]
    assert (record.outcome, record.reason) == ("skipped", "no_longer_configured")

    # The failure is closed, so the next repeat is suppressed rather than sent nowhere.
    assert _publish(db_session, suite, check, seq=3) is False
    assert post.calls == [_WS_URL] * 2, "the first publish and its retry only"


def test_a_channel_whose_secret_is_gone_records_a_failure(
    db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    suite, check = _suite(db_session)
    channel_id = _link_teams_channel(db_session, suite)
    publisher = CompositePublisher(
        [TeamsPublisher(secret_store=FakeSecretStore({}), workspace_secret_name=None)]
    )
    monkeypatch.setattr(registry, "get_result_publisher", lambda: publisher)
    monkeypatch.setattr(httpx, "post", _Post({}))

    _publish(db_session, suite, check, seq=1)

    record = _records(db_session, suite)[str(channel_id)]
    assert (record.outcome, record.reason) == ("failed", "secret_missing")


def test_a_record_write_failure_never_loses_the_alert(
    db_session: Any, monkeypatch: pytest.MonkeyPatch, teams: None
) -> None:
    from backend.app.services import delivery_service

    suite, check = _suite(db_session)
    post = _Post({_WS_URL: [200]})
    monkeypatch.setattr(httpx, "post", post)

    def _broken(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("database gone")

    monkeypatch.setattr(delivery_service, "insert", _broken)

    assert _publish(db_session, suite, check, seq=1) is True
    assert post.calls == [_WS_URL]
    assert _records(db_session, suite) == {}
