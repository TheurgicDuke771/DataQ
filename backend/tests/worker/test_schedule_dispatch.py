"""Dispatcher tests for scheduled suite runs (A7) — real Postgres."""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import func, select

from backend.app.db.models import (
    IMPORTED_ORIGIN,
    Connection,
    Notification,
    Run,
    Schedule,
    Suite,
    User,
)
from backend.app.worker import tasks

NOW = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)


def _suite(db_session: Any, *, target: dict[str, Any] | None) -> Suite:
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
    suite = Suite(name="nightly", connection_id=conn.id, created_by=owner.id, target=target)
    db_session.add(suite)
    db_session.commit()
    return suite


def _schedule(
    db_session: Any,
    suite: Suite,
    *,
    next_run_at: datetime,
    cron: str = "0 * * * *",
    enabled: bool = True,
) -> Schedule:
    sched = Schedule(
        suite_id=suite.id,
        cron=cron,
        timezone="UTC",
        enabled=enabled,
        next_run_at=next_run_at,
        created_by=suite.created_by,
    )
    db_session.add(sched)
    db_session.commit()
    return sched


def _runs(db_session: Any, suite_id: uuid.UUID) -> list[Run]:
    return list(db_session.scalars(select(Run).where(Run.suite_id == suite_id)))


def test_due_schedule_fires_run_and_advances(db_session: Any, stub_run_dispatch: list[str]) -> None:
    suite = _suite(db_session, target={"table": "ORDERS"})
    sched = _schedule(db_session, suite, next_run_at=NOW - timedelta(minutes=1))

    summary = tasks._dispatch_due_schedules(db_session, now=NOW)

    assert summary["due"] == 1 and summary["dispatched"] == 1
    runs = _runs(db_session, suite.id)
    assert len(runs) == 1
    assert runs[0].status == "queued"
    assert runs[0].triggered_by == f"schedule:{sched.id}"
    assert str(runs[0].id) in stub_run_dispatch  # handed to the worker
    db_session.refresh(sched)
    assert sched.last_run_at == NOW
    assert sched.last_skipped_at is None and sched.last_skip_reason is None
    assert sched.next_run_at > NOW  # rolled forward out of the due window


def test_future_schedule_not_fired(db_session: Any) -> None:
    suite = _suite(db_session, target={"table": "ORDERS"})
    _schedule(db_session, suite, next_run_at=NOW + timedelta(hours=1))

    summary = tasks._dispatch_due_schedules(db_session, now=NOW)

    assert summary["due"] == 0
    assert _runs(db_session, suite.id) == []


def test_disabled_schedule_not_fired(db_session: Any) -> None:
    suite = _suite(db_session, target={"table": "ORDERS"})
    _schedule(db_session, suite, next_run_at=NOW - timedelta(hours=1), enabled=False)

    summary = tasks._dispatch_due_schedules(db_session, now=NOW)

    assert summary["due"] == 0
    assert _runs(db_session, suite.id) == []


def test_invalid_target_skips_run_but_advances(
    db_session: Any, stub_run_dispatch: list[str]
) -> None:
    """A targetless suite can't resolve a table — the schedule is rolled forward
    (so it won't hot-loop every tick) but no doomed run is queued.
    """
    suite = _suite(db_session, target=None)
    sched = _schedule(db_session, suite, next_run_at=NOW - timedelta(minutes=1))

    summary = tasks._dispatch_due_schedules(db_session, now=NOW)

    assert summary["skipped_target"] == 1 and summary["dispatched"] == 0
    assert _runs(db_session, suite.id) == []
    assert stub_run_dispatch == []
    db_session.refresh(sched)
    assert sched.next_run_at > NOW
    assert sched.last_run_at is None  # nothing ran
    assert (sched.last_skipped_at, sched.last_skip_reason) == (NOW, "invalid_target")


