"""Per-destination delivery outcomes (#2639): classification, redaction, the email and webhook
publishers' outcomes, and the sweep that bounds the record.
"""

from __future__ import annotations

import smtplib
import uuid
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from backend.app.alerting import delivery
from backend.app.alerting.base import CheckReport, RunReport
from backend.app.alerting.delivery import DeliveryReason, Destination
from backend.app.alerting.email import EmailPublisher
from backend.app.alerting.teams import TeamsPublisher
from backend.app.alerting.webhook import WebhookPublisher
from backend.app.core.secrets import SecretNotFoundError, SecretStoreUnavailableError
from backend.app.db.models import (
    ChannelDelivery,
    Connection,
    NotificationChannel,
    Suite,
    SuiteNotificationChannel,
    User,
)
from backend.app.services import delivery_service
from backend.tests.support.fake_secret_store import FakeSecretStore

_WS_NAME = "teams-webhook"
_WS_URL = "https://contoso.webhook.office.com/workspace"


def _secretish() -> tuple[str, str]:
    """A URL carrying a token, built at runtime so no scanner sees a literal credential."""
    token = "".join(["tok", "en-", uuid.uuid4().hex])
    return f"https://hooks.example.invalid/services/{token}?sig={token}", token


def _status_error(status: int, url: str) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", url)
    response = httpx.Response(status, request=request)
    return httpx.HTTPStatusError(f"{status} for {url}", request=request, response=response)


@pytest.mark.parametrize(
    ("make_exc", "reason", "http_status"),
    [
        (lambda u: _status_error(404, u), DeliveryReason.REJECTED, 404),
        (lambda u: _status_error(429, u), DeliveryReason.REJECTED, 429),
        (lambda u: _status_error(502, u), DeliveryReason.RECEIVER_ERROR, 502),
        (lambda u: httpx.ReadTimeout(f"timed out {u}"), DeliveryReason.TIMEOUT, None),
        (TimeoutError, DeliveryReason.TIMEOUT, None),
        (lambda u: httpx.ConnectError(f"cannot reach {u}"), DeliveryReason.UNREACHABLE, None),
        (ConnectionRefusedError, DeliveryReason.UNREACHABLE, None),
        (SecretNotFoundError, DeliveryReason.SECRET_MISSING, None),
        (
            SecretStoreUnavailableError,
            DeliveryReason.SECRET_STORE_UNAVAILABLE,
            None,
        ),
        (
            lambda u: smtplib.SMTPAuthenticationError(535, u.encode()),
            DeliveryReason.SMTP_AUTH,
            None,
        ),
        (
            lambda u: smtplib.SMTPRecipientsRefused({u: (550, b"no")}),
            DeliveryReason.SMTP_REFUSED,
            None,
        ),
        (lambda u: smtplib.SMTPDataError(554, u.encode()), DeliveryReason.SMTP_REFUSED, None),
        (smtplib.SMTPServerDisconnected, DeliveryReason.UNREACHABLE, None),
        (RuntimeError, DeliveryReason.UNKNOWN, None),
    ],
)
def test_classification_reads_the_type_never_the_message(
    make_exc: Any, reason: DeliveryReason, http_status: int | None
) -> None:
    url, token = _secretish()
    got_reason, got_status = delivery.classify_delivery_error(make_exc(url))
    assert (got_reason, got_status) == (reason, http_status)
    assert token not in got_reason.value and "http" not in got_reason.value


def test_send_to_each_sends_one_message_per_url_and_records_every_destination() -> None:
    a, b, c = Destination("teams"), Destination("teams", uuid.uuid4()), Destination("teams", None)
    sent: list[str] = []
    outcomes = delivery.send_to_each(
        [(a, "https://x/1"), (b, "https://x/1"), (Destination("teams", uuid.uuid4()), "bad")],
        sent.append,
        url_of=str,
        allowed=lambda url: url.startswith("https://"),
        on_error=lambda _e: None,
    )
    assert sent == ["https://x/1"]
    assert [(o.destination.key, o.status, o.reason) for o in outcomes][:2] == [
        (a.key, "delivered", None),
        (b.key, "delivered", None),
    ]
    assert outcomes[2].status == "failed" and outcomes[2].reason == DeliveryReason.NOT_ALLOWED
    assert c.key == "suite"


def test_split_targets_keeps_only_the_redelivery_set() -> None:
    linked = uuid.uuid4()
    other = uuid.uuid4()
    sendable, unresolved = delivery.split_targets(
        "slack",
        "https://hooks.slack.com/suite",
        [(linked, "https://hooks.slack.com/a"), (other, DeliveryReason.SECRET_MISSING)],
        redeliver_only=frozenset({Destination("slack", linked)}),
    )
    assert sendable == [(Destination("slack", linked), "https://hooks.slack.com/a")]
    assert unresolved == []


