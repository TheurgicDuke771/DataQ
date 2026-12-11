"""Tests for the Slack + email publishers and the registry composite."""

from __future__ import annotations

import dataclasses
import smtplib
import uuid
from datetime import UTC, datetime
from typing import Any, ClassVar, cast

import httpx
import pytest

from backend.app.alerting import email as email_mod
from backend.app.alerting import slack as slack_mod
from backend.app.alerting.base import (
    HEALTH_FAILING,
    CheckReport,
    ConnectionHealthReport,
    RunReport,
)
from backend.app.alerting.composite import CompositePublisher
from backend.app.alerting.email import EmailPublisher, render_subject
from backend.app.alerting.routing import route_for
from backend.app.alerting.slack import SlackPublisher, render_slack_message
from backend.app.db.models import (
    Connection,
    NotificationChannel,
    Suite,
    SuiteNotification,
    SuiteNotificationChannel,
    User,
)
from backend.app.services import notification_service as svc
from backend.tests.support.fake_secret_store import FakeSecretStore


def _report(*, worst: str | None, run_status: str = "succeeded") -> RunReport:
    return RunReport(
        run_id=uuid.uuid4(),
        suite_id=uuid.uuid4(),
        suite_name="Orders Header",
        run_status=run_status,
        datasource_type="snowflake",
        target_label="DATAQ_DB.RETAIL.ORDERS_HEADER",
        worst_severity=worst,
        counts={"pass": 2, "fail": 1} if worst else {"pass": 3},
        checks=[
            CheckReport(
                "order_number not null",
                "expect_column_values_to_not_be_null",
                "pass",
                None,
                None,
                None,
                None,
            ),
            CheckReport(
                "order_total >= 0",
                "expect_column_values_to_be_between",
                worst or "pass",
                None,
                None,
                None,
                {"unexpected_percent": 3.2, "unexpected_count": 51},
            ),
        ],
        finished_at=datetime.now(UTC),
    )


# ── rendering ────────────────────────────────────────────────────────────────


def test_slack_render_failing_run_has_header_and_failing_check() -> None:
    report = _report(worst="fail")
    body = render_slack_message(report, route_for(report, "warn"))
    assert "1/3 checks failed" in str(body["text"])
    blocks_text = str(body["blocks"])
    assert "order_total >= 0" in blocks_text  # the failing check is listed
    assert "3.2% unexpected" in blocks_text  # redacted sample summary surfaced


def test_slack_render_critical_mentions_channel() -> None:
    report = _report(worst="critical")
    body = render_slack_message(report, route_for(report, "warn"))
    assert "<!channel>" in str(body["blocks"])


def test_email_subject_reflects_verdict() -> None:
    assert "FAIL" in render_subject(_report(worst="fail"))
    assert "all 3 checks passed" in render_subject(_report(worst=None))


def _report_with_unverified() -> RunReport:
    # Nothing breached, but a check errored: `success` is True and the old subject said
    # "all 3 checks passed" about a run that verified two.
    clean = _report(worst=None)
    checks = list(clean.checks)
    checks[1] = dataclasses.replace(checks[1], status="error")
    return dataclasses.replace(clean, checks=checks, counts={"pass": 2, "error": 1})


def test_unverified_checks_are_never_reported_as_passed() -> None:
    report = _report_with_unverified()
    assert "1/3 checks could not be verified" in render_subject(report)
    assert "passed" not in render_subject(report)
    slack = render_slack_message(report, route_for(report, "always"))
    assert "1/3 checks could not be verified" in str(slack["text"])


def test_email_html_escapes_and_lists_failures() -> None:
    html = email_mod.render_html_body(_report(worst="fail"))
    assert "order_total &gt;= 0" in html  # '>' escaped, check listed


# ── enrichment: deep link · metadata · expected-vs-observed (#416) ────────────