def test_an_imported_suite_s_tick_is_recorded_as_skipped(
    db_session: Any, stub_run_dispatch: list[str]
) -> None:
    suite = _suite(db_session, target={"table": "ORDERS"})
    sched = _schedule(db_session, suite, next_run_at=NOW - timedelta(minutes=1))
    suite.origin = IMPORTED_ORIGIN
    db_session.commit()

    summary = tasks._dispatch_due_schedules(db_session, now=NOW)

    assert summary["skipped_imported"] == 1 and stub_run_dispatch == []
    db_session.refresh(sched)
    assert sched.last_run_at is None
    assert (sched.last_skipped_at, sched.last_skip_reason) == (NOW, "imported_suite")


def test_a_later_run_keeps_the_last_skip_and_a_later_skip_keeps_the_last_run(
    db_session: Any, stub_run_dispatch: list[str]
) -> None:
    suite = _suite(db_session, target={"table": "ORDERS"})
    sched = _schedule(db_session, suite, cron="0 * * * *", next_run_at=NOW)
    earlier = _inflight(db_session, suite, status="running", triggered_by="manual:x")
    tasks._dispatch_due_schedules(db_session, now=NOW)

    earlier.status = "succeeded"
    db_session.commit()
    fired = NOW + timedelta(hours=1)
    assert tasks._dispatch_due_schedules(db_session, now=fired)["dispatched"] == 1
    db_session.refresh(sched)
    assert sched.last_run_at == fired
    assert (sched.last_skipped_at, sched.last_skip_reason) == (NOW, "run_in_flight")

    suite.target = {}
    db_session.commit()
    broken = NOW + timedelta(hours=2)
    assert tasks._dispatch_due_schedules(db_session, now=broken)["skipped_target"] == 1
    db_session.refresh(sched)
    assert sched.last_run_at == fired
    assert (sched.last_skipped_at, sched.last_skip_reason) == (broken, "invalid_target")


def test_no_backfill_fires_once_for_long_gap(db_session: Any, stub_run_dispatch: list[str]) -> None:
    """An hourly schedule whose next_run_at is hours stale fires exactly once and
    advances to the next *future* hour — not one run per missed slot.
    """
    suite = _suite(db_session, target={"table": "ORDERS"})
    sched = _schedule(db_session, suite, cron="0 * * * *", next_run_at=NOW - timedelta(hours=5))

    summary = tasks._dispatch_due_schedules(db_session, now=NOW)

    assert summary["dispatched"] == 1
    assert (
        db_session.scalar(select(func.count()).select_from(Run).where(Run.suite_id == suite.id))
        == 1
    )
    db_session.refresh(sched)
    assert sched.next_run_at == datetime(2026, 6, 15, 13, 0, tzinfo=UTC)  # next future hour


def test_impossible_cron_disables_schedule_without_crashing(
    db_session: Any, stub_run_dispatch: list[str]
) -> None:
    """A schedule whose stored cron can never fire (Feb 30 — reachable only via a
    direct DB write that bypassed create-time validation) must disable itself, not
    crash the whole dispatch tick and hot-loop every minute.
    """
    suite = _suite(db_session, target={"table": "ORDERS"})
    sched = _schedule(db_session, suite, cron="0 0 30 2 *", next_run_at=NOW - timedelta(minutes=1))

    summary = tasks._dispatch_due_schedules(db_session, now=NOW)  # must not raise

    assert summary["disabled"] == 1 and summary["dispatched"] == 0
    assert _runs(db_session, suite.id) == []
    assert stub_run_dispatch == []
    db_session.refresh(sched)
    assert sched.enabled is False  # taken out of the due set so it can't hot-loop
    assert sched.last_run_at is None and sched.last_skipped_at is None  # turned off, not skipped


