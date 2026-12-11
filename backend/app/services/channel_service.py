"""Reusable notification channels (#1514) — a destination, defined once, referenced
from many suites. Channel CRUD is Admin-gated (a webhook URL is a token-bearing
credential, same rationale as a `Connection`'s secret); linking/unlinking a suite
follows the suite's own `view`/`edit` ladder. Routing policy (`alert_on`, enabled,
auto-resolve) stays on `SuiteNotification` — a channel is only ever a destination.
"""

from __future__ import annotations

import secrets
import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from backend.app.alerting.delivery import DeliveryReason
from backend.app.core.config import get_settings
from backend.app.core.errors import DataQError
from backend.app.core.logging import get_logger
from backend.app.core.secrets import SecretNotFoundError, SecretStore, SecretStoreUnavailableError
from backend.app.db.models import (
    NOTIFICATION_CHANNEL_TYPES,
    NotificationChannel,
    Suite,
    SuiteNotificationChannel,
)
from backend.app.services import audit_service, notification_service
from backend.app.services.suite_service import SuiteNotFoundError

log = get_logger(__name__)


class ChannelNotFoundError(DataQError):
    status_code = 404
    code = "channel_not_found"


class ChannelTypeInvalidError(DataQError):
    status_code = 422
    code = "channel_type_invalid"


class ChannelInUseError(DataQError):
    """Raised when deleting a channel still linked to at least one suite."""

    status_code = 409
    code = "channel_in_use"


class ChannelFieldMismatchError(DataQError):
    """Raised when a destination field is supplied for the wrong channel type —
    e.g. a ``webhook`` on an ``email`` channel. Rejected outright rather than
    silently ignored: a caller who names the wrong field for the type should get
    a 422 naming the mismatch, not a 201/200 that quietly did nothing with it.
    """

    status_code = 422
    code = "channel_field_mismatch"


class NothingToPromoteError(DataQError):
    """Raised when the suite carries no legacy value for the destination named."""

    status_code = 409
    code = "nothing_to_promote"


class PromoteSecretMissingError(DataQError):
    """The legacy webhook's secret is gone, so a promoted channel would never deliver."""

    status_code = 409
    code = "promote_secret_missing"


class PromoteSecretStoreUnavailableError(DataQError):
    status_code = 503
    code = "secret_store_unavailable"


class ChannelCredentialRedirectError(DataQError):
    """Raised when a channel's ``webhook_url`` is changing while it already has
    a stored auth-header credential that isn't being re-supplied in the same
    request — the #1401 credential-redirect class (closed for `Connection` by
    ``connection_service._reject_uncredentialed_redirect``), which applies here
    too: `webhook_url` (destination) and `auth_header_value` (credential) are
    two independent fields, so silently changing the destination would send a
    stored credential to wherever the URL now points, with no proof the caller
    still knows the value (#1663 review).
    """

    status_code = 422
    code = "channel_credential_redirect"


def _validate_type(type_: str) -> None:
    if type_ not in NOTIFICATION_CHANNEL_TYPES:
        raise ChannelTypeInvalidError(
            "invalid channel type",
            detail={"type": type_, "allowed": list(NOTIFICATION_CHANNEL_TYPES)},
        )