def _rich_report() -> RunReport:
    """A failing report carrying run metadata + a deep link + a check with an
    expected/observed detail, to exercise the #416 enrichment end-to-end.
    """
    return dataclasses.replace(
        _report(worst="fail"),
        env="prod",
        started_at=datetime(2026, 7, 6, 4, 30, tzinfo=UTC),
        finished_at=datetime(2026, 7, 6, 4, 30, 12, tzinfo=UTC),
        triggered_by="adf:pl_orders:run-99",
        run_url="https://dataq.example.com/results/abc123",
        owner="Ada Lovelace",
        checks=[
            CheckReport(
                "order_total >= 0",
                "expect_column_values_to_be_between",
                "fail",
                None,
                {"observed_value": 12},
                {"min_value": 0},
                {"unexpected_percent": 3.2},
            ),
        ],
    )


def test_slack_render_includes_view_run_button_and_metadata() -> None:
    body = render_slack_message(_rich_report(), route_for(_report(worst="fail"), "warn"))
    blocks = cast(list[dict[str, Any]], body["blocks"])
    # A button block deep-links to the run.
    button = next(b for b in blocks if b.get("type") == "actions")
    assert button["elements"][0]["url"] == "https://dataq.example.com/results/abc123"
    text = str(blocks)
    assert "prod" in text and "Azure Data Factory" in text  # env + trigger metadata fields
    assert "Ada Lovelace" in text  # owner (#661)
    # expected-vs-observed detail on the failing check.
    assert "expected min_value=0 · observed 12 · 3.2% unexpected" in text


def test_slack_render_omits_button_without_run_url() -> None:
    body = render_slack_message(_report(worst="fail"), route_for(_report(worst="fail"), "warn"))
    blocks = cast(list[dict[str, Any]], body["blocks"])
    assert not any(b.get("type") == "actions" for b in blocks)


def test_email_html_has_deep_link_and_expected_observed() -> None:
    html = email_mod.render_html_body(_rich_report())
    assert "https://dataq.example.com/results/abc123" in html  # View run link
    assert "expected min_value=0 · observed 12 · 3.2% unexpected" in html
    assert "prod" in html and "Azure Data Factory" in html  # metadata row
    # #2108: a plain-language block per failing check; the raw detail is kept small.
    assert "What needs attention" in html and "Technical details: expected min_value=0" in html
    assert "<b>Suite</b>" in html and "Orders Header" in html  # suite in the details table
    assert "<b>Owner</b>" in html and "Ada Lovelace" in html  # owner in the details table


def test_email_text_has_deep_link_and_metadata() -> None:
    text = email_mod.render_text_body(_rich_report())
    assert "View run: https://dataq.example.com/results/abc123" in text
    assert "Owner: Ada Lovelace" in text
    assert "Environment: prod" in text
    assert "Triggered by: Azure Data Factory" in text
    assert "Duration: 12.0s" in text


# ── gating (quiet no-op) ─────────────────────────────────────────────────────


def test_slack_noop_when_unconfigured(db_session: Any) -> None:
    """No webhook secret name → never touches the network."""
    pub = SlackPublisher(
        secret_store=FakeSecretStore({}), webhook_secret_name=None, allowed_hosts=()
    )
    pub.publish(db_session, _report(worst="fail"))  # must not raise / post


def test_email_noop_when_unconfigured(db_session: Any) -> None:
    pub = EmailPublisher(
        secret_store=FakeSecretStore({}),
        smtp_host="smtp.example.com",
        smtp_port=587,
        username=None,
        password_secret_name=None,
        sender=None,
        recipients=(),
    )
    pub.publish(db_session, _report(worst="fail"))  # must not raise / connect


