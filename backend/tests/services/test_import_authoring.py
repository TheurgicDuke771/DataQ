"""Only the import authors an imported suite (ADR 0057 §5): every authoring door refuses it, and
a person may change only an imported check's dimension, tags, switch and snooze."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from fastmcp.exceptions import ToolError
from sqlalchemy import func, select

from backend.app.core.auth import get_current_user
from backend.app.db.models import (
    EXTERNAL_ENGINE,
    IMPORTED_KIND,
    IMPORTED_ORIGIN,
    Check,
    CheckVersion,
    Connection,
    Schedule,
    Suite,
    TriggerBinding,
    User,
)
from backend.app.db.session import get_db
from backend.app.main import app
from backend.app.mcp import server
from backend.app.services import (
    check_service,
    contract_service,
    schedule_service,
    suite_io_service,
    suite_service,
    trigger_binding_service,
)
from backend.app.services.import_guard import ImportedReadOnlyError


def _user(db: Any) -> User:
    user = User(aad_object_id=uuid.uuid4().hex, email=f"a-{uuid.uuid4().hex[:8]}@example.com")
    db.add(user)
    db.flush()
    return user


def _suite(db: Any, owner: User, *, origin: str = IMPORTED_ORIGIN) -> Suite:
    conn = Connection(
        name=f"sf-{uuid.uuid4().hex[:8]}",
        type="snowflake",
        env="dev",
        config={"account": "a", "database": "D", "schema": "S"},
        secret_ref="kv-sf",
        created_by=owner.id,
    )
    db.add(conn)
    db.flush()
    suite = Suite(
        name=f"s-{uuid.uuid4().hex[:6]}",
        connection_id=conn.id,
        created_by=owner.id,
        target={"table": "ORDERS"},
        origin=origin,
    )
    db.add(suite)
    db.commit()
    return suite


def _imported_check(db: Any, suite: Suite, name: str = "not_null_orders_id") -> Check:
    check = Check(
        suite_id=suite.id,
        name=name,
        kind=IMPORTED_KIND,
        engine=EXTERNAL_ENGINE,
        origin=IMPORTED_ORIGIN,
        expectation_type="external:dbt",
        config={},
        external_ref={"provider": "dbt", "unique_id": f"test.shop.{name}"},
    )
    db.add(check)
    db.commit()
    return check


@pytest.fixture
def owner(db_session: Any) -> User:
    return _user(db_session)


@pytest.fixture
def suite(db_session: Any, owner: User) -> Suite:
    return _suite(db_session, owner)


def test_no_check_can_be_added_to_an_imported_suite(db_session: Any, suite: Suite) -> None:
    with pytest.raises(ImportedReadOnlyError, match="add a check"):
        check_service.create_check(
            db_session,
            suite_id=suite.id,
            name="mine",
            kind="expectation",
            expectation_type="expect_column_values_to_not_be_null",
            config={"column": "id"},
            warn_threshold=None,
            fail_threshold=None,
            critical_threshold=None,
        )
    assert db_session.scalar(select(func.count()).where(Check.suite_id == suite.id)) == 0


def test_no_person_creates_an_imported_check(db_session: Any, owner: User) -> None:
    user_suite = _suite(db_session, owner, origin="user")
    with pytest.raises(ImportedReadOnlyError, match="only the test-results import"):
        check_service.create_check(
            db_session,
            suite_id=user_suite.id,
            name="forged",
            kind="expectation",
            expectation_type="expect_column_values_to_not_be_null",
            config={"column": "id"},
            warn_threshold=None,
            fail_threshold=None,
            critical_threshold=None,
            origin=IMPORTED_ORIGIN,
        )


@pytest.mark.parametrize(
    "change",
    [
        {"name": "renamed"},
        {"config": {"column": "x"}},
        {"expectation_type": "expect_other"},
        {"engine": "gx"},
        {"warn_threshold": Decimal("1")},
    ],
)
def test_an_imported_checks_definition_is_the_providers(
    db_session: Any, suite: Suite, change: dict[str, Any]
) -> None:
    check = _imported_check(db_session, suite)
    with pytest.raises(ImportedReadOnlyError, match="change this check's definition"):
        check_service.update_check(db_session, suite.id, check.id, **change)
    db_session.refresh(check)
    assert (check.name, check.config, check.engine) == ("not_null_orders_id", {}, EXTERNAL_ENGINE)


def test_a_person_may_set_an_imported_checks_dimension_tags_and_switch(
    db_session: Any, suite: Suite
) -> None:
    check = _imported_check(db_session, suite)

    check_service.update_check(
        db_session, suite.id, check.id, dimension="completeness", tags=["finance"], enabled=False
    )

    db_session.refresh(check)
    assert (check.dimension, check.enabled, check.tag_names) == ("completeness", False, ["finance"])
    assert db_session.scalar(select(func.count()).where(CheckVersion.check_id == check.id)) == 1
    with pytest.raises(check_service.CheckConfigInvalidError):
        check_service.update_check(db_session, suite.id, check.id, dimension="nonsense")


def test_an_imported_check_can_be_snoozed_and_switched_in_bulk(
    db_session: Any, suite: Suite
) -> None:
    check = _imported_check(db_session, suite)
    check_service.snooze_check(db_session, suite.id, check.id, hours=2)
    check_service.bulk_set_enabled(db_session, suite.id, [check.id], enabled=False)
    db_session.refresh(check)
    assert check.alert_snoozed_until is not None and check.enabled is False


def test_an_imported_check_is_never_deleted_thresholded_or_restored(
    db_session: Any, suite: Suite
) -> None:
    check, other = _imported_check(db_session, suite), _imported_check(db_session, suite, "u")
    with pytest.raises(ImportedReadOnlyError, match="delete this check"):
        check_service.delete_check(db_session, suite.id, check.id)
    with pytest.raises(ImportedReadOnlyError, match="delete these checks"):
        check_service.bulk_delete_checks(db_session, suite.id, [check.id, other.id])
    with pytest.raises(ImportedReadOnlyError, match="set thresholds"):
        check_service.bulk_set_thresholds(
            db_session, suite.id, [check.id], warn_threshold=Decimal("1")
        )
    with pytest.raises(ImportedReadOnlyError, match="restore a version"):
        check_service.restore_check_version(db_session, suite.id, check.id, 1)
    assert db_session.scalar(select(func.count()).where(Check.suite_id == suite.id)) == 2


def test_an_imported_suites_target_and_policy_are_the_imports(
    db_session: Any, suite: Suite
) -> None:
    with pytest.raises(ImportedReadOnlyError, match="change the run target"):
        suite_service.update_suite(db_session, suite.id, target={"table": "OTHER"})
    with pytest.raises(ImportedReadOnlyError, match="sample redaction policy"):
        suite_service.set_column_policy(
            db_session, suite.id, identifier_column="id", pii_columns=[]
        )
    renamed = suite_service.update_suite(db_session, suite.id, name="dbt: orders", tags=["dbt"])
    assert (renamed.name, renamed.target) == ("dbt: orders", {"table": "ORDERS"})


def test_an_imported_suite_is_never_scheduled_or_bound(
    db_session: Any, owner: User, suite: Suite
) -> None:
    with pytest.raises(ImportedReadOnlyError, match="schedule this suite"):
        schedule_service.create_schedule(
            db_session, suite_id=suite.id, cron_expr="0 * * * *", user_id=owner.id
        )
    with pytest.raises(ImportedReadOnlyError, match="bind this suite"):
        trigger_binding_service.create_binding(
            db_session,
            provider="adf",
            pipeline_or_dag_id="nightly",
            env="dev",
            suite_id=suite.id,
            user_id=owner.id,
        )
    # Nor chained onto: an imported suite never runs, so the binding would never fire.
    downstream = _suite(db_session, owner, origin="user")
    with pytest.raises(ImportedReadOnlyError, match="trigger from this suite"):
        trigger_binding_service.create_binding(
            db_session,
            provider="suite",
            pipeline_or_dag_id=str(suite.id),
            env=None,
            suite_id=downstream.id,
            user_id=owner.id,
        )
    assert db_session.scalar(select(func.count()).select_from(Schedule)) == 0
    assert db_session.scalar(select(func.count()).select_from(TriggerBinding)) == 0


def test_an_imported_suite_is_never_exported_applied_or_contract_linked(
    db_session: Any, owner: User, suite: Suite
) -> None:
    with pytest.raises(ImportedReadOnlyError, match="export this suite"):
        suite_io_service.export_suite(db_session, suite)
    with pytest.raises(ImportedReadOnlyError, match="apply a document"):
        suite_io_service.apply_document(
            db_session,
            suite,
            version=1,
            name=suite.name,
            description=None,
            checks=[],
            prune=True,
            dry_run=True,
            actor_id=owner.id,
        )
    with pytest.raises(ImportedReadOnlyError, match="link a data contract"):
        contract_service.link_suite(
            db_session, suite, contract_id=uuid.uuid4(), contract_object="orders", actor_id=owner.id
        )
    contract_service.link_suite(  # unlinking stays possible
        db_session, suite, contract_id=None, contract_object=None, actor_id=owner.id
    )


@pytest.fixture
def client(db_session: Any) -> Iterator[TestClient]:
    app.dependency_overrides[get_db] = lambda: db_session
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


def test_both_dry_run_doors_refuse_an_imported_suite(
    client: TestClient, db_session: Any, owner: User, suite: Suite, monkeypatch: Any
) -> None:
    app.dependency_overrides[get_current_user] = lambda: owner
    response = client.post(
        f"/api/v1/suites/{suite.id}/checks/dryrun",
        json={
            "expectation_type": "expect_column_values_to_not_be_null",
            "config": {"column": "id"},
        },
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "imported_read_only"

    monkeypatch.setattr(server, "get_session", lambda: db_session)
    monkeypatch.setattr(db_session, "close", lambda: None)
    monkeypatch.setattr(server, "resolve_current_user", lambda _session: owner)
    with pytest.raises(ToolError, match="dry-run a check"):
        server.dryrun_check(str(suite.id), "expect_column_values_to_not_be_null", {"column": "id"})
