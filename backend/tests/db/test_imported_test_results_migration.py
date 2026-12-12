"""Up/down test for `6dd9f2659104_add_imported_test_results_schema` (ADR 0057)."""

from __future__ import annotations

import contextlib
import uuid
from typing import Any

import pytest
from alembic.migration import MigrationContext
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, InternalError

from backend.app.db.models import (
    CHECK_ENGINES,
    CHECK_KINDS,
    CHECK_ORIGINS,
    EXTERNAL_ENGINE,
    IMPORTED_KIND,
    IMPORTED_ORIGIN,
    SUITE_ORIGINS,
)
from backend.app.services.orchestration_service import _ORCH_TRIGGER_PREDICATE
from backend.tests.support.migrations import load_migration, migration_ops

_FILE = "6dd9f2659104_add_imported_test_results_schema.py"
_PIPELINE_COLUMNS = {"test_results_pending_since", "test_results_import"}


def _run(db: Any, monkeypatch: pytest.MonkeyPatch, direction: str) -> None:
    """The revision's own statements; CONCURRENTLY stripped and no autocommit block, which
    cannot run inside this fixture's open transaction."""
    module = load_migration(_FILE)
    for builder in ("_create_sql", "_drop_sql"):
        statements = [sql.replace("CONCURRENTLY ", "") for sql in getattr(module, builder)()]
        monkeypatch.setattr(module, builder, lambda statements=statements: statements)
    original = module._dedup_sql

    def dedup(predicate: str) -> tuple[list[str], str]:
        concurrent, rename = original(predicate)
        return [sql.replace("CONCURRENTLY ", "") for sql in concurrent], rename

    monkeypatch.setattr(module, "_dedup_sql", dedup)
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
    names = [name for name, _, _ in load_migration(_FILE)._INDEXES]
    return set(
        db.scalars(text("SELECT indexname FROM pg_indexes WHERE indexname = ANY(:n)"), {"n": names})
    )


def _dedup_predicate(db: Any) -> str:
    return str(
        db.scalar(
            text("SELECT indexdef FROM pg_indexes WHERE indexname = 'uq_runs_suite_triggered_by'")
        )
    )


def _suite(db: Any, origin: str = "user") -> uuid.UUID:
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
            "INSERT INTO suites (id, name, connection_id, created_by, origin) "
            "VALUES (:id, :name, :cid, :uid, :origin)"
        ),
        {
            "id": suite_id,
            "name": f"s-{suite_id.hex[:8]}",
            "cid": conn_id,
            "uid": user_id,
            "origin": origin,
        },
    )
    return suite_id


def _imported_check(db: Any, suite_id: uuid.UUID, unique_id: str) -> None:
    db.execute(
        text(
            "INSERT INTO checks (id, suite_id, name, kind, engine, origin, expectation_type, "
            "config, external_ref) VALUES (:id, :sid, :name, 'imported', 'external', 'imported', "
            "'external:dbt', '{}'::jsonb, CAST(:ref AS jsonb))"
        ),
        {
            "id": uuid.uuid4(),
            "sid": suite_id,
            "name": f"t-{uuid.uuid4().hex[:6]}",
            "ref": f'{{"provider": "dbt", "unique_id": "{unique_id}"}}',
        },
    )


def _run_row(db: Any, suite_id: uuid.UUID, marker: str) -> None:
    db.execute(
        text(
            "INSERT INTO runs (id, suite_id, status, triggered_by) "
            "VALUES (:id, :sid, 'succeeded', :marker)"
        ),
        {"id": uuid.uuid4(), "sid": suite_id, "marker": marker},
    )


def test_revision_chain() -> None:
    module = load_migration(_FILE)
    assert (module.revision, module.down_revision) == ("6dd9f2659104", "82095b409568")


def test_the_frozen_vocabularies_match_the_model() -> None:
    """The migration is a frozen copy and must never import the model; this is the one place
    the two are compared. The imported values stay out of the authoring vocabularies."""
    module = load_migration(_FILE)
    assert module._KINDS == CHECK_KINDS
    assert module._ENGINES == CHECK_ENGINES
    assert module._SUITE_ORIGINS == SUITE_ORIGINS
    assert module._CHECK_ORIGINS == CHECK_ORIGINS
    assert IMPORTED_KIND not in CHECK_KINDS
    assert EXTERNAL_ENGINE not in CHECK_ENGINES
    assert IMPORTED_ORIGIN not in (*SUITE_ORIGINS, *CHECK_ORIGINS)


def test_the_dedup_predicate_matches_the_service() -> None:
    module = load_migration(_FILE)
    assert module._DEDUP_AFTER == str(_ORCH_TRIGGER_PREDICATE)


