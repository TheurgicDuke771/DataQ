"""Per-suite alert notification config — nested under a suite."""

from __future__ import annotations

import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, status
from sqlalchemy.orm import Session

from backend.app.api.v1._base import ApiModel, ApiRequestModel
from backend.app.api.v1.notification_channels import ChannelDeliveryRead
from backend.app.core.auth import get_current_user
from backend.app.core.secrets import SecretStore, get_secret_store
from backend.app.db.models import SuiteNotification, User
from backend.app.db.session import get_db
from backend.app.services import delivery_service
from backend.app.services import notification_service as svc
from backend.app.services.suite_authz import require_permission

router = APIRouter(tags=["notifications"])


class SuiteOwnDeliveryRead(ApiModel):
    """The last alert delivery to one of the suite's own destinations: its Teams, Slack or
    email destination outside any linked channel. `source`: `suite` = the suite's own legacy
    value, `workspace` = the workspace default it falls back to. Linked channels carry their
    own state on the suite's channel list."""

    channel_type: svc.OwnChannelType
    source: svc.OwnDestinationSource
    delivery: ChannelDeliveryRead


class SuiteNotificationRead(ApiModel):
    """A suite's effective notification config. ``configured`` distinguishes a
    saved row from the defaults a suite falls back to. The Teams/Slack webhook URLs
    are secrets and never returned — only whether each is set (``has_*_webhook``).
    ``email_recipients`` is not a secret (addresses), so it's returned for prefill.
    ``deliveries`` lists every own destination the suite has now, ``never_attempted``
    included; an empty list means it has none (it alerts only through linked channels).
    """

    configured: bool
    enabled: bool
    alert_on: str
    has_webhook: bool
    has_slack_webhook: bool
    email_recipients: str | None
    deliveries: list[SuiteOwnDeliveryRead]


class SuiteNotificationUpdate(ApiRequestModel):
    """`enabled`/`alert_on` plus channel links are the whole config (#1926). The
    three inline destinations below are accepted only as "" (clear a legacy
    value); any other value is refused for every caller."""

    enabled: bool = True
    # Default 'warn' matches the no-config fallback, so an omitted threshold
    # doesn't silently tighten delivery (a saved config keeps the prior behaviour).
    alert_on: Literal["fail", "warn", "always"] = "warn"
    # Each override is tri-state: omit/null = leave the stored value unchanged; "" = clear (fall
    # back to the workspace config); a value = set it.
    webhook: str | None = None  # per-suite Teams webhook (write-only secret)
    slack_webhook: str | None = None  # per-suite Slack webhook (write-only secret, #633)
    email_recipients: str | None = None  # per-suite email recipients, comma-separated (#633)


def _deliveries(
    db: Session, suite_id: uuid.UUID, config: SuiteNotification | None
) -> list[SuiteOwnDeliveryRead]:
    states = delivery_service.suite_destination_states(db, suite_id)
    return [
        SuiteOwnDeliveryRead(
            channel_type=channel_type,
            source=source,
            delivery=ChannelDeliveryRead.for_suite(states.get((channel_type, None))),
        )
        for channel_type, source in svc.suite_own_destinations(config)
    ]


def _read(
    db: Session, suite_id: uuid.UUID, config: SuiteNotification | None
) -> SuiteNotificationRead:
    deliveries = _deliveries(db, suite_id, config)
    if config is None:
        return SuiteNotificationRead(
            configured=False,
            enabled=True,
            alert_on=svc.DEFAULT_ALERT_ON,
            has_webhook=False,
            has_slack_webhook=False,
            email_recipients=None,
            deliveries=deliveries,
        )
    return SuiteNotificationRead(
        configured=True,
        enabled=config.enabled,
        alert_on=config.alert_on,
        has_webhook=config.webhook_secret_ref is not None,
        has_slack_webhook=config.slack_webhook_secret_ref is not None,
        email_recipients=config.email_recipients,
        deliveries=deliveries,
    )


@router.get(
    "/suites/{suite_id}/notifications",
    response_model=SuiteNotificationRead,
    summary="Get a suite's notification config",
)
def get_notifications(
    suite_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> SuiteNotificationRead:
    require_permission(db, suite_id, current_user.id, minimum="view")
    return _read(db, suite_id, svc.get_config(db, suite_id))


@router.put(
    "/suites/{suite_id}/notifications",
    response_model=SuiteNotificationRead,
    summary="Create or update a suite's notification config",
)
def put_notifications(
    suite_id: uuid.UUID,
    payload: SuiteNotificationUpdate,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
    secret_store: Annotated[SecretStore, Depends(get_secret_store)],
) -> SuiteNotificationRead:
    require_permission(db, suite_id, current_user.id, minimum="edit")
    # A suite never takes its own destination (#1926) — only a clear ("") gets through,
    # which is how an editor retires a legacy value in favour of a linked channel.
    inline = [
        name
        for name, value in (
            ("webhook", payload.webhook),
            ("slack_webhook", payload.slack_webhook),
            ("email_recipients", payload.email_recipients),
        )
        if value
    ]
    if inline:
        raise svc.InlineDestinationNotAllowedError(
            "a suite does not take its own webhook or recipient list — link one of the "
            "channels an Admin configured under Settings; an existing value can only be "
            "cleared, or promoted to a channel by an Admin",
            detail={"fields": inline},
        )
    config = svc.upsert_config(
        db,
        suite_id=suite_id,
        enabled=payload.enabled,
        alert_on=payload.alert_on,
        webhook=payload.webhook,
        slack_webhook=payload.slack_webhook,
        email_recipients=payload.email_recipients,
        secret_store=secret_store,
        actor_id=current_user.id,
    )
    return _read(db, suite_id, config)


@router.delete(
    "/suites/{suite_id}/notifications",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete a suite's notification config (revert to defaults)",
)
def delete_notifications(
    suite_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
    secret_store: Annotated[SecretStore, Depends(get_secret_store)],
) -> None:
    require_permission(db, suite_id, current_user.id, minimum="edit")
    svc.delete_config(db, suite_id, secret_store=secret_store, actor_id=current_user.id)
