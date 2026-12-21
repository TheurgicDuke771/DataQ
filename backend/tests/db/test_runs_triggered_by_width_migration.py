"""Up/down test for `60c6ae33f7d3_widen_runs_triggered_by`."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DataError, InternalError

from backend.app.db.models import TRIGGERED_BY_MAX_LENGTH, Connection, Run, Suite, User
from backend.tests.support.migrations import load_migration, migration_ops

_FILE = "60c6ae33f7d3_widen_runs_triggered_by.py"


def _run(db: Any, direction: str) -> None:
    with migration_ops(db.connection()):
        getattr(load_migration(_FILE), direction)()
    db.expire_all()


def _width(db: Any) -> int:
    return int(
        db.scalar(
            text(
                "SELECT character_maximum_length FROM information_schema.columns "
                "WHERE table_schema = current_schema() AND table_name = 'runs' "
                "AND column_name = 'triggered_by'"
            )
        )
    )


def _table_file(db: Any) -> int:
    """The table's file: unchanged means the ALTER did not rewrite it."""
    return int(db.scalar(text("SELECT relfilenode FROM pg_class WHERE relname = 'runs'")))


def _run_with(db: Any, marker: str) -> None:
    user = User(aad_object_id=uuid.uuid4().hex, email=f"{uuid.uuid4().hex}@x.io")
    db.add(user)
    db.flush()
    conn = Connection(
        name=f"c-{uuid.uuid4().hex[:6]}", type="postgres", env="dev", config={}, created_by=user.id
    )
    db.add(conn)
    db.flush()
    suite = Suite(name=f"s-{uuid.uuid4().hex[:6]}", connection_id=conn.id, created_by=user.id)
    db.add(suite)
    db.flush()
    db.add(Run(suite_id=suite.id, status="queued", triggered_by=marker))
    db.flush()


def test_revision_chain() -> None:
    module = load_migration(_FILE)
    assert (module.revision, module.down_revision) == ("60c6ae33f7d3", "7893a2fb1e60")


def test_the_widened_length_matches_the_model() -> None:
    """The migration is a frozen copy and never imports the model."""
    assert load_migration(_FILE)._AFTER == TRIGGERED_BY_MAX_LENGTH


def test_down_then_up_keeps_the_table(db_session: Any) -> None:
    assert _width(db_session) == TRIGGERED_BY_MAX_LENGTH  # the fixture schema already has it
    _run(db_session, "downgrade")
    assert _width(db_session) == 256
    with pytest.raises(DataError), db_session.begin_nested():
        _run_with(db_session, "adf:" + "p" * 300)
    _run_with(db_session, "adf:pipeline:run-1")  # code before this keeps writing
    before = _table_file(db_session)

    _run(db_session, "upgrade")

    assert _width(db_session) == TRIGGERED_BY_MAX_LENGTH
    assert _table_file(db_session) == before
    _run_with(db_session, "x" * TRIGGERED_BY_MAX_LENGTH)


def test_downgrade_refuses_while_a_longer_marker_exists(db_session: Any) -> None:
    _run_with(db_session, "adf:" + "p" * 300)
    with pytest.raises(InternalError, match="delete those runs before downgrading"):
        with db_session.begin_nested():
            _run(db_session, "downgrade")
    assert _width(db_session) == TRIGGERED_BY_MAX_LENGTH


def test_the_longest_marker_of_any_characters_fits_the_dedup_index(db_session: Any) -> None:
    """Why the width stops at 576: four-byte characters that do not compress, at full width,
    still fit a btree entry, so no marker the column accepts is refused by its index."""
    marker = "adf:" + "".join(chr(0x1F300 + i % 1500) for i in range(TRIGGERED_BY_MAX_LENGTH - 4))
    _run_with(db_session, marker)
