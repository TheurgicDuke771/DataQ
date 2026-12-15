"""Hash-chain tamper-evidence — ADR 0041 §9 / #1460."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest
from sqlalchemy import Table, delete, select, update
from sqlalchemy import event as sa_event
from sqlalchemy.orm import Session, sessionmaker

from backend.app.db.models import AuditChainCheckpoint, AuditChainState, AuditEvent, User
from backend.app.services import audit_chain, audit_service
from backend.tests.support.scratch_db import scratch_session as _scratch_session

_SCRATCH_DB = "dataq_audit_chain_scratch"


@pytest.fixture
def scratch_session() -> Iterator[Session]:
    """A dedicated, single-use database — for the two tests below that write
    directly to `AuditChainState`'s singleton row. `db_session`'s
    savepoint-rollback isolation is otherwise sufficient; these two are moved
    off the shared table anyway so a corrupted head (e.g. `test_probe_e2e`'s
    real-broker E2E, which commits for real against the same CI database) is
    isolated from what these tests assert about a dangling pointer, rather
    than compounding it.
    """
    tables = [
        cast(Table, User.__table__),
        cast(Table, AuditEvent.__table__),
        cast(Table, AuditChainState.__table__),
        cast(Table, AuditChainCheckpoint.__table__),
    ]
    with _scratch_session(_SCRATCH_DB, tables=tables) as session:
        yield session


def _record(session: Any, *, suffix: str = "") -> AuditEvent:
    return audit_service.record(
        session,
        action=f"check.update{suffix}",
        entity_type="check",
        entity_id=uuid.uuid4(),
        actor=None,
        actor_kind="webhook",
    )


def test_two_events_in_one_commit_chain_onto_each_other(db_session: Any) -> None:
    """`record()` itself never flushes — the chain is built by the `before_commit`
    hook, right before this session's own commit.
    """
    first = _record(db_session, suffix=".a")
    second = _record(db_session, suffix=".b")
    assert first.row_hash is None and second.row_hash is None  # not yet — pre-commit

    db_session.commit()

    assert first.row_hash is not None
    assert second.row_hash is not None
    assert second.prev_hash == first.row_hash
    state = db_session.get(AuditChainState, 1)
    assert state is not None
    assert state.head_hash == second.row_hash
    assert state.head_event_id == second.id


def test_a_later_commit_chains_onto_the_earlier_ones_head(db_session: Any) -> None:
    _record(db_session)
    db_session.commit()
    state_after_first = db_session.get(AuditChainState, 1)
    assert state_after_first is not None
    head_after_first = state_after_first.head_hash

    third = _record(db_session)
    db_session.commit()

    assert third.prev_hash == head_after_first


def test_verify_chain_reports_ok_on_an_untampered_chain(db_session: Any) -> None:
    """Counts are deltas, not absolutes: `audit_events` is shared, whole-process
    state (ADR 0041 §9's own design — one chain over the whole table), and other
    tests in the same run legitimately commit real rows outside this test's
    transaction. `result.ok` is the property actually under test here.
    """
    baseline = audit_chain.verify_chain(db_session)
    assert baseline.ok, baseline.first_break

    _record(db_session)
    _record(db_session)
    db_session.commit()

    result = audit_chain.verify_chain(db_session)

    assert result.ok
    assert result.first_break is None
    assert result.verified_count == baseline.verified_count + 2


def test_verify_chain_catches_a_direct_row_mutation(db_session: Any) -> None:
    """The scenario the whole feature exists for: someone edits a row directly,
    bypassing the app entirely.
    """
    event = _record(db_session)
    db_session.commit()

    event.after = {"tampered": True}
    db_session.commit()

    result = audit_chain.verify_chain(db_session)

    assert not result.ok
    assert result.first_break is not None
    assert result.first_break.event_id == event.id


def test_a_dangling_head_pointer_blames_the_row_it_named(scratch_session: Session) -> None:
    """The chain head points at a hash no live row carries — a row was deleted
    outside the documented retention path (no checkpoint), or the state row
    itself was edited directly. The blamed row (`head_event_id`) still exists,
    just under a different `row_hash` than the head claims.
    """
    event = _record(scratch_session)
    scratch_session.commit()

    state = scratch_session.get(AuditChainState, 1)
    assert state is not None
    state.head_hash = "0" * 64  # a hash no row carries
    scratch_session.commit()

    result = audit_chain.verify_chain(scratch_session)

    assert not result.ok
    assert result.first_break is not None
    assert result.first_break.event_id == event.id
    assert result.first_break.actual_prev_hash is None


def test_a_dangling_head_pointer_with_no_row_left_to_blame(scratch_session: Session) -> None:
    """Both the head hash AND the row it names are gone — still a break, just
    one with no row left to read `occurred_at` from.
    """
    state = AuditChainState(id=1, head_hash="0" * 64, head_event_id=uuid.uuid4())
    scratch_session.add(state)
    scratch_session.commit()

    result = audit_chain.verify_chain(scratch_session)

    assert not result.ok
    assert result.first_break is not None
    assert result.first_break.event_id == state.head_event_id
    assert result.first_break.occurred_at is None


def test_a_row_with_no_hash_is_reported_as_legacy_not_a_break(db_session: Any) -> None:
    """A row written before the chain shipped (`row_hash IS NULL`, never
    backfilled) must never be silently counted as verified OR flagged as tampered
    — it is a third, honestly-reported state.
    """
    baseline = audit_chain.verify_chain(db_session)
    assert baseline.ok, baseline.first_break

    legacy = AuditEvent(
        action_class="config",
        action="check.update",
        entity_type="check",
        entity_id=uuid.uuid4(),
        actor_kind="webhook",
    )
    db_session.add(legacy)
    db_session.flush()  # bypasses the before_commit hook's `row_hash is None` pending scan
    legacy.row_hash = None
    db_session.commit()

    result = audit_chain.verify_chain(db_session)

    assert result.unverifiable_legacy_count == baseline.unverifiable_legacy_count + 1
    assert result.verified_count == baseline.verified_count  # not counted as verified either
    assert result.ok  # no hashed rows to break


def test_verify_chain_accepts_a_documented_checkpoint_boundary(db_session: Any) -> None:
    """`verify_chain`'s side of the retention-purge contract, tested in
    isolation from `write_purge_checkpoint`'s row-selection query: a checkpoint
    naming this row as `first_surviving_event_id`, with `last_deleted_row_hash`
    equal to whatever this row's REAL `prev_hash` already is, must let the walk
    treat that link as legitimate rather than a break — regardless of what that
    `prev_hash` value actually is, since `audit_events` is shared, whole-process
    state (ADR 0041 §9) and this row's true predecessor may be another test's
    real commit, not one this test controls.

    `write_purge_checkpoint`'s OWN row-selection (picking the right
    `last_deleted`/`first_surviving` pair by chain link) is covered on an
    isolated throwaway database in `tests/db/test_audit_retention_privileges.py`;
    ambient events in the shared one would make it flaky here.
    """
    survivor = _record(db_session, suffix=".survivor")
    db_session.commit()
    # The REAL predecessor this session sees right now — whatever committed
    # before it, from any test.
    real_predecessor_hash = survivor.prev_hash

    checkpoint = AuditChainCheckpoint(
        cutoff=datetime.now(UTC),
        deleted_count=1,
        last_deleted_event_id=uuid.uuid4(),
        last_deleted_row_hash=real_predecessor_hash,
        first_surviving_event_id=survivor.id,
        anchored=False,
    )
    db_session.add(checkpoint)
    db_session.commit()

    result = audit_chain.verify_chain(db_session)

    assert result.ok, result.first_break


def test_purge_checkpoint_resets_the_head_when_nothing_survives(
    scratch_session: Session,
) -> None:
    """A cutoff past every existing row's `occurred_at` deletes the current
    chain head too — a real scenario (an idle workspace, or an admin lowering
    `AUDIT_RETENTION_DAYS`). Left unhandled, `AuditChainState` would keep
    pointing at a row about to be deleted, and every later `verify_chain` call
    would report a dangling-pointer break for an ordinary, documented purge
    (the review finding this test locks in). A future cutoff resets the WHOLE
    table's head — an isolated database, not the shared one, is the only safe
    place to do that.
    """
    _record(scratch_session, suffix=".about-to-be-the-head")
    scratch_session.commit()

    future_cutoff = datetime.now(UTC) + timedelta(days=1)
    checkpoint = audit_chain.write_purge_checkpoint(scratch_session, cutoff=future_cutoff)
    assert checkpoint is not None
    assert checkpoint.first_surviving_event_id is None
    scratch_session.commit()

    state = scratch_session.get(AuditChainState, 1)
    assert state is not None
    assert state.head_hash is None
    assert state.head_event_id is None
    scratch_session.execute(delete(AuditEvent))  # the purge this checkpoint announces
    scratch_session.commit()

    result = audit_chain.verify_chain(scratch_session)
    assert result.ok, result.first_break
    assert result.chain_head_hash is None


def test_purge_checkpoint_is_none_when_nothing_is_older_than_cutoff(db_session: Any) -> None:
    _record(db_session)
    db_session.commit()

    checkpoint = audit_chain.write_purge_checkpoint(
        db_session, cutoff=datetime.now(UTC) - timedelta(days=365)
    )

    assert checkpoint is None
    assert db_session.query(AuditChainCheckpoint).count() == 0


def test_an_event_flushed_before_commit_is_still_chained(db_session: Any) -> None:
    """An autoflush (any query after `record`) or an explicit flush moves the
    event out of `session.new`; the hook must still hash it (#1920)."""
    first = _record(db_session, suffix="-a")
    db_session.flush()
    second = _record(db_session, suffix="-b")
    db_session.execute(select(AuditEvent.id)).all()  # autoflush
    db_session.commit()
    assert first.row_hash is not None
    assert second.row_hash is not None
    assert second.prev_hash == first.row_hash


# ── a long chain is walked in batches (#1597) ────────────────────────────────


def _full_row_selects(session: Any, call: Any) -> int:
    """How many statements read whole audit rows (their `before`/`after` payloads)."""
    from sqlalchemy import event

    seen: list[str] = []

    def before(_conn: Any, _cursor: Any, statement: str, *_rest: Any) -> None:
        if statement.startswith("SELECT") and "audit_events.after" in statement:
            seen.append(statement)

    event.listen(session.get_bind(), "before_cursor_execute", before)
    try:
        call()
    finally:
        event.remove(session.get_bind(), "before_cursor_execute", before)
    return len(seen)


def test_a_chain_longer_than_a_batch_verifies_in_batches(
    scratch_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(audit_chain, "_WALK_BATCH", 4)
    for _ in range(25):
        _record(scratch_session)
    scratch_session.commit()

    queries = _full_row_selects(scratch_session, lambda: audit_chain.verify_chain(scratch_session))

    result = audit_chain.verify_chain(scratch_session)
    assert result.ok and result.verified_count == 25
    # 25 rows in batches of 4 is 7 reads of rows, plus one that finds no `access` rows: not one
    # read of everything, and not one per row.
    assert queries == 8


def test_a_row_edited_in_the_middle_of_a_batch_is_found(
    scratch_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(audit_chain, "_WALK_BATCH", 4)
    events = [_record(scratch_session) for _ in range(13)]
    scratch_session.commit()
    events[9].after = {"tampered": True}  # neither the first nor the last of its batch
    scratch_session.commit()

    result = audit_chain.verify_chain(scratch_session)

    assert not result.ok
    assert result.first_break is not None and result.first_break.event_id == events[9].id
    # The walk goes newest-first, so everything after the edited row was verified before it.
    assert result.verified_count == 3


def test_an_in_order_chain_holds_nothing_back(scratch_session: Session) -> None:
    """One commit each: events of one transaction share `now()`, so their read order is by id."""
    for _ in range(30):
        _record(scratch_session)
        scratch_session.commit()
    rows = audit_chain._ChainRows(scratch_session, batch=5)
    state = scratch_session.get(AuditChainState, 1)
    assert state is not None and state.head_hash is not None

    held: list[int] = []
    current: str | None = state.head_hash
    while current is not None:
        link = rows.get(current)
        assert link is not None
        held.append(len(rows._held))
        current = link.prev_hash

    assert len(held) == 30
    assert max(held) == 0  # each row read is the one the walk wants next


# ── what the batched walk does when the table changes under it (#1597) ───────


def test_a_row_deleted_since_the_links_were_read_is_a_dangling_pointer_not_a_crash(
    scratch_session: Session,
) -> None:
    for _ in range(6):
        _record(scratch_session)
    scratch_session.commit()
    rows = audit_chain._ChainRows(scratch_session, batch=3)
    state = scratch_session.get(AuditChainState, 1)
    assert state is not None and state.head_hash is not None
    head = scratch_session.scalars(
        select(AuditEvent).where(AuditEvent.row_hash == state.head_hash)
    ).one()
    scratch_session.delete(head)  # purged between the links read and the row read
    scratch_session.flush()

    assert rows.get(state.head_hash) is None


def test_a_break_that_comes_from_the_table_changing_mid_walk_is_not_reported(
    scratch_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first pass can see a purge or a scrub half-done and call it tampering; the second
    walk sees it finished. A real edit is there both times (the tamper test above)."""
    _record(scratch_session)
    scratch_session.commit()
    real = audit_chain._verify_chain_once
    walks: list[int] = []

    def flaky(session: Session, **kw: Any) -> audit_chain.ChainVerification:
        walks.append(1)
        result = real(session, **kw)
        if len(walks) == 1:  # the first pass trips over a row that was there a moment ago
            return audit_chain.ChainVerification(
                verified_count=0,
                unverifiable_legacy_count=0,
                chain_head_hash=result.chain_head_hash,
                first_break=audit_chain.ChainBreak(uuid.uuid4(), None, "h", None),
            )
        return result

    monkeypatch.setattr(audit_chain, "_verify_chain_once", flaky)

    result = audit_chain.verify_chain(scratch_session)

    assert result.ok and len(walks) == 2


def test_a_real_break_is_reported_after_the_second_walk_finds_it_too(
    scratch_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    event = _record(scratch_session)
    scratch_session.commit()
    event.after = {"tampered": True}
    scratch_session.commit()
    real = audit_chain._verify_chain_once
    walks: list[int] = []

    def counting(session: Session, **kw: Any) -> audit_chain.ChainVerification:
        walks.append(1)
        return real(session, **kw)

    monkeypatch.setattr(audit_chain, "_verify_chain_once", counting)

    result = audit_chain.verify_chain(scratch_session)

    assert not result.ok and result.first_break is not None
    assert result.first_break.event_id == event.id and len(walks) == 2


def test_an_intact_chain_is_walked_once(
    scratch_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    _record(scratch_session)
    scratch_session.commit()
    real = audit_chain._verify_chain_once
    walks: list[int] = []

    def counting(session: Session, **kw: Any) -> audit_chain.ChainVerification:
        walks.append(1)
        return real(session, **kw)

    monkeypatch.setattr(audit_chain, "_verify_chain_once", counting)

    assert audit_chain.verify_chain(scratch_session).ok
    assert len(walks) == 1


def test_a_batch_of_zero_is_refused(scratch_session: Session) -> None:
    with pytest.raises(ValueError, match="at least one"):
        audit_chain._ChainRows(scratch_session, batch=0)
    with pytest.raises(ValueError, match="at least one"):
        audit_chain._ChainRows(scratch_session, window=0)


# ── the paged walk against a hostile or moving table (#2821) ─────────────────


def _second_session(session: Session) -> Session:
    return sessionmaker(bind=session.get_bind())()


def test_an_empty_chain_verifies_as_empty(scratch_session: Session) -> None:
    result = audit_chain.verify_chain(scratch_session)

    assert result.ok
    assert (result.verified_count, result.unverifiable_legacy_count) == (0, 0)
    assert result.chain_head_hash is None


@pytest.mark.parametrize(("edited", "verified"), [(8, 3), (7, 4)])
def test_a_row_edited_at_a_page_boundary_is_found(
    scratch_session: Session, monkeypatch: pytest.MonkeyPatch, edited: int, verified: int
) -> None:
    """Pages of 4, newest first: rows 11-8 then 7-4. Row 8 ends the first page, row 7 starts the
    second."""
    monkeypatch.setattr(audit_chain, "_WALK_BATCH", 4)
    events = [_record(scratch_session) for _ in range(12)]
    scratch_session.commit()
    events[edited].after = {"tampered": True}
    scratch_session.commit()

    result = audit_chain.verify_chain(scratch_session)

    assert result.first_break is not None and result.first_break.event_id == events[edited].id
    assert result.verified_count == verified


def test_a_row_deleted_from_the_middle_breaks_at_the_row_that_names_it(
    scratch_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(audit_chain, "_WALK_BATCH", 4)
    events = [_record(scratch_session) for _ in range(10)]
    scratch_session.commit()
    gone = events[5].row_hash
    scratch_session.execute(delete(AuditEvent).where(AuditEvent.id == events[5].id))
    scratch_session.commit()

    result = audit_chain.verify_chain(scratch_session)

    assert result.first_break is not None
    assert result.first_break.event_id == events[6].id
    assert (result.first_break.expected_prev_hash, result.first_break.actual_prev_hash) == (
        gone,
        None,
    )
    assert result.verified_count == 4


def test_a_link_spliced_past_a_row_is_a_break(scratch_session: Session) -> None:
    events = [_record(scratch_session) for _ in range(6)]
    scratch_session.commit()
    scratch_session.execute(
        update(AuditEvent)
        .where(AuditEvent.id == events[4].id)
        .values(prev_hash=events[2].row_hash)  # skip row 3
    )
    scratch_session.commit()

    result = audit_chain.verify_chain(scratch_session)

    assert result.first_break is not None and result.first_break.event_id == events[4].id


def test_a_copy_of_a_row_under_its_hash_is_a_break_whichever_the_table_returns_first(
    scratch_session: Session,
) -> None:
    """The copy cannot recompute (its id is hashed), but a walk that happened to pick the
    original would pass it by. Touching the original moves it behind the copy in the heap."""
    events = [_record(scratch_session) for _ in range(5)]
    scratch_session.commit()
    original = events[2]
    copy_id = uuid.uuid4()
    scratch_session.add(
        AuditEvent(
            id=copy_id,
            occurred_at=original.occurred_at,
            action_class=original.action_class,
            action=original.action,
            entity_type=original.entity_type,
            entity_id=original.entity_id,
            actor_kind=original.actor_kind,
            after={"forged": True},
            prev_hash=original.prev_hash,
            row_hash=original.row_hash,
        )
    )
    scratch_session.commit()
    scratch_session.execute(
        update(AuditEvent).where(AuditEvent.id == original.id).values(scrubbed_at=None)
    )
    scratch_session.commit()

    result = audit_chain.verify_chain(scratch_session)

    assert result.first_break is not None and result.first_break.event_id == copy_id
    assert result.verified_count == 2


def test_a_copy_is_a_break_even_past_the_duplicates_the_walk_holds(
    scratch_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """More duplicated hashes than the walk holds: the copy it reaches is still checked."""
    monkeypatch.setattr(audit_chain, "_DUPLICATES_HELD", 0)
    events = [_record(scratch_session) for _ in range(5)]
    scratch_session.commit()
    original = events[2]
    # Sorted after the original, so a walk that only fetched one row per hash gets the original.
    copy_id = uuid.UUID(int=0)
    scratch_session.add(
        AuditEvent(
            id=copy_id,
            occurred_at=original.occurred_at,
            action_class=original.action_class,
            action=original.action,
            entity_type=original.entity_type,
            entity_id=original.entity_id,
            actor_kind=original.actor_kind,
            after={"forged": True},
            prev_hash=original.prev_hash,
            row_hash=original.row_hash,
        )
    )
    scratch_session.commit()

    result = audit_chain.verify_chain(scratch_session)

    assert result.first_break is not None and result.first_break.event_id == copy_id
    assert result.verified_count == 2


def test_a_chain_out_of_time_order_beyond_the_window_still_verifies(
    scratch_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A transaction that began first and committed last is the head, with the oldest
    `occurred_at`: every other row is read before it, more than the window holds."""
    monkeypatch.setattr(audit_chain, "_WALK_BATCH", 2)
    monkeypatch.setattr(audit_chain, "_WALK_WINDOW", 2)
    slow = _second_session(scratch_session)
    try:
        slow.execute(select(1))  # its transaction, and so its `now()`, starts here
        for _ in range(10):
            _record(scratch_session)
            scratch_session.commit()
        late = _record(slow)
        slow.commit()
        late_id = late.id
    finally:
        slow.close()
    state = scratch_session.get(AuditChainState, 1)
    assert state is not None and state.head_event_id == late_id

    result = audit_chain.verify_chain(scratch_session)

    assert result.ok, result.first_break
    assert result.verified_count == 11


def test_rows_committed_while_the_walk_runs_do_not_break_it(
    scratch_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One from a transaction that began before the walk (an `occurred_at` inside the pages still
    to read), one that began after it; neither is behind the head the walk started from."""
    monkeypatch.setattr(audit_chain, "_WALK_BATCH", 3)
    for _ in range(12):
        _record(scratch_session)
    scratch_session.commit()
    early = _second_session(scratch_session)
    late = _second_session(scratch_session)
    early.execute(select(1))
    pages: list[str] = []

    def append_after_the_first_page(_c: Any, _cur: Any, statement: str, *_rest: Any) -> None:
        if "audit_events.after" not in statement:
            return
        pages.append(statement)
        if len(pages) == 2:
            _record(early)
            early.commit()
            _record(late)
            late.commit()

    bind = scratch_session.get_bind()
    sa_event.listen(bind, "after_cursor_execute", append_after_the_first_page)
    try:
        result = audit_chain.verify_chain(scratch_session)
    finally:
        sa_event.remove(bind, "after_cursor_execute", append_after_the_first_page)
        early.close()
        late.close()

    assert result.ok, result.first_break
    assert result.verified_count == 12
    assert audit_chain.verify_chain(scratch_session).verified_count == 14


def test_a_loop_of_links_stops_as_a_break(scratch_session: Session) -> None:
    """Two rows pointing at each other, each vouched for by a forged scrub claim, would walk
    forever: the walk stops once it has verified more links than there are hashed rows."""
    first = _record(scratch_session)
    second = _record(scratch_session)
    scratch_session.commit()
    looped = audit_chain.compute_row_hash(first, second.row_hash)
    audit_service.record(
        scratch_session,
        action=audit_chain.SCRUB_ACTION,
        entity_type=audit_chain.SCRUB_ENTITY_TYPE,
        entity_id=first.id,
        actor=None,
        actor_kind="webhook",
        after={"target_row_hash": first.row_hash, "residual_hash": looped},
    )
    scratch_session.commit()
    scratch_session.execute(
        update(AuditEvent).where(AuditEvent.id == first.id).values(prev_hash=second.row_hash)
    )
    scratch_session.commit()

    result = audit_chain.verify_chain(scratch_session)

    assert result.first_break is not None and result.first_break.event_id == second.id
    assert result.verified_count == 3


def test_positions_are_kept_for_the_tracked_hashes_only(scratch_session: Session) -> None:
    events = [_record(scratch_session) for _ in range(5)]
    scratch_session.commit()
    assert events[1].row_hash is not None

    result = audit_chain.verify_chain(scratch_session, track={events[1].row_hash, "f" * 64})

    assert result.positions == {events[1].row_hash: 3}


# ── hashed rows the walk never reaches (#2969) ───────────────────────────────


def _forge(session: Session, *, prev_hash: str | None, age_days: float = 0) -> AuditEvent:
    """A row written beside the chain by someone with write access: its hash is self-consistent,
    but the head does not move."""
    forged = AuditEvent(
        id=uuid.uuid4(),
        occurred_at=datetime.now(UTC) - timedelta(days=age_days),
        action_class="config",
        action="check.update",
        entity_type="check",
        entity_id=uuid.uuid4(),
        actor_kind="user",
    )
    forged.prev_hash = prev_hash
    forged.row_hash = audit_chain.compute_row_hash(forged, prev_hash)
    session.add(forged)
    session.commit()
    return forged


def _chain_of(session: Session, count: int) -> list[AuditEvent]:
    events = [_record(session) for _ in range(count)]
    session.commit()
    return events


def test_a_forked_row_is_reported(scratch_session: Session) -> None:
    events = _chain_of(scratch_session, 4)
    forged = _forge(scratch_session, prev_hash=events[1].row_hash)

    result = audit_chain.verify_chain(scratch_session)

    assert not result.ok
    assert result.first_break is None
    assert (result.verified_count, result.unreached_count) == (4, 1)
    assert result.unreached_event_ids == (forged.id,)


def test_every_row_of_a_branch_is_named_newest_first(scratch_session: Session) -> None:
    _chain_of(scratch_session, 3)
    root = _forge(scratch_session, prev_hash="0" * 64)
    tip = _forge(scratch_session, prev_hash=root.row_hash)

    result = audit_chain.verify_chain(scratch_session)

    assert result.unreached_count == 2
    assert result.unreached_event_ids == (tip.id, root.id)


@pytest.mark.parametrize("hashes", [{"a": "a"}, {"a": "b", "b": "a"}], ids=["self", "pair"])
def test_unreached_rows_that_loop_are_still_named(
    scratch_session: Session, hashes: dict[str, str]
) -> None:
    _chain_of(scratch_session, 2)
    forged = set()
    for row_hash, prev_hash in hashes.items():
        row = _forge(scratch_session, prev_hash=prev_hash * 64)
        scratch_session.execute(
            update(AuditEvent).where(AuditEvent.id == row.id).values(row_hash=row_hash * 64)
        )
        forged.add(row.id)
    scratch_session.commit()

    result = audit_chain.verify_chain(scratch_session)

    assert result.unreached_count == len(forged)
    assert set(result.unreached_event_ids) == forged


def test_an_unhashed_row_after_a_stray_one_does_not_hide_it(scratch_session: Session) -> None:
    _chain_of(scratch_session, 2)
    stray = _forge(scratch_session, prev_hash=None)
    cover = _forge(scratch_session, prev_hash=stray.row_hash)
    scratch_session.execute(
        update(AuditEvent).where(AuditEvent.id == cover.id).values(row_hash=None)
    )
    scratch_session.commit()

    assert audit_chain.verify_chain(scratch_session).unreached_event_ids == (stray.id,)


def test_a_row_reached_by_lookup_is_not_named_when_the_stream_gets_to_it(
    scratch_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The late commit's `occurred_at` is the oldest, so it is looked up, then read again."""
    monkeypatch.setattr(audit_chain, "_WALK_BATCH", 2)
    monkeypatch.setattr(audit_chain, "_WALK_WINDOW", 2)
    slow = _second_session(scratch_session)
    try:
        slow.execute(select(1))
        _chain_of(scratch_session, 6)
        _record(slow)
        slow.commit()
    finally:
        slow.close()
    stray = _forge(scratch_session, prev_hash=None)

    result = audit_chain.verify_chain(scratch_session)

    assert (result.verified_count, result.unreached_count) == (7, 1)
    assert result.unreached_event_ids == (stray.id,)


def test_an_event_committed_during_the_walk_is_not_named_as_unreached(
    scratch_session: Session,
) -> None:
    events = _chain_of(scratch_session, 3)
    stray = _forge(scratch_session, prev_hash=events[0].row_hash)
    other = _second_session(scratch_session)
    added: list[uuid.UUID] = []

    def append_after_the_count(_c: Any, _cur: Any, statement: str, *_rest: Any) -> None:
        if "count(" in statement and "head_hash" in statement:
            event = _record(other)
            other.commit()
            added.append(event.id)

    bind = scratch_session.get_bind()
    sa_event.listen(bind, "after_cursor_execute", append_after_the_count)
    try:
        result = audit_chain.verify_chain(scratch_session)
    finally:
        sa_event.remove(bind, "after_cursor_execute", append_after_the_count)
        other.close()

    assert len(added) == 2  # one per walk
    assert result.unreached_count == 1
    assert result.unreached_event_ids == (stray.id,)


def test_the_count_is_exact_when_the_named_rows_are_capped(
    scratch_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(audit_chain, "MAX_UNREACHED_REPORTED", 2)
    _chain_of(scratch_session, 2)
    for _ in range(3):
        _forge(scratch_session, prev_hash=None)

    result = audit_chain.verify_chain(scratch_session)

    assert result.unreached_count == 3
    assert len(result.unreached_event_ids) == 2


def test_hashed_rows_without_a_head_are_not_an_empty_chain(scratch_session: Session) -> None:
    _chain_of(scratch_session, 2)
    state = scratch_session.get(AuditChainState, 1)
    assert state is not None
    state.head_hash = None
    state.head_event_id = None
    scratch_session.commit()

    result = audit_chain.verify_chain(scratch_session)

    assert not result.ok
    assert (result.verified_count, result.unreached_count) == (0, 2)


def test_after_a_break_the_unreached_count_is_unknown(scratch_session: Session) -> None:
    events = _chain_of(scratch_session, 4)
    scratch_session.execute(delete(AuditEvent).where(AuditEvent.id == events[1].id))
    scratch_session.commit()

    result = audit_chain.verify_chain(scratch_session)

    assert result.first_break is not None
    assert result.unreached_count is None
    assert result.unreached_event_ids == ()


def test_rows_a_started_purge_has_yet_to_delete_are_not_unreached(
    scratch_session: Session,
) -> None:
    """The checkpoint commits first and the rows go in chunks, so a verification can run between."""
    for age in (500, 400, 1):
        event = _record(scratch_session)
        event.occurred_at = datetime.now(UTC) - timedelta(days=age)
        scratch_session.commit()
    cutoff = datetime.now(UTC) - timedelta(days=365)
    assert audit_chain.write_purge_checkpoint(scratch_session, cutoff=cutoff) is not None
    scratch_session.commit()

    result = audit_chain.verify_chain(scratch_session)

    assert result.ok, (result.first_break, result.unreached_event_ids)
    assert result.verified_count == 3
    assert result.unreached_count == 0


def test_a_purge_left_unfinished_still_verifies_after_retention_is_turned_off(
    scratch_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    for age in (500, 450, 400, 1):
        event = _record(scratch_session)
        event.occurred_at = datetime.now(UTC) - timedelta(days=age)
        scratch_session.commit()
    now = datetime.now(UTC)
    audit_chain.write_purge_checkpoint(scratch_session, cutoff=now - timedelta(days=365))
    scratch_session.execute(
        delete(AuditEvent).where(AuditEvent.occurred_at < now - timedelta(days=460))
    )
    scratch_session.commit()
    monkeypatch.setattr(audit_chain, "legitimate_purge_cutoff", lambda _session: None)

    result = audit_chain.verify_chain(scratch_session)

    assert result.ok, (result.first_break, result.unreached_event_ids)
    assert result.verified_count == 3


def test_a_checkpoint_does_not_end_the_walk_while_older_rows_are_there(
    scratch_session: Session,
) -> None:
    """Otherwise a forged checkpoint would hide an edit to any row behind it."""
    events = _chain_of(scratch_session, 5)
    scratch_session.add(
        AuditChainCheckpoint(
            cutoff=datetime.now(UTC) + timedelta(days=1),
            deleted_count=3,
            last_deleted_event_id=events[2].id,
            last_deleted_row_hash=events[2].row_hash,
            first_surviving_event_id=events[3].id,
            anchored=False,
        )
    )
    scratch_session.commit()
    assert audit_chain.verify_chain(scratch_session).verified_count == 5

    scratch_session.execute(
        update(AuditEvent).where(AuditEvent.id == events[1].id).values(action="edited")
    )
    scratch_session.commit()
    result = audit_chain.verify_chain(scratch_session)
    assert result.first_break is not None and result.first_break.event_id == events[1].id


# ── unhashed rows dated after the chain started (#3083) ──────────────────────


def _aged(session: Session, age_days: float) -> AuditEvent:
    event = _record(session)
    event.occurred_at = datetime.now(UTC) - timedelta(days=age_days)
    session.commit()
    return event


def _unhashed(session: Session, age_days: float) -> AuditEvent:
    row = _forge(session, prev_hash=None, age_days=age_days)
    session.execute(update(AuditEvent).where(AuditEvent.id == row.id).values(row_hash=None))
    session.commit()
    return row


def test_an_unhashed_row_dated_after_the_chain_started_is_reported(
    scratch_session: Session,
) -> None:
    _aged(scratch_session, 10)
    _aged(scratch_session, 1)
    late = _unhashed(scratch_session, 5)

    result = audit_chain.verify_chain(scratch_session)

    assert not result.ok
    assert result.first_break is None
    assert (result.late_unhashed_count, result.unverifiable_legacy_count) == (1, 0)
    assert result.late_unhashed_event_ids == (late.id,)


@pytest.mark.parametrize("age_days", [20, 9.5], ids=["before-the-chain", "inside-the-grace"])
def test_an_unhashed_row_from_before_the_chain_is_history(
    scratch_session: Session, age_days: float
) -> None:
    _aged(scratch_session, 10)
    _aged(scratch_session, 1)
    _unhashed(scratch_session, age_days)

    result = audit_chain.verify_chain(scratch_session)

    assert result.ok, result.late_unhashed_event_ids
    assert (result.late_unhashed_count, result.unverifiable_legacy_count) == (0, 1)


def test_a_purge_that_cut_the_chain_keeps_its_start(scratch_session: Session) -> None:
    for age in (500, 450, 1):
        _aged(scratch_session, age)
    cutoff = datetime.now(UTC) - timedelta(days=460)
    assert audit_chain.write_purge_checkpoint(scratch_session, cutoff=cutoff) is not None
    scratch_session.execute(delete(AuditEvent).where(AuditEvent.occurred_at < cutoff))
    scratch_session.commit()
    late = _unhashed(scratch_session, 455)

    result = audit_chain.verify_chain(scratch_session)

    assert result.late_unhashed_event_ids == (late.id,)


def test_an_unhashed_row_a_started_purge_has_yet_to_delete_is_not_reported(
    scratch_session: Session,
) -> None:
    for age in (500, 1):
        _aged(scratch_session, age)
    _unhashed(scratch_session, 400)
    cutoff = datetime.now(UTC) - timedelta(days=365)
    assert audit_chain.write_purge_checkpoint(scratch_session, cutoff=cutoff) is not None
    scratch_session.commit()

    result = audit_chain.verify_chain(scratch_session)

    assert result.ok, result.late_unhashed_event_ids
    assert result.unverifiable_legacy_count == 1


def test_late_unhashed_rows_are_named_newest_first_up_to_the_cap(
    scratch_session: Session,
) -> None:
    _aged(scratch_session, 30)
    rows = [_unhashed(scratch_session, 25 - day) for day in range(21)]

    result = audit_chain.verify_chain(scratch_session)

    assert result.late_unhashed_count == 21
    assert result.late_unhashed_event_ids == tuple(r.id for r in reversed(rows))[:20]
