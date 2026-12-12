"""Per-suite alert notification config (``suite_notifications``)."""

from __future__ import annotations

import ipaddress
import re
import socket
import uuid
from typing import Literal
from urllib.parse import urlparse

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from backend.app.core.config import Settings, get_settings
from backend.app.core.errors import DataQError
from backend.app.core.logging import get_logger
from backend.app.core.secrets import SecretNotFoundError, SecretStore
from backend.app.db.models import ALERT_ON_POLICIES, SuiteNotification
from backend.app.services import audit_service

log = get_logger(__name__)

# Threshold used for a suite with no config row — preserves the pre-config behaviour (alert on
# warn+).
DEFAULT_ALERT_ON = "warn"


class InvalidAlertPolicyError(DataQError):
    """Raised when ``alert_on`` isn't one of the allowed policies."""

    status_code = 422
    code = "alert_policy_invalid"


class InvalidWebhookError(DataQError):
    """Raised when a webhook URL isn't https or targets a non-allowlisted host."""

    status_code = 422
    code = "webhook_invalid"


class InlineDestinationNotAllowedError(DataQError):
    """A suite never takes its own webhook or recipient list (#1926): destinations
    are the channels an Admin configured. An existing inline value can be cleared, or
    promoted to a channel by an Admin (#1762)."""

    status_code = 422
    code = "inline_destination_not_allowed"


class InvalidRecipientsError(DataQError):
    """Raised when a per-suite email recipient list is malformed (#633)."""

    status_code = 422
    code = "recipients_invalid"


class InvalidPayloadTemplateError(DataQError):
    """Raised when a webhook channel's payload template isn't a JSON object (#1663)."""

    status_code = 422
    code = "payload_template_invalid"


class InvalidAuthHeaderError(DataQError):
    """Raised when a webhook channel's auth header name isn't a plain HTTP token,
    or names a header DataQ already sets itself (#1663).
    """

    status_code = 422
    code = "auth_header_invalid"


def _hosts_from(raw: str) -> tuple[str, ...]:
    return tuple(host.strip().lower() for host in raw.split(",") if host.strip())


def allowed_webhook_hosts() -> tuple[str, ...]:
    """Host suffixes a per-suite **Teams** webhook URL may target (SSRF allowlist)."""
    return _hosts_from(get_settings().teams_webhook_allowed_hosts)


def allowed_slack_hosts() -> tuple[str, ...]:
    """Host suffixes a per-suite **Slack** webhook URL may target (#633)."""
    return _hosts_from(get_settings().slack_webhook_allowed_hosts)


def _host_allowed(url: str, hosts: tuple[str, ...]) -> bool:
    """True iff ``url`` is an https URL whose host is within ``hosts`` (exact or
    subdomain). SSRF guard: the webhook is user-supplied and POSTed server-side.
    """
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname:
        return False
    host = parsed.hostname.lower()
    return any(host == allowed or host.endswith(f".{allowed}") for allowed in hosts)


def is_allowed_webhook(url: str) -> bool:
    """True iff ``url`` passes the **Teams** SSRF allowlist."""
    return _host_allowed(url, allowed_webhook_hosts())


def assert_allowed_webhook(url: str) -> None:
    """Raise ``InvalidWebhookError`` unless ``url`` passes the Teams allowlist."""
    if not is_allowed_webhook(url):
        raise InvalidWebhookError(
            "webhook must be an https URL on an allowed host",
            detail={"allowed_hosts": list(allowed_webhook_hosts())},
        )


def assert_allowed_slack_webhook(url: str) -> None:
    """Raise ``InvalidWebhookError`` unless ``url`` passes the Slack allowlist (#633)."""
    if not _host_allowed(url, allowed_slack_hosts()):
        raise InvalidWebhookError(
            "Slack webhook must be an https URL on an allowed host",
            detail={"allowed_hosts": list(allowed_slack_hosts())},
        )


def _is_private_or_reserved(ip_str: str) -> bool:
    ip = ipaddress.ip_address(ip_str)
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
    )


class WebhookHostUnresolvedError(OSError):
    """The webhook's host did not resolve, so whether it is allowed is unknown. Nothing is
    sent to it; unlike a blocked host, it may resolve on the next attempt."""


def is_safe_generic_webhook_url(url: str) -> bool:
    """`check_generic_webhook_url`, failing closed: an unresolvable host is not safe."""
    try:
        return check_generic_webhook_url(url)
    except WebhookHostUnresolvedError:
        return False


