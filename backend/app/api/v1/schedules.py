"""Schedule CRUD endpoints — manage cron-driven suite run schedules (A7)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, status
from pydantic import ConfigDict, Field
from sqlalchemy.orm import Session

from backend.app.api.v1._base import ApiModel, ApiRequestModel
from backend.app.core.auth import get_current_user
from backend.app.core.roles import is_workspace_admin
from backend.app.db.models import Schedule, User
from backend.app.db.session import get_db
from backend.app.services import schedule_service as svc

router = APIRouter(tags=["schedules"])


#: Mirrors `SCHEDULE_SKIP_REASONS` (a test holds them equal).
ScheduleSkipReason = Literal["run_in_flight", "invalid_target", "imported_suite"]


class ScheduleCreate(ApiRequestModel):
    suite_id: uuid.UUID
    cron: str = Field(min_length=1, max_length=128)
    timezone: str = Field(default="UTC", min_length=1, max_length=64)
    enabled: bool = True


class ScheduleUpdate(ApiRequestModel):
    """Partial update — only the supplied fields change. `next_run_at` is
    recomputed by the service when the cadence changes or a paused schedule is
    re-enabled.
    """

    cron: str | None = Field(default=None, min_length=1, max_length=128)
    timezone: str | None = Field(default=None, min_length=1, max_length=64)
    enabled: bool | None = None


class ScheduleRead(ApiModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    suite_id: uuid.UUID
    cron: str
    timezone: str
    enabled: bool
    next_run_at: datetime
    last_run_at: datetime | None = Field(
        description="When the schedule last started a run. A skipped tick does not change it."
    )
    last_skipped_at: datetime | None = Field(
        default=None,
        description="When a due tick last started nothing. Only the latest skip is kept, and a "
        "later run does not clear it: compare it with `last_run_at`.",
    )
    last_skip_reason: ScheduleSkipReason | None = Field(
        default=None,
        description="Why that tick was skipped: the suite already had a run queued or running "
        "(`run_in_flight`), its run target does not resolve (`invalid_target`), or it holds "
        "imported results, which DataQ never runs (`imported_suite`).",
    )


@router.post(
    "/schedules",
    response_model=ScheduleRead,
    status_code=status.HTTP_201_CREATED,
    summary="Create a suite run schedule",
)
def create_schedule(
    payload: ScheduleCreate,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> Schedule:
    return svc.create_schedule(
        db,
        suite_id=payload.suite_id,
        cron_expr=payload.cron,
        timezone=payload.timezone,
        enabled=payload.enabled,
        user_id=current_user.id,
    )


@router.get(
    "/schedules",
    response_model=list[ScheduleRead],
    summary="List schedules on accessible suites",
)
def list_schedules(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
    suite_id: uuid.UUID | None = None,
    enabled: bool | None = None,
) -> list[Schedule]:
    return svc.list_schedules(
        db,
        user_id=current_user.id,
        suite_id=suite_id,
        enabled=enabled,
        include_all=is_workspace_admin(current_user),
    )


@router.get(
    "/schedules/{schedule_id}",
    response_model=ScheduleRead,
    summary="Get a schedule",
)
def get_schedule(
    schedule_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> Schedule:
    return svc.get_schedule(db, schedule_id, user_id=current_user.id)


@router.patch(
    "/schedules/{schedule_id}",
    response_model=ScheduleRead,
    summary="Update a schedule (cron / timezone / enabled)",
)
def update_schedule(
    schedule_id: uuid.UUID,
    payload: ScheduleUpdate,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> Schedule:
    return svc.update_schedule(
        db,
        schedule_id,
        user_id=current_user.id,
        cron_expr=payload.cron,
        timezone=payload.timezone,
        enabled=payload.enabled,
    )


@router.delete(
    "/schedules/{schedule_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete a schedule",
)
def delete_schedule(
    schedule_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> None:
    svc.delete_schedule(db, schedule_id, user_id=current_user.id)
