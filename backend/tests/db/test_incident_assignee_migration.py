"""Up/down test for `84d03ba37c54_add_incident_assignee_and_notification_kind` (ADR 0056)."""

from __future__ import annotations

import contextlib
import uuid
from typing import Any

import pytest
from alembic.migration import MigrationContext
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from backend.tests.support.migrations import load_migration, migration_ops

_FILE = "84d03ba37c54_add_incident_assignee_and_notification_kind.py"
_INCIDENT_COLUMNS = {"assignee_user_id", "assigned_at", "assigned_by"}
_NOTIFICATION_COLUMNS = {"kind", "asset_id", "occurrences", "last_occurred_at"}


def _run(db: Any, monkeypatch: pytest.MonkeyPatch, direction: str) -> None:
    """The revision's own statements; CONCURRENTLY stripped and no autocommit block, which
    cannot run inside this fixture's open transaction."""
    module = load_migration(_FILE)
    for builder in ("_create_sql", "_drop_sql"):
        statements = [sql.replace("CONCURRENTLY ", "") for sql in getattr(module, builder)()]
        monkeypatch.setattr(module, builder, lambda statements=statements: statements)
    monkeypatch.setattr(
        MigrationContext, "autocommit_block", lambda _self: contextlib.nullcontext()
    )
    with migration_ops(db.connection()):
        getattr(module, direction)()
    db.expire_all()


def _columns(db: Any, table: str) -> set[str]:
    return set(
        db.scalars(
            text(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = current_schema() AND table_name = :t"
            ),
            {"t": table},
        )
    )


def _indexes(db: Any) -> set[str]:
    module = load_migration(_FILE)
    names = [name for name, _, _ in module._INDEXES]
    return set(
        db.scalars(text("SELECT indexname FROM pg_indexes WHERE indexname = ANY(:n)"), {"n": names})
    )


def _suite_and_user(db: Any) -> tuple[uuid.UUID, uuid.UUID]:
    user_id, conn_id, suite_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    db.execute(
        text("INSERT INTO users (id, aad_object_id, email) VALUES (:id, :oid, :email)"),
        {"id": user_id, "oid": uuid.uuid4().hex, "email": f"m-{user_id.hex[:8]}@acme.io"},
    )
    db.execute(
        text(
            "INSERT INTO connections (id, name, type, env, config, secret_ref, created_by) "
            "VALUES (:id, :name, 'postgres', 'dev', '{}'::jsonb, 'kv', :uid)"
        ),
        {"id": conn_id, "name": f"c-{conn_id.hex[:8]}", "uid": user_id},
    )
    db.execute(
        text(
            "INSERT INTO suites (id, name, connection_id, created_by) "
            "VALUES (:id, :name, :cid, :uid)"
        ),
        {"id": suite_id, "name": f"s-{suite_id.hex[:8]}", "cid": conn_id, "uid": user_id},
    )
    return suite_id, user_id


def _old_code_feed_row(db: Any, suite_id: uuid.UUID, user_id: uuid.UUID) -> uuid.UUID:
    """A feed row as code before this revision writes it: no kind, no fold columns."""
    row_id = uuid.uuid4()
    db.execute(
        text(
            "INSERT INTO notifications (id, user_id, suite_id, severity, title, body, deep_link) "
            "VALUES (:id, :uid, :sid, 'fail', 't', 'b', '/runs/x')"
        ),
        {"id": row_id, "uid": user_id, "sid": suite_id},
    )
    return row_id


def test_revision_chain() -> None:
    module = load_migration(_FILE)
    assert (module.revision, module.down_revision) == ("84d03ba37c54", "82013ebfcd89")


def test_down_then_up_keeps_old_rows_as_run_entries(
    db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _run(db_session, monkeypatch, "downgrade")  # the fixture schema already has it
    assert not _INCIDENT_COLUMNS & _columns(db_session, "incidents")
    assert not _NOTIFICATION_COLUMNS & _columns(db_session, "notifications")
    assert _indexes(db_session) == set()
    suite_id, user_id = _suite_and_user(db_session)
    row_id = _old_code_feed_row(db_session, suite_id, user_id)

    _run(db_session, monkeypatch, "upgrade")

    assert _INCIDENT_COLUMNS <= _columns(db_session, "incidents")
    assert _NOTIFICATION_COLUMNS <= _columns(db_session, "notifications")
    assert _indexes(db_session) == {
        "ix_incidents_active_assignee",
        "ix_incidents_assigned_by",
        "ix_notifications_owner_fold",
        "ix_notifications_asset_id",
    }
    kind, occurrences, last = db_session.execute(
        text("SELECT kind, occurrences, last_occurred_at FROM notifications WHERE id = :id"),
        {"id": row_id},
    ).one()
    assert (kind, occurrences, last) == ("run", 1, None)
    # Old code keeps writing without naming the new columns.
    _old_code_feed_row(db_session, suite_id, user_id)


def test_the_kind_vocabulary_is_closed(db_session: Any) -> None:
    suite_id, user_id = _suite_and_user(db_session)
    row_id = _old_code_feed_row(db_session, suite_id, user_id)
    with pytest.raises(IntegrityError), db_session.begin_nested():
        db_session.execute(
            text("UPDATE notifications SET kind = 'bogus' WHERE id = :id"), {"id": row_id}
        )
    for kind in ("incident_owner", "incident_downstream", "incident_assigned"):
        db_session.execute(
            text("UPDATE notifications SET kind = :k WHERE id = :id"), {"k": kind, "id": row_id}
        )


def test_the_assignee_index_covers_only_assigned_incidents(db_session: Any) -> None:
    indexdef = db_session.scalar(
        text("SELECT indexdef FROM pg_indexes WHERE indexname = 'ix_incidents_active_assignee'")
    )
    assert indexdef.endswith("WHERE (assignee_user_id IS NOT NULL)")


def test_a_retry_after_a_partial_upgrade_completes(
    db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The autocommit block commits the columns before the revision is stamped, so a failed
    index build is retried against a schema that already has them."""
    db_session.execute(text("DROP INDEX ix_notifications_owner_fold"))
    db_session.execute(
        text(
            "UPDATE pg_index SET indisvalid = false "
            "WHERE indexrelid = 'ix_incidents_active_assignee'::regclass"
        )
    )

    _run(db_session, monkeypatch, "upgrade")

    assert _indexes(db_session) >= {"ix_notifications_owner_fold", "ix_incidents_active_assignee"}
    assert db_session.scalar(
        text(
            "SELECT indisvalid FROM pg_index "
            "WHERE indexrelid = 'ix_incidents_active_assignee'::regclass"
        )
    )