def check_generic_webhook_url(url: str) -> bool:
    """True iff ``url`` is https with a hostname that resolves to no private,
    loopback, link-local, reserved, multicast, or unspecified address. Raises
    `WebhookHostUnresolvedError` when the hostname does not resolve.

    A generic outbound webhook (#1662) has no fixed vendor allowlist — PagerDuty,
    Opsgenie, ServiceNow, Jira, and a self-hosted receiver are all legitimate
    destinations — so unlike the Teams/Slack allowlist above, this guards the
    DESTINATION RANGE instead: it blocks a channel from being pointed at a cloud
    metadata endpoint (169.254.169.254), localhost, or an internal network,
    which an admin-controlled arbitrary URL would otherwise permit outright.
    """
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname:
        return False
    hostname = parsed.hostname
    try:
        # A literal IP in the URL — check directly, no DNS involved.
        return not _is_private_or_reserved(hostname)
    except ValueError:
        pass  # not a literal IP — resolve it below
    try:
        infos = socket.getaddrinfo(hostname, None)
    except OSError as exc:
        raise WebhookHostUnresolvedError("the webhook host did not resolve") from exc
    except UnicodeError:  # a label IDNA cannot encode (over 63 characters): never valid
        return False
    # Every resolved address must be safe — a hostname resolving to even one
    # private/internal address is a DNS-rebinding-style SSRF vector.
    return all(not _is_private_or_reserved(str(info[4][0])) for info in infos)


def assert_safe_generic_webhook_url(url: str) -> None:
    """Raise ``InvalidWebhookError`` unless ``url`` passes the generic-webhook SSRF guard."""
    try:
        safe = check_generic_webhook_url(url)
    except WebhookHostUnresolvedError:
        raise InvalidWebhookError("webhook host could not be resolved; check the URL") from None
    if not safe:
        raise InvalidWebhookError(
            "webhook must be an https URL that does not resolve to a private, "
            "loopback, or otherwise internal network address"
        )


def parse_recipients(raw: str) -> list[str]:
    """Split a comma-separated recipient string into stripped, non-empty addresses."""
    return [part.strip() for part in raw.split(",") if part.strip()]


_RECIPIENTS_MAX_LEN = 1024  # matches the suite_notifications.email_recipients column
# Whitespace/control chars that must never reach an address: CR/LF would let a stored value inject
# an email header (and raise at EmailMessage['To'] set time → a silent, permanent per-suite email
# outage swallowed by the composite, #639 review); TAB and internal spaces are likewise never valid
# inside an address.
_UNSAFE_IN_RECIPIENT = re.compile(r"[\r\n\t ]")


def assert_valid_recipients(raw: str) -> None:
    """Raise ``InvalidRecipientsError`` unless every comma-part is a plausible email."""
    if len(raw) > _RECIPIENTS_MAX_LEN:
        raise InvalidRecipientsError(f"recipient list too long (max {_RECIPIENTS_MAX_LEN} chars)")
    parts = parse_recipients(raw)
    if not parts:
        raise InvalidRecipientsError("at least one recipient is required")
    for addr in parts:
        local, sep, domain = addr.partition("@")
        if _UNSAFE_IN_RECIPIENT.search(addr) or not sep or not local or "." not in domain:
            raise InvalidRecipientsError(f"invalid email recipient: {addr!r}")


OwnChannelType = Literal["teams", "slack", "email"]
OwnDestinationSource = Literal["suite", "workspace"]


def suite_own_destinations(
    config: SuiteNotification | None, settings: Settings | None = None
) -> list[tuple[OwnChannelType, OwnDestinationSource]]:
    """The suite's own Teams, Slack and email destinations (a run alert's `Destination` with no
    channel), each with where it comes from: the suite's own legacy value or the workspace
    default. Linked channels are not included. Email is listed whenever recipients exist,
    SMTP or not: a send with no SMTP is a recorded failure."""
    settings = settings or get_settings()
    candidates: tuple[tuple[OwnChannelType, object, object], ...] = (
        ("teams", config and config.webhook_secret_ref, settings.teams_webhook_secret_name),
        ("slack", config and config.slack_webhook_secret_ref, settings.slack_webhook_secret_name),
        ("email", config and config.email_recipients, settings.email_to),
    )
    own: list[tuple[OwnChannelType, OwnDestinationSource]] = []
    for channel_type, suite_value, workspace_value in candidates:
        if suite_value:
            own.append((channel_type, "suite"))
        elif workspace_value:
            own.append((channel_type, "workspace"))
    return own


def get_config(
    session: Session, suite_id: uuid.UUID, *, for_update: bool = False
) -> SuiteNotification | None:
    """The suite's notification config, or None if it has never been saved.

    ``for_update`` row-locks it: every path that takes a secret ref off the row (a clear,
    a delete, a promote to a channel) reads under the lock, so two of them can never both
    act on the same ref — the loser sees it already gone (#1762).
    """
    stmt = select(SuiteNotification).where(SuiteNotification.suite_id == suite_id)
    if for_update:
        # populate_existing: a row this session already loaded would otherwise keep its
        # pre-lock values, and the waiter would act on a ref someone else just took.
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    return session.scalars(stmt).first()