def test_a_disabled_schedule_tells_the_suite_s_audience(
    db_session: Any, stub_run_dispatch: list[str]
) -> None:
    """Turning the schedule off is not enough: whoever relies on it has to hear that it stopped
    (a croniter upgrade can make a stored expression never fire)."""
    from backend.app.api.v1.notification_feed import _to_read

    suite = _suite(db_session, target={"table": "ORDERS"})
    _schedule(db_session, suite, cron="0 0 30 2 *", next_run_at=NOW - timedelta(minutes=1))

    tasks._dispatch_due_schedules(db_session, now=NOW)

    entries = list(
        db_session.scalars(select(Notification).where(Notification.suite_id == suite.id))
    )
    assert suite.created_by in {e.user_id for e in entries}
    entry = next(e for e in entries if e.user_id == suite.created_by)
    assert entry.run_id is None and entry.severity == "error"
    assert "turned off" in entry.title and "'0 0 30 2 *' (UTC)" in entry.body
    # The feed keeps the suite link: only a run's link is withheld once the run is gone.
    assert _to_read(entry, None).deep_link == f"/suites/{suite.id}"


def test_two_stopped_schedules_make_one_entry_per_recipient(
    db_session: Any, stub_run_dispatch: list[str]
) -> None:
    suite = _suite(db_session, target={"table": "ORDERS"})
    for cron in ("0 0 30 2 *", "0 0 31 4 *"):
        _schedule(db_session, suite, cron=cron, next_run_at=NOW - timedelta(minutes=1))

    tasks._dispatch_due_schedules(db_session, now=NOW)

    entries = list(
        db_session.scalars(
            select(Notification).where(
                Notification.suite_id == suite.id, Notification.user_id == suite.created_by
            )
        )
    )
    assert len(entries) == 1
    assert "2 schedules" in entries[0].title
    assert "'0 0 30 2 *'" in entries[0].body and "'0 0 31 4 *'" in entries[0].body


def test_a_failed_notification_still_disables_the_schedule(
    db_session: Any, stub_run_dispatch: list[str], monkeypatch: Any
) -> None:
    """A database error inside the feed write aborts only its savepoint; the disable commits."""
    from sqlalchemy import text

    from backend.app.services import notification_feed_service

    def _fails_in_the_database(session: Any, **_: object) -> int:
        session.execute(text("SELECT 1 / 0"))
        return 0

    monkeypatch.setattr(
        notification_feed_service, "record_schedule_disabled", _fails_in_the_database
    )
    suite = _suite(db_session, target={"table": "ORDERS"})
    sched = _schedule(db_session, suite, cron="0 0 30 2 *", next_run_at=NOW - timedelta(minutes=1))

    summary = tasks._dispatch_due_schedules(db_session, now=NOW)

    assert summary["disabled"] == 1
    db_session.refresh(sched)
    assert sched.enabled is False
    assert db_session.scalar(select(Notification).where(Notification.suite_id == suite.id)) is None


def test_broker_failure_marks_run_failed(db_session: Any, monkeypatch: Any) -> None:
    """If the broker is unreachable at dispatch, the queued run is driven to
    `failed` (never left stuck queued) and the outcome is counted.
    """
    from backend.app.services import run_dispatch

    def _boom(_run_id: object) -> str:
        raise RuntimeError("broker down")

    monkeypatch.setattr(run_dispatch, "dispatch_run", _boom)

    suite = _suite(db_session, target={"table": "ORDERS"})
    _schedule(db_session, suite, next_run_at=NOW - timedelta(minutes=1))

    summary = tasks._dispatch_due_schedules(db_session, now=NOW)

    assert summary["dispatch_failed"] == 1
    runs = _runs(db_session, suite.id)
    assert len(runs) == 1
    assert runs[0].status == "failed"
    assert runs[0].finished_at is not None


# --- #2643: one in-flight scheduled run per suite -------------------------------------


def _inflight(db_session: Any, suite: Suite, *, status: str, triggered_by: str) -> Run:
    run = Run(suite_id=suite.id, status=status, triggered_by=triggered_by)
    db_session.add(run)
    db_session.commit()
    return run