def _validate_destination(
    type_: str,
    *,
    webhook: str | None,
    email_recipients: str | None,
    webhook_url: str | None = None,
    payload_template: dict[str, Any] | None = None,
    auth_header_name: str | None = None,
    auth_header_value: str | None = None,
    existing_auth_header_name: str | None = None,
) -> None:
    """Same validators the per-suite fields already use — one allowlist, one rule
    set — plus a type/field match check: ``None`` means "not supplied" and is
    always fine, but a caller who explicitly names a field the type doesn't use
    (``webhook`` on ``email``, ``email_recipients`` on ``teams``/``slack``) gets
    a 422, not a silently-dropped write.

    ``existing_auth_header_name`` is the channel's CURRENT name (``None`` on a
    create, where there is no prior state) — used only to compute the
    EFFECTIVE post-call name for the pairing check below, not validated on its
    own account.
    """
    field_types: dict[str, tuple[object | None, tuple[str, ...]]] = {
        "webhook": (webhook, ("teams", "slack")),
        "email_recipients": (email_recipients, ("email",)),
        "webhook_url": (webhook_url, ("webhook",)),
        "payload_template": (payload_template, ("webhook",)),
        "auth_header_name": (auth_header_name, ("webhook",)),
        "auth_header_value": (auth_header_value, ("webhook",)),
    }
    for field, (value, allowed_types) in field_types.items():
        if value is not None and type_ not in allowed_types:
            raise ChannelFieldMismatchError(
                f"{field!r} does not apply to a {type_!r} channel", detail={"type": type_}
            )
    if type_ == "teams" and webhook:
        notification_service.assert_allowed_webhook(webhook)
    elif type_ == "slack" and webhook:
        notification_service.assert_allowed_slack_webhook(webhook)
    elif type_ == "email" and email_recipients:
        notification_service.assert_valid_recipients(email_recipients)
    elif type_ == "webhook" and webhook_url:
        notification_service.assert_safe_generic_webhook_url(webhook_url)
    if type_ == "webhook" and payload_template is not None:
        notification_service.assert_valid_payload_template(payload_template)
    if type_ == "webhook" and auth_header_name:
        notification_service.assert_valid_auth_header_name(auth_header_name)
    if type_ == "webhook" and auth_header_value:
        # A value with no name is a secret that can never be sent (resolve_
        # webhook_channels requires BOTH) — an orphaned SecretStore entry
        # `has_auth_header: true` would then misreport as configured (#1663
        # review). Checks the EFFECTIVE name so setting a value while
        # SIMULTANEOUSLY clearing the name (auth_header_name="") is caught
        # too, not just "no name supplied at all".
        effective_name = (
            auth_header_name if auth_header_name is not None else existing_auth_header_name
        )
        if not effective_name:
            raise notification_service.InvalidAuthHeaderError(
                "auth_header_value requires auth_header_name to be set in the same request"
            )


@dataclass(frozen=True)
class WebhookDestination:
    """One resolved generic-webhook send target — everything `WebhookPublisher`
    needs to build and sign a request, already pulled out of the SecretStore.
    """

    url: str
    hmac_secret: str
    payload_template: dict[str, Any] | None
    auth_header_name: str | None
    auth_header_value: str | None


def _mint_channel_secret(
    channel: NotificationChannel,
    secret_store: SecretStore,
    *,
    value: str,
    ref_attr: str,
    ref_prefix: str,
) -> str:
    """Store ``value`` at whichever ref column ``ref_attr`` names — rotating in
    place when the channel already has a ref there (the old value is
    replaced, then explicitly purged), the tri-state rotation contract every
    secret-bearing channel field shares via `apply_secret_webhook`. Shared by
    every channel secret (HMAC key, auth-header value) so a bug in the
    rotate-and-purge sequence is fixed once, not once per field.
    """
    new_ref, cleared = notification_service.apply_secret_webhook(
        value,
        getattr(channel, ref_attr),
        ref_prefix=ref_prefix,
        config_id=channel.id,
        secret_store=secret_store,
    )
    setattr(channel, ref_attr, new_ref)
    if cleared:
        secret_store.delete(cleared)
    return value


def _mint_hmac_secret(channel: NotificationChannel, secret_store: SecretStore) -> str:
    """Generate a fresh HMAC signing key and store it."""
    return _mint_channel_secret(
        channel,
        secret_store,
        value=secrets.token_urlsafe(32),
        ref_attr="hmac_secret_ref",
        ref_prefix="channel-hmac",
    )


def get_channel(session: Session, channel_id: uuid.UUID) -> NotificationChannel:
    channel = session.get(NotificationChannel, channel_id)
    if channel is None:
        raise ChannelNotFoundError("notification channel not found")
    return channel


def list_channels(session: Session) -> list[NotificationChannel]:
    return list(session.scalars(select(NotificationChannel).order_by(NotificationChannel.name)))


