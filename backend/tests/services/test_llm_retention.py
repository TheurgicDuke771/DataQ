"""`llm_invocations` retention (#2824): content cleared first, the record deleted later."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select

from backend.app.db.models import Check, Connection, Incident, LlmInvocation, Result, Run, User
from backend.app.services import incident_service, llm_rca, llm_retention, suite_service
from backend.tests.support.llm_helpers import admin_user

_SF_CONFIG = {"account": "ab12345.eu-west-1", "database": "ANALYTICS", "schema": "PUBLIC"}
_NARRATIVE = {"summary": "bad loader", "ranked_hypotheses": [], "blind_spots": []}


def _incident(db: Any, owner: User) -> Incident:
    conn = Connection(
        name=f"sf-{uuid.uuid4().hex[:8]}",
        type="snowflake",
        env="dev",
        config=_SF_CONFIG,
        secret_ref="kv-x",
        created_by=owner.id,
    )
    db.add(conn)
    db.commit()
    suite = suite_service.create_suite(
        db,
        name=f"s-{uuid.uuid4().hex[:6]}",
        description=None,
        connection_id=conn.id,
        created_by=owner.id,
        target={"table": "ORDERS"},
    )
    check = Check(
        suite_id=suite.id,
        name="orders_not_null",
        kind="expectation",
        expectation_type="expect_column_values_to_not_be_null",
        config={"column": "id"},
    )
    db.add(check)
    db.flush()
    run = Run(suite_id=suite.id, status="succeeded", asset_id=suite.asset_id)
    db.add(run)
    db.flush()
    db.add(Result(run_id=run.id, check_id=check.id, status="fail", metric_value=0.4))
    db.commit()
    incident_service.sync_incidents_for_run(db, run_id=run.id)
    incident: Incident | None = db.scalars(
        select(Incident).where(Incident.suite_id == suite.id)
    ).first()
    assert incident is not None
    return incident


def _row(
    db: Any,
    *,
    age_days: int,
    kind: str = "sql_generation",
    status: str = "succeeded",
    request: dict[str, Any] | None = None,
    response: dict[str, Any] | None = None,
    error: str | None = None,
) -> uuid.UUID:
    when = datetime.now(UTC) - timedelta(days=age_days)
    row = LlmInvocation(
        kind=kind,
        status=status,
        request=request,
        response=response,
        error=error,
        context_fingerprint="f" * 64,
        input_tokens=120,
        output_tokens=40,
        created_at=when,
        finished_at=when,
    )
    db.add(row)
    db.commit()
    return row.id


def _get(db: Any, row_id: uuid.UUID) -> LlmInvocation | None:
    db.expire_all()
    row: LlmInvocation | None = db.get(LlmInvocation, row_id)
    return row


def test_clears_content_and_keeps_the_record(db_session: Any) -> None:
    row_id = _row(
        db_session,
        age_days=91,
        request={"description": "orders with a negative amount", "include_profile": True},
        response={"sql": "SELECT * FROM orders WHERE amount < -42"},
    )

    assert llm_retention.clear_expired_content(db_session, older_than_days=90) == 1

    row = _get(db_session, row_id)
    assert row is not None
    assert row.response is None
    assert row.error is None
    assert row.request == {"include_profile": True}
    assert row.context_fingerprint == "f" * 64
    assert (row.input_tokens, row.output_tokens) == (120, 40)


def test_clears_a_failed_rows_error(db_session: Any) -> None:
    row_id = _row(db_session, age_days=91, status="failed", error="provider echoed 'x@y.io'")

    assert llm_retention.clear_expired_content(db_session, older_than_days=90) == 1
    row = _get(db_session, row_id)
    assert row is not None
    assert row.error is None


def test_leaves_rows_inside_the_window_and_in_flight_rows(db_session: Any) -> None:
    fresh = _row(db_session, age_days=10, response={"sql": "SELECT 1"})
    running = _row(db_session, age_days=91, status="running", request={"description": "d"})

    assert llm_retention.clear_expired_content(db_session, older_than_days=90) == 0
    fresh_row, running_row = _get(db_session, fresh), _get(db_session, running)
    assert fresh_row is not None and fresh_row.response == {"sql": "SELECT 1"}
    assert running_row is not None and running_row.request == {"description": "d"}


def test_a_cleared_row_is_not_counted_again(db_session: Any) -> None:
    _row(db_session, age_days=91, request={"include_profile": False})

    assert llm_retention.clear_expired_content(db_session, older_than_days=90) == 0


@pytest.mark.parametrize("status", ["open", "acknowledged"])
def test_keeps_the_narrative_of_an_active_incident(db_session: Any, status: str) -> None:
    incident = _incident(db_session, admin_user(db_session, prefix="ret"))
    incident.status = status
    db_session.commit()
    row_id = _row(
        db_session,
        age_days=200,
        kind=llm_rca.RCA_KIND,
        request={"incident_id": str(incident.id)},
        response=_NARRATIVE,
    )
    # A row with no incident id must still clear while an active incident exists:
    # `NULL NOT IN (...)` is NULL, not true.
    other_id = _row(db_session, age_days=200, response={"sql": "SELECT 1"})

    assert llm_retention.clear_expired_content(db_session, older_than_days=90) == 1
    row, other = _get(db_session, row_id), _get(db_session, other_id)
    assert row is not None
    assert row.response == _NARRATIVE
    assert other is not None
    assert other.response is None


def test_clears_the_narrative_once_the_incident_resolves(db_session: Any) -> None:
    incident = _incident(db_session, admin_user(db_session, prefix="ret"))
    incident.status = "resolved"
    incident.resolved_at = datetime.now(UTC)
    db_session.commit()
    row_id = _row(
        db_session,
        age_days=200,
        kind=llm_rca.RCA_KIND,
        request={"incident_id": str(incident.id)},
        response=_NARRATIVE,
    )

    assert llm_retention.clear_expired_content(db_session, older_than_days=90) == 1
    row = _get(db_session, row_id)
    assert row is not None
    assert row.response is None
    assert row.request == {"incident_id": str(incident.id)}
    assert llm_rca.latest_narrative_for_incident(db_session, incident.id) is None


def test_clears_the_narrative_of_an_incident_that_is_gone(db_session: Any) -> None:
    row_id = _row(
        db_session,
        age_days=200,
        kind=llm_rca.RCA_KIND,
        request={"incident_id": str(uuid.uuid4())},
        response=_NARRATIVE,
    )

    assert llm_retention.clear_expired_content(db_session, older_than_days=90) == 1
    row = _get(db_session, row_id)
    assert row is not None
    assert row.response is None


@pytest.mark.parametrize("request_body", [{}, {"incident_id": None}])
def test_clears_a_narrative_with_no_incident_id(
    db_session: Any, request_body: dict[str, Any]
) -> None:
    # An active incident makes the exemption's subquery non-empty, where NULL bites.
    incident = _incident(db_session, admin_user(db_session, prefix="ret"))
    assert incident.status == "open"
    row_id = _row(
        db_session,
        age_days=200,
        kind=llm_rca.RCA_KIND,
        request=request_body,
        response=_NARRATIVE,
    )

    assert llm_retention.clear_expired_content(db_session, older_than_days=90) == 1
    row = _get(db_session, row_id)
    assert row is not None
    assert row.response is None


def test_deletes_finished_rows_past_the_audit_window(db_session: Any) -> None:
    old = _row(db_session, age_days=400)
    young = _row(db_session, age_days=300)
    stuck = _row(db_session, age_days=400, status="pending")

    assert llm_retention.delete_expired_invocations(db_session, older_than_days=365) == 1
    assert _get(db_session, old) is None
    assert _get(db_session, young) is not None
    assert _get(db_session, stuck) is not None


@pytest.mark.parametrize("days", [0, -1])
def test_a_non_positive_window_is_a_no_op(db_session: Any, days: int) -> None:
    row_id = _row(db_session, age_days=4000, response={"sql": "SELECT 1"})

    assert llm_retention.clear_expired_content(db_session, older_than_days=days) == 0
    assert llm_retention.delete_expired_invocations(db_session, older_than_days=days) == 0
    row = _get(db_session, row_id)
    assert row is not None
    assert row.response == {"sql": "SELECT 1"}
