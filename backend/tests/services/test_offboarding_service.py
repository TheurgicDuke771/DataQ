"""Offboarding at the service level (#1699) — the last-admin guard, and the proof
that the whole pass is one transaction.

Both live here rather than beside the API tests because the API's dev-bypass
caller is re-upserted as a stored-role admin on EVERY request, so "the target is
the only stored-role admin" is unreachable through the client; and because
atomicity cannot be observed from inside the transaction doing the writing.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import delete, select, text
from sqlalchemy.orm import Session as SASession

from backend.app.db.models import (
    ApiKey,
    Asset,
    AuditEvent,
    Check,
    Connection,
    Incident,
    Share,
    Suite,
    User,
    UserSession,
    WorkspaceMember,
)
from backend.app.services import membership_service, offboarding_service


def _user(session: Any, role: str = "member") -> User:
    user = User(
        id=uuid.uuid4(),
        aad_object_id=None,
        email=f"{role}-{uuid.uuid4().hex[:8]}@example.com",
        role=role,
    )
    session.add(user)
    session.flush()
    return user


# ── The last-admin guard ─────────────────────────────────────────────────────


def test_the_only_stored_role_admin_cannot_be_offboarded(db_session: Any) -> None:
    db_session.execute(delete(User))
    sole = _user(db_session, "admin")
    actor = sole
    db_session.commit()

    assert offboarding_service.preview(db_session, sole.id, actor=actor).is_last_admin is True
    with pytest.raises(offboarding_service.OffboardBlockedError):
        offboarding_service.offboard(
            db_session, sole.id, new_owner_user_id=None, confirm_email=sole.email, actor=actor
        )


def test_a_second_admin_unblocks_the_pass(db_session: Any) -> None:
    db_session.execute(delete(User))
    leaver = _user(db_session, "admin")
    keeper = _user(db_session, "admin")
    db_session.commit()

    assert offboarding_service.preview(db_session, leaver.id, actor=keeper).is_last_admin is False
    receipt = offboarding_service.offboard(
        db_session, leaver.id, new_owner_user_id=None, confirm_email=leaver.email, actor=keeper
    )
    assert receipt.user_id == leaver.id
    # The stored role goes with them (#1924): an offboarded admin must not keep
    # counting toward the last-admin guard.
    assert receipt.role_demoted_from == "admin"
    db_session.refresh(leaver)
    assert leaver.role == "viewer"
    demotion = (
        db_session.query(AuditEvent).filter_by(action="user.role_change", entity_id=leaver.id).one()
    )
    assert (demotion.before or {})["role"] == "admin"
    assert (demotion.after or {})["role"] == "viewer"
    assert demotion.actor_user_id == keeper.id


def test_an_allowlist_admin_does_not_satisfy_the_guard(
    db_session: Any, make_workspace_admin: Any
) -> None:
    """An allowlist-resolved admin can vanish with the next deploy, so it cannot
    stand in for the stored-role admin the guard exists to preserve.
    """
    db_session.execute(delete(User))
    leaver = _user(db_session, "admin")
    standby = _user(db_session, "member")
    db_session.commit()
    make_workspace_admin(standby.email)

    assert offboarding_service.preview(db_session, leaver.id, actor=standby).is_last_admin is True


# ── Incident assignments (ADR 0056) ──────────────────────────────────────────


def _owned_suite(session: Any, owner: User) -> Suite:
    connection = Connection(
        name=f"sf-{uuid.uuid4().hex[:8]}",
        type="snowflake",
        env="dev",
        config={"account": "ab12345.eu-west-1"},
        secret_ref="kv-sf",
        created_by=owner.id,
    )
    session.add(connection)
    session.flush()
    suite = Suite(
        name=f"suite-{uuid.uuid4().hex[:6]}", connection_id=connection.id, created_by=owner.id
    )
    session.add(suite)
    session.flush()
    return suite


def _assigned(session: Any, suite: Suite, assignee: User, *, status: str = "open") -> Incident:
    asset = Asset(namespace="snowflake://acct/RETAIL", name=f"t-{uuid.uuid4().hex[:6]}")
    check = Check(
        suite_id=suite.id, name=f"c-{uuid.uuid4().hex[:6]}", expectation_type="x", config={}
    )
    session.add_all([asset, check])
    session.flush()
    incident = Incident(
        asset_id=asset.id,
        check_id=check.id,
        suite_id=suite.id,
        status=status,
        assignee_user_id=assignee.id,
        assigned_at=datetime.now(UTC),
        assigned_by=assignee.id,
    )
    session.add(incident)
    session.flush()
    return incident


def test_offboarding_hands_active_assignments_to_the_heir_or_clears_them(db_session: Any) -> None:
    actor = _user(db_session, "admin")
    leaver = _user(db_session, "member")
    heir = _user(db_session, "member")
    colleague = _user(db_session, "member")
    owned = _owned_suite(db_session, leaver)
    shared = _owned_suite(db_session, colleague)
    db_session.add(Share(suite_id=shared.id, user_id=leaver.id, permission="edit"))
    to_heir = _assigned(db_session, owned, leaver, status="acknowledged")
    cleared = _assigned(db_session, shared, leaver)
    handled = _assigned(db_session, owned, leaver, status="resolved")
    someone_elses = _assigned(db_session, owned, colleague)
    db_session.commit()

    receipt = offboarding_service.offboard(
        db_session,
        leaver.id,
        new_owner_user_id=heir.id,
        confirm_email=leaver.email,
        actor=actor,
    )

    assert (receipt.incidents_reassigned, receipt.incidents_unassigned) == (1, 1)
    assignees = {
        i.id: (i.assignee_user_id, i.assigned_by)
        for i in db_session.scalars(
            select(Incident).where(
                Incident.id.in_([to_heir.id, cleared.id, handled.id, someone_elses.id])
            )
        )
    }
    assert assignees == {
        to_heir.id: (heir.id, actor.id),
        cleared.id: (None, None),
        handled.id: (leaver.id, leaver.id),
        someone_elses.id: (colleague.id, colleague.id),
    }
    events = db_session.scalars(
        select(AuditEvent).where(
            AuditEvent.action == "incident.assign", AuditEvent.actor_user_id == actor.id
        )
    ).all()
    assert {e.entity_id for e in events} == {to_heir.id, cleared.id}


# ── One transaction, observed from a second connection ───────────────────────


class _Fixture:
    """A leaver whose rows are really COMMITTED, plus an independent connection.

    The shared `db_session` fixture rolls everything back, so a test reading
    through it cannot tell a commit from an uncommitted write — which is exactly
    the question here.
    """

    def __init__(self, engine: Any) -> None:
        self.engine = engine
        self.session = SASession(bind=engine)
        self.actor = _user(self.session, "admin")
        self.leaver = _user(self.session, "member")
        self.heir = _user(self.session, "member")
        self.viewer = _user(self.session, "viewer")
        connection = Connection(
            name=f"sf-{uuid.uuid4().hex[:8]}",
            type="snowflake",
            env="dev",
            config={"account": "ab12345.eu-west-1"},
            secret_ref="kv-sf",
            created_by=self.leaver.id,
        )
        self.session.add(connection)
        self.session.flush()
        self.suite = Suite(
            name=f"suite-{uuid.uuid4().hex[:6]}",
            connection_id=connection.id,
            created_by=self.leaver.id,
        )
        self.session.add(self.suite)
        self.member = WorkspaceMember(
            id=uuid.uuid4(),
            email=self.leaver.email.lower(),
            initial_role="member",
            source="admin",
            invited_by=None,
        )
        self.session.add(self.member)
        self.key = ApiKey(
            id=uuid.uuid4(),
            user_id=self.leaver.id,
            name="laptop",
            key_prefix="dq_live_test",
            key_hash=uuid.uuid4().hex,
            expires_at=datetime.now(UTC) + timedelta(days=30),
        )
        self.session.add(self.key)
        self.user_session = UserSession(
            id=uuid.uuid4(),
            user_id=self.leaver.id,
            token_hash=uuid.uuid4().hex,
            expires_at=datetime.now(UTC) + timedelta(hours=4),
        )
        self.session.add(self.user_session)
        self.connection_id = connection.id
        self.session.commit()
        # Plain ids from here on. Every ORM instance above belongs to a session
        # whose rows the pass deletes, and touching one afterwards refreshes it —
        # which RAISES for a deleted row instead of reading as absent.
        self.actor_id = self.actor.id
        self.leaver_id = self.leaver.id
        self.leaver_email = self.leaver.email
        self.heir_id = self.heir.id
        self.viewer_id = self.viewer.id
        self.suite_id = self.suite.id
        self.member_id = self.member.id
        self.key_id = self.key.id
        self.session_id = self.user_session.id

    def observe(self) -> dict[str, Any]:
        """Read the outcomes on a SEPARATE connection, and end its transaction.

        A reader left open holds locks that the cleanup below — and the suite's
        own `drop_all` — then wait on forever.
        """
        with SASession(bind=self.engine) as other:
            suite = other.get(Suite, self.suite_id)
            key = other.get(ApiKey, self.key_id)
            row = other.get(UserSession, self.session_id)
            assert suite is not None and key is not None and row is not None
            snapshot = {
                "suite_owner": suite.created_by,
                "key_revoked": key.revoked_at is not None,
                "session_revoked": row.revoked_at is not None,
                "member_present": other.get(WorkspaceMember, self.member_id) is not None,
                "offboard_events": len(
                    other.scalars(
                        select(AuditEvent).where(
                            AuditEvent.action == offboarding_service.AUDIT_ACTION,
                            AuditEvent.entity_id == self.leaver_id,
                        )
                    ).all()
                ),
            }
            other.rollback()
        return snapshot

    def close(self) -> None:
        """Clean up on the fixture's OWN connection — a second one would queue
        behind whatever locks this one still holds.
        """
        self.session.rollback()
        for stmt in (
            delete(AuditEvent).where(AuditEvent.actor_user_id == self.actor_id),
            delete(AuditEvent).where(AuditEvent.entity_id.in_([self.leaver_id, self.suite_id])),
            delete(UserSession).where(UserSession.user_id == self.leaver_id),
            delete(ApiKey).where(ApiKey.user_id == self.leaver_id),
            delete(WorkspaceMember).where(WorkspaceMember.id == self.member_id),
            delete(Suite).where(Suite.id == self.suite_id),
            delete(Connection).where(Connection.id == self.connection_id),
            delete(User).where(
                User.id.in_([self.actor_id, self.leaver_id, self.heir_id, self.viewer_id])
            ),
        ):
            self.session.execute(stmt)
        self.session.commit()
        self.session.close()


@pytest.fixture
def committed(_db_engine: Any) -> Iterator[_Fixture]:
    fixture = _Fixture(_db_engine)
    try:
        yield fixture
    finally:
        fixture.close()


@pytest.mark.commits_for_real
def test_the_committed_pass_is_visible_on_another_connection(committed: _Fixture) -> None:
    """The positive control for the test below: without it, an all-rollback bug
    would make the failure assertions pass for the wrong reason.
    """
    offboarding_service.offboard(
        committed.session,
        committed.leaver_id,
        new_owner_user_id=committed.heir_id,
        confirm_email=committed.leaver_email,
        actor=committed.actor,
    )

    observed = committed.observe()
    assert observed["suite_owner"] == committed.heir_id
    assert observed["key_revoked"] is True
    assert observed["session_revoked"] is True
    assert observed["member_present"] is False
    assert observed["offboard_events"] == 1


def test_a_transfer_that_fails_leaves_no_credential_revoked_and_no_suite_moved(
    committed: _Fixture,
) -> None:
    """A viewer cannot own a suite, so the FIRST transfer raises and the pass
    stops there. Checked from a connection that can only see committed state.

    This one proves the guard refuses cleanly; the rollback of work that already
    reached its own step is the test below, which is the one that goes red when
    the rollback is mutated away.
    """
    with pytest.raises(Exception, match="viewer cannot own a suite"):
        offboarding_service.offboard(
            committed.session,
            committed.leaver_id,
            new_owner_user_id=committed.viewer_id,
            confirm_email=committed.leaver_email,
            actor=committed.actor,
        )

    observed = committed.observe()
    assert observed["suite_owner"] == committed.leaver_id
    assert observed["key_revoked"] is False
    assert observed["session_revoked"] is False
    assert observed["member_present"] is True
    assert observed["offboard_events"] == 0


def test_a_failure_after_the_transfers_takes_them_back_too(
    committed: _Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The atomicity claim itself: the suites move FIRST and `transfer_ownership`
    ends in its own `commit()`, so a failure at the LAST step has to undo work
    that already looked committed. Mutation-checked — swapping the rollback for a
    commit turns this test red.
    """

    def _boom(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("membership backend is down")

    monkeypatch.setattr(membership_service, "remove_member", _boom)

    with pytest.raises(RuntimeError, match="membership backend is down"):
        offboarding_service.offboard(
            committed.session,
            committed.leaver_id,
            new_owner_user_id=committed.heir_id,
            confirm_email=committed.leaver_email,
            actor=committed.actor,
        )

    observed = committed.observe()
    assert observed["suite_owner"] == committed.leaver_id
    assert observed["key_revoked"] is False
    assert observed["session_revoked"] is False
    assert observed["member_present"] is True
    assert observed["offboard_events"] == 0


@pytest.mark.commits_for_real
def test_every_audit_event_of_the_pass_is_chained(committed: _Fixture) -> None:
    """A flush between `record_entity_change` and commit moved the api_key.revoke
    events out of `session.new`, so the before_commit chain hook never hashed
    them (#1920)."""
    offboarding_service.offboard(
        committed.session,
        committed.leaver_id,
        new_owner_user_id=committed.heir_id,
        confirm_email=committed.leaver_email,
        actor=committed.actor,
    )
    with committed.engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT action, row_hash IS NULL FROM audit_events "
                "WHERE action IN ('api_key.revoke', 'user.offboard', 'suite.transfer')"
            )
        ).all()
    assert {a for a, _ in rows} >= {"api_key.revoke", "user.offboard"}
    assert [a for a, unhashed in rows if unhashed] == []


def test_the_preview_holds_no_row_locks(committed: _Fixture) -> None:
    """A GET must not serialise the workspace's admin writes behind a screen
    (#1922): after a preview on one connection, another can still lock an
    admin row without waiting."""
    # An ADMIN leaver: only then does the preview consult the cross-table guard.
    # Seeded on the fixture's REAL-commit connection, so it must be removed here
    # too — a leaked stored-role admin breaks every later last-admin test.
    departing_admin = _user(committed.session, "admin")
    committed.session.commit()
    try:
        offboarding_service.preview(committed.session, departing_admin.id, actor=committed.actor)
        with committed.engine.connect() as other:
            other.execute(text("SET lock_timeout = '500ms'"))
            locked = other.execute(
                text("SELECT id FROM users WHERE role = 'admin' ORDER BY id FOR UPDATE NOWAIT")
            ).all()
            other.rollback()
        assert locked  # the fixture seeds at least one stored-role admin
    finally:
        committed.session.rollback()
        committed.session.delete(departing_admin)
        committed.session.commit()
