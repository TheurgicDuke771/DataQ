"""Tests for the stuck-run reaper (`run_service.reap_stuck_runs`, #309)."""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select, text

from backend.app.db.models import Check, Connection, Result, Run, Suite, User
from backend.app.services import run_admission, run_dispatch, run_service

NOW = datetime(2026, 6, 29, 12, 0, tzinfo=UTC)


def _suite(db_session: Any) -> Suite:
    owner = User(aad_object_id=uuid.uuid4().hex, email=f"u-{uuid.uuid4().hex[:6]}@example.com")
    db_session.add(owner)
    db_session.flush()
    conn = Connection(
        name=f"sf-{uuid.uuid4().hex[:8]}",
        type="snowflake",
        env="dev",
        config={"account": "a"},
        secret_ref="kv-sf",
        created_by=owner.id,
    )
    db_session.add(conn)
    db_session.flush()
    suite = Suite(name="s", connection_id=conn.id, created_by=owner.id, target={"table": "T"})
    db_session.add(suite)
    db_session.flush()
    return suite


def _run(
    db_session: Any,
    *,
    status: str,
    created_min_ago: int,
    started_min_ago: int | None = None,
) -> Run:
    run = Run(
        suite_id=_suite(db_session).id,
        status=status,
        created_at=NOW - timedelta(minutes=created_min_ago),
        started_at=(
            (NOW - timedelta(minutes=started_min_ago)) if started_min_ago is not None else None
        ),
    )
    db_session.add(run)
    db_session.commit()
    return run


def _reap(db_session: Any) -> list[Run]:
    return run_service.reap_stuck_runs(db_session, threshold_minutes=60, now=NOW)


def test_reaps_queued_run_past_threshold(db_session: Any) -> None:
    """The orphan window: queued, never dispatched, older than the threshold."""
    stuck = _run(db_session, status="queued", created_min_ago=90)

    reaped = _reap(db_session)

    assert [r.id for r in reaped] == [stuck.id]
    db_session.refresh(stuck)
    assert stuck.status == "failed"
    assert stuck.finished_at == NOW
    assert stuck.started_at is None  # never started → left NULL (canonical shape)
    # Never picked up: says so instead of blaming a worker that never had it (#2638).
    assert stuck.failure_reason == run_dispatch.NEVER_PICKED_UP_REASON


def test_reaps_running_run_stuck_past_threshold(db_session: Any) -> None:
    """A worker died mid-execution: running, started long ago."""
    stuck = _run(db_session, status="running", created_min_ago=120, started_min_ago=90)

    reaped = _reap(db_session)

    assert [r.id for r in reaped] == [stuck.id]
    db_session.refresh(stuck)
    assert stuck.status == "failed"
    assert stuck.finished_at == NOW
    # started_at is preserved (it really did start) for duration/history views
    assert stuck.started_at == NOW - timedelta(minutes=90)


def test_does_not_reap_recently_started_running_run(db_session: Any) -> None:
    """Staleness is COALESCE(started_at, created_at): an actively-running run that
    *started* recently is safe even if it was created long ago (sat queued).
    """
    alive = _run(db_session, status="running", created_min_ago=120, started_min_ago=5)

    assert _reap(db_session) == []
    db_session.refresh(alive)
    assert alive.status == "running"


def test_does_not_reap_fresh_queued_run(db_session: Any) -> None:
    """A just-created queued run is mid-dispatch, not stuck."""
    fresh = _run(db_session, status="queued", created_min_ago=2)

    assert _reap(db_session) == []
    db_session.refresh(fresh)
    assert fresh.status == "queued"


def test_does_not_reap_terminal_runs(db_session: Any) -> None:
    """succeeded / failed / cancelled are terminal — never reaped, however old."""
    for status in ("succeeded", "failed", "cancelled"):
        run = _run(db_session, status=status, created_min_ago=999, started_min_ago=998)
        reaped = _reap(db_session)
        assert reaped == []
        db_session.refresh(run)
        assert run.status == status