def apply_secret_webhook(
    value: str | None,
    current_ref: str | None,
    *,
    ref_prefix: str,
    config_id: uuid.UUID,
    secret_store: SecretStore,
) -> tuple[str | None, str | None]:
    """Apply a tri-state webhook change to a secret-backed ref column: ``None`` =
    unchanged, ``""`` = clear, a value = set/rotate (in place — the ref itself is
    stable once minted, only the value at it changes). Shared with any other
    module minting its own `ref_prefix`-scoped webhook refs (`channel_service`).
    """
    if value is None:
        return current_ref, None
    if value == "":
        return None, current_ref
    ref = current_ref or f"{ref_prefix}-{config_id}-{uuid.uuid4().hex[:12]}"
    secret_store.set(ref, value)
    return ref, None


def upsert_config(
    session: Session,
    *,
    suite_id: uuid.UUID,
    enabled: bool,
    alert_on: str,
    webhook: str | None,
    slack_webhook: str | None = None,
    email_recipients: str | None = None,
    secret_store: SecretStore,
    actor_id: uuid.UUID | None = None,
) -> SuiteNotification:
    """Create or update a suite's notification config."""
    if alert_on not in ALERT_ON_POLICIES:
        raise InvalidAlertPolicyError(
            "invalid alert policy",
            detail={"alert_on": alert_on, "allowed": list(ALERT_ON_POLICIES)},
        )
    # Validate every supplied value up front (before touching the DB / SecretStore).
    if webhook:
        assert_allowed_webhook(webhook)
    if slack_webhook:
        assert_allowed_slack_webhook(slack_webhook)
    if email_recipients:
        assert_valid_recipients(email_recipients)

    config = get_config(session, suite_id, for_update=True)
    # Before any field is assigned below. `None` here means the row did not exist,
    # so the event reads as a create rather than an update with a blank prior state.
    audit_before = audit_service.snapshot("suite_notification", config)
    if config is None:
        try:
            # SAVEPOINT so a concurrent first-write losing the unique race
            # (uq_suite_notifications_suite_id) rolls back just this insert.
            with session.begin_nested():
                config = SuiteNotification(suite_id=suite_id, enabled=enabled, alert_on=alert_on)
                session.add(config)
                session.flush()
        except IntegrityError:
            # A concurrent request won the insert — update its row instead of
            # 500-ing on the unique violation (#384).
            config = get_config(session, suite_id, for_update=True)
            if config is None:  # pragma: no cover — the winner's row must exist post-rollback
                raise
            # Re-snapshot: the outer `audit_before` is None because OUR read found no row, but the
            # concurrent winner's row exists and we are about to overwrite it.
            audit_before = audit_service.snapshot("suite_notification", config)
            config.enabled = enabled
            config.alert_on = alert_on
    else:
        config.enabled = enabled
        config.alert_on = alert_on

    # Teams + Slack webhooks — secret-backed, tri-state; cleared refs are soft-deleted
    # after commit (#372) so a rolled-back commit can't orphan a live ref.
    config.webhook_secret_ref, cleared_teams = apply_secret_webhook(
        webhook,
        config.webhook_secret_ref,
        ref_prefix="suite-notif",
        config_id=config.id,
        secret_store=secret_store,
    )
    config.slack_webhook_secret_ref, cleared_slack = apply_secret_webhook(
        slack_webhook,
        config.slack_webhook_secret_ref,
        ref_prefix="suite-notif-slack",
        config_id=config.id,
        secret_store=secret_store,
    )
    # Email recipients — inline, tri-state ("" clears to NULL → workspace fallback).
    if email_recipients is not None:
        config.email_recipients = email_recipients or None

    # Records the POINTERS (`*_secret_ref`) and never the webhook URLs, which are token-bearing
    # credentials living in the SecretStore — the same rule as `connection.reauth`.
    audit_service.record_entity_change(
        session,
        action="suite_notification.update",
        entity_type="suite_notification",
        entity=config,
        actor=actor_id,
        before=audit_before,
    )
    session.commit()
    session.refresh(config)
    # Post-commit, fail-soft: remove any now-orphaned webhook secrets (#372).
    for cleared in (cleared_teams, cleared_slack):
        if cleared:
            secret_store.delete(cleared)
    log.info("suite_notification_saved", suite_id=str(suite_id), enabled=enabled, alert_on=alert_on)
    return config


