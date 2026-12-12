"""Dispatch a persisted `Run` to the Celery worker — the one place that publishes."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.orm import Session

from backend.app.core import platform_metrics, usage_telemetry
from backend.app.core.logging import get_logger
from backend.app.db.models import Run, Suite
from backend.app.services import import_guard
from backend.app.worker.celery_app import (
    LLM_INVOKE_TASK_NAME,
    OTP_SEND_TASK_NAME,
    SWEEP_ORPHAN_SECRETS_TASK_NAME,
    celery_app,
)

log = get_logger(__name__)

_RUN_SUITE_TASK = "run_suite"
_AUTO_CLASSIFY_TASK = "auto_classify_columns"
_LLM_INVOKE_TASK = LLM_INVOKE_TASK_NAME
_OTP_SEND_TASK = OTP_SEND_TASK_NAME
_SWEEP_ORPHAN_SECRETS_TASK = SWEEP_ORPHAN_SECRETS_TASK_NAME
#: What the broker's task-received / task-failed log lines show instead of the real kwargs.
_OTP_SEND_KWARGS_REPR = "{to: <redacted>, code: <redacted>}"


def new_queued_run(suite: Suite, *, triggered_by: str) -> Run:
    """A fresh ``queued`` `Run` for ``suite``, asset stamped at dispatch (ADR 0034). Refuses
    an imported suite (ADR 0057), which is never run."""
    import_guard.ensure_runnable(suite)
    return Run(
        suite_id=suite.id,
        asset_id=suite.asset_id,
        status="queued",
        triggered_by=triggered_by,
    )


def dispatch_auto_classify(suite_id: uuid.UUID) -> None:
    """Fire-and-forget the auto-classify task for a suite that gained a target (#634)."""
    try:
        celery_app.send_task(_AUTO_CLASSIFY_TASK, args=[str(suite_id)])
    except Exception:
        log.warning("auto_classify_dispatch_failed", suite_id=str(suite_id), exc_info=True)


def dispatch_llm_invocation(invocation_id: uuid.UUID) -> None:
    """Publish the ``llm_invoke`` task (ADR 0042). Raises on broker failure — the
    caller owns marking the invocation row failed (nothing here can commit it).
    """
    celery_app.send_task(_LLM_INVOKE_TASK, args=[str(invocation_id)])


def dispatch_otp_code(*, to: str, code: str, expires_in_minutes: int) -> None:
    """Publish the ``send_otp_code`` task (#1731). Raises on broker failure — the
    caller owns keeping the sign-in response uniform.

    The plaintext code has to cross the broker (the DB holds only its hash), so the
    message is given a redacted ``kwargsrepr`` (Celery's received/failed log lines
    render that, not the kwargs) and ``expires`` at the code's own TTL — a message
    that outlives the code would deliver digits nothing accepts any more.
    """
    celery_app.send_task(
        _OTP_SEND_TASK,
        kwargs={"to": to, "code": code, "expires_in_minutes": expires_in_minutes},
        kwargsrepr=_OTP_SEND_KWARGS_REPR,
        expires=expires_in_minutes * 60,
        # One attempt: publish retries would hold an ELIGIBLE request past the floor while a
        # stranger's answers at it — the timing channel this exists to close, moved to the broker.
        retry=False,
    )


def dispatch_run(run_id: uuid.UUID) -> str:
    """Publish the ``run_suite`` task for ``run_id`` and return its Celery task id."""
    result = celery_app.send_task(_RUN_SUITE_TASK, args=[str(run_id)])
    return str(result.id)


def dispatch_secret_sweep() -> str:
    """Enqueue the sweep report-only (a UI run never purges); raises on broker failure."""
    result = celery_app.send_task(_SWEEP_ORPHAN_SECRETS_TASK, kwargs={"force_report_only": True})
    return str(result.id)


#: Fixed, secret-free `failure_reason` strings (#605) for the non-runner failure paths — a
#: broker/dispatch failure vs the stuck-run reaper.
DISPATCH_FAILED_REASON = (
    "The run could not be dispatched to the worker — the task broker was unreachable."
)
REAPED_REASON = (
    "The run did not complete in time and was marked failed — the worker may have "
    "stopped mid-execution."
)
#: A `queued` run no worker ever picked up, found while the broker held no message (#2638).
LOST_QUEUED_REASON = (
    "The run was queued but no worker picked it up, and the task queue no longer holds it — "
    "the queue may have been lost when the broker restarted. Run the suite again."
)
#: A `queued` run no worker picked up within the stuck-run threshold, while the broker still
#: held messages: the workers were stopped or busy throughout.
NEVER_PICKED_UP_REASON = (
    "The run was queued for longer than allowed and no worker picked it up — the workers may "
    "be stopped or busy with other runs. Run the suite again."
)
#: The worker process executing this run died outright (SIGKILL) — overwhelmingly the OOM killer on
#: a large materialisation (#755).
WORKER_LOST_REASON = (
    "The worker process running this suite was terminated before it finished — "
    "most often because the dataset did not fit in worker memory. Try a smaller "
    "batch or a narrower run target."
)


def dispatch_failed_values(
    *, at: datetime | None = None, reason: str = DISPATCH_FAILED_REASON
) -> dict[str, Any]:
    """The canonical terminal-failed shape for a broker/dispatch failure, as column values."""
    return {
        "status": "failed",
        "finished_at": at or datetime.now(UTC),
        "failure_reason": reason,
        "queued_reason": None,
    }


def mark_dispatch_failed(
    run: Run, *, at: datetime | None = None, reason: str = DISPATCH_FAILED_REASON
) -> None:
    """Apply `dispatch_failed_values` to ``run``."""
    for column, value in dispatch_failed_values(at=at, reason=reason).items():
        setattr(run, column, value)


def dispatch_or_fail(session: Session, run: Run, **log_context: str) -> bool:
    """Dispatch a committed queued ``run``; on broker failure record the canonical
    terminal-failed shape. Returns ``True`` if dispatched, ``False`` if the broker
    was unreachable (the run is now ``failed`` with ``finished_at`` set, committed).
    """
    try:
        run.celery_task_id = dispatch_run(run.id)
        session.commit()
        usage_telemetry.emit(
            usage_telemetry.UsageEvent.SUITE_RUN_TRIGGERED,
            session=session,
            trigger=usage_telemetry.trigger_kind(run.triggered_by or ""),
        )
        return True
    except Exception:
        log.exception("run_dispatch_failed", run_id=str(run.id), **log_context)
        mark_dispatch_failed(run)
        session.commit()
        platform_metrics.record_platform_failures(platform_metrics.PlatformFailure.DISPATCH_FAILED)
        return False


def revoke_run(task_id: str | None) -> None:
    """Best-effort revoke of a dispatched run's Celery task."""
    if not task_id:
        return
    try:
        celery_app.control.revoke(task_id)
    except Exception:
        log.warning("run_revoke_failed", celery_task_id=task_id)
