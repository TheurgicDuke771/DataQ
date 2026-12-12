"""Owner routing (ADR 0056 §4 to §7): when an incident opens, tell the owners of its asset and of
the assets downstream of it, in their in-app feed.

Each recipient is told only what they may see. A recipient with `view` on the failing suite
gets the suite, the check and a link to the incident. Anyone else gets the upstream asset (which
is workspace-visible), the dimension, the tier and the time, with a link to the asset page. The
row still stores the suite and the incident for cascade and dedup; the feed read withholds both
from a reader who cannot view the suite.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Literal

from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from backend.app.alerting.routing import ALWAYS, DEFAULT_POLICY, FAIL_ONLY
from backend.app.core.logging import get_logger
from backend.app.db.models import Asset, Check, Incident, Notification, Suite, User
from backend.app.lineage.edges import downstream_assets
from backend.app.services import asset_owners, asset_view_service, notification_service
from backend.app.services.suite_authz import levels_for_users

log = get_logger(__name__)

#: How far downstream an incident reaches its owners (ADR 0056 §4).
DOWNSTREAM_DEPTH = 3
#: Per incident: the downstream assets whose owners are told, and the people told (§5).
MAX_DOWNSTREAM_ASSETS = 25
MAX_RECIPIENTS = 20
#: A downstream owner hears about one upstream asset at most once in this window (§5).
FOLD_WINDOW = timedelta(hours=6)

OWNER: Final = "incident_owner"
DOWNSTREAM: Final = "incident_downstream"
ASSIGNED = "incident_assigned"

_TITLE_MAX = 256
_QUALIFIERS_SHOWN = 2

Kind = Literal["incident_owner", "incident_downstream"]


@dataclass(frozen=True)
class _Recipient:
    user_id: uuid.UUID
    kind: Kind
    #: The recipient's own asset the incident reaches: the failing asset for an owner, the
    #: first downstream asset of theirs in walk order for a downstream owner.
    their_asset: Asset


def route_opened_incidents(session: Session, incident_ids: Sequence[uuid.UUID]) -> None:
    """Notify the owners of each newly opened incident. **Never raises**: a failure on one
    incident is logged and rolled back, and the others still route."""
    for incident_id in incident_ids:
        try:
            _route(session, incident_id)
            session.commit()
        except Exception:
            session.rollback()
            log.exception("owner_routing_failed", incident_id=str(incident_id))


def _tier(incident: Incident) -> str:
    failing = (incident.evidence or {}).get("failing_result")
    status = failing.get("status") if isinstance(failing, dict) else None
    return status if status in ("warn", "fail", "critical") else "fail"


def _policy_alerts(session: Session, suite_id: uuid.UUID, tier: str) -> bool:
    """Whether the suite's alerting policy would have alerted on a result of ``tier``: its
    `suite_notifications` row, or the default (warn and worse) when it has none."""
    config = notification_service.get_config(session, suite_id)
    if config is not None and not config.enabled:
        return False
    policy = config.alert_on if config is not None else DEFAULT_POLICY
    if policy == FAIL_ONLY:
        return tier in ("fail", "critical")
    return policy == ALWAYS or tier in ("warn", "fail", "critical")


def _route(session: Session, incident_id: uuid.UUID) -> None:
    incident = session.get(Incident, incident_id, with_for_update=True)
    if incident is None or incident.status == "resolved":
        return
    if incident.owner_notifications_capped is not None:
        return  # already routed (a redelivered task)
    suite = session.get(Suite, incident.suite_id)
    asset = session.get(Asset, incident.asset_id)
    check = session.get(Check, incident.check_id)
    if suite is None or asset is None:
        return
    tier = _tier(incident)
    snoozed = (
        check is not None
        and check.alert_snoozed_until is not None
        and check.alert_snoozed_until > datetime.now(UTC)
    )
    if snoozed or not _policy_alerts(session, suite.id, tier):
        return

    downstream = downstream_assets(session, asset.id, max_depth=DOWNSTREAM_DEPTH)
    owners = asset_owners.effective_owners(session, [asset, *downstream])
    recipients: dict[uuid.UUID, _Recipient] = {}
    for user in owners[asset.id].owners:
        recipients.setdefault(user.id, _Recipient(user.id, OWNER, asset))
    notified_assets = downstream[:MAX_DOWNSTREAM_ASSETS]
    for down in notified_assets:
        for user in owners[down.id].owners:
            recipients.setdefault(user.id, _Recipient(user.id, DOWNSTREAM, down))
    # Everyone the caps leave out, the owners of the unwalked assets included, so the count is
    # of people rather than of assets.
    left_out = {
        user.id
        for down in downstream[MAX_DOWNSTREAM_ASSETS:]
        for user in owners[down.id].owners
        if user.id not in recipients
    }
    chosen = list(recipients.values())[:MAX_RECIPIENTS]
    left_out.update(r.user_id for r in list(recipients.values())[MAX_RECIPIENTS:])
    incident.owner_notifications_sent = len(chosen)
    incident.owner_notifications_capped = len(left_out)

    if chosen:
        levels = levels_for_users(session, [(suite, r.user_id) for r in chosen])
        caveat = _lineage_caveat(session) if downstream else ""
        now = datetime.now(UTC)
        for recipient in chosen:
            can_view = levels.get((suite.id, recipient.user_id)) is not None
            _write(
                session,
                recipient,
                incident=incident,
                suite=suite,
                asset=asset,
                check=check,
                tier=tier,
                can_view=can_view,
                downstream_count=len(downstream),
                caveat=caveat,
                now=now,
            )
    log.info(
        "owner_routing_done",
        incident_id=str(incident.id),
        sent=incident.owner_notifications_sent,
        capped=incident.owner_notifications_capped,
    )


def _lineage_caveat(session: Session) -> str:
    qualifiers = asset_view_service.lineage_qualifiers(
        asset_view_service.failing_lineage_sources(session),
        asset_view_service.warehouse_lineage_status(session),
    )
    if not qualifiers:
        return ""
    shown = "; ".join(qualifiers[:_QUALIFIERS_SHOWN])
    more = len(qualifiers) - _QUALIFIERS_SHOWN
    return (
        " The lineage behind this may be incomplete, so other assets may be affected too: "
        f"{shown}" + (f" (and {more} more)" if more > 0 else "") + "."
    )


def _write(
    session: Session,
    recipient: _Recipient,
    *,
    incident: Incident,
    suite: Suite,
    asset: Asset,
    check: Check | None,
    tier: str,
    can_view: bool,
    downstream_count: int,
    caveat: str,
    now: datetime,
) -> None:
    dimension = (check.dimension if check is not None else None) or "data-quality"
    what = (
        f"{check.name} in {suite.name}"
        if can_view and check is not None
        else f"A {dimension} check"
    )
    when = now.strftime("%Y-%m-%d %H:%M UTC")
    if recipient.kind == OWNER:
        title = f"Incident on your asset {asset.name} ({tier})"
        reach = (
            f" {downstream_count} asset{'s' if downstream_count != 1 else ''} downstream may be "
            "affected."
            if downstream_count
            else ""
        )
        body = f"{what} breached ({tier}) on {asset.name} at {when}.{reach}{caveat}"
    else:
        title = f"Upstream of {recipient.their_asset.name}: incident on {asset.name} ({tier})"
        body = (
            f"{what} breached ({tier}) on {asset.name}, upstream of your asset "
            f"{recipient.their_asset.name}, at {when}.{caveat}"
        )
    deep_link = f"/assets/{asset.id}?incident={incident.id}" if can_view else f"/assets/{asset.id}"
    values = {
        "user_id": recipient.user_id,
        "suite_id": suite.id,
        "incident_id": incident.id,
        "kind": recipient.kind,
        "asset_id": asset.id,
        "occurrences": 1,
        "last_occurred_at": now,
        "severity": tier,
        "title": title[:_TITLE_MAX],
        "body": body,
        "deep_link": deep_link,
    }
    if recipient.kind == DOWNSTREAM and _fold(session, values, now=now):
        return
    session.execute(pg_insert(Notification).values(values))


def _fold(session: Session, values: Mapping[str, Any], *, now: datetime) -> bool:
    """Fold into the recipient's entry for this upstream asset from the last six hours, if
    there is one: count it, move it to the newest incident, and make it unread again. The
    advisory lock serialises two workers folding for the same (user, asset), so neither
    inserts a second entry beside the other's."""
    key = f"owner-fold:{values['user_id']}:{values['asset_id']}"
    session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"), {"k": key})
    existing = session.scalars(
        select(Notification)
        .where(
            Notification.user_id == values["user_id"],
            Notification.kind == DOWNSTREAM,
            Notification.asset_id == values["asset_id"],
            Notification.last_occurred_at >= now - FOLD_WINDOW,
        )
        .order_by(Notification.last_occurred_at.desc())
        .limit(1)
        .with_for_update()
    ).first()
    if existing is None:
        return False
    existing.occurrences += 1
    existing.last_occurred_at = now
    existing.read_at = None
    for field in ("incident_id", "suite_id", "severity", "title", "body", "deep_link"):
        setattr(existing, field, values[field])
    return True