def test_disabled_when_threshold_non_positive(db_session: Any) -> None:
    stuck = _run(db_session, status="queued", created_min_ago=999)

    assert run_service.reap_stuck_runs(db_session, threshold_minutes=0, now=NOW) == []
    assert run_service.reap_stuck_runs(db_session, threshold_minutes=-1, now=NOW) == []
    db_session.refresh(stuck)
    assert stuck.status == "queued"  # untouched


def test_reap_emits_terminal_lineage_only_for_started_runs(
    db_session: Any, monkeypatch: Any
) -> None:
    """Review finding on #765: a reaped `running` run emitted an OpenLineage START
    (the worker got that far), so the reaper must close it with a terminal event —
    while a reaped `queued` run never emitted a START and must get none.
    """
    from backend.app.lineage import dispatch as lineage_dispatch

    emitted: list[uuid.UUID] = []
    monkeypatch.setattr(
        lineage_dispatch,
        "emit_run_lineage_terminal",
        lambda _s, *, run_id: emitted.append(run_id),
    )
    was_running = _run(db_session, status="running", created_min_ago=120, started_min_ago=90)
    was_queued = _run(db_session, status="queued", created_min_ago=90)

    reaped = _reap(db_session)

    assert {r.id for r in reaped} == {was_running.id, was_queued.id}
    # Only the run that had actually started (→ had a START) gets the closing FAIL.
    assert emitted == [was_running.id]


def test_reaping_a_running_run_discards_the_phases_it_had_committed(db_session: Any) -> None:
    """A worker that died after an incremental phase committed leaves result rows
    behind (#318 G2): nothing inside the task runs when it is SIGKILLed, so the
    run path's own discard never happens and the reaper is the only thing left.
    """
    stuck = _run(db_session, status="running", created_min_ago=120, started_min_ago=90)
    check = Check(suite_id=stuck.suite_id, name="c", expectation_type="e", config={})
    db_session.add(check)
    db_session.flush()
    db_session.add(Result(run_id=stuck.id, check_id=check.id, status="pass"))
    db_session.commit()

    _reap(db_session)

    db_session.refresh(stuck)
    assert stuck.status == "failed"
    assert db_session.scalars(select(Result).where(Result.run_id == stuck.id)).all() == []


def test_reaping_a_queued_run_touches_no_results(db_session: Any) -> None:
    """The control: a `queued` run never executed, so there is nothing of its own
    to discard — and the discard must not reach for another run's rows.
    """
    other = _run(db_session, status="succeeded", created_min_ago=5)
    check = Check(suite_id=other.suite_id, name="c", expectation_type="e", config={})
    db_session.add(check)
    db_session.flush()
    db_session.add(Result(run_id=other.id, check_id=check.id, status="pass"))
    _run(db_session, status="queued", created_min_ago=90)
    db_session.commit()

    _reap(db_session)

    assert len(db_session.scalars(select(Result).where(Result.run_id == other.id)).all()) == 1


# ── a run a worker finished behind the caller's back (#2010) ─────────────────
#
# `result_status_hourly` counts a succeeded run's results, so a run must never leave
# `succeeded`. Each transition below is handed a copy of the run loaded while it was still
# `running`; the worker's commit of `succeeded` is stood in for by an UPDATE that leaves the
# caller's copy stale, as a second connection's commit would.


def _finished_behind_its_back(db_session: Any, run: Run) -> None:
    db_session.execute(
        text("UPDATE runs SET status = 'succeeded', finished_at = now() WHERE id = :id"),
        {"id": run.id},
    )
    assert run.status == "running"  # the caller's copy is stale


def test_cancel_does_not_overwrite_a_run_that_just_succeeded(db_session: Any) -> None:
    run = _run(db_session, status="running", created_min_ago=5, started_min_ago=5)
    _finished_behind_its_back(db_session, run)

    assert run_service.cancel_run(db_session, run) is False

    db_session.refresh(run)
    assert run.status == "succeeded"


