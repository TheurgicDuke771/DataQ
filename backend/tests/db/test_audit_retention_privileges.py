"""The retention sweep versus the migration's own `REVOKE` — ADR 0041 §2.7 (#1318)."""

from __future__ import annotations

import importlib.util
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import pytest
from sqlalchemy import Table, create_engine, select, text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.orm import Session, sessionmaker
from structlog.testing import capture_logs

from backend.app.db.models import AuditChainCheckpoint, AuditChainState, AuditEvent, Base, User
from backend.app.services import audit_chain, audit_read_service
from backend.tests.conftest import TEST_DATABASE_URL
from backend.tests.support.scratch_db import per_worker_name

_MIGRATION_PATH = (
    Path(__file__).resolve().parents[2]
    / "alembic"
    / "versions"
    / "ecda713656ac_add_audit_events.py"
)
_ROLE = per_worker_name("dataq_audit_retention_probe")
_DB = per_worker_name("dataq_audit_retention_probe")
# Test-only, never a real credential: this role exists for the length of one test on a throwaway
# database, and is dropped in teardown.
_PASSWORD = uuid.uuid4().hex


def _revoke_statement(role: str) -> str:
    """The migration's OWN statement, loaded from the migration."""
    spec = importlib.util.spec_from_file_location("_audit_migration_for_privs", _MIGRATION_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return str(module.revoke_statement(role))


@pytest.fixture
def owner_session() -> Iterator[Session]:
    """A session connected as a NON-superuser role that owns `audit_events`."""
    if not TEST_DATABASE_URL:
        pytest.skip("needs TEST_DATABASE_URL")

    admin = create_engine(TEST_DATABASE_URL, isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as conn:
            try:
                conn.execute(text(f'DROP DATABASE IF EXISTS "{_DB}"'))
                conn.execute(text(f'DROP ROLE IF EXISTS "{_ROLE}"'))
                conn.execute(text(f"CREATE ROLE \"{_ROLE}\" LOGIN PASSWORD '{_PASSWORD}'"))
                conn.execute(text(f'CREATE DATABASE "{_DB}" OWNER "{_ROLE}"'))
            except ProgrammingError as exc:  # pragma: no cover - permission-dependent
                pytest.skip(f"cannot create a probe role/database: {exc}")
    finally:
        admin.dispose()

    url = TEST_DATABASE_URL.rsplit("/", 1)[0].split("://")[0]
    host = TEST_DATABASE_URL.rsplit("@", 1)[-1].rsplit("/", 1)[0]
    owner_url = f"{url}://{_ROLE}:{_PASSWORD}@{host}/{_DB}"
    engine = create_engine(owner_url)
    try:
        # Created BY the probe role, so the role owns them — the production shape. Includes the
        # hash-chain tables (#1460): the `before_commit` chaining hook fires on ANY session
        # commit, this probe role's included, so it must find them.
        tables = [
            cast(Table, User.__table__),
            cast(Table, AuditEvent.__table__),
            cast(Table, AuditChainState.__table__),
            cast(Table, AuditChainCheckpoint.__table__),
        ]
        Base.metadata.create_all(engine, tables=tables)
        session = sessionmaker(bind=engine)()
        try:
            yield session
        finally:
            session.close()
    finally:
        engine.dispose()
        admin = create_engine(TEST_DATABASE_URL, isolation_level="AUTOCOMMIT")
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{_DB}"'))
            conn.execute(text(f'DROP ROLE IF EXISTS "{_ROLE}"'))
        admin.dispose()


def _seed(session: Session, *, age_days: int, count: int = 3) -> None:
    occurred = datetime.now(UTC) - timedelta(days=age_days)
    for i in range(count):
        session.add(
            AuditEvent(
                occurred_at=occurred,
                action_class="config",
                action=f"check.update.{i}",
                entity_type="check",
                entity_id=uuid.uuid4(),
                actor_kind="user",
            )
        )
    session.commit()


def _has_delete(session: Session) -> bool:
    return bool(
        session.execute(
            text("SELECT has_table_privilege(CURRENT_USER, 'audit_events', 'DELETE')")
        ).scalar()
    )


def test_the_revoke_really_blocks_a_delete_for_this_role(owner_session: Session) -> None:
    """Property 1 — the precondition every other assertion here depends on."""
    _seed(owner_session, age_days=500)
    owner_session.execute(text(_revoke_statement(_ROLE)))
    owner_session.commit()

    assert _has_delete(owner_session) is False
    with pytest.raises(ProgrammingError):
        owner_session.execute(text("DELETE FROM audit_events"))
    owner_session.rollback()


def test_the_sweep_deletes_despite_the_revoke(owner_session: Session) -> None:
    """Property 2 — ADR 0041 §2.7 requires the sweep to run as this very role, and
    the migration revokes DELETE from it. The sweep re-grants around its own
    statement.
    """
    _seed(owner_session, age_days=500)
    _seed(owner_session, age_days=1)
    owner_session.execute(text(_revoke_statement(_ROLE)))
    owner_session.commit()

    deleted = audit_read_service.purge_expired_events(owner_session, retention_days=365)

    assert deleted == 3
    remaining = owner_session.scalars(AuditEvent.__table__.select()).all()
    assert len(remaining) == 3, "the recent events must survive — this is a cutoff, not a wipe"


def test_the_sweep_leaves_the_guard_back_in_place(owner_session: Session) -> None:
    """Property 3 — and the one most likely to rot silently."""
    _seed(owner_session, age_days=500)
    owner_session.execute(text(_revoke_statement(_ROLE)))
    owner_session.commit()

    audit_read_service.purge_expired_events(owner_session, retention_days=365)
    assert _has_delete(owner_session) is False


def test_a_database_level_failure_still_restores_the_guard(
    owner_session: Session, monkeypatch: Any
) -> None:
    """The failure path, provoked by a REAL database error — which is the whole
    point, and which the first version of this test could not do.
    """
    _seed(owner_session, age_days=500)
    owner_session.execute(text(_revoke_statement(_ROLE)))
    owner_session.commit()

    real = audit_read_service._set_delete_privilege

    def _skip_the_grant(session: Session, *, granted: bool) -> None:
        if granted:
            return
        real(session, granted=granted)

    monkeypatch.setattr(audit_read_service, "_set_delete_privilege", _skip_the_grant)
    with pytest.raises(ProgrammingError):
        audit_read_service.purge_expired_events(owner_session, retention_days=365)
    monkeypatch.undo()

    # The session must be usable — i.e. it was rolled back rather than left
    # poisoned — and the guard must still be in place.
    assert _has_delete(owner_session) is False
    assert len(owner_session.scalars(AuditEvent.__table__.select()).all()) == 3


def test_a_crash_mid_sweep_cannot_leave_delete_granted(owner_session: Session) -> None:
    """The property the one-transaction-per-batch design exists for."""
    owner_session.execute(text(_revoke_statement(_ROLE)))
    owner_session.commit()

    audit_read_service._set_delete_privilege(owner_session, granted=True)
    assert _has_delete(owner_session) is True, "precondition: the grant took effect"
    owner_session.rollback()  # stands in for the process dying

    assert _has_delete(owner_session) is False


def test_a_failure_before_the_revoke_does_not_leave_the_grant_committed(
    owner_session: Session, monkeypatch: Any
) -> None:
    """The property the one-transaction-per-batch design exists for, asserted
    against the SWEEP rather than the primitive.
    """
    _seed(owner_session, age_days=500)
    owner_session.execute(text(_revoke_statement(_ROLE)))
    owner_session.commit()

    real = audit_read_service._set_delete_privilege

    def _explode_on_revoke(session: Session, *, granted: bool) -> None:
        if not granted:
            raise RuntimeError("worker died before revoking")
        real(session, granted=granted)

    monkeypatch.setattr(audit_read_service, "_set_delete_privilege", _explode_on_revoke)
    with pytest.raises(RuntimeError):
        audit_read_service.purge_expired_events(owner_session, retention_days=365)
    monkeypatch.undo()

    assert _has_delete(owner_session) is False, (
        "the grant was committed separately from the revoke — a crash in this "
        "window leaves DELETE granted permanently"
    )
    # The delete must have gone with it: the batch is one transaction, so a
    # failure anywhere in it undoes the whole batch, not just the privilege.
    assert len(owner_session.scalars(AuditEvent.__table__.select()).all()) == 3


def test_an_unknown_rowcount_terminates_instead_of_spinning(
    owner_session: Session, monkeypatch: Any
) -> None:
    """Some DB-API drivers return -1 for "unknown rowcount", which is TRUTHY."""
    _seed(owner_session, age_days=500)

    class _UnknownRowcount:
        rowcount = -1

    real_execute = owner_session.execute
    seen = {"deletes": 0}

    def _fake_execute(statement: Any, *args: Any, **kwargs: Any) -> Any:
        text_sql = str(statement)
        if text_sql.strip().upper().startswith("DELETE"):
            seen["deletes"] += 1
            if seen["deletes"] > 3:  # a spin guard for the test itself
                raise AssertionError("the loop did not terminate on an unknown rowcount")
            return _UnknownRowcount()
        return real_execute(statement, *args, **kwargs)

    monkeypatch.setattr(owner_session, "execute", _fake_execute)
    total = audit_read_service.purge_expired_events(owner_session, retention_days=365)
    monkeypatch.undo()

    assert total == 0
    assert seen["deletes"] == 1, "an unknown rowcount must read as zero and stop"


def test_a_non_positive_retention_is_an_off_switch_not_a_wipe(owner_session: Session) -> None:
    """The cutoff is `now - retention_days`, so without the guard a value of 0
    collapses it to "now" and EVERY row matches — including the event written a
    moment ago.
    """
    _seed(owner_session, age_days=500)
    owner_session.execute(text(_revoke_statement(_ROLE)))
    owner_session.commit()

    for retention in (0, -1):
        assert audit_read_service.purge_expired_events(owner_session, retention_days=retention) == 0
    assert len(owner_session.scalars(AuditEvent.__table__.select()).all()) == 3


def test_a_zero_row_sweep_still_logs(owner_session: Session) -> None:
    """A compliance sweep with nothing to delete must still say it ran (#1477) —
    the only way "it ran and found nothing" stays distinguishable from "it never
    ran at all".
    """
    owner_session.execute(text(_revoke_statement(_ROLE)))
    owner_session.commit()

    with capture_logs() as logs:
        deleted = audit_read_service.purge_expired_events(owner_session, retention_days=365)

    assert deleted == 0
    events = [entry for entry in logs if entry.get("event") == "audit_events_purged"]
    assert len(events) == 1
    assert events[0]["deleted"] == 0
    assert events[0]["retention_days"] == 365


def test_the_sweep_writes_a_checkpoint_before_deleting(owner_session: Session) -> None:
    """#1460: the checkpoint is what lets `verify_chain` cross the boundary a purge
    creates — it must exist and be correct BEFORE the row it describes is gone.
    """
    _seed(owner_session, age_days=500)
    _seed(owner_session, age_days=1)
    owner_session.execute(text(_revoke_statement(_ROLE)))
    owner_session.commit()
    old = {
        e.row_hash: e.id
        for e in owner_session.scalars(
            select(AuditEvent).where(
                AuditEvent.occurred_at < datetime.now(UTC) - timedelta(days=365)
            )
        )
    }
    # The link the purge cuts: a recent row chained onto an old one.
    survivor = owner_session.scalars(
        select(AuditEvent).where(
            AuditEvent.prev_hash.in_(old), AuditEvent.id.not_in(list(old.values()))
        )
    ).one()
    survivor_id, cut_hash = survivor.id, survivor.prev_hash

    audit_read_service.purge_expired_events(owner_session, retention_days=365)

    checkpoints = owner_session.scalars(select(AuditChainCheckpoint)).all()
    assert len(checkpoints) == 1
    checkpoint = checkpoints[0]
    assert checkpoint.deleted_count == 3
    assert checkpoint.first_surviving_event_id == survivor_id
    assert checkpoint.last_deleted_row_hash == cut_hash
    assert checkpoint.last_deleted_event_id == old[cut_hash]


def _events_at(session: Session, *ages_days: float) -> list[AuditEvent]:
    """One committed event per age, chained in the order given."""
    now = datetime.now(UTC)
    events = [
        AuditEvent(
            occurred_at=now - timedelta(days=age),
            action_class="config",
            action=f"check.update.{i}",
            entity_type="check",
            entity_id=uuid.uuid4(),
            actor_kind="user",
        )
        for i, age in enumerate(ages_days)
    ]
    for event in events:
        session.add(event)
        session.commit()
    return events


def test_the_chain_verifies_after_a_purge_between_commits_of_several_events(
    owner_session: Session,
) -> None:
    """#3070: events of one commit share an `occurred_at` and have random ids, so the pair either
    side of the cutoff by time is usually not the pair the chain links."""
    for _ in range(12):
        _seed(owner_session, age_days=500)
        _seed(owner_session, age_days=1)
        assert audit_read_service.purge_expired_events(owner_session, retention_days=365) == 3
        result = audit_chain.verify_chain(owner_session)
        assert result.ok, result.first_break
        assert result.verified_count == 3
        audit_read_service._set_delete_privilege(owner_session, granted=True)
        owner_session.execute(text("DELETE FROM audit_events"))
        owner_session.execute(text("DELETE FROM audit_chain_checkpoints"))
        owner_session.execute(text("UPDATE audit_chain_state SET head_hash=NULL"))
        owner_session.commit()


def test_a_purge_never_strands_a_row_when_transactions_overlapped_the_cutoff(
    owner_session: Session,
) -> None:
    """The chain runs 366d, 364.99d, 365.01d, 364d: the third commit began first. Deleting it
    alone would leave the second row behind a gap, so it waits for the next purge."""
    events = _events_at(owner_session, 366, 364.99, 365.01, 364)
    kept = [e.id for e in events[1:]]

    assert audit_read_service.purge_expired_events(owner_session, retention_days=365) == 1

    result = audit_chain.verify_chain(owner_session)
    assert result.ok, result.first_break
    assert result.verified_count == 3
    assert set(owner_session.scalars(select(AuditEvent.id))) == set(kept)


def test_an_old_row_chained_onto_a_recent_one_does_not_stop_retention(
    owner_session: Session,
) -> None:
    _events_at(owner_session, 500, 1, 400)
    assert audit_read_service.purge_expired_events(owner_session, retention_days=365) == 2
    assert not audit_chain.verify_chain(owner_session).ok  # the head is gone; the 1-day row is not


def test_deleting_the_head_while_chained_rows_survive_is_not_an_empty_chain(
    owner_session: Session,
) -> None:
    _events_at(owner_session, 1, 400)
    assert audit_read_service.purge_expired_events(owner_session, retention_days=365) == 1
    result = audit_chain.verify_chain(owner_session)
    assert result.first_break is not None
    assert result.chain_head_hash is not None


def test_a_row_far_out_of_order_does_not_stop_the_wait_for_an_overlap(
    owner_session: Session,
) -> None:
    """The 500-day row goes although it is chained after a recent one; the 365.01-day row, out of
    order by minutes, still waits."""
    _events_at(owner_session, 500, 366.5, 364.995, 365.005, 364)
    stray = _events_at(owner_session, 450)[0]
    stray_id = stray.id
    assert audit_read_service.purge_expired_events(owner_session, retention_days=365) == 3
    ages = {
        (datetime.now(UTC) - at).total_seconds() / 86400
        for at in owner_session.scalars(select(AuditEvent.occurred_at))
    }
    assert sorted(round(a, 3) for a in ages) == [364.0, 364.995, 365.005]
    assert owner_session.get(AuditEvent, stray_id) is None


def test_a_no_op_sweep_writes_no_checkpoint(owner_session: Session) -> None:
    _seed(owner_session, age_days=1)
    owner_session.execute(text(_revoke_statement(_ROLE)))
    owner_session.commit()

    audit_read_service.purge_expired_events(owner_session, retention_days=365)

    assert owner_session.scalars(select(AuditChainCheckpoint)).all() == []


_GRANT_MIGRATION_PATH = (
    Path(__file__).resolve().parents[2]
    / "alembic"
    / "versions"
    / "0ef2edb2ea38_grant_hash_column_update_on_audit_events.py"
)


def _migration_statement(path: Path, attr: str, role: str) -> str:
    spec = importlib.util.spec_from_file_location(f"_audit_migration_{attr}", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return str(getattr(module, attr)(role))


def _grant_statement(role: str) -> str:
    return _migration_statement(_GRANT_MIGRATION_PATH, "grant_statement", role)


def test_the_chain_can_seal_rows_under_the_revoke_plus_grant(owner_session: Session) -> None:
    """#1621: the chain seals a row via UPDATE on the hash columns, which the
    append-only REVOKE alone blocks — the exact 500 prod hit on first deploy.
    """
    owner_session.execute(text(_revoke_statement(_ROLE)))
    owner_session.execute(text(_grant_statement(_ROLE)))
    owner_session.commit()

    # Without the grant this raises InsufficientPrivilege (the prod failure shape).
    # Two rows: the genesis row's prev_hash is NULL by design, the second row's is not —
    # asserting on it proves the seal UPDATE actually ran, not merely that inserts work.
    _seed(owner_session, age_days=0, count=2)
    sealed = owner_session.execute(
        text(
            "SELECT count(*) FROM audit_events WHERE row_hash IS NOT NULL AND prev_hash IS NOT NULL"
        )
    ).scalar()
    assert sealed is not None and sealed >= 1

    # Payload stays append-only: a non-hash column UPDATE is still refused.
    with pytest.raises(ProgrammingError):
        owner_session.execute(text("UPDATE audit_events SET action = 'tampered'"))
    owner_session.rollback()
    with pytest.raises(ProgrammingError):
        owner_session.execute(text("DELETE FROM audit_events"))
    owner_session.rollback()


def test_without_the_grant_the_seal_update_is_refused(owner_session: Session) -> None:
    """The mutation half: the sibling test passes BECAUSE of the grant — under the
    revoke alone, the chain hook's seal UPDATE raises, which is prod's #1621 500.
    """
    owner_session.execute(text(_revoke_statement(_ROLE)))
    owner_session.commit()

    with pytest.raises(ProgrammingError):
        _seed(owner_session, age_days=0, count=1)
    owner_session.rollback()


def _can_update_payload(session: Session) -> bool:
    return bool(
        session.execute(
            text("SELECT has_column_privilege(CURRENT_USER, 'audit_events', 'before', 'UPDATE')")
        ).scalar()
    )


def _check_event(session: Session) -> uuid.UUID:
    session.execute(text(_revoke_statement(_ROLE)))
    session.execute(text(_grant_statement(_ROLE)))
    event = AuditEvent(
        action_class="config",
        action="check.update",
        entity_type="check",
        entity_id=uuid.uuid4(),
        actor_kind="user",
        after={"config": {"column": "status", "value_set": ["PASTED_LITERAL"]}},
    )
    session.add(event)
    session.commit()
    return event.id


def test_the_scrub_updates_despite_the_revoke_and_hands_the_privilege_back(
    owner_session: Session,
) -> None:
    """ADR 0041 §9 (2026-11-08): the scrub grants itself `UPDATE (before, after, scrubbed_at)` for
    its own statement, as this very role, and revokes it again inside the same transaction.
    """
    from backend.app.services import audit_scrub

    event_id = _check_event(owner_session)
    assert _can_update_payload(owner_session) is False

    target = audit_scrub.scrub_event(owner_session, event_id, actor=None, reason="r")
    assert _can_update_payload(owner_session) is False
    owner_session.commit()

    owner_session.refresh(target)
    assert target.after == {"config": {"column": "status"}}
    assert target.scrubbed_at is not None
    assert _can_update_payload(owner_session) is False
    with pytest.raises(ProgrammingError):
        owner_session.execute(text("UPDATE audit_events SET before = NULL"))
    owner_session.rollback()


def test_a_scrub_that_fails_mid_update_leaves_no_privilege(
    owner_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    from backend.app.services import audit_scrub

    event_id = _check_event(owner_session)

    def _boom(*_: Any, **__: Any) -> Any:
        raise RuntimeError("mid-update")

    monkeypatch.setattr(audit_scrub, "update", _boom)
    with pytest.raises(RuntimeError):
        audit_scrub.scrub_event(owner_session, event_id, actor=None, reason="r")
    assert _can_update_payload(owner_session) is False
    owner_session.rollback()
    assert _can_update_payload(owner_session) is False


def test_a_database_error_mid_scrub_surfaces_as_itself(
    owner_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The REVOKE after an aborted UPDATE fails too; the caller must see the UPDATE's error."""
    from sqlalchemy.exc import DataError

    from backend.app.services import audit_scrub

    event_id = _check_event(owner_session)
    # JSONB refuses a NUL, so the UPDATE itself fails at the database and aborts the transaction.
    monkeypatch.setattr(audit_scrub, "_kept", lambda value, keep: {"column": "a\x00b"})
    with pytest.raises(DataError):
        audit_scrub.scrub_event(owner_session, event_id, actor=None, reason="r")
    owner_session.rollback()
    assert _can_update_payload(owner_session) is False