def create_channel(
    session: Session,
    *,
    name: str,
    type: str,
    webhook: str | None = None,
    email_recipients: str | None = None,
    webhook_url: str | None = None,
    payload_template: dict[str, Any] | None = None,
    auth_header_name: str | None = None,
    auth_header_value: str | None = None,
    secret_store: SecretStore,
    actor_id: uuid.UUID | None = None,
) -> tuple[NotificationChannel, str | None]:
    """Returns ``(channel, hmac_secret)`` — the second element is the freshly
    minted HMAC signing key in plaintext, populated only when a ``webhook``-type
    channel's URL was set on this call (DataQ generates it; it is never taken
    from the caller and never retrievable again after this response).
    """
    _validate_type(type)
    _validate_destination(
        type,
        webhook=webhook,
        email_recipients=email_recipients,
        webhook_url=webhook_url,
        payload_template=payload_template,
        auth_header_name=auth_header_name,
        auth_header_value=auth_header_value,
    )

    channel = NotificationChannel(name=name, type=type, created_by=actor_id)
    session.add(channel)
    session.flush()  # mint channel.id before it's used in the secret ref below

    if type in ("teams", "slack") and webhook:
        # A create has no prior ref to clear, so the tri-state helper's second
        # return value is always None here — only the minted ref is kept.
        channel.webhook_secret_ref = notification_service.apply_secret_webhook(
            webhook, None, ref_prefix="channel", config_id=channel.id, secret_store=secret_store
        )[0]
    if type == "email" and email_recipients:
        channel.email_recipients = email_recipients
    hmac_secret: str | None = None
    if type == "webhook":
        if webhook_url:
            channel.webhook_url = webhook_url
            hmac_secret = _mint_hmac_secret(channel, secret_store)
        if payload_template is not None:
            channel.payload_template = payload_template
        if auth_header_name:
            channel.auth_header_name = auth_header_name
        if auth_header_value:
            _mint_channel_secret(
                channel,
                secret_store,
                value=auth_header_value,
                ref_attr="auth_header_secret_ref",
                ref_prefix="channel-auth",
            )

    audit_service.record_entity_change(
        session,
        action="notification_channel.create",
        entity_type="notification_channel",
        entity=channel,
        actor=actor_id,
        before=None,
    )
    session.commit()
    session.refresh(channel)
    return channel, hmac_secret