def test_the_reaper_does_not_fail_a_run_that_just_succeeded(db_session: Any) -> None:
    run = _run(db_session, status="running", created_min_ago=300, started_min_ago=300)
    _finished_behind_its_back(db_session, run)

    reaped = run_service.reap_stuck_runs(db_session, threshold_minutes=60, now=NOW)

    assert reaped == []
    db_session.refresh(run)
    assert run.status == "succeeded"


def test_worker_lost_does_not_fail_a_run_that_just_succeeded(db_session: Any) -> None:
    run = _run(db_session, status="running", created_min_ago=5, started_min_ago=5)
    db_session.expire_all()
    run = db_session.get(Run, run.id)
    assert run is not None and run.status == "running"
    _finished_behind_its_back(db_session, run)

    assert run_service.fail_run_worker_lost(db_session, run_id=run.id) is False

    db_session.refresh(run)
    assert run.status == "succeeded"


def test_a_run_that_is_still_running_is_still_cancelled(db_session: Any) -> None:
    run = _run(db_session, status="running", created_min_ago=5, started_min_ago=5)

    assert run_service.cancel_run(db_session, run) is True

    assert run.status == "cancelled"


# ───────────── lost queued runs: the shorter threshold (#2638) ─────────────


def _reap_lost(db_session: Any, *, idle: bool) -> list[Run]:
    return run_service.reap_stuck_runs(
        db_session,
        threshold_minutes=60,
        queued_threshold_minutes=20,
        broker_idle=lambda: idle,
        now=NOW,
    )


def test_a_queued_run_no_worker_took_is_failed_as_lost_once_the_broker_is_empty(
    db_session: Any,
) -> None:
    lost = _run(db_session, status="queued", created_min_ago=25)
    fresh = _run(db_session, status="queued", created_min_ago=10)

    assert [r.id for r in _reap_lost(db_session, idle=True)] == [lost.id]
    db_session.refresh(lost)
    db_session.refresh(fresh)
    assert lost.status == "failed"
    assert lost.failure_reason == run_dispatch.LOST_QUEUED_REASON
    assert lost.finished_at == NOW
    assert fresh.status == "queued"


def test_a_queued_run_waits_for_the_long_threshold_while_the_broker_holds_messages(
    db_session: Any,
) -> None:
    """A backlog behind busy workers looks the same as a lost message from the database."""
    waiting = _run(db_session, status="queued", created_min_ago=25)

    assert _reap_lost(db_session, idle=False) == []
    db_session.refresh(waiting)
    assert waiting.status == "queued"


def test_the_broker_is_not_asked_when_no_queued_run_is_old_enough(db_session: Any) -> None:
    _run(db_session, status="queued", created_min_ago=5)
    asked: list[bool] = []

    def broker_idle() -> bool:
        asked.append(True)
        return True

    run_service.reap_stuck_runs(
        db_session,
        threshold_minutes=60,
        queued_threshold_minutes=20,
        broker_idle=broker_idle,
        now=NOW,
    )
    assert asked == []


@pytest.mark.parametrize("reason", ["awaiting_worker_memory", "starting"])
def test_a_queued_run_a_worker_holds_is_never_failed_as_lost(db_session: Any, reason: str) -> None:
    """Deferred for worker memory, or picked up and still connecting: not lost."""
    held = _run(db_session, status="queued", created_min_ago=25)
    held.queued_reason = reason
    db_session.commit()

    assert _reap_lost(db_session, idle=True) == []
    db_session.refresh(held)
    assert held.status == "queued"


def test_a_running_run_keeps_the_long_threshold(db_session: Any) -> None:
    running = _run(db_session, status="running", created_min_ago=40, started_min_ago=35)

    assert _reap_lost(db_session, idle=True) == []
    db_session.refresh(running)
    assert running.status == "running"


