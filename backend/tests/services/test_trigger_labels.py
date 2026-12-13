"""`runs.triggered_by` -> display label, against a real Postgres (#1735)."""

import uuid
from typing import Any

import pytest
from sqlalchemy import event

from backend.app.db.models import User
from backend.app.orchestration.registry import _PROVIDERS, provider_display_names
from backend.app.services.trigger_labels import trigger_labels


def _user(db_session: Any, email: str, display_name: str | None = None) -> User:
    user = User(aad_object_id=uuid.uuid4().hex, email=email, display_name=display_name)
    db_session.add(user)
    db_session.flush()
    return user


@pytest.mark.parametrize(
    ("kind", "prefix"), [("manual", "Manual"), ("mcp", "MCP"), ("probe", "Probe")]
)
def test_user_marker_shows_the_display_name(db_session: Any, kind: str, prefix: str) -> None:
    user = _user(db_session, "olivia@ex", "Olivia Admin")
    marker = f"{kind}:{user.id}"

    assert trigger_labels(db_session, [marker]) == {marker: f"{prefix} — Olivia Admin"}


def test_user_without_a_display_name_shows_the_email(db_session: Any) -> None:
    user = _user(db_session, "otp-user@ex")
    marker = f"manual:{user.id}"

    assert trigger_labels(db_session, [marker]) == {marker: "Manual — otp-user@ex"}


# Fixed ids: a random one differs per process, and parallel workers must collect the same tests.
@pytest.mark.parametrize(
    "rest", [str(uuid.uuid4()), "u1", ""], ids=["unknown-uuid", "not-a-uuid", "empty"]
)
def test_unresolvable_user_marker_shows_the_kind_only(db_session: Any, rest: str) -> None:
    marker = f"manual:{rest}"

    assert trigger_labels(db_session, [marker]) == {marker: "Manual"}


def test_schedule_marker_hides_the_schedule_id(db_session: Any) -> None:
    marker = f"schedule:{uuid.uuid4()}"

    assert trigger_labels(db_session, [marker]) == {marker: "Schedule"}


def test_orchestration_marker_keeps_the_remainder_whole(db_session: Any) -> None:
    # An Airflow run id carries colons, so the remainder is never split.
    marker = "airflow:nightly_etl:scheduled__2026-06-01T00:00:00+00:00"

    assert trigger_labels(db_session, [marker]) == {
        marker: "Apache Airflow — nightly_etl:scheduled__2026-06-01T00:00:00+00:00"
    }


def test_import_marker_names_the_provider_and_keeps_job_and_invocation(db_session: Any) -> None:
    # ADR 0057: the results were evaluated by the provider; DataQ only recorded them.
    marker = "import:dbt:nightly:a438bada-a5dd-4a98-ac5c-4c3513e03948"
    unknown = "import:nope:nightly:inv"

    assert trigger_labels(db_session, [marker, unknown, "import:dbt"]) == {
        marker: "dbt test import — nightly:a438bada-a5dd-4a98-ac5c-4c3513e03948"
    }


def test_suite_marker_names_the_upstream_suite(db_session: Any) -> None:
    # ADR 0051: the one marker that splits — the upstream suite is named, the run id is not shown.
    from backend.app.db.models import Connection, Suite, User

    owner = User(aad_object_id=uuid.uuid4().hex, email=f"l-{uuid.uuid4().hex[:8]}@example.com")
    db_session.add(owner)
    db_session.flush()
    conn = Connection(name="pg", type="postgres", env="dev", config={}, created_by=owner.id)
    db_session.add(conn)
    db_session.flush()
    suite = Suite(name="orders upstream", connection_id=conn.id, created_by=owner.id)
    db_session.add(suite)
    db_session.commit()
    marker = f"suite:{suite.id}:{uuid.uuid4()}"
    gone = f"suite:{uuid.uuid4()}:{uuid.uuid4()}"

    # The owner (or a workspace admin) sees the name; a viewer with no grant on the upstream,
    # and a call with no viewer at all, get the kind only — the name must not leak.
    assert trigger_labels(db_session, [marker, gone], viewer_id=owner.id) == {
        marker: "Suite — orders upstream",
        gone: "Suite",
    }
    stranger = User(aad_object_id=uuid.uuid4().hex, email=f"s-{uuid.uuid4().hex[:8]}@example.com")
    db_session.add(stranger)
    db_session.commit()
    assert trigger_labels(db_session, [marker], viewer_id=stranger.id) == {marker: "Suite"}
    assert trigger_labels(db_session, [marker], viewer_id=stranger.id, include_all=True) == {
        marker: "Suite — orders upstream"
    }
    assert trigger_labels(db_session, [marker]) == {marker: "Suite"}


def test_every_registered_provider_has_a_label() -> None:
    assert set(provider_display_names()) == set(_PROVIDERS)


@pytest.mark.parametrize("marker", ["seed:run:failed", "airflow", "gibberish"])
def test_unknown_shape_gets_no_label(db_session: Any, marker: str) -> None:
    assert trigger_labels(db_session, [marker, None]) == {}


def test_a_page_of_user_markers_costs_one_query(db_session: Any) -> None:
    markers = [f"manual:{_user(db_session, f'u{i}@ex').id}" for i in range(5)]
    statements: list[str] = []
    bind = db_session.get_bind()

    def _count(*args: Any) -> None:
        statements.append(args[2])

    event.listen(bind, "before_cursor_execute", _count)
    try:
        labels = trigger_labels(db_session, markers)
    finally:
        event.remove(bind, "before_cursor_execute", _count)

    assert len(labels) == 5
    assert len(statements) == 1


def test_an_alert_and_the_runs_table_name_every_kind_of_trigger_alike(db_session: Any) -> None:
    """One mapping: the alert's "Triggered by" is the runs-table label up to the name it
    adds for someone allowed to see it, for every marker shape."""
    from backend.app.alerting import render

    user = _user(db_session, "olivia@ex", "Olivia Admin")
    markers = [
        f"manual:{user.id}",
        f"mcp:{user.id}",
        f"probe:{user.id}",
        f"schedule:{uuid.uuid4()}",
        f"suite:{uuid.uuid4()}:{uuid.uuid4()}",
        *(f"{provider}:pipe:run1" for provider in _PROVIDERS),
    ]
    labels = trigger_labels(db_session, markers)

    assert set(labels) == set(markers)
    for marker in markers:
        assert render.triggered_source(marker) == labels[marker].split(" — ")[0], marker