# ── persistence ──────────────────────────────────────────────────────────────


def _suite(db: Any) -> Suite:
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
    db.commit()
    return suite


def _channel(db: Any, suite: Suite | None, **kw: Any) -> NotificationChannel:
    channel = NotificationChannel(name=f"ch-{uuid.uuid4().hex[:6]}", **kw)
    db.add(channel)
    db.flush()
    if suite is not None:
        db.add(SuiteNotificationChannel(suite_id=suite.id, channel_id=channel.id))
    db.commit()
    return channel


def _report(suite: Suite) -> RunReport:
    return RunReport(
        run_id=uuid.uuid4(),
        suite_id=suite.id,
        suite_name=suite.name,
        run_status="succeeded",
        datasource_type="snowflake",
        target_label="T",
        worst_severity="fail",
        counts={"fail": 1},
        checks=[CheckReport("c", "e", "fail", None, None, None, None)],
        finished_at=datetime.now(UTC),
    )


def _rows(db: Any, suite: Suite) -> list[ChannelDelivery]:
    db.expire_all()
    return list(db.scalars(select(ChannelDelivery).where(ChannelDelivery.suite_id == suite.id)))


def test_a_secret_bearing_send_error_is_stored_as_a_code(
    db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    suite = _suite(db_session)
    url, token = _secretish()

    def _boom(*_a: Any, **_k: Any) -> httpx.Response:
        raise httpx.ConnectError(f"connect to {url} failed (token {token})")

    monkeypatch.setattr(httpx, "post", _boom)
    publisher = TeamsPublisher(
        secret_store=FakeSecretStore({_WS_NAME: _WS_URL}), workspace_secret_name=_WS_NAME
    )
    outcomes = publisher.publish(db_session, _report(suite))
    delivery_service.record_outcomes(db_session, suite_id=suite.id, run_id=None, outcomes=outcomes)

    (row,) = _rows(db_session, suite)
    assert (row.outcome, row.reason) == ("failed", "unreachable")
    stored = " ".join(str(getattr(row, col.key)) for col in ChannelDelivery.__table__.columns)
    assert token not in stored
    assert "hooks.example" not in stored and "webhook.office" not in stored


def test_an_unclassified_error_with_a_url_and_token_is_stored_as_unknown(
    db_session: Any,
) -> None:
    suite = _suite(db_session)
    url, token = _secretish()
    outcome = delivery.failed_from(Destination("slack"), RuntimeError(f"{url} {token}"))
    delivery_service.record_outcomes(db_session, suite_id=suite.id, run_id=None, outcomes=[outcome])

    (row,) = _rows(db_session, suite)
    assert (row.outcome, row.reason, row.http_status) == ("failed", "unknown", None)
    stored = " ".join(str(getattr(row, col.key)) for col in ChannelDelivery.__table__.columns)
    assert token not in stored and "hooks.example" not in stored


def _email(store: FakeSecretStore, **kw: Any) -> EmailPublisher:
    defaults: dict[str, Any] = {
        "smtp_host": "smtp.example.com",
        "smtp_port": 587,
        "username": "alerts@example.com",
        "password_secret_name": "smtp-pass",
        "sender": "alerts@example.com",
        "recipients": ("ops@example.com",),
    }
    return EmailPublisher(secret_store=store, **{**defaults, **kw})


class _RefusingSmtp:
    def __init__(self, *_a: Any, **_k: Any) -> None:
        pass

    def __enter__(self) -> _RefusingSmtp:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def starttls(self, context: Any = None) -> None:
        return None

    def login(self, username: str, password: str) -> None:
        raise smtplib.SMTPAuthenticationError(535, f"bad password {password}".encode())


def test_an_email_send_failure_is_one_failed_outcome_per_email_destination(
    db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    suite = _suite(db_session)
    channel = _channel(db_session, suite, type="email", email_recipients="team@example.com")
    monkeypatch.setattr("backend.app.alerting.email.smtplib.SMTP", _RefusingSmtp)

    outcomes = _email(FakeSecretStore({"smtp-pass": "x"})).publish(db_session, _report(suite))

    assert {(o.destination.key, o.status, o.reason) for o in outcomes} == {
        ("suite", "failed", DeliveryReason.SMTP_AUTH),
        (str(channel.id), "failed", DeliveryReason.SMTP_AUTH),
    }


def test_email_with_recipients_but_no_smtp_transport_is_a_failure_not_silence(
    db_session: Any,
) -> None:
    suite = _suite(db_session)

    outcomes = _email(FakeSecretStore({}), username=None, sender=None).publish(
        db_session, _report(suite)
    )

    assert [(o.destination.key, o.reason) for o in outcomes] == [
        ("suite", DeliveryReason.NOT_CONFIGURED)
    ]


def test_email_with_no_recipients_reports_nothing(db_session: Any) -> None:
    suite = _suite(db_session)
    assert _email(FakeSecretStore({}), recipients=()).publish(db_session, _report(suite)) == []


def test_a_webhook_whose_host_does_not_resolve_is_unreachable_and_never_posted(
    db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import socket

    suite = _suite(db_session)
    channel = _channel(
        db_session,
        suite,
        type="webhook",
        webhook_url="https://receiver.example.com/hook",
        hmac_secret_ref="k1",
    )
    lookups: list[str] = []

    def _no_dns(host: str, *_a: Any, **_k: Any) -> list[Any]:
        lookups.append(host)
        raise socket.gaierror(socket.EAI_AGAIN, "temporary failure in name resolution")

    def _post(*_a: Any, **_k: Any) -> httpx.Response:
        raise AssertionError("an unresolved host must never be posted to")

    monkeypatch.setattr(socket, "getaddrinfo", _no_dns)
    monkeypatch.setattr(httpx, "post", _post)
    monkeypatch.setattr(delivery, "_sleep", lambda _s: None)

    (outcome,) = WebhookPublisher(secret_store=FakeSecretStore({"k1": "s1"})).publish(
        db_session, _report(suite)
    )
    assert outcome.destination.channel_id == channel.id
    assert (outcome.status, outcome.reason) == ("failed", "unreachable")
    assert lookups == ["receiver.example.com"] * 2  # checked again before the retry


def test_two_webhook_channels_with_one_url_post_once_and_both_record_it(
    db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    suite = _suite(db_session)
    url = "https://receiver.example.com/hook"
    first = _channel(db_session, suite, type="webhook", webhook_url=url, hmac_secret_ref="k1")
    second = _channel(db_session, suite, type="webhook", webhook_url=url, hmac_secret_ref="k2")
    calls: list[str] = []

    def _post(u: str, **_k: Any) -> httpx.Response:
        calls.append(u)
        return httpx.Response(200, request=httpx.Request("POST", u))

    monkeypatch.setattr(httpx, "post", _post)
    monkeypatch.setattr(
        "backend.app.services.notification_service.check_generic_webhook_url", lambda _u: True
    )

    outcomes = WebhookPublisher(secret_store=FakeSecretStore({"k1": "s1", "k2": "s2"})).publish(
        db_session, _report(suite)
    )

    assert calls == [url]
    assert {(o.destination.channel_id, o.status) for o in outcomes} == {
        (first.id, "delivered"),
        (second.id, "delivered"),
    }


def test_purge_drops_only_the_records_of_unlinked_channels(db_session: Any) -> None:
    suite = _suite(db_session)
    linked = _channel(db_session, suite, type="teams", webhook_secret_ref="r1")
    unlinked = _channel(db_session, None, type="teams", webhook_secret_ref="r2")
    delivery_service.record_outcomes(
        db_session,
        suite_id=suite.id,
        run_id=None,
        outcomes=[
            delivery.delivered(Destination("teams")),
            delivery.delivered(Destination("teams", linked.id)),
            delivery.failed(Destination("teams", unlinked.id), DeliveryReason.REJECTED),
        ],
    )

    assert delivery_service.purge_unlinked(db_session) >= 1

    assert {row.destination_key for row in _rows(db_session, suite)} == {"suite", str(linked.id)}


def test_an_unlinked_channels_failure_is_not_redelivered(db_session: Any) -> None:
    suite = _suite(db_session)
    unlinked = _channel(db_session, None, type="teams", webhook_secret_ref="r2")
    delivery_service.record_outcomes(
        db_session,
        suite_id=suite.id,
        run_id=None,
        outcomes=[
            delivery.failed(Destination("teams", unlinked.id), DeliveryReason.REJECTED),
            delivery.failed(Destination("slack"), DeliveryReason.TIMEOUT),
        ],
    )

    assert delivery_service.failed_destinations(db_session, suite.id) == frozenset(
        {Destination("slack")}
    )


def test_the_in_app_feed_writes_nothing_on_a_redelivery(
    db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace

    from backend.app.alerting.inapp import InAppPublisher
    from backend.app.services import notification_feed_service

    def _must_not_write(*_a: Any, **_k: Any) -> int:
        raise AssertionError("the feed already holds this ongoing failure")

    monkeypatch.setattr(notification_feed_service, "record_run_alert", _must_not_write)
    report = replace(_report(_suite(db_session)), redeliver_only=frozenset({Destination("teams")}))

    InAppPublisher().publish(db_session, report)  # raises if the feed is written
