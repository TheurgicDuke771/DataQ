"""Retention for `llm_invocations` (#2824): the content goes first, the record later.

A row is two things (ADR 0042): the content a model returned (`response`, `error`, and the
free-text `description` a SQL-generation request carries) and the record that a call was
made (kind, requester, suite, fingerprint, tokens, timings). The content is cleared after
`llm_content_retention_days`; the whole row is deleted after `audit_retention_days`, the
window every other audit record keeps.

A narrative of an incident that is still open or acknowledged keeps its content until the
incident resolves: it is what the incident page and the next alert show.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import String, cast, delete, func, not_, or_, select, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Session

from backend.app.core.logging import get_logger
from backend.app.db.literals import sql_constant
from backend.app.db.models import (
    INCIDENT_ACTIVE_STATUSES,
    LLM_INVOCATION_OPEN_STATUSES,
    Incident,
    LlmInvocation,
)
from backend.app.services.llm_rca import RCA_KIND

log = get_logger(__name__)

#: The SQL-generation request's free-text ask, typed by the user.
_FREE_TEXT_REQUEST_KEY = "description"


def clear_expired_content(session: Session, *, older_than_days: int) -> int:
    """Null `response` and `error`, and drop the request's free text, on finished rows
    created more than ``older_than_days`` ago. Returns the count cleared; ``<= 0`` is a
    no-op. The rest of the row stays as the audit and cost record."""
    if older_than_days <= 0:
        return 0
    cutoff = datetime.now(UTC) - timedelta(days=older_than_days)
    active_incident_ids = select(cast(Incident.id, String)).where(
        Incident.status.in_(INCIDENT_ACTIVE_STATUSES)
    )
    result = session.execute(
        update(LlmInvocation)
        .where(
            LlmInvocation.created_at < cutoff,
            LlmInvocation.status.not_in(LLM_INVOCATION_OPEN_STATUSES),
            or_(
                LlmInvocation.response.is_not(None),
                LlmInvocation.error.is_not(None),
                LlmInvocation.request.has_key(sql_constant(_FREE_TEXT_REQUEST_KEY)),
            ),
            or_(
                LlmInvocation.kind != sql_constant(RCA_KIND),
                # coalesce: a missing id must clear, and `NULL NOT IN (...)` is NULL.
                not_(
                    func.coalesce(
                        LlmInvocation.request[sql_constant("incident_id")].astext,
                        sql_constant(""),
                    ).in_(active_incident_ids)
                ),
            ),
        )
        .values(
            response=None,
            error=None,
            request=LlmInvocation.request.op("-", return_type=JSONB)(
                sql_constant(_FREE_TEXT_REQUEST_KEY)
            ),
        )
        .execution_options(synchronize_session=False)
    )
    session.commit()
    cleared = int(result.rowcount or 0)  # type: ignore[attr-defined]  # UPDATE yields a CursorResult
    if cleared:
        log.info("llm_invocation_content_cleared", cleared=cleared, older_than_days=older_than_days)
    return cleared


def delete_expired_invocations(session: Session, *, older_than_days: int) -> int:
    """Delete finished rows created more than ``older_than_days`` ago. Returns the count;
    ``<= 0`` is a no-op."""
    if older_than_days <= 0:
        return 0
    cutoff = datetime.now(UTC) - timedelta(days=older_than_days)
    result = session.execute(
        delete(LlmInvocation).where(
            LlmInvocation.created_at < cutoff,
            LlmInvocation.status.not_in(LLM_INVOCATION_OPEN_STATUSES),
        )
    )
    session.commit()
    deleted = int(result.rowcount or 0)  # type: ignore[attr-defined]  # DELETE yields a CursorResult
    if deleted:
        log.info("llm_invocations_purged", deleted=deleted, older_than_days=older_than_days)
    return deleted
