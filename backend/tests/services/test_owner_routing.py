"""Owner routing (ADR 0056 §4 to §7) against a real Postgres."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from backend.app.core.auth import get_current_user
from backend.app.db.models import (
    Asset,
    Check,
    Connection,
    Incident,
    LineageEdge,
    Notification,
    Result,
    Run,
    Share,
    Suite,
    SuiteNotification,
    User,
)
from backend.app.db.session import get_db
from backend.app.main import app
from backend.app.services import incident_service, owner_routing


class _World:
    def __init__(self, db: Any) -> None:
        self.db = db
        self.up_owner = self.user("up-owner")
        self.conn = Connection(
            name=f"c-{uuid.uuid4().hex[:8]}",
            type="snowflake",
            env="dev",
            config={},
            created_by=self.up_owner.id,
        )
        db.add(self.conn)
        db.flush()
        self.upstream = self.asset("ORDERS")
        self.suite = self.suite_on(self.upstream, self.up_owner, name="Orders quality")
        self.check = self.check_on(self.suite, name="id not null")

    def user(self, name: str) -> User:
        user = User(
            id=uuid.uuid4(), aad_object_id=None, email=f"{name}-{uuid.uuid4().hex[:6]}@a.io"
        )
        self.db.add(user)
        self.db.flush()
        return user

    def asset(self, name: str) -> Asset:
        asset = Asset(namespace="snowflake://acct/RETAIL", name=f"{name}-{uuid.uuid4().hex}")
        self.db.add(asset)
        self.db.flush()
        return asset

    def suite_on(self, asset: Asset, owner: User, *, name: str = "s") -> Suite:
        suite = Suite(
            name=f"{name}-{uuid.uuid4().hex[:4]}",
            connection_id=self.conn.id,
            asset_id=asset.id,
            created_by=owner.id,
        )
        self.db.add(suite)
        self.db.flush()
        return suite

    def check_on(self, suite: Suite, *, name: str) -> Check:
        check = Check(
            suite_id=suite.id,
            name=name,
            expectation_type="expect_column_values_to_not_be_null",
            dimension="completeness",
            config={},
        )
        self.db.add(check)
        self.db.flush()
        return check

    def downstream_of(self, up: Asset, owner: User) -> Asset:
        down = self.asset("DOWN")
        self.suite_on(down, owner)
        self.db.add(
            LineageEdge(
                upstream_asset_id=up.id,
                downstream_asset_id=down.id,
                source="dbt",
                connection_id=self.conn.id,
            )
        )
        self.db.flush()
        return down

    def open(self, *, check: Check | None = None, tier: str = "fail") -> list[uuid.UUID]:
        """Open an incident the way a run does, and return what the sync says it opened."""
        check = check or self.check
        run = Run(
            suite_id=self.suite.id,
            status="succeeded",
            triggered_by="t",
            asset_id=self.upstream.id,
        )
        self.db.add(run)
        self.db.flush()
        self.db.add(Result(run_id=run.id, check_id=check.id, status=tier, metric_value=0.5))
        self.db.commit()
        return incident_service.sync_incidents_for_run(self.db, run_id=run.id)

    def feed(self, user: User) -> list[Notification]:
        return list(
            self.db.scalars(
                select(Notification)
                .where(Notification.user_id == user.id)
                .order_by(Notification.created_at)
            )
        )


@pytest.fixture
def world(db_session: Any) -> _World:
    return _World(db_session)


def test_the_sync_returns_only_the_incidents_it_opened(world: _World) -> None:
    opened = world.open()
    assert len(opened) == 1
    reopened = world.open()
    assert reopened == []  # the second breach attaches


def test_the_owner_and_a_downstream_owner_are_told_what_each_may_see(world: _World) -> None:
    down_owner = world.user("down-owner")
    down = world.downstream_of(world.upstream, down_owner)

    owner_routing.route_opened_incidents(world.db, world.open())

    [own] = world.feed(world.up_owner)
    assert own.kind == "incident_owner"
    assert world.check.name in own.body and world.suite.name in own.body
    assert "1 asset downstream may be affected" in own.body
    assert own.deep_link.endswith(f"?incident={own.incident_id}")
    [theirs] = world.feed(down_owner)
    assert theirs.kind == "incident_downstream"
    assert theirs.asset_id == world.upstream.id
    assert down.name in theirs.title
    # No view on the failing suite: neither the suite nor the check is named, and the link is
    # the asset page, not the incident.
    assert world.suite.name not in theirs.title + theirs.body
    assert world.check.name not in theirs.title + theirs.body
    assert "completeness" in theirs.body
    assert theirs.deep_link == f"/assets/{world.upstream.id}"
    incident = world.db.get(Incident, own.incident_id)
    assert (incident.owner_notifications_sent, incident.owner_notifications_capped) == (2, 0)


def test_an_incident_nobody_owns_routes_with_nobody_told(world: _World) -> None:
    world.suite.created_by = None
    world.db.flush()

    opened = world.open()
    owner_routing.route_opened_incidents(world.db, opened)

    incident = world.db.get(Incident, opened[0])
    assert (incident.owner_notifications_sent, incident.owner_notifications_capped) == (0, 0)
    assert world.feed(world.up_owner) == []


def test_a_downstream_owner_with_view_is_told_the_suite_and_check(world: _World) -> None:
    down_owner = world.user("down-viewer")
    world.downstream_of(world.upstream, down_owner)
    world.db.add(Share(suite_id=world.suite.id, user_id=down_owner.id, permission="view"))
    world.db.commit()

    owner_routing.route_opened_incidents(world.db, world.open())

    [theirs] = world.feed(down_owner)
    assert world.check.name in theirs.body and world.suite.name in theirs.body
    assert "?incident=" in theirs.deep_link


@pytest.mark.parametrize(
    ("enabled", "alert_on", "tier", "routes"),
    [
        (False, "warn", "critical", False),
        (True, "fail", "warn", False),
        (True, "fail", "fail", True),
        (True, "warn", "warn", True),
        (True, "always", "warn", True),
    ],
)
def test_only_an_incident_the_alert_policy_alerts_on_is_routed(
    world: _World, enabled: bool, alert_on: str, tier: str, routes: bool
) -> None:
    world.db.add(SuiteNotification(suite_id=world.suite.id, enabled=enabled, alert_on=alert_on))
    world.db.commit()

    opened = world.open(tier=tier)
    owner_routing.route_opened_incidents(world.db, opened)

    assert bool(world.feed(world.up_owner)) is routes
    capped = world.db.get(Incident, opened[0]).owner_notifications_capped
    assert (capped is not None) is routes


def test_a_snoozed_check_routes_nothing(world: _World) -> None:
    world.check.alert_snoozed_until = datetime.now(UTC) + timedelta(hours=1)
    world.db.commit()
    owner_routing.route_opened_incidents(world.db, world.open())
    assert world.feed(world.up_owner) == []


def test_a_user_hears_once_per_incident_however_many_of_their_assets_it_reaches(
    world: _World,
) -> None:
    world.downstream_of(world.upstream, world.up_owner)
    owner_routing.route_opened_incidents(world.db, world.open())
    assert [n.kind for n in world.feed(world.up_owner)] == ["incident_owner"]


def test_routing_the_same_incident_twice_writes_nothing_new(world: _World) -> None:
    opened = world.open()
    owner_routing.route_opened_incidents(world.db, opened)
    owner_routing.route_opened_incidents(world.db, opened)
    assert len(world.feed(world.up_owner)) == 1


def test_the_caps_are_applied_and_counted_in_people(world: _World) -> None:
    owners = [world.user(f"d{i}") for i in range(30)]
    for owner in owners:
        world.downstream_of(world.upstream, owner)
    world.db.commit()

    opened = world.open()
    owner_routing.route_opened_incidents(world.db, opened)

    told = world.db.scalars(
        select(Notification.user_id).where(Notification.incident_id == opened[0])
    ).all()
    assert len(told) == owner_routing.MAX_RECIPIENTS
    assert world.up_owner.id in told  # the asset's own owner comes first
    # 31 candidates: 1 owner + 25 walked downstream owners + 5 owners of unwalked assets.
    incident = world.db.get(Incident, opened[0])
    assert incident.owner_notifications_sent == owner_routing.MAX_RECIPIENTS
    assert incident.owner_notifications_capped == 31 - owner_routing.MAX_RECIPIENTS


def test_a_downstream_entry_folds_within_six_hours_and_turns_unread(world: _World) -> None:
    down_owner = world.user("folded")
    world.downstream_of(world.upstream, down_owner)
    owner_routing.route_opened_incidents(world.db, world.open())
    [entry] = world.feed(down_owner)
    entry.read_at = datetime.now(UTC)
    world.db.commit()

    second = world.open(check=world.check_on(world.suite, name="amount positive"))
    owner_routing.route_opened_incidents(world.db, second)

    [entry] = world.feed(down_owner)
    world.db.refresh(entry)
    assert entry.occurrences == 2
    assert entry.read_at is None
    assert entry.incident_id == second[0]
    assert len(world.feed(world.up_owner)) == 2  # the asset's own owner hears each incident


def test_a_downstream_entry_older_than_the_window_is_not_folded_into(world: _World) -> None:
    down_owner = world.user("unfolded")
    world.downstream_of(world.upstream, down_owner)
    owner_routing.route_opened_incidents(world.db, world.open())
    [entry] = world.feed(down_owner)
    entry.last_occurred_at = datetime.now(UTC) - owner_routing.FOLD_WINDOW - timedelta(minutes=1)
    world.db.commit()

    owner_routing.route_opened_incidents(
        world.db, world.open(check=world.check_on(world.suite, name="late"))
    )

    assert [n.occurrences for n in world.feed(down_owner)] == [1, 1]


def test_one_failing_incident_does_not_stop_the_others(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = world.open()
    second = world.open(check=world.check_on(world.suite, name="second"))
    real = owner_routing._route

    def flaky(session: Any, incident_id: uuid.UUID) -> None:
        if incident_id == first[0]:
            raise RuntimeError("lineage store down")
        real(session, incident_id)

    monkeypatch.setattr(owner_routing, "_route", flaky)
    owner_routing.route_opened_incidents(world.db, [*first, *second])

    assert [n.incident_id for n in world.feed(world.up_owner)] == second


# ── through the API: the feed read and assignment ────────────────────────────


@pytest.fixture
def client(db_session: Any) -> Iterator[TestClient]:
    app.dependency_overrides[get_db] = lambda: db_session
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


def _as(user: User) -> None:
    app.dependency_overrides[get_current_user] = lambda: user


def test_the_feed_withholds_the_suite_and_incident_from_a_reader_without_view(
    world: _World, client: TestClient
) -> None:
    down_owner = world.user("reader")
    world.downstream_of(world.upstream, down_owner)
    owner_routing.route_opened_incidents(world.db, world.open())

    _as(down_owner)
    [row] = client.get("/api/v1/notifications").json()
    _as(world.up_owner)
    [up_owner_view] = client.get("/api/v1/notifications").json()

    assert row["kind"] == "incident_downstream"
    assert (row["suite_id"], row["incident_id"], row["incident_link"]) == (None, None, None)
    assert row["asset_id"] == str(world.upstream.id)
    assert up_owner_view["suite_id"] == str(world.suite.id)
    assert up_owner_view["incident_id"] is not None


def test_an_entry_written_while_the_reader_could_view_is_withheld_once_they_cannot(
    world: _World, client: TestClient
) -> None:
    reader = world.user("lost-view")
    world.downstream_of(world.upstream, reader)
    share = Share(suite_id=world.suite.id, user_id=reader.id, permission="edit")
    world.db.add(share)
    world.db.commit()
    [incident_id] = world.open()
    owner_routing.route_opened_incidents(world.db, [incident_id])
    _as(world.up_owner)
    client.patch(f"/api/v1/incidents/{incident_id}/assignee", json={"user_id": str(reader.id)})
    assert {n.kind for n in world.feed(reader)} == {"incident_downstream", "incident_assigned"}
    world.db.delete(share)
    world.db.commit()

    _as(reader)
    rows = client.get("/api/v1/notifications").json()

    assert {r["kind"] for r in rows} == {"incident_downstream", "incident_assigned"}
    for row in rows:
        shown = row["title"] + row["body"] + row["deep_link"]
        assert world.suite.name not in shown and world.check.name not in shown
        assert str(incident_id) not in shown
        assert row["deep_link"] == f"/assets/{world.upstream.id}"
        assert (row["suite_id"], row["incident_id"], row["incident_link"]) == (None, None, None)
        assert world.upstream.name in row["title"]
    marked = client.post(f"/api/v1/notifications/{rows[0]['id']}/read").json()
    assert str(incident_id) not in marked["deep_link"] + marked["body"]


def test_assigning_someone_else_tells_them_and_self_assignment_tells_nobody(
    world: _World, client: TestClient
) -> None:
    editor = world.user("assignee")
    world.db.add(Share(suite_id=world.suite.id, user_id=editor.id, permission="edit"))
    world.db.commit()
    [incident_id] = world.open()
    _as(world.up_owner)

    self_assigned = client.patch(
        f"/api/v1/incidents/{incident_id}/assignee", json={"user_id": str(world.up_owner.id)}
    )
    assigned = client.patch(
        f"/api/v1/incidents/{incident_id}/assignee", json={"user_id": str(editor.id)}
    )

    assert (self_assigned.status_code, assigned.status_code) == (200, 200)
    assert [n.kind for n in world.feed(world.up_owner)] == []
    [entry] = world.feed(editor)
    assert entry.kind == "incident_assigned"
    assert entry.incident_id == incident_id


def test_the_incident_detail_says_how_many_owners_were_left_out(
    world: _World, client: TestClient
) -> None:
    [incident_id] = world.open()
    _as(world.up_owner)
    before = client.get(f"/api/v1/incidents/{incident_id}").json()
    owner_routing.route_opened_incidents(world.db, [incident_id])
    after = client.get(f"/api/v1/incidents/{incident_id}").json()
    counts = ("owner_notifications_sent", "owner_notifications_capped")
    assert [before[k] for k in counts] == [None, None]
    assert [after[k] for k in counts] == [1, 0]