def delete_config(
    session: Session,
    suite_id: uuid.UUID,
    *,
    secret_store: SecretStore,
    actor_id: uuid.UUID | None = None,
) -> bool:
    """Delete a suite's config (revert to defaults). Returns whether a row existed."""
    config = get_config(session, suite_id, for_update=True)
    if config is None:
        return False
    # Capture both webhook refs before delete so we can soft-delete them after commit.
    orphaned_refs = [config.webhook_secret_ref, config.slack_webhook_secret_ref]
    audit_before = audit_service.snapshot("suite_notification", config)
    session.delete(config)
    audit_service.record_entity_change(
        session,
        action="suite_notification.delete",
        entity_type="suite_notification",
        entity=None,
        actor=actor_id,
        before=audit_before,
    )
    session.commit()
    # Best-effort remove the orphaned per-suite webhook secrets (#372), fail-soft.
    for ref in orphaned_refs:
        if ref:
            secret_store.delete(ref)
    log.info("suite_notification_deleted", suite_id=str(suite_id))
    return True


def _resolve_secret_webhook(
    ref: str | None,
    workspace_secret_name: str | None,
    *,
    secret_store: SecretStore,
    channel: str,
) -> str | None:
    """The webhook URL to deliver to: the per-suite ref, else the workspace secret."""
    if ref:
        try:
            return secret_store.get(ref)
        except SecretNotFoundError:
            log.warning("suite_webhook_unresolved", channel=channel, secret_ref=ref)
    if workspace_secret_name:
        try:
            return secret_store.get(workspace_secret_name)
        except SecretNotFoundError:
            log.warning(
                "workspace_webhook_unresolved", channel=channel, secret_name=workspace_secret_name
            )
    return None


def resolve_webhook(
    config: SuiteNotification | None,
    *,
    secret_store: SecretStore,
    workspace_secret_name: str | None,
) -> str | None:
    """The **Teams** webhook to deliver to: the per-suite one, else the workspace one."""
    ref = config.webhook_secret_ref if config is not None else None
    return _resolve_secret_webhook(
        ref, workspace_secret_name, secret_store=secret_store, channel="teams"
    )


def resolve_slack_webhook(
    config: SuiteNotification | None,
    *,
    secret_store: SecretStore,
    workspace_secret_name: str | None,
) -> str | None:
    """The **Slack** webhook to deliver to: the per-suite one, else the workspace one (#633)."""
    ref = config.slack_webhook_secret_ref if config is not None else None
    return _resolve_secret_webhook(
        ref, workspace_secret_name, secret_store=secret_store, channel="slack"
    )


def resolve_email_recipients(
    config: SuiteNotification | None,
    *,
    workspace_recipients: tuple[str, ...],
) -> tuple[str, ...]:
    """The **email** recipients to deliver to: the per-suite list, else the workspace
    ``EMAIL_TO`` (#633). Empty tuple when neither is set (delivery is then skipped).
    """
    if config is not None and config.email_recipients:
        return tuple(parse_recipients(config.email_recipients))
    return workspace_recipients


# ── generic-webhook payload templates + auth header (#1663) ─────────────────

# DataQ sets these itself on every webhook send — a template's own auth header
# must not collide with (and silently override) either one.
_RESERVED_HEADER_NAMES = frozenset({"content-type", "x-dataq-signature"})
# A plain HTTP header-field token (RFC 7230 §3.2.6, restricted to the common
# ASCII subset actually used in practice): this is also what rules out a
# CR/LF-injected header name, since neither character is in the allowed set.
_HEADER_NAME_RE = re.compile(r"[A-Za-z0-9-]{1,128}")


def assert_valid_payload_template(template: object) -> None:
    """Raise ``InvalidPayloadTemplateError`` unless ``template`` is a JSON
    object. Nothing deeper is validated here: rendering (``alerting.webhook.
    render_templated_payload``) resolves placeholders by key lookup only
    against the already-redacted generic payload — there is no expression
    language, so no template shape can reach a field the payload doesn't
    already expose (#1118/#1401 class).
    """
    if not isinstance(template, dict):
        raise InvalidPayloadTemplateError("payload_template must be a JSON object")


def assert_valid_auth_header_name(name: str) -> None:
    """Raise ``InvalidAuthHeaderError`` unless ``name`` is a plain HTTP header
    token that isn't one DataQ already sets on every webhook send.
    """
    if not _HEADER_NAME_RE.fullmatch(name):
        raise InvalidAuthHeaderError(
            "auth header name must contain only letters, digits, and hyphens"
        )
    if name.lower() in _RESERVED_HEADER_NAMES:
        raise InvalidAuthHeaderError(f"{name!r} is set by DataQ itself and cannot be overridden")
