"""Alert dedup — fire on the *first* failure, not every subsequent run.

The rule (:func:`redelivery_destinations`, #2639): a run whose failures repeat the previous
executed run's (:func:`is_duplicate_alert`) is a repeat. A repeat goes to each destination whose
last recorded delivery for the suite failed, and to no other; with no such destination it is
suppressed. A delivery that failed therefore never counts as alerted: the next run of the same
unresolved failure tries that destination again, until one delivery succeeds.
"""

from __future__ import annotations

from sqlalchemy import and_, or_, select, tuple_
from sqlalchemy.orm import Session

from backend.app.alerting.delivery import Destination
from backend.app.db.models import SEVERITY_RANK, Result, Run
from backend.app.services import delivery_service
from backend.app.services.rollup import AGGREGATABLE_RUN_STATUSES, run_evaluated_a_check

# Dedup ranks failing checks by the single shared severity order (`SEVERITY_RANK`, #386/#655) so it
# can't drift from the rest of the alerting layer (routing, suppression) or run-outcome rollups.
_OPERATIONAL_KEY = "__run__"
_OPERATIONAL_RANK = SEVERITY_RANK["fail"]


def _failing_ranks(session: Session, run: Run) -> dict[str, int]:
    """The failing checks of ``run`` as ``{check_id: rank}`` (escalation-aware)."""
    rows = (
        session.execute(select(Result.check_id, Result.status).where(Result.run_id == run.id)).all()
        if run.status in AGGREGATABLE_RUN_STATUSES
        else []
    )
    ranks = {
        str(check_id): SEVERITY_RANK[status] for check_id, status in rows if status in SEVERITY_RANK
    }
    if not ranks and run.status == "failed":
        return {_OPERATIONAL_KEY: _OPERATIONAL_RANK}
    # A `succeeded` run with only pass/skip/error results has no signature here (empty) —
    # intentional: it isn't alert-worthy under routing (worst_severity is None → no send).
    return ranks


def _previous_terminal_run(session: Session, run: Run) -> Run | None:
    """The suite's most recent executed run before ``run`` (succeeded/failed).

    A succeeded run that evaluated no check is passed over (#2416): it says nothing about the
    data, so it must not read as the recovery that makes the next failure a new alert.
    """
    return session.scalars(
        select(Run)
        .where(
            Run.suite_id == run.suite_id,
            or_(Run.status == "failed", and_(Run.status == "succeeded", run_evaluated_a_check())),
            tuple_(Run.created_at, Run.id) < (run.created_at, run.id),
        )
        .order_by(Run.created_at.desc(), Run.id.desc())
        .limit(1)
    ).first()


def is_duplicate_alert(session: Session, run: Run) -> bool:
    """True when ``run``'s alert repeats the suite's previous run (→ suppress)."""
    current = _failing_ranks(session, run)
    if not current:
        return False  # clean run — nothing to dedup
    previous_run = _previous_terminal_run(session, run)
    if previous_run is None:
        return False  # first-ever run of the suite → always fire
    previous = _failing_ranks(session, previous_run)
    # New alert if any failing check is worse than (or absent in) the prior run.
    return not any(rank > previous.get(key, 0) for key, rank in current.items())


def redelivery_destinations(session: Session, run: Run) -> frozenset[Destination] | None:
    """Where ``run``'s alert goes: ``None`` for a new alert (every destination); for a repeat,
    the destinations whose last delivery for the suite failed — empty means suppress it.
    """
    if not is_duplicate_alert(session, run):
        return None
    return delivery_service.failed_destinations(session, run.suite_id)