def update_channel(
    session: Session,
    channel_id: uuid.UUID,
    *,
    name: str | None = None,
    webhook: str | None = None,
    email_recipients: str | None = None,
    webhook_url: str | None = None,
    payload_template: dict[str, Any] | None = None,
    clear_payload_template: bool = False,
    auth_header_name: str | None = None,
    auth_header_value: str | None = None,
    regenerate_hmac_secret: bool = False,
    secret_store: SecretStore,
    actor_id: uuid.UUID | None = None,
) -> tuple[NotificationChannel, str | None]:
    """``webhook``/``email_recipients``/``webhook_url``/``auth_header_value``
    are tri-state, same convention as `notification_service.upsert_config`:
    ``None`` = unchanged, ``""`` = clear, a value = set/rotate. Rotating a
    channel referenced by N suites is the point — this is the one place that
    value changes. ``payload_template`` can't use the same "" = clear
    convention (an empty object is a legitimate template value, distinct from
    "no template"), so clearing it is the explicit ``clear_payload_template``
    flag instead. ``auth_header_name`` is plain text, not tri-state — passing
    ``""`` clears it (there's no rotate-in-place concept for a header name).

    Returns ``(channel, hmac_secret)`` — the second element is the newly minted
    plaintext HMAC key, populated when ``regenerate_hmac_secret`` is set, or
    when a ``webhook``-type channel's URL is being set for the first time
    (mints the signing key it never had). ``None`` otherwise — the existing key
    is never re-shown.
    """
    channel = get_channel(session, channel_id)
    _validate_destination(
        channel.type,
        webhook=webhook,
        email_recipients=email_recipients,
        webhook_url=webhook_url,
        payload_template=payload_template,
        auth_header_name=auth_header_name,
        auth_header_value=auth_header_value,
        existing_auth_header_name=channel.auth_header_name,
    )
    if (
        channel.type == "webhook"
        and webhook_url
        and webhook_url != channel.webhook_url
        and channel.auth_header_secret_ref is not None
        and auth_header_value is None
    ):
        # The #1401 credential-redirect class: webhook_url (destination) and
        # auth_header_value (credential) are independent fields, so silently
        # repointing the URL would send a stored credential to wherever it
        # now points with no proof the caller still knows the value.
        raise ChannelCredentialRedirectError(
            "changing webhook_url on a channel with a stored auth header requires "
            "re-supplying auth_header_value in the same request",
            detail={"field": "auth_header_value"},
        )
    audit_before = audit_service.snapshot("notification_channel", channel)

    if name is not None:
        channel.name = name

    cleared_secret: str | None = None
    if channel.type in ("teams", "slack") and webhook is not None:
        channel.webhook_secret_ref, cleared_secret = notification_service.apply_secret_webhook(
            webhook,
            channel.webhook_secret_ref,
            ref_prefix="channel",
            config_id=channel.id,
            secret_store=secret_store,
        )
    if channel.type == "email" and email_recipients is not None:
        channel.email_recipients = email_recipients or None

    hmac_secret: str | None = None
    cleared_auth_header: str | None = None
    if channel.type == "webhook":
        if webhook_url is not None:
            channel.webhook_url = webhook_url or None
        # Two distinct triggers, kept named rather than collapsed into one
        # opaque flag: an explicit rotation request, or the implicit
        # first-ever mint when a URL is set on a channel with no key yet.
        first_time_mint = channel.webhook_url is not None and channel.hmac_secret_ref is None
        if regenerate_hmac_secret or first_time_mint:
            hmac_secret = _mint_hmac_secret(channel, secret_store)
        if payload_template is not None:
            channel.payload_template = payload_template
        elif clear_payload_template:
            channel.payload_template = None
        if auth_header_name is not None:
            if auth_header_name == "":
                # Clearing the name orphans any secret ref it gated (a value
                # with no visible name can never be sent again, and the
                # sweep can't find it by name either) — tear down both
                # halves of the pair together (#1663 review).
                channel.auth_header_name = None
                if channel.auth_header_secret_ref:
                    cleared_auth_header = channel.auth_header_secret_ref
                    channel.auth_header_secret_ref = None
            else:
                channel.auth_header_name = auth_header_name
        if auth_header_value is not None:
            if auth_header_value == "":
                if channel.auth_header_secret_ref:
                    cleared_auth_header = channel.auth_header_secret_ref
                channel.auth_header_secret_ref = None
            else:
                _mint_channel_secret(
                    channel,
                    secret_store,
                    value=auth_header_value,
                    ref_attr="auth_header_secret_ref",
                    ref_prefix="channel-auth",
                )

    audit_service.record_entity_change(
        session,
        action="notification_channel.update",
        entity_type="notification_channel",
        entity=channel,
        actor=actor_id,
        before=audit_before,
    )
    session.commit()
    session.refresh(channel)
    if cleared_secret:
        secret_store.delete(cleared_secret)
    if cleared_auth_header:
        secret_store.delete(cleared_auth_header)
    return channel, hmac_secret


def _linked_suites_detail(session: Session, channel_id: uuid.UUID) -> dict[str, Any] | None:
    rows = session.execute(
        select(Suite.id, Suite.name)
        .join(SuiteNotificationChannel, SuiteNotificationChannel.suite_id == Suite.id)
        .where(SuiteNotificationChannel.channel_id == channel_id)
        .order_by(Suite.name)
    ).all()
    if not rows:
        return None
    return {
        "total": len(rows),
        "suites": [{"id": str(sid), "name": name} for sid, name in rows],
    }


def delete_channel(
    session: Session,
    channel_id: uuid.UUID,
    *,
    secret_store: SecretStore,
    actor_id: uuid.UUID | None = None,
) -> None:
    channel = get_channel(session, channel_id)
    linked = _linked_suites_detail(session, channel_id)
    if linked:
        raise ChannelInUseError(
            f"{linked['total']} suite(s) still reference this channel — unlink them first",
            detail=linked,
        )
    secret_ref = channel.webhook_secret_ref
    hmac_ref = channel.hmac_secret_ref
    auth_header_ref = channel.auth_header_secret_ref
    audit_before = audit_service.snapshot("notification_channel", channel)
    try:
        # SAVEPOINT: a link committed between the check above and this delete trips
        # the ON DELETE RESTRICT FK — caught here and reported as the same clean 409
        # the pre-check gives, not an unhandled IntegrityError (500).
        with session.begin_nested():
            session.delete(channel)
            session.flush()
    except IntegrityError:
        linked = _linked_suites_detail(session, channel_id) or {"total": 0, "suites": []}
        raise ChannelInUseError(
            f"{linked['total']} suite(s) still reference this channel — unlink them first",
            detail=linked,
        ) from None
    audit_service.record_entity_change(
        session,
        action="notification_channel.delete",
        entity_type="notification_channel",
        entity=None,
        actor=actor_id,
        before=audit_before,
    )
    session.commit()
    if secret_ref:
        secret_store.delete(secret_ref)
    if hmac_ref:
        secret_store.delete(hmac_ref)
    if auth_header_ref:
        secret_store.delete(auth_header_ref)


