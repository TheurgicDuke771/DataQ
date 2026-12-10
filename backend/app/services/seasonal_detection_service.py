"""Detected seasonal periods (ADR 0048 decision 5): read from a check's stored history on
request, stored nowhere, and promoted to the declared calendar only by an admin."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from typing import Any

from sqlalchemy.orm import Session

from backend.app.core.errors import DataQError
from backend.app.core.logging import get_logger
from backend.app.datasources.monitors import (
    ANOMALY,
    WHOLE_TABLE_YEARLY_METRICS,
    MonitorConfigError,
    anomaly_params,
)
from backend.app.db.models import Check, SeasonalPeriod
from backend.app.services import (
    anomaly,
    check_service,
    coverage_settings_service,
    seasonal,
    seasonal_period_service,
)
from backend.app.services.monitor_baseline import get_baseline

log = get_logger(__name__)


class DetectedPeriodNotFoundError(DataQError):
    status_code = 404
    code = "detected_period_not_found"


class DetectedPeriodDeclaredError(DataQError):
    status_code = 409
    code = "detected_period_already_declared"


def detected_periods(
    session: Session, check: Check, *, now: datetime | None = None
) -> seasonal.Detection:
    """What the check's history shows now, with the level its scoring uses: a per-period
    check's stored periods, or a whole-table check's one-a-day series (``yearly`` on), whose
    closed days are read as the index reads them (the day in progress, in the check's zone,
    is not history yet). A day is only ever observed there, so nothing is backfilled. An
    inheriting automatic baseline is read with the shape it runs on, ``yearly`` included."""
    if check.kind != ANOMALY:
        return seasonal.Detection(reason=seasonal.NOT_PER_PERIOD)
    config = dict(check.config or {})
    inherited = coverage_settings_service.inherited_settings(session, [check]).get(check.id)
    if inherited is not None:
        config = inherited.config(config)
    try:
        params = anomaly_params(config)
    except MonitorConfigError:
        return seasonal.Detection(reason=seasonal.INVALID_CONFIG)
    if params.period is None and params.target_metric not in WHOLE_TABLE_YEARLY_METRICS:
        return seasonal.Detection(reason=seasonal.NOT_PER_PERIOD)
    if params.period is None and not params.yearly:
        return seasonal.Detection(reason=seasonal.YEARLY_OFF)
    calendar = (
        seasonal_period_service.calendar_for(session, params.seasonal_periods)
        if params.seasonal_periods
        else None
    )
    row = get_baseline(session, check.id)
    if params.period is None:
        daily = anomaly.load_daily(row, params)
        today = anomaly.local_day(now or datetime.now(UTC), params.timezone)
        return seasonal.detect(daily.before(today) if daily else {}, params, calendar)
    observations = anomaly.load_observations(row, params)
    return seasonal.detect(
        {o.ts.date(): o.value for o in observations},
        params,
        calendar,
        backfilled=frozenset(o.ts.date() for o in observations if not o.observed),
    )


def _entry_fields(found: seasonal.DetectedPeriod, fields: dict[str, Any]) -> dict[str, Any]:
    if found.kind == seasonal.RECURRING:
        if found.range is None:
            raise seasonal_period_service.SeasonalPeriodInvalidError(
                "this detected period spans a whole year and cannot be a recurring entry"
            )
        start_month, start_day, end_month, end_day = found.range
        return {
            **fields,
            "kind": seasonal.RECURRING,
            "start_month": start_month,
            "start_day": start_day,
            "end_month": end_month,
            "end_day": end_day,
        }
    return {**fields, "kind": seasonal.DATED, "start_date": found.start, "end_date": found.end}


def promote(
    session: Session,
    *,
    suite_id: uuid.UUID,
    check_id: uuid.UUID,
    start: date,
    fields: dict[str, Any],
    attach: bool,
    actor_id: uuid.UUID,
) -> SeasonalPeriod:
    """A calendar entry from the detected period of ``check_id`` whose most recent season
    starts on ``start``, refused when an entry already covers that season. Recurring
    becomes a month/day range, seen once a dated entry; ``fields`` carries the name, note
    and (dated only) series. With ``attach`` the check names the new entry too, in the
    same transaction, so a refused attachment (no ``yearly``) leaves no entry behind."""
    check = check_service.get_check(session, suite_id, check_id)
    found = next((p for p in detected_periods(session, check).periods if p.start == start), None)
    if found is None:
        raise DetectedPeriodNotFoundError(
            f"no detected period of this check starts on {start.isoformat()}; "
            "read the detected periods again",
            detail={"check_id": str(check_id), "start": start.isoformat()},
        )
    entries = tuple(
        seasonal_period_service.declared(r) for r in seasonal_period_service.list_periods(session)
    )
    covering = seasonal.overlapping(entries, found.start, found.end)
    if covering:
        # One season, one entry: attach the existing entry instead of declaring it twice.
        raise DetectedPeriodDeclaredError(
            "the calendar already has an entry over this period; attach that entry instead",
            detail={"entries": [{"id": str(e.id), "name": e.name} for e in covering]},
        )
    try:
        row = seasonal_period_service.create_period(
            session,
            _entry_fields(found, fields),
            actor_id=actor_id,
            annotations={
                "promoted_from": {
                    "check_id": str(check_id),
                    "kind": found.kind,
                    "start": found.start.isoformat(),
                    "end": found.end.isoformat(),
                    "years_seen": found.years_seen,
                }
            },
            commit=False,
        )
        if attach:
            # The config the check runs on, as the editor sends it back: an inheriting check
            # keeps inheriting, with the yearly its settings give it.
            config = dict(check.config or {})
            inherited = coverage_settings_service.inherited_settings(session, [check]).get(check.id)
            if inherited is not None:
                config = inherited.shown(config)
            named = config.get(seasonal_period_service.CONFIG_KEY)
            config[seasonal_period_service.CONFIG_KEY] = [
                *(named if isinstance(named, list) else []),
                str(row.id),
            ]
            check_service.update_check(
                session, suite_id, check_id, config=config, actor_id=actor_id
            )
        else:
            session.commit()
    except Exception:
        session.rollback()
        raise
    session.refresh(row)
    log.info(
        "seasonal_period_promoted",
        period_id=str(row.id),
        check_id=str(check_id),
        kind=row.kind,
        attached=attach,
    )
    return row
