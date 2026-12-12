"""Tests for notification_service — per-suite alert config + webhook resolution."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import select

from backend.app.core.secrets import SecretWriteError
from backend.app.db.models import Connection, Suite, SuiteNotification, User
from backend.app.services import notification_service as svc
from backend.app.services.notification_service import (
    InvalidAlertPolicyError,
    InvalidRecipientsError,
    InvalidWebhookError,
)
from backend.tests.support.fake_secret_store import FakeSecretStore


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


def test_get_config_none_until_saved(db_session: Any) -> None:
    suite = _suite(db_session)
    assert svc.get_config(db_session, suite.id) is None


def test_upsert_creates_then_updates(db_session: Any) -> None:
    suite = _suite(db_session)
    store = FakeSecretStore()
    created = svc.upsert_config(
        db_session,
        suite_id=suite.id,
        enabled=True,
        alert_on="fail",
        webhook=None,
        secret_store=store,
    )
    assert created.alert_on == "fail"
    assert created.webhook_secret_ref is None

    updated = svc.upsert_config(
        db_session,
        suite_id=suite.id,
        enabled=False,
        alert_on="always",
        webhook=None,
        secret_store=store,
    )
    assert updated.id == created.id  # same row (upsert)
    assert updated.enabled is False
    assert updated.alert_on == "always"


def test_upsert_recovers_from_concurrent_first_write_race(
    db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # #384: a concurrent first-write wins the unique (uq_suite_notifications_suite_id) race.
    suite = _suite(db_session)
    winner = SuiteNotification(suite_id=suite.id, enabled=False, alert_on="warn")
    db_session.add(winner)
    db_session.flush()

    real_get = svc.get_config
    seen = {"n": 0}

    def stale_then_real(session: Any, suite_id: Any, **kwargs: Any) -> Any:
        # First read (in upsert) returns None to drive the INSERT path; the
        # post-conflict re-fetch returns the real winner row.
        seen["n"] += 1
        return None if seen["n"] == 1 else real_get(session, suite_id, **kwargs)

    monkeypatch.setattr(svc, "get_config", stale_then_real)

    result = svc.upsert_config(
        db_session,
        suite_id=suite.id,
        enabled=True,
        alert_on="fail",
        webhook=None,
        secret_store=FakeSecretStore(),
    )

    assert result.enabled is True  # the winner's row was updated, no exception
    assert result.alert_on == "fail"
    rows = db_session.scalars(
        select(SuiteNotification).where(SuiteNotification.suite_id == suite.id)
    ).all()
    assert len(rows) == 1  # no duplicate row inserted


def test_upsert_writes_webhook_through_secret_store(db_session: Any) -> None:
    suite = _suite(db_session)
    store = FakeSecretStore()
    config = svc.upsert_config(
        db_session,
        suite_id=suite.id,
        enabled=True,
        alert_on="fail",
        webhook="https://contoso.webhook.office.com/hook",
        secret_store=store,
    )
    # Unique per-set ref (stable prefix + a fresh suffix, #372 review) — see
    # test_clear_then_reset_webhook_does_not_reuse_soft_deleted_name for why.
    assert config.webhook_secret_ref is not None
    assert config.webhook_secret_ref.startswith(f"suite-notif-{config.id}-")
    # The URL lives in the store, not the DB row.
    assert store.data[config.webhook_secret_ref] == "https://contoso.webhook.office.com/hook"


def test_upsert_blank_webhook_clears_ref(db_session: Any) -> None:
    suite = _suite(db_session)
    store = FakeSecretStore()
    svc.upsert_config(
        db_session,
        suite_id=suite.id,
        enabled=True,
        alert_on="fail",
        webhook="https://x.webhook.office.com/h",
        secret_store=store,
    )
    cleared = svc.upsert_config(
        db_session, suite_id=suite.id, enabled=True, alert_on="fail", webhook="", secret_store=store
    )
    assert cleared.webhook_secret_ref is None


def test_upsert_rejects_bad_policy(db_session: Any) -> None:
    suite = _suite(db_session)
    with pytest.raises(InvalidAlertPolicyError):
        svc.upsert_config(
            db_session,
            suite_id=suite.id,
            enabled=True,
            alert_on="nope",
            webhook=None,
            secret_store=FakeSecretStore(),
        )


def test_upsert_rejects_non_https_webhook(db_session: Any) -> None:
    suite = _suite(db_session)
    with pytest.raises(InvalidWebhookError):
        svc.upsert_config(
            db_session,
            suite_id=suite.id,
            enabled=True,
            alert_on="fail",
            webhook="http://insecure",
            secret_store=FakeSecretStore(),
        )


def test_upsert_rejects_non_allowlisted_host(db_session: Any) -> None:
    # https but a host outside the Teams/Power-Automate allowlist (SSRF guard).
    suite = _suite(db_session)
    with pytest.raises(InvalidWebhookError):
        svc.upsert_config(
            db_session,
            suite_id=suite.id,
            enabled=True,
            alert_on="fail",
            webhook="https://169.254.169.254/latest/meta-data",
            secret_store=FakeSecretStore(),
        )


def test_delete_config_removes_row_and_webhook_secret(db_session: Any) -> None:
    suite = _suite(db_session)
    store = FakeSecretStore()
    config = svc.upsert_config(
        db_session,
        suite_id=suite.id,
        enabled=True,
        alert_on="fail",
        webhook="https://suite.webhook.office.com",
        secret_store=store,
    )
    ref = config.webhook_secret_ref
    assert ref in store.data
    assert svc.delete_config(db_session, suite.id, secret_store=store) is True
    assert svc.get_config(db_session, suite.id) is None
    assert ref not in store.data  # #372: orphaned webhook secret removed
    assert svc.delete_config(db_session, suite.id, secret_store=store) is False  # idempotent


def test_clearing_webhook_removes_the_secret(db_session: Any) -> None:
    suite = _suite(db_session)
    store = FakeSecretStore()
    config = svc.upsert_config(
        db_session,
        suite_id=suite.id,
        enabled=True,
        alert_on="fail",
        webhook="https://suite.webhook.office.com",
        secret_store=store,
    )
    ref = config.webhook_secret_ref
    assert ref in store.data
    # Clearing the webhook ("") nulls the ref AND removes the secret (#372).
    updated = svc.upsert_config(
        db_session,
        suite_id=suite.id,
        enabled=True,
        alert_on="fail",
        webhook="",
        secret_store=store,
    )
    assert updated.webhook_secret_ref is None
    assert ref not in store.data


class _SoftDeleteStore(FakeSecretStore):
    """Simulates Azure Key Vault soft-delete: `set` of a previously-deleted name raises (the 409
    'deleted but recoverable' the app can't purge/recover past). `delete` is inherited unchanged
    from `FakeSecretStore` — it already pops `self.data` and records the name in `self.deleted`,
    which doubles here as the soft-delete membership check.
    """

    def set(self, name: str, value: str) -> None:
        if name in self.deleted:
            raise SecretWriteError(f"{name} is in a deleted but recoverable state")
        super().set(name, value)


def test_clear_then_reset_webhook_does_not_reuse_soft_deleted_name(db_session: Any) -> None:
    # Regression (#372 review): clearing soft-deletes the secret; a re-set must mint a
    # NEW name, not reuse the soft-deleted one (which KV refuses to set → would 500).
    suite = _suite(db_session)
    store = _SoftDeleteStore()
    url = "https://suite.webhook.office.com"

    def _save(webhook: str) -> Any:
        return svc.upsert_config(
            db_session,
            suite_id=suite.id,
            enabled=True,
            alert_on="fail",
            webhook=webhook,
            secret_store=store,
        )

    ref1 = _save(url).webhook_secret_ref
    _save("")  # clear → soft-delete ref1
    ref2 = _save(url).webhook_secret_ref  # re-set — must not raise
    assert ref2 != ref1
    assert ref2 in store.data


def test_resolve_webhook_prefers_suite_then_workspace(db_session: Any) -> None:
    suite = _suite(db_session)
    store = FakeSecretStore()
    store.data["ws"] = "https://workspace"
    # No config → workspace fallback.
    assert (
        svc.resolve_webhook(None, secret_store=store, workspace_secret_name="ws")
        == "https://workspace"
    )

    config = svc.upsert_config(
        db_session,
        suite_id=suite.id,
        enabled=True,
        alert_on="fail",
        webhook="https://suite.webhook.office.com",
        secret_store=store,
    )
    assert (
        svc.resolve_webhook(config, secret_store=store, workspace_secret_name="ws")
        == "https://suite.webhook.office.com"
    )


def test_resolve_webhook_none_when_nothing_set(db_session: Any) -> None:
    assert (
        svc.resolve_webhook(None, secret_store=FakeSecretStore(), workspace_secret_name=None)
        is None
    )


# ── Per-suite Slack + email (#633) ──────────────────────────────────────────


def test_upsert_slack_webhook_stored_under_distinct_ref(db_session: Any) -> None:
    suite = _suite(db_session)
    store = FakeSecretStore()
    config = svc.upsert_config(
        db_session,
        suite_id=suite.id,
        enabled=True,
        alert_on="fail",
        webhook="https://contoso.webhook.office.com/hook",
        slack_webhook="https://hooks.slack.com/services/T/B/xyz",
        secret_store=store,
    )
    # Slack rides its own ref namespace, distinct from the Teams ref.
    assert config.slack_webhook_secret_ref is not None
    assert config.slack_webhook_secret_ref.startswith(f"suite-notif-slack-{config.id}-")
    assert config.slack_webhook_secret_ref != config.webhook_secret_ref
    assert store.data[config.slack_webhook_secret_ref] == "https://hooks.slack.com/services/T/B/xyz"


def test_upsert_rejects_non_slack_host(db_session: Any) -> None:
    suite = _suite(db_session)
    with pytest.raises(InvalidWebhookError):
        svc.upsert_config(
            db_session,
            suite_id=suite.id,
            enabled=True,
            alert_on="fail",
            webhook=None,
            slack_webhook="https://evil.example.com/hook",
            secret_store=FakeSecretStore(),
        )


def test_upsert_email_recipients_inline_and_clear(db_session: Any) -> None:
    suite = _suite(db_session)
    store = FakeSecretStore()
    config = svc.upsert_config(
        db_session,
        suite_id=suite.id,
        enabled=True,
        alert_on="fail",
        webhook=None,
        email_recipients="a@x.io, b@y.io",
        secret_store=store,
    )
    assert config.email_recipients == "a@x.io, b@y.io"  # inline, not a secret ref
    # "" clears back to NULL (workspace fallback).
    cleared = svc.upsert_config(
        db_session,
        suite_id=suite.id,
        enabled=True,
        alert_on="fail",
        webhook=None,
        email_recipients="",
        secret_store=store,
    )
    assert cleared.email_recipients is None


def test_upsert_rejects_malformed_recipients(db_session: Any) -> None:
    suite = _suite(db_session)
    with pytest.raises(InvalidRecipientsError):
        svc.upsert_config(
            db_session,
            suite_id=suite.id,
            enabled=True,
            alert_on="fail",
            webhook=None,
            email_recipients="not-an-email, also-bad",
            secret_store=FakeSecretStore(),
        )


def test_upsert_rejects_recipients_with_control_chars(db_session: Any) -> None:
    # #639 review: a CR/LF in a recipient passes a naive @-check but breaks
    # EmailMessage['To'] at send time (a silent per-suite email outage) — reject it.
    suite = _suite(db_session)
    for bad in ("a@b.com\nBcc: evil@x.io", "a@b.com\r\nx", "a@ b.com", "a@b.com\tx"):
        with pytest.raises(InvalidRecipientsError):
            svc.upsert_config(
                db_session,
                suite_id=suite.id,
                enabled=True,
                alert_on="fail",
                webhook=None,
                email_recipients=bad,
                secret_store=FakeSecretStore(),
            )


def test_upsert_rejects_empty_recipient_list(db_session: Any) -> None:
    # A truthy-but-empty value (just a comma) parses to no addresses.
    suite = _suite(db_session)
    with pytest.raises(InvalidRecipientsError):
        svc.upsert_config(
            db_session,
            suite_id=suite.id,
            enabled=True,
            alert_on="fail",
            webhook=None,
            email_recipients=",",
            secret_store=FakeSecretStore(),
        )


def test_clearing_slack_webhook_removes_the_secret(db_session: Any) -> None:
    # #372/#633 parity with Teams: clearing the Slack webhook nulls the ref AND
    # soft-deletes the secret.
    suite = _suite(db_session)
    store = FakeSecretStore()
    config = svc.upsert_config(
        db_session,
        suite_id=suite.id,
        enabled=True,
        alert_on="fail",
        webhook=None,
        slack_webhook="https://hooks.slack.com/services/T/B/xyz",
        secret_store=store,
    )
    ref = config.slack_webhook_secret_ref
    assert ref in store.data
    cleared = svc.upsert_config(
        db_session,
        suite_id=suite.id,
        enabled=True,
        alert_on="fail",
        webhook=None,
        slack_webhook="",
        secret_store=store,
    )
    assert cleared.slack_webhook_secret_ref is None
    assert ref not in store.data


def test_resolve_slack_webhook_prefers_suite_then_workspace(db_session: Any) -> None:
    suite = _suite(db_session)
    store = FakeSecretStore()
    store.data["ws-slack"] = "https://hooks.slack.com/services/WS"
    # No config → workspace fallback.
    assert (
        svc.resolve_slack_webhook(None, secret_store=store, workspace_secret_name="ws-slack")
        == "https://hooks.slack.com/services/WS"
    )
    config = svc.upsert_config(
        db_session,
        suite_id=suite.id,
        enabled=True,
        alert_on="fail",
        webhook=None,
        slack_webhook="https://hooks.slack.com/services/SUITE",
        secret_store=store,
    )
    assert (
        svc.resolve_slack_webhook(config, secret_store=store, workspace_secret_name="ws-slack")
        == "https://hooks.slack.com/services/SUITE"
    )


def test_resolve_email_recipients_prefers_suite_then_workspace(db_session: Any) -> None:
    suite = _suite(db_session)
    store = FakeSecretStore()
    ws = ("ops@x.io",)
    # No config → workspace fallback.
    assert svc.resolve_email_recipients(None, workspace_recipients=ws) == ws
    config = svc.upsert_config(
        db_session,
        suite_id=suite.id,
        enabled=True,
        alert_on="fail",
        webhook=None,
        email_recipients="team@x.io, lead@y.io",
        secret_store=store,
    )
    assert svc.resolve_email_recipients(config, workspace_recipients=ws) == (
        "team@x.io",
        "lead@y.io",
    )


def test_delete_config_removes_slack_secret_too(db_session: Any) -> None:
    suite = _suite(db_session)
    store = FakeSecretStore()
    config = svc.upsert_config(
        db_session,
        suite_id=suite.id,
        enabled=True,
        alert_on="fail",
        webhook="https://contoso.webhook.office.com/hook",
        slack_webhook="https://hooks.slack.com/services/T/B/xyz",
        secret_store=store,
    )
    teams_ref, slack_ref = config.webhook_secret_ref, config.slack_webhook_secret_ref
    assert teams_ref in store.data and slack_ref in store.data
    assert svc.delete_config(db_session, suite.id, secret_store=store) is True
    # #372: both orphaned webhook secrets removed.
    assert teams_ref not in store.data and slack_ref not in store.data


# ── generic-webhook SSRF guard (#1662) ───────────────────────────────────────
# IP literals throughout (never a real hostname) so these stay fast and
# network-free: `ipaddress.ip_address` parses a literal directly, no DNS.


def test_generic_webhook_accepts_a_public_https_ip() -> None:
    assert svc.is_safe_generic_webhook_url("https://8.8.8.8/hook") is True


def test_generic_webhook_rejects_http() -> None:
    assert svc.is_safe_generic_webhook_url("http://8.8.8.8/hook") is False


def test_generic_webhook_rejects_loopback() -> None:
    assert svc.is_safe_generic_webhook_url("https://127.0.0.1/hook") is False


def test_generic_webhook_rejects_the_cloud_metadata_address() -> None:
    # 169.254.169.254 — the canonical SSRF target across every major cloud.
    assert svc.is_safe_generic_webhook_url("https://169.254.169.254/latest/meta-data") is False


def test_generic_webhook_rejects_private_ranges() -> None:
    for host in ("10.0.0.5", "172.16.0.5", "192.168.1.5"):
        assert svc.is_safe_generic_webhook_url(f"https://{host}/hook") is False


def test_generic_webhook_rejects_ipv6_loopback() -> None:
    assert svc.is_safe_generic_webhook_url("https://[::1]/hook") is False


def test_generic_webhook_rejects_a_url_with_no_hostname() -> None:
    assert svc.is_safe_generic_webhook_url("https:///hook") is False


def test_generic_webhook_rejects_a_hostname_that_resolves_private(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The DNS-rebinding case: a hostname (not a literal IP) that resolves to a
    private address must be rejected too — the guard is on the DESTINATION,
    not on the URL's surface text.
    """
    import socket

    def fake_getaddrinfo(host: str, port: Any, *a: Any, **kw: Any) -> list[Any]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.1.2.3", 0))]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    assert svc.is_safe_generic_webhook_url("https://internal.example.corp/hook") is False


def test_generic_webhook_rejects_an_unresolvable_hostname(monkeypatch: pytest.MonkeyPatch) -> None:
    import socket

    def fake_getaddrinfo(host: str, port: Any, *a: Any, **kw: Any) -> list[Any]:
        raise OSError("name resolution failed")

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    assert svc.is_safe_generic_webhook_url("https://nowhere.example.invalid/hook") is False
    with pytest.raises(svc.WebhookHostUnresolvedError):
        svc.check_generic_webhook_url("https://nowhere.example.invalid/hook")
    with pytest.raises(InvalidWebhookError, match="could not be resolved"):
        svc.assert_safe_generic_webhook_url("https://nowhere.example.invalid/hook")


def test_generic_webhook_rejects_a_hostname_idna_cannot_encode() -> None:
    url = f"https://{'a' * 64}.example.com/hook"
    assert svc.check_generic_webhook_url(url) is False
    with pytest.raises(InvalidWebhookError, match="private"):
        svc.assert_safe_generic_webhook_url(url)


def test_assert_safe_generic_webhook_url_raises_on_a_bad_target() -> None:
    with pytest.raises(InvalidWebhookError):
        svc.assert_safe_generic_webhook_url("https://127.0.0.1/hook")