def list_channels_for_suite(session: Session, suite_id: uuid.UUID) -> list[NotificationChannel]:
    return list(
        session.scalars(
            select(NotificationChannel)
            .join(
                SuiteNotificationChannel,
                SuiteNotificationChannel.channel_id == NotificationChannel.id,
            )
            .where(SuiteNotificationChannel.suite_id == suite_id)
            .order_by(NotificationChannel.name)
        )
    )


def _unresolved_reason(exc: SecretNotFoundError | SecretStoreUnavailableError) -> DeliveryReason:
    if isinstance(exc, SecretNotFoundError):
        return DeliveryReason.SECRET_MISSING
    return DeliveryReason.SECRET_STORE_UNAVAILABLE


def resolve_channel_webhook_targets(
    session: Session, suite_id: uuid.UUID, *, channel_type: str, secret_store: SecretStore
) -> list[tuple[uuid.UUID, str | DeliveryReason]]:
    """``(channel_id, url)`` for each of the suite's linked channels of ``channel_type``, or
    ``(channel_id, reason)`` for one whose secret cannot be read (#2639): a delivery that
    cannot happen is reported, not dropped. Not deduped by URL; the publisher groups.
    """
    targets: list[tuple[uuid.UUID, str | DeliveryReason]] = []
    for channel in list_channels_for_suite(session, suite_id):
        if channel.type != channel_type or not channel.webhook_secret_ref:
            continue
        try:
            targets.append((channel.id, secret_store.get(channel.webhook_secret_ref)))
        except (SecretNotFoundError, SecretStoreUnavailableError) as exc:
            log.warning(
                "notification_channel_webhook_unresolved",
                channel_id=str(channel.id),
                channel_type=channel_type,
                error_type=type(exc).__name__,
            )
            targets.append((channel.id, _unresolved_reason(exc)))
    return targets


def resolve_channel_webhooks(
    session: Session, suite_id: uuid.UUID, *, channel_type: str, secret_store: SecretStore
) -> list[str]:
    """Every distinct, resolved webhook URL from the suite's linked channels of
    ``channel_type`` — a channel whose secret cannot be read is skipped (logged),
    same fail-soft posture as the per-suite/workspace resolvers.
    """
    targets = resolve_channel_webhook_targets(
        session, suite_id, channel_type=channel_type, secret_store=secret_store
    )
    return list(dict.fromkeys(t for _, t in targets if not isinstance(t, DeliveryReason)))


def resolve_webhook_channel_targets(
    session: Session, suite_id: uuid.UUID, *, secret_store: SecretStore
) -> list[tuple[uuid.UUID, WebhookDestination | DeliveryReason]]:
    """``(channel_id, destination)`` for each of the suite's configured ``webhook`` channels,
    or ``(channel_id, reason)`` when its HMAC signing key cannot be read (#2639). A channel
    with no URL or no key ref was never configured and is left out. Not deduped by URL.
    The signing key never leaves the process except as an HMAC digest.

    An unresolvable AUTH HEADER secret is a softer failure than a missing HMAC
    key: the header is an extra, optional layer some receivers want beside the
    signature, not the thing securing the request, so the destination still
    delivers — just without that header — rather than being dropped entirely.
    """
    targets: list[tuple[uuid.UUID, WebhookDestination | DeliveryReason]] = []
    for channel in list_channels_for_suite(session, suite_id):
        if channel.type != "webhook" or not channel.webhook_url or not channel.hmac_secret_ref:
            continue
        try:
            hmac_secret = secret_store.get(channel.hmac_secret_ref)
        except (SecretNotFoundError, SecretStoreUnavailableError) as exc:
            log.warning(
                "notification_channel_hmac_unresolved",
                channel_id=str(channel.id),
                error_type=type(exc).__name__,
            )
            targets.append((channel.id, _unresolved_reason(exc)))
            continue
        auth_header_value: str | None = None
        if channel.auth_header_name and channel.auth_header_secret_ref:
            try:
                auth_header_value = secret_store.get(channel.auth_header_secret_ref)
            except SecretNotFoundError:
                log.warning(
                    "notification_channel_auth_header_unresolved", channel_id=str(channel.id)
                )
        targets.append(
            (
                channel.id,
                WebhookDestination(
                    url=channel.webhook_url,
                    hmac_secret=hmac_secret,
                    payload_template=channel.payload_template,
                    auth_header_name=channel.auth_header_name if auth_header_value else None,
                    auth_header_value=auth_header_value,
                ),
            )
        )
    return targets