def notify_assigned(
    session: Session, incident: Incident, *, assignee: User, assigned_by: uuid.UUID
) -> None:
    """Tell someone they were assigned an incident; a self-assignment tells nobody. The
    assignee holds `edit` on the suite, so the entry names it. Written in the caller's
    transaction, so it lands exactly when the assignment does."""
    if assignee.id == assigned_by:
        return
    suite = session.get(Suite, incident.suite_id)
    asset = session.get(Asset, incident.asset_id)
    check = session.get(Check, incident.check_id)
    if suite is None or asset is None:
        return
    assigner = session.get(User, assigned_by)
    who = (assigner.display_name or assigner.email) if assigner is not None else "Someone"
    what = check.name if check is not None else "a check"
    session.execute(
        pg_insert(Notification).values(
            user_id=assignee.id,
            suite_id=suite.id,
            incident_id=incident.id,
            kind=ASSIGNED,
            asset_id=asset.id,
            occurrences=1,
            last_occurred_at=func.now(),
            severity=_tier(incident),
            title=f"Assigned to you: incident on {asset.name}"[:_TITLE_MAX],
            body=f"{who} assigned you the incident on {asset.name} ({what} in {suite.name}).",
            deep_link=f"/assets/{asset.id}?incident={incident.id}",
        )
    )