@pytest.mark.parametrize("status", ["queued", "running"])
def test_a_tick_skips_a_suite_whose_earlier_run_is_still_in_flight(
    db_session: Any, stub_run_dispatch: list[str], status: str
) -> None:
    suite = _suite(db_session, target={"table": "ORDERS"})
    sched = _schedule(db_session, suite, next_run_at=NOW - timedelta(minutes=1))
    earlier = _inflight(db_session, suite, status=status, triggered_by=f"schedule:{sched.id}")

    summary = tasks._dispatch_due_schedules(db_session, now=NOW)

    assert summary["due"] == 1
    assert summary["dispatched"] == 0 and summary["skipped_overlap"] == 1
    assert [r.id for r in _runs(db_session, suite.id)] == [earlier.id]
    assert stub_run_dispatch == []
    db_session.refresh(sched)
    assert sched.next_run_at > NOW  # still advanced: the tick is spent, not deferred
    assert sched.last_run_at is None  # it did not fire
    assert (sched.last_skipped_at, sched.last_skip_reason) == (NOW, "run_in_flight")


@pytest.mark.parametrize("status", ["succeeded", "failed", "cancelled"])
def test_a_finished_earlier_run_does_not_hold_the_next_tick(
    db_session: Any, stub_run_dispatch: list[str], status: str
) -> None:
    suite = _suite(db_session, target={"table": "ORDERS"})
    sched = _schedule(db_session, suite, next_run_at=NOW - timedelta(minutes=1))
    _inflight(db_session, suite, status=status, triggered_by=f"schedule:{sched.id}")

    summary = tasks._dispatch_due_schedules(db_session, now=NOW)

    assert summary["dispatched"] == 1 and summary["skipped_overlap"] == 0
    assert len(_runs(db_session, suite.id)) == 2


@pytest.mark.parametrize("trigger", ["manual:{owner}", "adf:pipe:run-1"])
def test_any_in_flight_run_holds_the_tick_whatever_started_it(
    db_session: Any, stub_run_dispatch: list[str], trigger: str
) -> None:
    """The guard is on the suite, not the schedule: a run someone started by hand, or a
    pipeline triggered, reads the same table the tick would."""
    suite = _suite(db_session, target={"table": "ORDERS"})
    _schedule(db_session, suite, next_run_at=NOW - timedelta(minutes=1))
    _inflight(db_session, suite, status="running", triggered_by=trigger.format(owner=uuid.uuid4()))

    summary = tasks._dispatch_due_schedules(db_session, now=NOW)

    assert summary["skipped_overlap"] == 1
    assert len(_runs(db_session, suite.id)) == 1


def test_two_schedules_of_one_suite_due_together_fire_one_run(
    db_session: Any, stub_run_dispatch: list[str]
) -> None:
    suite = _suite(db_session, target={"table": "ORDERS"})
    first = _schedule(db_session, suite, next_run_at=NOW - timedelta(minutes=2))
    second = _schedule(db_session, suite, next_run_at=NOW - timedelta(minutes=1))

    summary = tasks._dispatch_due_schedules(db_session, now=NOW)

    assert summary["due"] == 2
    assert summary["dispatched"] == 1 and summary["skipped_overlap"] == 1
    runs = _runs(db_session, suite.id)
    assert [r.triggered_by for r in runs] == [f"schedule:{first.id}"]  # the longest overdue
    for sched in (first, second):
        db_session.refresh(sched)
        assert sched.next_run_at > NOW
    assert first.last_run_at == NOW and second.last_run_at is None


def test_other_suites_still_fire_beside_a_held_one(
    db_session: Any, stub_run_dispatch: list[str]
) -> None:
    held = _suite(db_session, target={"table": "ORDERS"})
    free = _suite(db_session, target={"table": "ORDERS"})
    _schedule(db_session, held, next_run_at=NOW - timedelta(minutes=1))
    _schedule(db_session, free, next_run_at=NOW - timedelta(minutes=1))
    _inflight(db_session, held, status="queued", triggered_by="schedule:x")

    summary = tasks._dispatch_due_schedules(db_session, now=NOW)

    assert summary["dispatched"] == 1 and summary["skipped_overlap"] == 1
    assert len(_runs(db_session, free.id)) == 1