def test_down_then_up(db_session: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    _run(db_session, monkeypatch, "downgrade")  # the fixture schema already has it
    assert "external_ref" not in _columns(db_session, "checks")
    assert not _PIPELINE_COLUMNS & _columns(db_session, "pipeline_runs")
    assert _indexes(db_session) == set()
    assert "import:%" not in _dedup_predicate(db_session)
    assert "suite:%" in _dedup_predicate(db_session)
    with pytest.raises(IntegrityError), db_session.begin_nested():
        _suite(db_session, origin="imported")
    suite_id = _suite(db_session)
    _run_row(db_session, suite_id, "dbt:nightly:run-1")  # code before this keeps writing

    _run(db_session, monkeypatch, "upgrade")

    assert "external_ref" in _columns(db_session, "checks")
    assert _PIPELINE_COLUMNS <= _columns(db_session, "pipeline_runs")
    assert _indexes(db_session) == {
        "uq_checks_imported_external_ref",
        "uq_suites_imported_per_asset",
        "ix_pipeline_runs_test_results_pending",
    }
    assert "import:%" in _dedup_predicate(db_session)
    imported = _suite(db_session, origin="imported")
    _imported_check(db_session, imported, "test.shop.not_null_orders_id")
    _run_row(db_session, imported, "import:dbt:nightly:inv-1")


def test_downgrade_refuses_while_imported_rows_exist(
    db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _suite(db_session, origin="imported")
    with pytest.raises(InternalError, match="delete them before downgrading"):
        with db_session.begin_nested():
            _run(db_session, monkeypatch, "downgrade")
    assert "import:%" in _dedup_predicate(db_session)


def test_old_code_upserts_still_infer_the_widened_dedup_index(db_session: Any) -> None:
    """Code before this revision names the narrower predicate in ON CONFLICT; Postgres accepts
    an arbiter index whose predicate that statement's implies."""
    suite_id = _suite(db_session)
    narrow = load_migration(_FILE)._DEDUP_BEFORE
    upsert = text(
        "INSERT INTO runs (id, suite_id, status, triggered_by) "
        "VALUES (:id, :sid, 'queued', 'dbt:nightly:run-9') "
        f"ON CONFLICT (suite_id, triggered_by) WHERE {narrow} DO NOTHING"
    )
    for _ in range(2):
        db_session.execute(upsert, {"id": uuid.uuid4(), "sid": suite_id})
    assert (
        db_session.scalar(
            text("SELECT count(*) FROM runs WHERE suite_id = :sid"), {"sid": suite_id}
        )
        == 1
    )


def test_an_imported_test_is_unique_per_suite(db_session: Any) -> None:
    suite_id = _suite(db_session, origin="imported")
    _imported_check(db_session, suite_id, "test.shop.unique_orders_id")
    with pytest.raises(IntegrityError), db_session.begin_nested():
        _imported_check(db_session, suite_id, "test.shop.unique_orders_id")
    _imported_check(db_session, _suite(db_session, origin="imported"), "test.shop.unique_orders_id")


def test_an_import_run_is_deduplicated(db_session: Any) -> None:
    suite_id = _suite(db_session, origin="imported")
    _run_row(db_session, suite_id, "import:dbt:nightly:inv-1")
    with pytest.raises(IntegrityError), db_session.begin_nested():
        _run_row(db_session, suite_id, "import:dbt:nightly:inv-1")


@pytest.mark.parametrize(
    ("column", "value"), [("kind", "bogus"), ("engine", "bogus"), ("origin", "bogus")]
)
def test_the_widened_vocabularies_stay_closed(db_session: Any, column: str, value: str) -> None:
    suite_id = _suite(db_session, origin="imported")
    _imported_check(db_session, suite_id, "test.shop.x")
    with pytest.raises(IntegrityError), db_session.begin_nested():
        db_session.execute(
            text(f"UPDATE checks SET {column} = :v WHERE suite_id = :sid"),  # nosec B608
            {"v": value, "sid": suite_id},
        )


def test_a_retry_after_a_partial_upgrade_completes(
    db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The autocommit block commits the columns and constraints before the revision is
    stamped, so a failed build is retried against a schema that already has them: here the
    dedup rebuild stopped after creating its scratch index, and one index build was left
    INVALID."""
    db_session.execute(text("DROP INDEX uq_suites_imported_per_asset"))
    db_session.execute(
        text(
            "UPDATE pg_index SET indisvalid = false "
            "WHERE indexrelid = 'ix_pipeline_runs_test_results_pending'::regclass"
        )
    )
    db_session.execute(
        text(
            "CREATE UNIQUE INDEX uq_runs_suite_triggered_by_next ON runs (suite_id, triggered_by) "
            f"WHERE {load_migration(_FILE)._DEDUP_AFTER}"
        )
    )

    _run(db_session, monkeypatch, "upgrade")

    assert _indexes(db_session) == {
        "uq_checks_imported_external_ref",
        "uq_suites_imported_per_asset",
        "ix_pipeline_runs_test_results_pending",
    }
    assert db_session.scalar(
        text(
            "SELECT indisvalid FROM pg_index "
            "WHERE indexrelid = 'ix_pipeline_runs_test_results_pending'::regclass"
        )
    )
    assert "import:%" in _dedup_predicate(db_session)
    assert (
        db_session.scalar(text("SELECT to_regclass('uq_runs_suite_triggered_by_next') IS NULL"))
        is True
    )