def resolve_webhook_channels(
    session: Session, suite_id: uuid.UUID, *, secret_store: SecretStore
) -> list[WebhookDestination]:
    """Every distinct :class:`WebhookDestination` for the suite's linked ``webhook``
    channels, deduped by URL (two channels that point at the same destination deliver
    once); a channel whose signing key cannot be read is skipped.
    """
    destinations: list[WebhookDestination] = []
    seen_urls: set[str] = set()
    targets = resolve_webhook_channel_targets(session, suite_id, secret_store=secret_store)
    for _, target in targets:
        if isinstance(target, DeliveryReason) or target.url in seen_urls:
            continue
        seen_urls.add(target.url)
        destinations.append(target)
    return destinations


def resolve_channel_email_targets(
    session: Session, suite_id: uuid.UUID
) -> list[tuple[uuid.UUID, tuple[str, ...]]]:
    """``(channel_id, recipients)`` for each of the suite's linked ``email`` channels that
    lists any recipient.
    """
    return [
        (channel.id, tuple(notification_service.parse_recipients(channel.email_recipients)))
        for channel in list_channels_for_suite(session, suite_id)
        if channel.type == "email" and channel.email_recipients
    ]


def resolve_channel_email_recipients(session: Session, suite_id: uuid.UUID) -> tuple[str, ...]:
    """Every distinct recipient across the suite's linked ``email`` channels."""
    targets = resolve_channel_email_targets(session, suite_id)
    return tuple(dict.fromkeys(addr for _, addrs in targets for addr in addrs))


def link_suite(
    session: Session,
    suite_id: uuid.UUID,
    channel_id: uuid.UUID,
    *,
    actor_id: uuid.UUID | None = None,
) -> None:
    """Idempotent: linking an already-linked channel is a no-op, not a conflict —
    the caller asked for a state, not an event.
    """
    get_channel(session, channel_id)  # 404s cleanly if the channel doesn't exist
    existing = session.get(SuiteNotificationChannel, (suite_id, channel_id))
    if existing is not None:
        return
    link = SuiteNotificationChannel(suite_id=suite_id, channel_id=channel_id)
    try:
        # SAVEPOINT so a concurrent first-linker winning the composite-PK race rolls
        # back just this insert, not the whole transaction — same shape as
        # notification_service.upsert_config's fix for the identical race (#384).
        with session.begin_nested():
            session.add(link)
            session.flush()
    except IntegrityError:
        # Someone else linked this exact pair between our check and our insert —
        # the no-op state the caller asked for either way.
        return
    audit_service.record_entity_change(
        session,
        action="suite_notification_channel.link",
        entity_type="suite_notification_channel",
        entity=link,
        actor=actor_id,
        before=None,
    )
    session.commit()


#: destination → (the legacy `SuiteNotification` column, the channel column it moves to).
_PROMOTABLE: dict[str, tuple[str, str]] = {
    "teams": ("webhook_secret_ref", "webhook_secret_ref"),
    "slack": ("slack_webhook_secret_ref", "webhook_secret_ref"),
    "email": ("email_recipients", "email_recipients"),
}


