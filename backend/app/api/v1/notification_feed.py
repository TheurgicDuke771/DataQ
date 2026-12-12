"""The caller's own in-app notification feed (#1687): list, unread count, read-acks.

Every route is scoped to the signed-in user's rows and nothing else — there is no
cross-user read, no admin override, and another user's entry is a 404, never a 403.
Workspace Viewers may read and acknowledge their own feed: an ack is per-user state,
not a suite mutation (ADR 0033 clamps only suite edits).
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy.orm import Session

from backend.app.api.v1._base import TOTAL_COUNT_HEADER, ApiModel, total_count_responses
from backend.app.core.auth import get_current_user
from backend.app.db.models import Notification, User
from backend.app.db.session import get_db
from backend.app.services import notification_feed_service as svc

router = APIRouter(tags=["notification-feed"])


class NotificationRead(ApiModel):
    """One entry of the caller's feed: a run's outcome, a schedule that stopped (no
    `run_id`), or an incident routed to its owners. `deep_link` is the run page while the run
    still exists and null once it is gone (the entry outlives the run), the suite page for a
    stopped schedule, or the incident or asset page for an owner entry; `incident_link` is the
    incident's own view while the incident exists.
    """

    id: uuid.UUID
    # run | incident_owner (an incident on your asset) | incident_downstream (an incident
    # upstream of your asset) | incident_assigned (an incident assigned to you).
    kind: str = "run"
    # null on an owner entry whose suite you cannot view: the entry then names only the
    # upstream asset, and `incident_id` is null too.
    suite_id: uuid.UUID | None
    run_id: uuid.UUID | None
    incident_id: uuid.UUID | None
    # The asset an owner entry is about (the upstream asset for `incident_downstream`).
    asset_id: uuid.UUID | None = None
    # Incidents folded into a downstream entry in its six-hour window; 1 otherwise.
    occurrences: int = 1
    last_occurred_at: datetime | None = None
    # pass | warn | fail | critical | error — the run's worst tier, `error` = failed to execute.
    severity: str
    title: str
    body: str
    deep_link: str | None
    incident_link: str | None
    created_at: datetime
    read_at: datetime | None


class UnreadCountRead(ApiModel):
    unread: int


class ReadAllResult(ApiModel):
    # How many entries this call flipped from unread to read (0 when nothing was unread).
    marked: int


def _to_read(
    row: Notification, asset_id: uuid.UUID | None, *, hidden: svc.WithheldEntry | None = None
) -> NotificationRead:
    withheld = hidden is not None
    return NotificationRead(
        id=row.id,
        kind=row.kind,
        suite_id=None if withheld else row.suite_id,
        run_id=row.run_id,
        incident_id=None if withheld else row.incident_id,
        asset_id=row.asset_id,
        occurrences=row.occurrences,
        last_occurred_at=row.last_occurred_at,
        severity=row.severity,
        title=hidden.title if hidden is not None else row.title,
        body=hidden.body if hidden is not None else row.body,
        deep_link=(
            hidden.deep_link
            if hidden is not None
            else (
                None
                if row.run_id is None and row.deep_link.startswith(svc.RUN_LINK_PREFIX)
                else row.deep_link
            )
        ),
        incident_link=(
            f"/assets/{asset_id}?incident={row.incident_id}"
            if row.incident_id is not None and asset_id is not None and not withheld
            else None
        ),
        created_at=row.created_at,
        read_at=row.read_at,
    )


@router.get(
    "/notifications",
    response_model=list[NotificationRead],
    summary="List my notifications (newest first)",
    responses=total_count_responses(
        "Total entries in the caller's own feed matching `unread_only` — the population this "
        "page's limit/offset slice into; a page shorter than `limit` does not by itself "
        "prove there are no more."
    ),
)
def list_notifications(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
    response: Response,
    unread_only: bool = Query(default=False, description="Only entries not yet marked read"),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> list[NotificationRead]:
    response.headers[TOTAL_COUNT_HEADER] = str(
        svc.count_feed(db, user_id=current_user.id, unread_only=unread_only)
    )
    rows = svc.list_feed(
        db, user_id=current_user.id, unread_only=unread_only, limit=limit, offset=offset
    )
    hidden = svc.withheld_entries(db, user_id=current_user.id, rows=[row for row, _ in rows])
    return [_to_read(row, asset_id, hidden=hidden.get(row.id)) for row, asset_id in rows]


@router.get(
    "/notifications/unread_count",
    response_model=UnreadCountRead,
    summary="How many of my notifications are unread",
)
def get_unread_count(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> UnreadCountRead:
    return UnreadCountRead(unread=svc.unread_count(db, user_id=current_user.id))


@router.post(
    "/notifications/read_all",
    response_model=ReadAllResult,
    summary="Mark all my notifications read",
)
def read_all_notifications(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> ReadAllResult:
    return ReadAllResult(marked=svc.mark_all_read(db, user_id=current_user.id))


@router.post(
    "/notifications/{notification_id}/read",
    response_model=NotificationRead,
    summary="Mark one of my notifications read",
)
def read_notification(
    notification_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> NotificationRead:
    row, asset_id = svc.mark_read(db, user_id=current_user.id, notification_id=notification_id)
    hidden = svc.withheld_entries(db, user_id=current_user.id, rows=[row])
    return _to_read(row, asset_id, hidden=hidden.get(row.id))
