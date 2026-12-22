"""The usage-telemetry opt-in as a workspace setting (ADR 0050, #1707).

Two gates, both required: `TELEMETRY_SINK` (the operator, env) and this row (the admin, UI).
The emitter reads the row itself (`usage_telemetry.opt_in`, cached per process); this module
writes it and drops that cache, so the admin's toggle lands without a restart.
"""

from __future__ import annotations

from typing import Final

from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from backend.app.core import usage_telemetry
from backend.app.core.config import get_settings
from backend.app.core.logging import get_logger
from backend.app.db.models import TelemetrySetting, User
from backend.app.services import audit_service

log = get_logger(__name__)

_SETTINGS_ROW_ID: Final = usage_telemetry.SETTINGS_ROW_ID

get_row = usage_telemetry.settings_row
stored_enabled = usage_telemetry.stored_opt_in
opt_in = usage_telemetry.opt_in
invalidate = usage_telemetry.invalidate_opt_in


def sink_active() -> bool:
    return get_settings().telemetry_sink != "off"


def sink_ready() -> bool:
    """The sink is configured AND this process built it; false when setup failed (logged)."""
    return sink_active() and usage_telemetry.configured()


def effective(session: Session) -> bool:
    return sink_ready() and stored_enabled(session)


def set_enabled(session: Session, *, enabled: bool, actor: User) -> TelemetrySetting:
    """Write the toggle, audited; the cache is dropped so the emitter sees it at once."""
    created = session.scalar(
        pg_insert(TelemetrySetting)
        .values(id=_SETTINGS_ROW_ID, enabled=False)
        .on_conflict_do_nothing(index_elements=["id"])
        .returning(TelemetrySetting.id)
    )
    row = session.get(TelemetrySetting, _SETTINGS_ROW_ID, with_for_update=True)
    if row is None:  # unreachable: just inserted or already present, and now locked
        raise RuntimeError("telemetry_settings row vanished between insert and lock")
    before = None if created is not None else audit_service.snapshot("telemetry_setting", row)
    row.enabled = enabled
    row.updated_by = actor.id
    session.flush()
    audit_service.record(
        session,
        action="telemetry_setting.update",
        entity_type="telemetry_setting",
        entity_id=None,
        actor=actor,
        before=before,
        after=audit_service.snapshot("telemetry_setting", row),
    )
    invalidate()
    log.info("usage_telemetry_opt_in_saved", enabled=enabled, sink_active=sink_active())
    return row