def workspace_default_set(destination: str) -> bool:
    """Whether the deployment configures a workspace-wide default for ``destination`` —
    what a suite with no inline value of its own is also delivered to. Reads settings
    only, never a secret. Email counts only with the SMTP transport configured, the same
    gate `EmailPublisher` applies before it sends anything.
    """
    settings = get_settings()
    if destination == "email":
        return bool(
            settings.email_to.strip()
            and settings.email_username
            and settings.email_password_secret_name
        )
    return bool(
        {
            "teams": settings.teams_webhook_secret_name,
            "slack": settings.slack_webhook_secret_name,
        }[destination]
    )


def promote_suite_destination(
    session: Session,
    suite_id: uuid.UUID,
    *,
    destination: str,
    name: str,
    secret_store: SecretStore,
    actor_id: uuid.UUID | None = None,
) -> NotificationChannel:
    """Move a suite's legacy inline destination into a new channel linked to that suite
    (#1762), in one transaction. A webhook moves by its SecretStore REF — the URL is never
    read, and the secret is never deleted, because the channel now owns it. The legacy
    column is nulled so the secret has exactly one owner. A ref whose secret is gone is
    refused (#2413): the channel would never deliver.
    """
    legacy_attr, channel_attr = _PROMOTABLE[destination]
    # Suite row first, then its config: the order a suite delete takes them (the row,
    # then the cascade), so the two cannot deadlock, and the link below cannot lose its
    # suite between the check and the insert.
    suite_exists = session.scalar(
        select(Suite.id).where(Suite.id == suite_id).with_for_update(read=True, key_share=True)
    )
    if suite_exists is None:
        raise SuiteNotFoundError("suite not found", detail={"suite_id": str(suite_id)})
    config = notification_service.get_config(session, suite_id, for_update=True)
    value = getattr(config, legacy_attr) if config is not None else None
    if config is None or not value:
        raise NothingToPromoteError(
            f"this suite has no legacy {destination} destination to promote",
            detail={"destination": destination},
        )
    if destination == "email":
        # A list stored before recipients were validated would fail every send of every
        # suite the channel is later linked to, not just this one.
        notification_service.assert_valid_recipients(value)
    else:
        try:
            present = secret_store.exists(value)
        except SecretStoreUnavailableError as exc:
            raise PromoteSecretStoreUnavailableError(
                "the secret store could not be reached to check this webhook; try again",
                detail={"destination": destination},
            ) from exc
        if not present:
            raise PromoteSecretMissingError(
                f"this suite's {destination} webhook secret is missing from the secret "
                "store, so a channel made from it would never deliver; set a new webhook "
                "URL on the suite or create a channel with one",
                detail={"destination": destination},
            )

    channel = NotificationChannel(name=name, type=destination, created_by=actor_id)
    setattr(channel, channel_attr, value)
    session.add(channel)
    session.flush()
    audit_service.record_entity_change(
        session,
        action="notification_channel.create",
        entity_type="notification_channel",
        entity=channel,
        actor=actor_id,
        before=None,
        annotations={"promoted_from_suite_id": str(suite_id)},
    )

    link = SuiteNotificationChannel(suite_id=suite_id, channel_id=channel.id)
    session.add(link)
    session.flush()
    audit_service.record_entity_change(
        session,
        action="suite_notification_channel.link",
        entity_type="suite_notification_channel",
        entity=link,
        actor=actor_id,
        before=None,
    )

    audit_before = audit_service.snapshot("suite_notification", config)
    setattr(config, legacy_attr, None)
    audit_service.record_entity_change(
        session,
        action="suite_notification.update",
        entity_type="suite_notification",
        entity=config,
        actor=actor_id,
        before=audit_before,
    )
    session.commit()
    session.refresh(channel)
    log.info(
        "suite_destination_promoted",
        suite_id=str(suite_id),
        channel_id=str(channel.id),
        destination=destination,
    )
    return channel


def unlink_suite(
    session: Session,
    suite_id: uuid.UUID,
    channel_id: uuid.UUID,
    *,
    actor_id: uuid.UUID | None = None,
) -> bool:
    link = session.get(SuiteNotificationChannel, (suite_id, channel_id))
    if link is None:
        return False
    audit_before = audit_service.snapshot("suite_notification_channel", link)
    session.delete(link)
    audit_service.record_entity_change(
        session,
        action="suite_notification_channel.unlink",
        entity_type="suite_notification_channel",
        entity=None,
        actor=actor_id,
        before=audit_before,
    )
    session.commit()
    return True