def test_slack_noop_on_clean_run_below_threshold(
    db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A clean run under the default 'warn' policy must not post."""
    posted: list[object] = []
    monkeypatch.setattr("backend.app.alerting.slack.httpx.post", lambda *a, **k: posted.append(a))
    pub = SlackPublisher(
        secret_store=FakeSecretStore({"wh": "https://hooks.slack.com/services/x"}),
        webhook_secret_name="wh",
        allowed_hosts=("hooks.slack.com",),
    )
    pub.publish(db_session, _report(worst=None))
    assert posted == []


class _Boom:
    """A channel that is down on both seams."""

    def __init__(self, calls: list[str]) -> None:
        self._calls = calls

    def publish(self, session, report):  # type: ignore[no-untyped-def]
        self._calls.append("boom")
        raise RuntimeError("channel down")

    def publish_health(self, session, report):  # type: ignore[no-untyped-def]
        self._calls.append("boom")
        raise RuntimeError("channel down")

    def publish_workspace_signal(self, session, report):  # type: ignore[no-untyped-def]
        self._calls.append("boom")
        raise RuntimeError("channel down")


class _Ok:
    def __init__(self, calls: list[str]) -> None:
        self._calls = calls

    def publish(self, session, report):  # type: ignore[no-untyped-def]
        self._calls.append("ok")

    def publish_health(self, session, report):  # type: ignore[no-untyped-def]
        self._calls.append("ok")
        return True  # #1101: the composite counts a channel as delivered only if it says so

    def publish_workspace_signal(self, session, report):  # type: ignore[no-untyped-def]
        self._calls.append("ok")
        return True


def test_composite_isolates_a_failing_child(db_session: Any) -> None:
    """One child raising must not stop the others."""
    calls: list[str] = []
    CompositePublisher([_Boom(calls), _Ok(calls)]).publish(db_session, _report(worst="fail"))
    assert calls == ["boom", "ok"]  # the second ran despite the first raising


def test_composite_isolates_a_failing_child_on_the_health_seam(db_session: Any) -> None:
    """Same contract on the connection-health seam (#837): a dead Slack webhook must not
    swallow the email telling you the poll has been down for half an hour.
    """
    calls: list[str] = []
    report = ConnectionHealthReport(
        connection_id=uuid.uuid4(),
        connection_name="dbt-prod",
        connection_type="dbt",
        state=HEALTH_FAILING,
        consecutive_failures=3,
        reason="auth_failed",
        last_polled_at=None,
    )
    CompositePublisher([_Boom(calls), _Ok(calls)]).publish_health(db_session, report)
    assert calls == ["boom", "ok"]


# ── rendering, remaining branches (W8 coverage audit) ────────────────────────


def test_slack_render_clean_run_headline() -> None:
    report = _report(worst=None)
    body = render_slack_message(report, route_for(report, "always"))
    assert "all 3 checks passed" in str(body["text"])
    assert "<!channel>" not in str(body["blocks"])


def _report_with_many_failures(count: int) -> RunReport:
    many = [
        CheckReport(f"check {i}", "expect_x", "fail", None, None, None, {"unexpected_count": i})
        for i in range(count)
    ]
    return dataclasses.replace(
        _report(worst="fail"), checks=many, counts={"pass": 0, "fail": count}
    )


def test_slack_render_truncates_beyond_max_check_lines() -> None:
    report = _report_with_many_failures(25)
    body = render_slack_message(report, route_for(report, "warn"))
    text = str(body["blocks"])
    assert f"…and {25 - slack_mod._MAX_CHECK_LINES} more" in text
    assert "3 unexpected" in text  # count-only sample note branch (render.check_detail)


def test_email_text_body_lists_failures_in_plain_language() -> None:
    text = email_mod.render_text_body(_report(worst="fail"))
    assert "* order_total >= 0 [Failed]" in text
    assert "  What we found: 51 rows (3.2%) didn't meet this rule." in text
    assert "  Technical details: 3.2% unexpected" in text


def test_email_text_body_truncates_beyond_max_check_lines() -> None:
    text = email_mod.render_text_body(_report_with_many_failures(25))
    assert f"…and {25 - email_mod._MAX_CHECK_LINES} more" in text
    assert "0 unexpected" in text  # count-only note; falsy-zero must still render


def test_email_text_body_clean_run_has_no_failing_section() -> None:
    text = email_mod.render_text_body(_report(worst=None))
    assert "What we found" not in text and "every check passed" in text


# ── publish paths (W8 coverage audit) ────────────────────────────────────────


def _bare_suite(db: Any) -> Any:
    """A real suite row with no notification config at all — the default
    enabled/warn policy applies, so a channel link is the only thing that decides
    whether anything sends.
    """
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
    suite = Suite(
        name="Orders QA", connection_id=conn.id, created_by=owner.id, target={"table": "T"}
    )
    db.add(suite)
    db.commit()
    return suite


def _link_channel(
    db: Any,
    suite: Any,
    *,
    type: str,
    secret_ref: str | None = None,
    email_recipients: str | None = None,
) -> None:
    channel = NotificationChannel(
        id=uuid.uuid4(),
        name="c",
        type=type,
        webhook_secret_ref=secret_ref,
        email_recipients=email_recipients,
        created_by=None,
    )
    db.add(channel)
    db.flush()
    db.add(SuiteNotificationChannel(suite_id=suite.id, channel_id=channel.id))
    db.commit()


def _disabled_config_suite(db: Any) -> Any:
    """A real suite row with alerting disabled — the gate is exercised DB-backed
    (the test_teams.py pattern), not against a hand-encoded config stand-in.
    """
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
    suite = Suite(
        name="Orders QA", connection_id=conn.id, created_by=owner.id, target={"table": "T"}
    )
    db.add(suite)
    db.flush()
    db.add(SuiteNotification(suite_id=suite.id, enabled=False))
    db.commit()
    return suite


class _FakeSmtp:
    """Capture-only stand-in for smtplib.SMTP (the transport boundary)."""

    instances: ClassVar[list[_FakeSmtp]] = []

    def __init__(self, host: str, port: int, timeout: float | None = None) -> None:
        self.host, self.port = host, port
        self.calls: list[str] = []
        self.message: Any = None
        _FakeSmtp.instances.append(self)

    def __enter__(self) -> _FakeSmtp:
        return self

    def __exit__(self, *exc: object) -> None:
        self.calls.append("closed")

    def starttls(self, context: Any = None) -> None:
        self.calls.append("starttls")

    def login(self, username: str, password: str) -> None:
        self.calls.append(f"login:{username}:{password}")

    def send_message(self, message: Any) -> None:
        self.calls.append("send")
        self.message = message


@pytest.fixture()
def fake_smtp(monkeypatch: pytest.MonkeyPatch) -> list[_FakeSmtp]:
    """Patch the SMTP transport; yield a fresh per-test instance registry."""
    _FakeSmtp.instances.clear()
    monkeypatch.setattr("backend.app.alerting.email.smtplib.SMTP", _FakeSmtp)
    return _FakeSmtp.instances


def _email_publisher(store: FakeSecretStore) -> EmailPublisher:
    return EmailPublisher(
        secret_store=store,
        smtp_host="smtp.example.com",
        smtp_port=587,
        username="alerts@example.com",
        password_secret_name="smtp-pass",
        sender="alerts@example.com",
        recipients=("a@example.com", "b@example.com"),
    )


def test_email_publish_happy_path_sends_over_starttls(
    db_session: Any, fake_smtp: list[_FakeSmtp]
) -> None:
    _email_publisher(FakeSecretStore({"smtp-pass": "not-a-real-password"})).publish(
        db_session, _report(worst="fail")
    )
    (smtp,) = fake_smtp
    assert smtp.calls == [
        "starttls",
        "login:alerts@example.com:not-a-real-password",
        "send",
        "closed",
    ]
    assert smtp.message["To"] == "a@example.com, b@example.com"
    assert "FAIL" in smtp.message["Subject"]


def test_email_publish_noop_below_threshold(db_session: Any, fake_smtp: list[_FakeSmtp]) -> None:
    """Clean run under the default 'warn' policy must not connect at all."""
    _email_publisher(FakeSecretStore({"smtp-pass": "not-a-real-password"})).publish(
        db_session, _report(worst=None)
    )
    assert fake_smtp == []


def test_email_publish_noop_when_suite_disabled_alerting(
    db_session: Any, fake_smtp: list[_FakeSmtp]
) -> None:
    suite = _disabled_config_suite(db_session)
    report = dataclasses.replace(_report(worst="fail"), suite_id=suite.id)
    _email_publisher(FakeSecretStore({"smtp-pass": "not-a-real-password"})).publish(
        db_session, report
    )
    assert fake_smtp == []


def test_email_publish_noop_when_password_secret_missing(
    db_session: Any, fake_smtp: list[_FakeSmtp]
) -> None:
    """Unresolvable password logs a warning and skips — never raises."""
    _email_publisher(FakeSecretStore({})).publish(db_session, _report(worst="fail"))
    assert fake_smtp == []


def test_email_publish_retries_once_when_the_server_dropped_before_the_message(
    db_session: Any, fake_smtp: list[_FakeSmtp], monkeypatch: pytest.MonkeyPatch
) -> None:
    from backend.app.core import usage_telemetry

    emitted: list[Any] = []
    monkeypatch.setattr(usage_telemetry, "emit", lambda event, **_k: emitted.append(event))
    real_starttls = _FakeSmtp.starttls

    def _starttls(self: _FakeSmtp, context: Any = None) -> None:
        if len(_FakeSmtp.instances) == 1:
            raise smtplib.SMTPServerDisconnected("dropped at STARTTLS")
        real_starttls(self, context)

    monkeypatch.setattr(_FakeSmtp, "starttls", _starttls)
    outcomes = _email_publisher(FakeSecretStore({"smtp-pass": "not-a-real-password"})).publish(
        db_session, _report(worst="fail")
    )
    assert len(fake_smtp) == 2 and "send" in fake_smtp[1].calls
    assert {o.status for o in outcomes} == {"delivered"}
    assert emitted == [usage_telemetry.UsageEvent.ALERT_DELIVERED]


def test_email_publish_never_resends_after_the_message_was_handed_over(
    db_session: Any, fake_smtp: list[_FakeSmtp], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A drop after DATA may follow acceptance: a retry would mail every recipient twice."""

    def _send_message(self: _FakeSmtp, message: Any) -> None:
        raise smtplib.SMTPServerDisconnected("dropped after DATA")

    monkeypatch.setattr(_FakeSmtp, "send_message", _send_message)
    outcomes = _email_publisher(FakeSecretStore({"smtp-pass": "not-a-real-password"})).publish(
        db_session, _report(worst="fail")
    )
    assert len(fake_smtp) == 1
    assert {(o.status, o.reason) for o in outcomes} == {("failed", "unreachable")}


class _CapturePost:
    """httpx.post stand-in returning a REAL httpx.Response, so raise_for_status
    is the genuine article — a 4xx/5xx genuinely raises `HTTPStatusError` inside
    `publish()`. Since #1514, that raise is caught and isolated per-destination
    there, not left to propagate to `CompositePublisher`.
    """

    def __init__(self, *, status_code: int = 200) -> None:
        self.calls: list[tuple[str, dict[str, object]]] = []
        self._status_code = status_code

    def __call__(self, url: str, *, json: dict[str, object], timeout: float) -> httpx.Response:
        self.calls.append((url, json))
        return httpx.Response(self._status_code, request=httpx.Request("POST", url))


def _slack_publisher(store: FakeSecretStore) -> SlackPublisher:
    return SlackPublisher(
        secret_store=store,
        webhook_secret_name="wh",
        allowed_hosts=("hooks.slack.com",),
    )


def test_slack_publish_happy_path_posts_payload(
    db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    post = _CapturePost()
    monkeypatch.setattr("backend.app.alerting.slack.httpx.post", post)
    store = FakeSecretStore({"wh": "https://hooks.slack.com/services/T00/B00/xyz"})
    _slack_publisher(store).publish(db_session, _report(worst="fail"))
    ((url, payload),) = post.calls
    assert url.startswith("https://hooks.slack.com/")
    assert "1/3 checks failed" in str(payload["text"])


def test_slack_publish_isolates_a_webhook_http_error(
    db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 5xx from one destination is logged, not raised (#1514): a suite can now
    fan out to several Slack destinations (the workspace/suite webhook plus any
    linked channels), and one failing must never block delivery to — or abort the
    whole publish() call over — the others. The attempt itself still happens.
    """
    post = _CapturePost(status_code=500)
    monkeypatch.setattr("backend.app.alerting.slack.httpx.post", post)
    store = FakeSecretStore({"wh": "https://hooks.slack.com/services/T00/B00/xyz"})
    _slack_publisher(store).publish(db_session, _report(worst="fail"))
    assert len(post.calls) == 1, "a 5xx may follow a delivery: never retried"


def test_slack_every_destination_failing_still_logs_the_aggregate_event(
    db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """publish() itself never raises anymore (#1514's isolation), so
    CompositePublisher's try/except can no longer observe a Slack failure —
    this aggregate warning is what replaces that signal.
    """
    from structlog.testing import capture_logs

    monkeypatch.setattr("backend.app.alerting.slack.httpx.post", _CapturePost(status_code=500))
    store = FakeSecretStore({"wh": "https://hooks.slack.com/services/T00/B00/xyz"})
    with capture_logs() as logs:
        _slack_publisher(store).publish(db_session, _report(worst="fail"))
    events = [e["event"] for e in logs]
    assert "channel_publish_failed" in events


def test_slack_publish_blocks_non_allowlisted_webhook_host(
    db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SSRF guard: a webhook secret pointing off-allowlist is never POSTed."""
    posted: list[object] = []
    monkeypatch.setattr("backend.app.alerting.slack.httpx.post", lambda *a, **k: posted.append(a))
    store = FakeSecretStore({"wh": "https://evil.example.com/exfil"})
    _slack_publisher(store).publish(db_session, _report(worst="fail"))
    assert posted == []


def test_slack_publish_blocks_non_https_workspace_webhook(
    db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#639 review: an http:// workspace webhook (never write-validated) must not be
    POSTed in cleartext — the send-time re-check enforces https, not just the host.
    """
    posted: list[object] = []
    monkeypatch.setattr("backend.app.alerting.slack.httpx.post", lambda *a, **k: posted.append(a))
    store = FakeSecretStore(
        {"wh": "http://hooks.slack.com/services/x"}
    )  # allowlisted host, wrong scheme
    _slack_publisher(store).publish(db_session, _report(worst="fail"))
    assert posted == []


def test_slack_publish_noop_when_webhook_secret_missing(
    db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    posted: list[object] = []
    monkeypatch.setattr("backend.app.alerting.slack.httpx.post", lambda *a, **k: posted.append(a))
    _slack_publisher(FakeSecretStore({})).publish(db_session, _report(worst="fail"))
    assert posted == []


def test_slack_publish_noop_when_suite_disabled_alerting(
    db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    post = _CapturePost()
    monkeypatch.setattr("backend.app.alerting.slack.httpx.post", post)
    suite = _disabled_config_suite(db_session)
    report = dataclasses.replace(_report(worst="fail"), suite_id=suite.id)
    _slack_publisher(FakeSecretStore({"wh": "https://hooks.slack.com/services/x"})).publish(
        db_session, report
    )
    assert post.calls == []


# ── reusable channels (#1514) ────────────────────────────────────────────────


def test_slack_publish_delivers_to_a_linked_channel_alone(
    db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A linked Slack channel is a destination on its own — no workspace webhook
    needs to be configured for it to fire.
    """
    suite = _bare_suite(db_session)
    channel_url = "https://hooks.slack.com/services/T00/CHAN/xyz"
    _link_channel(db_session, suite, type="slack", secret_ref="ch-slack")
    post = _CapturePost()
    monkeypatch.setattr("backend.app.alerting.slack.httpx.post", post)
    report = dataclasses.replace(_report(worst="fail"), suite_id=suite.id)
    SlackPublisher(
        secret_store=FakeSecretStore({"ch-slack": channel_url}),
        webhook_secret_name=None,
        allowed_hosts=("hooks.slack.com",),
    ).publish(db_session, report)
    assert [url for url, _payload in post.calls] == [channel_url]


def test_email_publish_unions_channel_recipients_with_the_workspace_set(
    db_session: Any, fake_smtp: list[_FakeSmtp]
) -> None:
    """A linked email channel's recipients are ADDED to, not a replacement for,
    the resolved set — one message, every intended reader.
    """
    suite = _bare_suite(db_session)
    _link_channel(db_session, suite, type="email", email_recipients="c@x.io")
    report = dataclasses.replace(_report(worst="fail"), suite_id=suite.id)
    _email_publisher(FakeSecretStore({"smtp-pass": "not-a-real-password"})).publish(
        db_session, report
    )
    (sent,) = fake_smtp
    # `_email_publisher`'s fixed workspace recipients, plus the linked channel's.
    assert set(sent.message["To"].split(", ")) == {"a@example.com", "b@example.com", "c@x.io"}


# ── per-suite override (#633) ────────────────────────────────────────────────


def _suite_with_config(db: Any, store: FakeSecretStore, **overrides: Any) -> Any:
    """A real suite whose notification config carries per-suite channel overrides
    (slack_webhook / email_recipients), written through the real service path.
    """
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
    suite = Suite(
        name="Orders QA", connection_id=conn.id, created_by=owner.id, target={"table": "T"}
    )
    db.add(suite)
    db.commit()
    svc.upsert_config(
        db,
        suite_id=suite.id,
        enabled=True,
        alert_on="warn",
        webhook=None,
        secret_store=store,
        **overrides,
    )
    return suite


def test_slack_publish_prefers_per_suite_webhook_over_workspace(
    db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A suite with its own Slack webhook posts THERE, not to the workspace one (#633)."""
    post = _CapturePost()
    monkeypatch.setattr("backend.app.alerting.slack.httpx.post", post)
    store = FakeSecretStore({"ws": "https://hooks.slack.com/services/WORKSPACE"})
    suite = _suite_with_config(
        db_session, store, slack_webhook="https://hooks.slack.com/services/SUITE"
    )
    report = dataclasses.replace(_report(worst="fail"), suite_id=suite.id)
    SlackPublisher(
        secret_store=store, webhook_secret_name="ws", allowed_hosts=("hooks.slack.com",)
    ).publish(db_session, report)
    ((url, _payload),) = post.calls
    assert url.endswith("/SUITE")  # the per-suite webhook won


def test_email_publish_prefers_per_suite_recipients_over_workspace(
    db_session: Any, fake_smtp: list[_FakeSmtp]
) -> None:
    """A suite with its own recipients receives there, not the workspace EMAIL_TO (#633)."""
    store = FakeSecretStore({"smtp-pass": "not-a-real-password"})
    suite = _suite_with_config(db_session, store, email_recipients="only@suite.io, lead@suite.io")
    report = dataclasses.replace(_report(worst="fail"), suite_id=suite.id)
    # The publisher's workspace recipients are a@/b@ — the per-suite list overrides.
    _email_publisher(store).publish(db_session, report)
    (smtp,) = fake_smtp
    assert smtp.message["To"] == "only@suite.io, lead@suite.io"