def test_a_run_picked_up_between_the_read_and_the_flip_is_not_failed(
    db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The broker check runs after the candidate read; a worker that claims the run in
    between must win."""
    run = _run(db_session, status="queued", created_min_ago=25)

    def claimed_meanwhile() -> bool:
        db_session.execute(
            text("UPDATE runs SET queued_reason = 'starting' WHERE id = :id"), {"id": run.id}
        )
        return True

    reaped = run_service.reap_stuck_runs(
        db_session,
        threshold_minutes=60,
        queued_threshold_minutes=20,
        broker_idle=claimed_meanwhile,
        now=NOW,
    )
    assert reaped == []
    db_session.refresh(run)
    assert run.status == "queued"


def test_a_non_positive_queued_threshold_turns_the_short_path_off(db_session: Any) -> None:
    waiting = _run(db_session, status="queued", created_min_ago=45)
    reaped = run_service.reap_stuck_runs(
        db_session,
        threshold_minutes=60,
        queued_threshold_minutes=0,
        broker_idle=lambda: True,
        now=NOW,
    )
    assert reaped == []
    db_session.refresh(waiting)
    assert waiting.status == "queued"


def test_a_lost_run_past_the_long_threshold_says_it_was_lost(db_session: Any) -> None:
    lost = _run(db_session, status="queued", created_min_ago=90)

    assert [r.id for r in _reap_lost(db_session, idle=True)] == [lost.id]
    db_session.refresh(lost)
    assert lost.failure_reason == run_dispatch.LOST_QUEUED_REASON


def test_a_worker_reaching_a_reaped_run_leaves_it_failed(db_session: Any) -> None:
    """The task survived after all (a slow broker, not a lost one): the run the reaper failed
    must stay failed, whichever step the worker reaches it at (#2638)."""
    lost = _run(db_session, status="queued", created_min_ago=25)
    _reap_lost(db_session, idle=True)

    assert run_admission.claim_queued(db_session, run=lost) is False
    assert run_service.begin_run(db_session, lost) is False
    db_session.refresh(lost)
    assert lost.status == "failed"
    assert lost.failure_reason == run_dispatch.LOST_QUEUED_REASON
    assert lost.started_at is None


def test_a_worker_claims_and_starts_a_queued_run(db_session: Any) -> None:
    run = _run(db_session, status="queued", created_min_ago=1)

    assert run_admission.claim_queued(db_session, run=run) is True
    db_session.refresh(run)
    assert run.queued_reason == run_admission.STARTING
    assert run_service.begin_run(db_session, run) is True
    db_session.commit()
    status, reason, started = db_session.execute(
        select(Run.status, Run.queued_reason, Run.started_at).where(Run.id == run.id)
    ).one()
    assert (status, reason) == ("running", None)
    assert started is not None


def test_a_held_queued_run_past_the_long_threshold_is_still_reaped(db_session: Any) -> None:
    """A worker holding a run for an hour is stuck, not lost: the long threshold still applies."""
    held = _run(db_session, status="queued", created_min_ago=90)
    held.queued_reason = "starting"
    db_session.commit()

    assert [r.id for r in _reap_lost(db_session, idle=True)] == [held.id]
    db_session.refresh(held)
    assert held.failure_reason == run_dispatch.REAPED_REASON
    assert held.queued_reason is None


@pytest.mark.parametrize("reason", ["awaiting_worker_memory", "starting"])
def test_cancelling_a_held_run_clears_why_it_was_queued(db_session: Any, reason: str) -> None:
    """``queued_reason`` describes a queued run only: a cancelled run must not read as one a
    worker is still starting."""
    run = _run(db_session, status="queued", created_min_ago=1)
    run.queued_reason = reason
    db_session.commit()

    assert run_service.cancel_run(db_session, run) is True
    reread = db_session.scalar(select(Run.queued_reason).where(Run.id == run.id))
    assert reread is None
