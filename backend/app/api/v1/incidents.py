"""Incident read + lifecycle API (ADR 0034 decision 4, gap G-d phase 3, #761)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query, Response
from pydantic import Field
from sqlalchemy.orm import Session

from backend.app.api.v1._base import (
    INCIDENTS_LIST,
    TOTAL_COUNT_HEADER,
    ApiModel,
    ApiRequestModel,
    cursor_page_responses,
    finish_page,
    read_cursor,
)
from backend.app.core.auth import get_current_user
from backend.app.core.errors import DataQError
from backend.app.core.roles import is_workspace_admin
from backend.app.db.models import INCIDENT_STATUSES, Incident, User
from backend.app.db.session import get_db
from backend.app.services import incident_service, llm_rca

router = APIRouter(tags=["incidents"])

_NOTE_MAX_LEN = 2000


# ── response models ───────────────────────────────────────────────────────────


class IncidentAssigneeRead(ApiModel):
    """Who an incident is assigned to."""

    id: uuid.UUID
    email: str
    display_name: str | None


class IncidentRead(ApiModel):
    """List-row / summary view of an incident. ``check_name`` / ``asset_*`` are
    lifted from the snapshotted evidence card (fallbacks when absent) so the list
    renders without a join; ``latest_status`` is the breaching tier of the most
    recent occurrence.
    """

    id: uuid.UUID
    asset_id: uuid.UUID
    check_id: uuid.UUID
    suite_id: uuid.UUID
    status: str
    resolved_by: str | None
    occurrence_count: int
    created_at: datetime
    last_seen_at: datetime
    acknowledged_at: datetime | None
    resolved_at: datetime | None
    # fixed | expected_change | false_positive, as stated by whoever resolved it. NULL on an
    # unresolved incident, an auto-resolved one, and a manual resolve that did not say.
    resolution: str | None = None
    check_name: str | None
    asset_namespace: str | None
    asset_name: str | None
    latest_status: str | None
    # null means nobody is assigned. An assignee who has since lost `edit` on the suite stays
    # here with `assignee_has_access` false; show such an incident as unowned.
    assignee: IncidentAssigneeRead | None = None
    # null exactly when `assignee` is null.
    assignee_has_access: bool | None = None
    assigned_at: datetime | None = None


class IncidentDetailRead(IncidentRead):
    """Incident detail — the summary plus the full evidence card + transition
    actors/notes + the reopen link.
    """

    acknowledged_by: uuid.UUID | None
    resolved_by_user_id: uuid.UUID | None
    assigned_by: uuid.UUID | None = None
    # Owner routing when the incident opened: how many people it notified, and how many the caps
    # left out (at most 25 downstream assets and 20 people). Both null = it was not routed: the
    # alert policy or a snooze withheld it, it was already resolved, routing failed, or it opened
    # before routing existed. Sent 0 = nobody owns the asset or anything downstream of it.
    owner_notifications_sent: int | None = None
    owner_notifications_capped: int | None = None
    prior_incident_id: uuid.UUID | None
    acknowledge_note: str | None
    resolution_note: str | None
    evidence: dict[str, Any] | None


class IncidentActionRequest(ApiRequestModel):
    """Optional note on an ack / resolve. NUL bytes are rejected by ``ApiModel``;
    the length cap keeps a hostile note off the unbounded Text column.
    """

    note: str | None = Field(default=None, max_length=_NOTE_MAX_LEN)


class IncidentAssigneeRequest(ApiRequestModel):
    """The user to assign, or null to clear the assignment. Required, so an empty body is a 422
    rather than a silent unassign."""

    user_id: uuid.UUID | None


class IncidentResolveRequest(IncidentActionRequest):
    # What the incident turned out to be. Optional; left out, it is recorded as unstated.
    # `false_positive` feeds the false-positive rate shown beside coverage.
    resolution: Literal["fixed", "expected_change", "false_positive"] | None = None


# ── serialization ─────────────────────────────────────────────────────────────


def _evidence_get(evidence: dict[str, Any] | None, *path: str) -> Any:
    """Safely walk a snapshotted-evidence path (any missing layer → ``None``)."""
    node: Any = evidence
    for key in path:
        if not isinstance(node, dict):
            return None
        node = node.get(key)
    return node


def _summary_fields(
    incident: Incident, assignee: incident_service.AssigneeView | None
) -> dict[str, Any]:
    ev = incident.evidence
    return {
        "id": incident.id,
        "asset_id": incident.asset_id,
        "check_id": incident.check_id,
        "suite_id": incident.suite_id,
        "status": incident.status,
        "resolved_by": incident.resolved_by,
        "occurrence_count": incident.occurrence_count,
        "created_at": incident.created_at,
        "last_seen_at": incident.last_seen_at,
        "acknowledged_at": incident.acknowledged_at,
        "resolved_at": incident.resolved_at,
        "resolution": incident.resolution,
        "check_name": _evidence_get(ev, "check", "name"),
        "asset_namespace": _evidence_get(ev, "asset", "namespace"),
        "asset_name": _evidence_get(ev, "asset", "name"),
        "latest_status": _evidence_get(ev, "failing_result", "status"),
        "assignee": (
            IncidentAssigneeRead(
                id=assignee.user.id,
                email=assignee.user.email,
                display_name=assignee.user.display_name,
            )
            if assignee is not None
            else None
        ),
        "assignee_has_access": assignee.has_access if assignee is not None else None,
        "assigned_at": incident.assigned_at if assignee is not None else None,
    }


def _to_detail(
    db: Session, incident: Incident, evidence: dict[str, Any] | None
) -> IncidentDetailRead:
    assignee = incident_service.assignee_views(db, [incident]).get(incident.id)
    return IncidentDetailRead(
        **_summary_fields(incident, assignee),
        acknowledged_by=incident.acknowledged_by,
        resolved_by_user_id=incident.resolved_by_user_id,
        assigned_by=incident.assigned_by if assignee is not None else None,
        owner_notifications_sent=incident.owner_notifications_sent,
        owner_notifications_capped=incident.owner_notifications_capped,
        prior_incident_id=incident.prior_incident_id,
        acknowledge_note=incident.acknowledge_note,
        resolution_note=incident.resolution_note,
        evidence=evidence,
    )


# ── endpoints ─────────────────────────────────────────────────────────────────


@router.get(
    "/incidents",
    response_model=list[IncidentRead],
    summary="List visible incidents",
    responses=cursor_page_responses(
        "Total incidents visible to the caller matching the `asset_id`/`suite_id`/"
        "`state` filters (#1108) — the same accessible-suite-scoped population "
        "this page's limit/offset slice into. #772 added `offset` but shipped only "
        "that half of the /assets paging shape; a page shorter than `limit` "
        "doesn't by itself prove there's no more — compare against this header.",
        "An incident's position is its `last_seen_at`, which moves each time it breaches again, "
        "so an incident bumped past the cursor while a client pages can be missed; none is "
        "returned twice (paging by `offset` can repeat rows as well as miss them).",
    ),
)
def list_incidents(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
    response: Response,
    asset_id: uuid.UUID | None = None,
    suite_id: uuid.UUID | None = None,
    state: str | None = Query(default=None, description="Filter by lifecycle status"),
    limit: int = Query(default=100, ge=1, le=500),
    # Pagination offset — the #772 /assets shape; limit alone truncated silently.
    offset: int = Query(default=0, ge=0),
    cursor: str | None = Query(
        default=None,
        description=(
            "Start the page after the incident this cursor names (the `X-Next-Cursor` header of "
            "the previous page). Costs the same at any depth. Opaque; send it instead of "
            "`offset`, never with it (422). Incidents sort by `last_seen_at`, which moves: an "
            "incident bumped past the cursor while you page can be missed, none repeats."
        ),
    ),
    assignee: str | None = Query(
        default=None,
        description=(
            "`me` (incidents assigned to you), `none` (nobody assigned) or a user id. A user's "
            "incidents include any whose assignee has since lost `edit`; "
            "`assignee_has_access` marks them."
        ),
    ),
) -> list[IncidentRead]:
    if state is not None and state not in INCIDENT_STATUSES:
        # A bogus state is a 422, not a silent empty list (the #570 clean-input rule).
        raise DataQError(
            code="incident_state_invalid",
            message="invalid incident state filter",
            status_code=422,
            detail={"state": state, "allowed": list(INCIDENT_STATUSES)},
        )
    assignee_filter = _assignee_filter(assignee, current_user)
    include_all = is_workspace_admin(current_user)
    after = read_cursor(INCIDENTS_LIST, cursor, offset)
    if cursor is None:  # a cursor page leaves the total to the first page (see `/runs`)
        response.headers[TOTAL_COUNT_HEADER] = str(
            incident_service.count_incidents(
                db,
                user_id=current_user.id,
                include_all=include_all,
                asset_id=asset_id,
                suite_id=suite_id,
                state=state,
                assignee=assignee_filter,
            )
        )
    incidents = finish_page(
        response,
        incident_service.list_incidents(
            db,
            user_id=current_user.id,
            include_all=include_all,
            asset_id=asset_id,
            suite_id=suite_id,
            state=state,
            assignee=assignee_filter,
            limit=limit + 1,
            offset=offset,
            after=after,
        ),
        limit=limit,
        page_list=INCIDENTS_LIST,
    )
    views = incident_service.assignee_views(db, incidents)
    return [IncidentRead(**_summary_fields(i, views.get(i.id))) for i in incidents]


def _assignee_filter(value: str | None, current_user: User) -> incident_service.AssigneeFilter:
    if value is None:
        return None
    if value == "me":
        return current_user.id
    if value == "none":
        return "none"
    try:
        return uuid.UUID(value)
    except ValueError:
        raise DataQError(
            code="incident_assignee_filter_invalid",
            message="assignee must be 'me', 'none' or a user id",
            status_code=422,
            detail={"assignee": value[:64]},
        ) from None


@router.get(
    "/incidents/{incident_id}", response_model=IncidentDetailRead, summary="Get an incident"
)
def get_incident(
    incident_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> IncidentDetailRead:
    incident = incident_service.load_visible_incident(
        db, incident_id, user_id=current_user.id, for_action=False
    )
    evidence = incident_service.evidence_for_caller(db, incident, user_id=current_user.id)
    return _to_detail(db, incident, evidence)


class IncidentNarrativeRead(ApiModel):
    """The latest root-cause narrative for an incident (#1633), as the UI reads it.

    `narrative` is null both when none was ever generated (the common case — RCA
    is on demand) and when one exists but is withheld from this caller; the two
    are told apart by `withheld_reason`, so a client never renders "no narrative"
    over one it simply may not read. `content_cleared` is true when one was generated
    but its text has since been cleared by the retention sweep (#2824).
    """

    narrative: dict[str, Any] | None
    invocation_id: uuid.UUID | None
    generated_at: datetime | None
    withheld_reason: str | None
    content_cleared: bool = False


@router.get(
    "/incidents/{incident_id}/narrative",
    response_model=IncidentNarrativeRead,
    summary="Latest root-cause narrative for an incident (view)",
)
def get_incident_narrative(
    incident_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> IncidentNarrativeRead:
    incident = incident_service.load_visible_incident(
        db, incident_id, user_id=current_user.id, for_action=False
    )
    invocation, withheld = llm_rca.narrative_for_caller(
        db, incident, user_id=current_user.id, is_admin=is_workspace_admin(current_user)
    )
    if invocation is None:
        return IncidentNarrativeRead(
            narrative=None, invocation_id=None, generated_at=None, withheld_reason=None
        )
    return IncidentNarrativeRead(
        narrative=None if withheld else invocation.response,
        invocation_id=invocation.id,
        generated_at=invocation.finished_at or invocation.created_at,
        withheld_reason=withheld,
        content_cleared=invocation.response is None,
    )


@router.post(
    "/incidents/{incident_id}/ack",
    response_model=IncidentDetailRead,
    summary="Acknowledge an incident (requires edit on its suite)",
)
def acknowledge_incident(
    incident_id: uuid.UUID,
    payload: IncidentActionRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> IncidentDetailRead:
    incident = incident_service.load_visible_incident(
        db, incident_id, user_id=current_user.id, for_action=True
    )
    incident = incident_service.acknowledge_incident(
        db, incident, user_id=current_user.id, note=payload.note
    )
    evidence = incident_service.evidence_for_caller(db, incident, user_id=current_user.id)
    return _to_detail(db, incident, evidence)


@router.post(
    "/incidents/{incident_id}/resolve",
    response_model=IncidentDetailRead,
    summary="Resolve an incident (requires edit on its suite)",
)
def resolve_incident(
    incident_id: uuid.UUID,
    payload: IncidentResolveRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> IncidentDetailRead:
    incident = incident_service.load_visible_incident(
        db, incident_id, user_id=current_user.id, for_action=True
    )
    incident = incident_service.resolve_incident(
        db, incident, user_id=current_user.id, note=payload.note, resolution=payload.resolution
    )
    evidence = incident_service.evidence_for_caller(db, incident, user_id=current_user.id)
    return _to_detail(db, incident, evidence)


@router.get(
    "/incidents/{incident_id}/assignable",
    response_model=list[IncidentAssigneeRead],
    summary="Who an incident can be assigned to (requires view on its suite)",
    description=(
        "The users who hold `edit` or better on the incident's suite (its owner, `edit` grantees "
        "and workspace admins), sorted by name. These are exactly the users "
        "`PATCH /incidents/{id}/assignee` accepts. The caller needs `view` on the suite, which "
        "already shows its shares."
    ),
)
def list_assignable_users(
    incident_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> list[IncidentAssigneeRead]:
    incident = incident_service.load_visible_incident(
        db, incident_id, user_id=current_user.id, for_action=False
    )
    return [
        IncidentAssigneeRead(id=u.id, email=u.email, display_name=u.display_name)
        for u in incident_service.assignable_users(db, incident)
    ]


@router.patch(
    "/incidents/{incident_id}/assignee",
    response_model=IncidentDetailRead,
    summary="Assign or unassign an incident (requires edit on its suite)",
    description=(
        "Sets the assignee to `user_id`, or clears it when `user_id` is null. The caller needs "
        "`edit` on the incident's suite, and so does the assignee (422 "
        "`incident_assignee_cannot_act` otherwise). Self-assignment is allowed. A resolved "
        "incident keeps who handled it: changing its assignee is a 409."
    ),
)
def assign_incident(
    incident_id: uuid.UUID,
    payload: IncidentAssigneeRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> IncidentDetailRead:
    incident = incident_service.load_visible_incident(
        db, incident_id, user_id=current_user.id, for_action=True
    )
    incident = incident_service.assign_incident(
        db, incident, user_id=current_user.id, assignee_id=payload.user_id
    )
    evidence = incident_service.evidence_for_caller(db, incident, user_id=current_user.id)
    return _to_detail(db, incident, evidence)
