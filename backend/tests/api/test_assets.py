"""Asset view API tests against a real Postgres (db_session) via TestClient."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

from backend.app.core.auth import get_current_user
from backend.app.db.models import Asset, Check, LineageEdge, Result, Run, Share, Suite, User
from backend.app.db.session import get_db
from backend.app.main import app
from backend.app.services import suite_service

# A fully-resolvable snowflake config (account+database+schema) so a suite target resolves to a
# first-class asset (ADR 0034).
_SF_CONFIG = {"account": "ab12345.eu-west-1", "database": "ANALYTICS", "schema": "PUBLIC"}
_ADMIN_EMAIL = "admin@example.com"


@pytest.fixture
def client(db_session: Any) -> Iterator[TestClient]:
    app.dependency_overrides[get_db] = lambda: db_session
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


def _as(user: User) -> None:
    app.dependency_overrides[get_current_user] = lambda: user


def _user(db_session: Any, email: str, *, role: str = "member") -> User:
    u = User(aad_object_id=uuid.uuid4().hex, email=email, role=role)
    db_session.add(u)
    db_session.flush()
    return u


def _connection(db_session: Any, owner: User) -> Any:
    from backend.app.db.models import Connection

    conn = Connection(
        name=f"sf-{uuid.uuid4().hex[:8]}",
        type="snowflake",
        env="dev",
        config=_SF_CONFIG,
        secret_ref="kv-x",
        created_by=owner.id,
    )
    db_session.add(conn)
    db_session.commit()
    return conn


def _suite(db_session: Any, owner: User, conn: Any, *, name: str, table: str) -> Suite:
    """Create a suite via the service so its target resolves to an asset."""
    return suite_service.create_suite(
        db_session,
        name=name,
        description=None,
        connection_id=conn.id,
        created_by=owner.id,
        target={"table": table},
    )


def _seed_run(db_session: Any, suite: Suite, *, status: str = "fail") -> Run:
    """One succeeded run on `suite` carrying a single check result of `status`."""
    check = Check(
        suite_id=suite.id,
        name=f"c-{uuid.uuid4().hex[:6]}",
        kind="expectation",
        expectation_type="expect_column_values_to_not_be_null",
        config={"column": "x"},
    )
    db_session.add(check)
    db_session.flush()
    run = Run(suite_id=suite.id, status="succeeded", triggered_by="t", asset_id=suite.asset_id)
    db_session.add(run)
    db_session.flush()
    db_session.add(Result(run_id=run.id, check_id=check.id, status=status))
    db_session.commit()
    return run


def _share(db_session: Any, suite: Suite, user: User, permission: str) -> None:
    db_session.add(Share(suite_id=suite.id, user_id=user.id, permission=permission))
    db_session.commit()


# ── the shared world: asset X (2 suites), asset Y (1 suite) ──────────────────


@pytest.fixture
def world(db_session: Any) -> dict[str, Any]:
    owner = _user(db_session, "owner@example.com")
    conn = _connection(db_session, owner)
    s1 = _suite(db_session, owner, conn, name="Orders quality", table="ORDERS")
    s2 = _suite(db_session, owner, conn, name="Orders volume", table="ORDERS")
    s3 = _suite(db_session, owner, conn, name="Customers", table="CUSTOMERS")
    # s1 + s2 share the ORDERS asset; s3 is a distinct asset.
    assert s1.asset_id is not None and s1.asset_id == s2.asset_id
    assert s3.asset_id is not None and s3.asset_id != s1.asset_id
    _seed_run(db_session, s1, status="fail")
    return {
        "owner": owner,
        "conn": conn,
        "s1": s1,
        "s2": s2,
        "s3": s3,
        "asset_x": s1.asset_id,
        "asset_y": s3.asset_id,
    }


# ── list authz ───────────────────────────────────────────────────────────────


def test_owner_sees_both_assets_with_full_suite_counts(
    client: TestClient, world: dict[str, Any]
) -> None:
    _as(world["owner"])
    resp = client.get("/api/v1/assets")
    assert resp.status_code == 200
    by_id = {a["id"]: a for a in resp.json()}
    assert str(world["asset_x"]) in by_id and str(world["asset_y"]) in by_id
    # Asset X composes BOTH orders suites for the owner (full grants).
    assert by_id[str(world["asset_x"])]["suite_count"] == 2
    assert by_id[str(world["asset_y"])]["suite_count"] == 1
    # The failing run rolls up into the asset health.
    assert by_id[str(world["asset_x"])]["worst_severity"] == "fail"


def test_partial_grant_browse_is_workspace_true(client: TestClient, world: dict[str, Any]) -> None:
    """ADR 0037: a view-share on ONLY s1 still sees asset X with suite_count=2 —
    the rollup aggregates over ALL composing suites, identical for every viewer
    (a per-viewer partial would silently disagree between users). Asset Y arrives
    as a full identity row too.
    """
    viewer = _user(client_db(client), "viewer@example.com")
    _share(client_db(client), world["s1"], viewer, "view")
    _as(viewer)
    resp = client.get("/api/v1/assets")
    assert resp.status_code == 200
    by_id = {a["id"]: a for a in resp.json()}
    assert by_id[str(world["asset_x"])]["suite_count"] == 2  # workspace-true
    assert by_id[str(world["asset_x"])]["worst_severity"] == "fail"
    y = by_id[str(world["asset_y"])]
    assert y["name"] == "ANALYTICS.PUBLIC.CUSTOMERS" and y["suite_count"] == 1


def test_edit_share_sees_asset(client: TestClient, world: dict[str, Any]) -> None:
    editor = _user(client_db(client), "editor@example.com")
    _share(client_db(client), world["s1"], editor, "edit")
    _as(editor)
    resp = client.get("/api/v1/assets")
    assert resp.status_code == 200
    assert str(world["asset_x"]) in {a["id"] for a in resp.json()}


def test_no_share_sees_full_rows_workspace_true(client: TestClient, world: dict[str, Any]) -> None:
    """ADR 0037 (supersedes #920's redacted rows): a member with ZERO grants gets
    every asset fully named with the workspace-true rollup — identity and the
    aggregate verdict are workspace knowledge; only suite-derived detail is not.
    """
    outsider = _user(client_db(client), "outsider@example.com")
    _as(outsider)
    resp = client.get("/api/v1/assets")
    assert resp.status_code == 200
    by_id = {a["id"]: a for a in resp.json()}
    x = by_id[str(world["asset_x"])]
    assert x["name"] == "ANALYTICS.PUBLIC.ORDERS"
    assert x["suite_count"] == 2 and x["worst_severity"] == "fail"
    assert by_id[str(world["asset_y"])]["name"] == "ANALYTICS.PUBLIC.CUSTOMERS"


def test_workspace_admin_sees_all(
    client: TestClient, world: dict[str, Any], make_workspace_admin: Any
) -> None:
    admin = _user(client_db(client), _ADMIN_EMAIL)
    make_workspace_admin(_ADMIN_EMAIL)
    _as(admin)
    resp = client.get("/api/v1/assets")
    assert resp.status_code == 200
    by_id = {a["id"]: a for a in resp.json()}
    assert str(world["asset_x"]) in by_id and str(world["asset_y"]) in by_id
    assert by_id[str(world["asset_x"])]["suite_count"] == 2  # admin sees every suite


def test_viewer_role_browses_assets_like_any_grant_holder(
    client: TestClient, world: dict[str, Any]
) -> None:
    """#1476: an ADR-0033 workspace-Viewer with a view-share is a distinct axis from the ADR-0027
    view-share itself (a stale comment here used to say this axis was untested because the role
    didn't exist yet — it shipped 2026-08-16 and the comment was never updated).
    """
    viewer = _user(client_db(client), "viewer-role@example.com", role="viewer")
    _share(client_db(client), world["s1"], viewer, "view")
    _as(viewer)
    resp = client.get("/api/v1/assets")
    assert resp.status_code == 200
    by_id = {a["id"]: a for a in resp.json()}
    assert by_id[str(world["asset_x"])]["suite_count"] == 2  # workspace-true
    assert by_id[str(world["asset_x"])]["worst_severity"] == "fail"
    assert by_id[str(world["asset_y"])]["suite_count"] == 1


# ── detail authz + no-leak ───────────────────────────────────────────────────


def test_owner_detail_has_both_suites(client: TestClient, world: dict[str, Any]) -> None:
    _as(world["owner"])
    resp = client.get(f"/api/v1/assets/{world['asset_x']}")
    assert resp.status_code == 200
    body = resp.json()
    assert len(body["suites"]) == 2  # health across ≥2 suites (the #760 criterion)
    assert {s["my_permission"] for s in body["suites"]} == {"owner"}


def test_view_share_detail_filtered_to_one_suite(client: TestClient, world: dict[str, Any]) -> None:
    viewer = _user(client_db(client), "viewer2@example.com")
    _share(client_db(client), world["s1"], viewer, "view")
    _as(viewer)
    resp = client.get(f"/api/v1/assets/{world['asset_x']}")
    assert resp.status_code == 200
    body = resp.json()
    assert len(body["suites"]) == 1
    assert body["suites"][0]["suite_id"] == str(world["s1"].id)
    assert body["suites"][0]["my_permission"] == "view"


def test_no_share_detail_opens_with_suite_boundary_intact(
    client: TestClient, world: dict[str, Any]
) -> None:
    """ADR 0037: the detail opens for a member with zero grants — identity +
    workspace-true summary in full — while the ITEMIZED layer holds: no suite
    names cross, only `restricted_suite_count`.
    """
    outsider = _user(client_db(client), "outsider2@example.com")
    _as(outsider)
    resp = client.get(f"/api/v1/assets/{world['asset_x']}")
    assert resp.status_code == 200
    body = resp.json()
    assert body["summary"]["name"] == "ANALYTICS.PUBLIC.ORDERS"
    assert body["summary"]["suite_count"] == 2  # workspace-true
    assert body["summary"]["worst_severity"] == "fail"
    assert body["suites"] == []
    assert body["restricted_suite_count"] == 2
    # The suite boundary at the wire: the suite NAMES survive nowhere in the body.
    assert "Orders quality" not in resp.text and "Orders volume" not in resp.text


def test_unknown_asset_404(client: TestClient, world: dict[str, Any]) -> None:
    _as(world["owner"])
    resp = client.get(f"/api/v1/assets/{uuid.uuid4()}")
    assert resp.status_code == 404


def test_detail_split_follows_the_grant(client: TestClient, world: dict[str, Any]) -> None:
    """The visible/restricted suite split moves with the grant, per suite: a
    view-share on s1 lists s1 by name and collapses s2 into the count — and the
    workspace-true summary is identical either way.
    """
    viewer = _user(client_db(client), "outsider3@example.com")
    _share(client_db(client), world["s1"], viewer, "view")
    _as(viewer)
    body = client.get(f"/api/v1/assets/{world['asset_x']}").json()
    assert [s["suite_id"] for s in body["suites"]] == [str(world["s1"].id)]
    assert body["suites"][0]["my_permission"] == "view"
    assert body["restricted_suite_count"] == 1
    assert body["summary"]["suite_count"] == 2


def test_viewer_role_caps_an_edit_share_to_view_on_the_asset_surface(
    client: TestClient, world: dict[str, Any]
) -> None:
    """#1476: the interaction the stale N/A comment left unpinned. A workspace Viewer's
    `edit`→`view` cap (`suite_authz._cap_for_viewer`) is proven against the suite endpoints, but
    this asset detail response stamps `my_permission` from its OWN call into
    `effective_permissions` (asset_view_service.py) — a second call site the cap has to reach
    independently.
    """
    viewer = _user(client_db(client), "viewer-role-edit@example.com", role="viewer")
    _share(client_db(client), world["s1"], viewer, "edit")
    _as(viewer)
    body = client.get(f"/api/v1/assets/{world['asset_x']}").json()
    assert body["suites"][0]["suite_id"] == str(world["s1"].id)
    assert body["suites"][0]["my_permission"] == "view"  # capped, not "edit"


def test_garbage_uuid_is_422_not_500(client: TestClient, world: dict[str, Any]) -> None:
    """Malformed path/query input is a validation error, never a 500 (#570 class)."""
    _as(world["owner"])
    resp = client.get("/api/v1/assets/not-a-uuid")
    assert resp.status_code == 422
    resp = client.get("/api/v1/assets/%00")
    assert resp.status_code == 422
    resp = client.patch("/api/v1/assets/definitely-garbage", json={})
    assert resp.status_code in (403, 422)
    # List query params validate too: limit/offset outside their bounds.
    resp = client.get("/api/v1/assets", params={"limit": "abc"})
    assert resp.status_code == 422
    resp = client.get("/api/v1/assets", params={"limit": 0})
    assert resp.status_code == 422
    resp = client.get("/api/v1/assets", params={"limit": 201})
    assert resp.status_code == 422
    resp = client.get("/api/v1/assets", params={"offset": -1})
    assert resp.status_code == 422


def test_list_pagination_stable_slices(client: TestClient, world: dict[str, Any]) -> None:
    """limit/offset slice the stable (namespace, name) ordering deterministically."""
    _as(world["owner"])
    full = client.get("/api/v1/assets").json()
    assert len(full) == 2
    page1 = client.get("/api/v1/assets", params={"limit": 1, "offset": 0}).json()
    page2 = client.get("/api/v1/assets", params={"limit": 1, "offset": 1}).json()
    assert len(page1) == 1 and len(page2) == 1
    assert [a["id"] for a in full] == [page1[0]["id"], page2[0]["id"]]
    # Past the end → empty page, not an error.
    resp = client.get("/api/v1/assets", params={"offset": 5})
    assert resp.json() == []


def test_list_carries_the_health_score_and_sorts_by_it(
    client: TestClient, db_session: Any, world: dict[str, Any]
) -> None:
    """ORDERS (asset X) sorts after CUSTOMERS by name; by score it comes first — its
    one result failed — and CUSTOMERS, which never ran, has no score and comes last."""
    _as(world["owner"])
    by_name = client.get("/api/v1/assets").json()
    by_score = client.get("/api/v1/assets", params={"sort": "health_score"}).json()

    assert [a["id"] for a in by_name] == [str(world["asset_y"]), str(world["asset_x"])]
    assert [a["id"] for a in by_score] == [str(world["asset_x"]), str(world["asset_y"])]
    # One fail of one evaluated result, default weights → 50.0.
    assert [a["health_score"] for a in by_score] == [50.0, None]
    detail = client.get(f"/api/v1/assets/{world['asset_x']}").json()
    assert detail["summary"]["health_score"] == 50.0


def test_detail_carries_the_score_delta_and_bounds_its_look_back(
    client: TestClient, world: dict[str, Any]
) -> None:
    _as(world["owner"])
    detail = client.get(f"/api/v1/assets/{world['asset_x']}", params={"score_delta_days": 30})
    out_of_range = client.get(f"/api/v1/assets/{world['asset_x']}", params={"score_delta_days": 0})

    body = detail.json()
    assert body["score_delta_days"] == 30
    # Nothing had run 30 days ago, so there is no comparison.
    assert (body["previous_health_score"], body["health_score_delta"]) == (None, None)
    assert out_of_range.status_code == 422


def test_list_rejects_an_unknown_sort(client: TestClient, world: dict[str, Any]) -> None:
    _as(world["owner"])
    resp = client.get("/api/v1/assets", params={"sort": "severity"})
    assert resp.status_code == 422


def test_total_count_header_matches_full_population(
    client: TestClient, world: dict[str, Any]
) -> None:
    """#925: `X-Total-Count` is the unfiltered population `list_visible_assets`
    pages through — with no limit/offset, the world fixture's 2 assets.
    """
    _as(world["owner"])
    resp = client.get("/api/v1/assets")
    assert resp.status_code == 200
    assert resp.headers["x-total-count"] == "2"
    assert len(resp.json()) == 2


def test_total_count_header_pins_truncation_beyond_the_page(
    client: TestClient, world: dict[str, Any]
) -> None:
    """#925's actual defect: a page shorter than the full population must still report the TRUE
    total via the header, so a client whose `limit` is smaller than the workspace can tell a
    truncated page from a complete one — the body alone (2 rows on a `limit=1` page) can't
    distinguish "that's everything" from "there's more".
    """
    db = client_db(client)
    # 3 more bare (suite-less) assets — count_assets counts identity rows, not composing suites.
    for i in range(3):
        db.add(Asset(namespace="snowflake://ab12345.eu-west-1", name=f"EXTRA.T{i}"))
    db.commit()

    _as(world["owner"])
    resp = client.get("/api/v1/assets", params={"limit": 1, "offset": 0})
    assert resp.status_code == 200
    assert len(resp.json()) == 1  # the page is small…
    assert resp.headers["x-total-count"] == "5"  # …but the header says the truth

    # The header is stable across the whole page walk — not itself paginated.
    resp2 = client.get("/api/v1/assets", params={"limit": 1, "offset": 4})
    assert resp2.status_code == 200
    assert len(resp2.json()) == 1
    assert resp2.headers["x-total-count"] == "5"

    # Walking one past the end: an empty page still reports the real total.
    resp3 = client.get("/api/v1/assets", params={"limit": 1, "offset": 5})
    assert resp3.status_code == 200
    assert resp3.json() == []
    assert resp3.headers["x-total-count"] == "5"


def test_summary_flags_failed_and_active_runs(client: TestClient, world: dict[str, Any]) -> None:
    """An operationally-failed latest run (no results → no severity) and an
    in-flight run surface as summary flags so the UI never rolls them up green.
    """
    db = client_db(client)
    db.add(
        Run(
            suite_id=world["s2"].id,
            status="failed",
            triggered_by="t-failed",
            asset_id=world["s2"].asset_id,
        )
    )
    db.add(
        Run(
            suite_id=world["s3"].id,
            status="queued",
            triggered_by="t-queued",
            asset_id=world["s3"].asset_id,
        )
    )
    db.commit()
    _as(world["owner"])
    by_id = {a["id"]: a for a in client.get("/api/v1/assets").json()}
    asset_x = by_id[str(world["asset_x"])]
    assert asset_x["has_failed_run"] is True  # s2's latest run failed
    asset_y = by_id[str(world["asset_y"])]
    assert asset_y["has_active_run"] is True  # s3's latest run is queued
    assert asset_y["has_failed_run"] is False


def test_ungranted_neighbour_arrives_fully_named_at_the_wire(
    client: TestClient, world: dict[str, Any]
) -> None:
    """ADR 0037 (supersedes #845's anonymous node): lineage topology is identity,
    so a neighbour monitored by someone else's suite arrives named, with its TRUE
    monitored flag — asserted at the wire, where the old redaction test looked.
    """
    db = client_db(client)
    stranger = _user(db, "stranger2@example.com")
    conn = _connection(db, stranger)
    secret = _suite(db, stranger, conn, name="Secret mart", table="MART_SECRET_REVENUE")
    assert secret.asset_id is not None
    secret_asset = db.get(Asset, secret.asset_id)
    assert secret_asset is not None
    db.add(
        LineageEdge(
            upstream_asset_id=world["asset_x"],
            downstream_asset_id=secret.asset_id,
            source="dbt",
        )
    )
    db.commit()

    _as(world["owner"])
    resp = client.get(f"/api/v1/assets/{world['asset_x']}")
    assert resp.status_code == 200

    node = next(n for n in resp.json()["downstream"] if n["id"] == str(secret.asset_id))
    assert node["name"] == secret_asset.name
    assert node["namespace"] == secret_asset.namespace
    assert node["is_monitored"] is True  # the true structural fact
    # The suite boundary still holds even here: the stranger's SUITE name does
    # not ride along with the asset identity.
    assert "Secret mart" not in resp.text


def test_asset_with_only_unshared_suites_is_listed_and_openable(
    client: TestClient, world: dict[str, Any]
) -> None:
    """ADR 0037: an asset someone *else* monitors is a full browse row AND an
    openable detail for any member — what stays closed is the suite grain (its
    suite is a count on detail, and the suite endpoint itself keeps 404-no-leak,
    pinned in the suites API tests).
    """
    db = client_db(client)
    stranger = _user(db, "stranger@example.com")
    conn = _connection(db, stranger)
    secret_suite = _suite(db, stranger, conn, name="Secret revenue", table="MART_REVENUE")
    assert secret_suite.asset_id is not None

    _as(world["owner"])
    resp = client.get("/api/v1/assets")
    by_id = {a["id"]: a for a in resp.json()}
    row = by_id[str(secret_suite.asset_id)]
    assert row["name"] == "ANALYTICS.PUBLIC.MART_REVENUE"
    assert row["suite_count"] == 1
    detail = client.get(f"/api/v1/assets/{secret_suite.asset_id}")
    assert detail.status_code == 200
    assert detail.json()["restricted_suite_count"] == 1
    assert "Secret revenue" not in detail.text  # the suite name stays granted


def test_orphan_asset_after_composing_suite_deleted(
    client: TestClient, world: dict[str, Any], make_workspace_admin: Any
) -> None:
    """Deleting an asset's only composing suite (after it ran) orphans the asset. It stays
    visible — to **everyone**, not just admins (ADR 0034 amendment, #845/#846) — with an
    empty suites list and no health.
    """
    db = client_db(client)
    _seed_run(db, world["s3"], status="pass")  # the suite has run history
    suite_service.delete_suite(db, world["s3"].id)  # cascades runs/results (#540)

    _as(world["owner"])
    listed = {a["id"] for a in client.get("/api/v1/assets").json()}
    assert str(world["asset_y"]) in listed  # browse shows what exists
    resp = client.get(f"/api/v1/assets/{world['asset_y']}")
    assert resp.status_code == 200
    body = resp.json()
    assert body["suites"] == []
    assert body["summary"]["suite_count"] == 0
    assert body["summary"]["last_run_at"] is None  # run history died with the suite

    admin = _user(db, _ADMIN_EMAIL)
    make_workspace_admin(_ADMIN_EMAIL)
    _as(admin)
    admin_body = client.get(f"/api/v1/assets/{world['asset_y']}").json()
    assert admin_body["suites"] == []


# ── lineage in detail ────────────────────────────────────────────────────────


def test_detail_includes_lineage_nodes(client: TestClient, world: dict[str, Any]) -> None:
    db = client_db(client)
    # An upstream asset (no suite → not monitored) and a downstream one (monitored
    # = asset Y, which has s3).
    upstream = Asset(namespace="snowflake://ab12345.eu-west-1", name="RAW.ORDERS")
    db.add(upstream)
    db.flush()
    conn_id = world["conn"].id
    db.add(
        LineageEdge(
            upstream_asset_id=upstream.id,
            downstream_asset_id=world["asset_x"],
            source="dbt",
            connection_id=conn_id,
        )
    )
    db.add(
        LineageEdge(
            upstream_asset_id=world["asset_x"],
            downstream_asset_id=world["asset_y"],
            source="dbt",
            connection_id=conn_id,
        )
    )
    db.commit()
    _as(world["owner"])
    body = client.get(f"/api/v1/assets/{world['asset_x']}").json()
    up = {n["name"]: n for n in body["upstream"]}
    down = {n["name"]: n for n in body["downstream"]}
    assert "RAW.ORDERS" in up and up["RAW.ORDERS"]["is_monitored"] is False
    assert (
        "ANALYTICS.PUBLIC.CUSTOMERS" in down
        and down["ANALYTICS.PUBLIC.CUSTOMERS"]["is_monitored"] is True
    )


def _edge(db: Any, up: uuid.UUID, down: uuid.UUID, conn_id: uuid.UUID) -> LineageEdge:
    return LineageEdge(
        upstream_asset_id=up, downstream_asset_id=down, source="dbt", connection_id=conn_id
    )


def test_lineage_cycle_terminates_and_dedupes(client: TestClient, world: dict[str, Any]) -> None:
    """A cycle in `lineage_edges` (X → Y → X) must not hang the BFS; the peer
    node appears exactly once per direction (reachable BOTH upstream and
    downstream), and the start asset never lists itself.
    """
    db = client_db(client)
    conn_id = world["conn"].id
    db.add(_edge(db, world["asset_x"], world["asset_y"], conn_id))
    db.add(_edge(db, world["asset_y"], world["asset_x"], conn_id))
    db.commit()
    _as(world["owner"])
    resp = client.get(f"/api/v1/assets/{world['asset_x']}")
    assert resp.status_code == 200
    body = resp.json()
    assert [n["id"] for n in body["upstream"]] == [str(world["asset_y"])]
    assert [n["id"] for n in body["downstream"]] == [str(world["asset_y"])]


def test_lineage_depth_cap_respected(client: TestClient, world: dict[str, Any]) -> None:
    """A 12-hop downstream chain is cut at the BFS depth cap (10 hops)."""
    db = client_db(client)
    conn_id = world["conn"].id
    chain: list[uuid.UUID] = [world["asset_x"]]
    for i in range(12):
        node = Asset(namespace="snowflake://ab12345.eu-west-1.aws", name=f"CHAIN.N{i:02d}")
        db.add(node)
        db.flush()
        db.add(_edge(db, chain[-1], node.id, conn_id))
        chain.append(node.id)
    db.commit()
    _as(world["owner"])
    body = client.get(f"/api/v1/assets/{world['asset_x']}").json()
    down_ids = [n["id"] for n in body["downstream"]]
    # 10 hops reachable; hops 11 and 12 are beyond the cap.
    assert down_ids == [str(a) for a in chain[1:11]]
    assert str(chain[11]) not in down_ids and str(chain[12]) not in down_ids


# ── PATCH metadata: workspace-admin-only ─────────────────────────────────────


def test_patch_metadata_forbidden_for_owner_non_admin(
    client: TestClient, world: dict[str, Any]
) -> None:
    # The SUITE owner is still NOT a workspace-admin → metadata mutation is 403.
    _as(world["owner"])
    resp = client.patch(f"/api/v1/assets/{world['asset_x']}", json={"description": "hi"})
    assert resp.status_code == 403


def test_patch_metadata_admin_sets_owner_and_description(
    client: TestClient, world: dict[str, Any], make_workspace_admin: Any
) -> None:
    admin = _user(client_db(client), _ADMIN_EMAIL)
    make_workspace_admin(_ADMIN_EMAIL)
    _as(admin)
    resp = client.patch(
        f"/api/v1/assets/{world['asset_x']}",
        json={"description": "The canonical orders table", "owner_user_id": str(admin.id)},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["description"] == "The canonical orders table"
    assert body["owner_user_id"] == str(admin.id)


def test_patch_metadata_unknown_asset_404(
    client: TestClient, world: dict[str, Any], make_workspace_admin: Any
) -> None:
    admin = _user(client_db(client), _ADMIN_EMAIL)
    make_workspace_admin(_ADMIN_EMAIL)
    _as(admin)
    resp = client.patch(f"/api/v1/assets/{uuid.uuid4()}", json={"description": "x"})
    assert resp.status_code == 404


def test_patch_null_vs_omitted_field_semantics(
    client: TestClient, world: dict[str, Any], make_workspace_admin: Any
) -> None:
    """Through the real route: an OMITTED field is left untouched, an explicit
    `null` clears it (`model_fields_set` discrimination).
    """
    admin = _user(client_db(client), _ADMIN_EMAIL)
    make_workspace_admin(_ADMIN_EMAIL)
    _as(admin)
    url = f"/api/v1/assets/{world['asset_x']}"
    seeded = client.patch(url, json={"description": "d1", "owner_user_id": str(admin.id)})
    assert seeded.status_code == 200

    # Omit description, null the owner: description survives, owner clears.
    resp = client.patch(url, json={"owner_user_id": None})
    assert resp.status_code == 200
    body = resp.json()
    assert body["description"] == "d1"
    assert body["owner_user_id"] is None

    # Explicit null description clears it; omitted owner stays cleared.
    resp = client.patch(url, json={"description": None})
    assert resp.status_code == 200
    assert resp.json()["description"] is None

    # Empty body = touch nothing.
    resp = client.patch(url, json={})
    assert resp.status_code == 200
    assert resp.json()["description"] is None


def test_patch_unknown_field_rejected(
    client: TestClient, world: dict[str, Any], make_workspace_admin: Any
) -> None:
    """`extra="forbid"`: a typo'd field must 422, not silently no-op — with
    omitted-vs-null semantics a swallowed typo would read as 'leave unchanged'.
    """
    admin = _user(client_db(client), _ADMIN_EMAIL)
    make_workspace_admin(_ADMIN_EMAIL)
    _as(admin)
    resp = client.patch(f"/api/v1/assets/{world['asset_x']}", json={"descripton": "typo"})
    assert resp.status_code == 422


def test_patch_owner_must_exist(
    client: TestClient, world: dict[str, Any], make_workspace_admin: Any
) -> None:
    """A non-existent owner_user_id is a clean 422 (FK pre-check), never a 500."""
    admin = _user(client_db(client), _ADMIN_EMAIL)
    make_workspace_admin(_ADMIN_EMAIL)
    _as(admin)
    resp = client.patch(
        f"/api/v1/assets/{world['asset_x']}", json={"owner_user_id": str(uuid.uuid4())}
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "asset_owner_invalid"


def test_patch_nul_byte_and_oversized_description_422(
    client: TestClient, world: dict[str, Any], make_workspace_admin: Any
) -> None:
    """The #570 guard class: NUL bytes and over-cap strings are 422s, never 500s."""
    admin = _user(client_db(client), _ADMIN_EMAIL)
    make_workspace_admin(_ADMIN_EMAIL)
    _as(admin)
    url = f"/api/v1/assets/{world['asset_x']}"
    resp = client.patch(url, json={"description": "bad\x00value"})
    assert resp.status_code == 422
    resp = client.patch(url, json={"description": "x" * 1025})
    assert resp.status_code == 422
    # The cap boundary itself is accepted.
    resp = client.patch(url, json={"description": "x" * 1024})
    assert resp.status_code == 200


# ── asset_id exposed on SuiteRead / RunRead (deferred to #760 by #764) ───────


def test_suite_read_exposes_asset_id(client: TestClient, world: dict[str, Any]) -> None:
    _as(world["owner"])
    resp = client.get(f"/api/v1/suites/{world['s1'].id}")
    assert resp.status_code == 200
    assert resp.json()["asset_id"] == str(world["asset_x"])


def test_run_read_exposes_asset_id(client: TestClient, world: dict[str, Any]) -> None:
    run = _seed_run(client_db(client), world["s2"], status="pass")
    _as(world["owner"])
    resp = client.get(f"/api/v1/runs/{run.id}")
    assert resp.status_code == 200
    assert resp.json()["asset_id"] == str(world["asset_x"])


def client_db(client: TestClient) -> Any:
    """The db_session the client's get_db override is bound to."""
    return app.dependency_overrides[get_db]()


def test_column_lineage_pairs_reach_every_member(client: TestClient, world: dict[str, Any]) -> None:
    """#901 under ADR 0037: column pairs are schema metadata — identity — so an
    edge to an asset monitored by someone else's suite still returns its pairs in
    full (the count-only redacted box is retired). Table-grain edges stay null.
    """
    db = client_db(client)
    stranger = _user(db, "stranger3@example.com")
    conn = _connection(db, stranger)
    secret = _suite(db, stranger, conn, name="Secret cols", table="MART_SECRET_COLS")
    assert secret.asset_id is not None
    db.add(
        LineageEdge(
            upstream_asset_id=world["asset_x"],
            downstream_asset_id=secret.asset_id,
            source="unity_catalog",
            connection_id=conn.id,
            columns=[["comment", "sentiment_col"], ["customer_id", "customer_id"]],
        )
    )
    db.add(
        LineageEdge(
            upstream_asset_id=world["asset_x"],
            downstream_asset_id=world["asset_y"],
            source="unity_catalog",
            connection_id=conn.id,
            columns=[["order_id", "order_id"]],
        )
    )
    db.commit()

    _as(world["owner"])
    resp = client.get(f"/api/v1/assets/{world['asset_x']}")
    assert resp.status_code == 200
    edges = {(e["source"], e["target"]): e for e in resp.json()["lineage_edges"]}

    to_secret = edges[(str(world["asset_x"]), str(secret.asset_id))]
    assert to_secret["columns"] == [
        ["comment", "sentiment_col"],
        ["customer_id", "customer_id"],
    ]
    visible = edges[(str(world["asset_x"]), str(world["asset_y"]))]
    assert visible["columns"] == [["order_id", "order_id"]]

    # A table-grain-only edge carries no column payload.
    for e in resp.json()["lineage_edges"]:
        if (e["source"], e["target"]) not in (
            (str(world["asset_x"]), str(secret.asset_id)),
            (str(world["asset_x"]), str(world["asset_y"])),
        ):
            assert e["columns"] is None


def test_json_null_columns_row_never_500s_the_asset_page(
    client: TestClient, world: dict[str, Any]
) -> None:
    """#907 regression, pinned at the exact defect: a `columns` value of JSON `null`
    (what the pre-fix bulk upsert wrote for every no-pairs edge — NOT SQL NULL, so it
    passes `is_not(None)` filters) must render as a no-grain edge, never 500.
    """
    from sqlalchemy import text as sql_text

    db = client_db(client)
    db.add(
        LineageEdge(
            upstream_asset_id=world["asset_x"],
            downstream_asset_id=world["asset_y"],
            source="snowflake",
        )
    )
    db.commit()
    db.execute(
        sql_text(
            "UPDATE lineage_edges SET columns = 'null'::jsonb "
            "WHERE upstream_asset_id = :up AND source = 'snowflake'"
        ),
        {"up": str(world["asset_x"])},
    )
    db.commit()

    _as(world["owner"])
    resp = client.get(f"/api/v1/assets/{world['asset_x']}")
    assert resp.status_code == 200
    edge = next(
        e
        for e in resp.json()["lineage_edges"]
        if (e["source"], e["target"]) == (str(world["asset_x"]), str(world["asset_y"]))
    )
    assert edge["columns"] is None


def test_orm_none_columns_persists_as_sql_null(client: TestClient, world: dict[str, Any]) -> None:
    """#907 write side: a no-pairs edge written through the model must store SQL NULL
    (queryable with IS NULL), not JSON null — `none_as_null=True` pinned.
    """
    from sqlalchemy import text as sql_text

    db = client_db(client)
    db.add(
        LineageEdge(
            upstream_asset_id=world["asset_y"],
            downstream_asset_id=world["asset_x"],
            source="snowflake",
            columns=None,
        )
    )
    db.commit()
    n = db.execute(
        sql_text(
            "SELECT count(*) FROM lineage_edges "
            "WHERE upstream_asset_id = :up AND source = 'snowflake' AND columns IS NULL"
        ),
        {"up": str(world["asset_y"])},
    ).scalar_one()
    assert n == 1


def test_browse_rows_are_byte_identical_across_viewers(
    client: TestClient, world: dict[str, Any], make_workspace_admin: Any
) -> None:
    """ADR 0037 pinned at the wire: the browse row for an asset monitored solely by
    a stranger's suite is BYTE-IDENTICAL for the stranger, an unrelated member, and
    a workspace admin — identity and the workspace-true rollup, one truth for all.
    """
    db = client_db(client)
    stranger = _user(db, "stranger4@example.com")
    conn = _connection(db, stranger)
    secret = _suite(db, stranger, conn, name="Secret browse", table="MART_SECRET_BROWSE")
    assert secret.asset_id is not None
    secret_asset = db.get(Asset, secret.asset_id)
    assert secret_asset is not None
    db.commit()

    def row_for(user: User) -> dict[str, Any]:
        _as(user)
        resp = client.get("/api/v1/assets", params={"limit": 200})
        assert resp.status_code == 200
        rows: dict[str, dict[str, Any]] = {r["id"]: r for r in resp.json()}
        return rows[str(secret.asset_id)]

    member_row = row_for(world["owner"])
    stranger_row = row_for(stranger)
    admin = _user(db, _ADMIN_EMAIL)
    make_workspace_admin(_ADMIN_EMAIL)
    admin_row = row_for(admin)

    assert member_row["name"] == secret_asset.name
    assert member_row["namespace"] == secret_asset.namespace
    assert member_row["suite_count"] == 1
    assert member_row["last_seen"] is not None
    assert member_row == stranger_row == admin_row


# ── DQ scorecard (#889) ──────────────────────────────────────────────────────


def _seed_dimensioned_run(db_session: Any, suite: Any, *, dimension: str, status: str) -> None:
    """A run on `suite` whose single check carries `dimension`."""
    check = Check(
        suite_id=suite.id,
        name=f"c-{uuid.uuid4().hex[:6]}",
        kind="expectation",
        expectation_type="expect_column_values_to_not_be_null",
        config={"column": "x"},
        dimension=dimension,
    )
    db_session.add(check)
    db_session.flush()
    run = Run(suite_id=suite.id, status="succeeded", triggered_by="t", asset_id=suite.asset_id)
    db_session.add(run)
    db_session.flush()
    db_session.add(Result(run_id=run.id, check_id=check.id, status=status))
    db_session.commit()


def test_scorecard_is_workspace_true_across_viewers(
    client: TestClient, world: dict[str, Any]
) -> None:
    """ADR 0037's core rule, applied to the scorecard: the aggregate covers ALL
    composing suites, so two people looking at the same asset see the same numbers.
    """
    db = client_db(client)
    _seed_dimensioned_run(db, world["s2"], dimension="uniqueness", status="fail")

    _as(world["owner"])
    owner_card = client.get(f"/api/v1/assets/{world['asset_x']}").json()["scorecard"]
    # Guard the guard: the fixture must actually produce a covered dimension.
    assert [d["dimension"] for d in owner_card["covered"]] == ["uniqueness"]
    assert owner_card["covered"][0]["score"] == 50.0  # ADR 0005: all-fail is 50, not 0

    viewer = _user(db, "scorecard-outsider@example.com")
    _share(db, world["s1"], viewer, "view")  # s1 only — s2 stays restricted
    _as(viewer)
    body = client.get(f"/api/v1/assets/{world['asset_x']}").json()
    assert body["restricted_suite_count"] == 1  # s2 really is hidden from them
    assert body["scorecard"] == owner_card


def test_unclassified_checks_are_reported_not_bucketed(
    client: TestClient, world: dict[str, Any]
) -> None:
    """The world fixture's check predates ADR 0038 (no dimension), which is exactly
    the shape every existing check has. It must be counted, not filed anywhere.
    """
    _as(world["owner"])
    card = client.get(f"/api/v1/assets/{world['asset_x']}").json()["scorecard"]
    assert card["unclassified_checks"] == 1
    assert card["covered"] == []
    assert len(card["uncovered"]) == 7  # nothing was inferred from the NULL


def test_scorecard_shape_is_serialised(client: TestClient, world: dict[str, Any]) -> None:
    _as(world["owner"])
    card = client.get(f"/api/v1/assets/{world['asset_x']}").json()["scorecard"]
    assert set(card) == {"covered", "uncovered", "unclassified_checks"}
    for row in card["covered"]:
        assert set(row) == {"dimension", "checks_total", "checks_passing", "score"}


# ── profiler-detected classifications on the asset (ADR 0049) ────────────────


def _detect(db_session: Any, asset_id: Any, column: str = "Contact") -> None:
    from types import SimpleNamespace

    from backend.app.db.models import Asset
    from backend.app.services.column_detections import record_profile_detections

    emails = [{"value": f"u{i}@example.com", "count": 1} for i in range(10)]
    asset = db_session.get(Asset, asset_id)
    record_profile_detections(
        db_session, asset, [SimpleNamespace(column=column, top_values=emails)], full_profile=True
    )


def _dismiss(client: TestClient, asset_id: Any, column: str, dismissed: bool) -> Any:
    return client.patch(
        f"/api/v1/assets/{asset_id}/classifications",
        json={"column": column, "dismissed": dismissed},
    )


def test_detail_lists_detected_classifications_and_when_it_last_looked(
    client: TestClient, world: dict[str, Any]
) -> None:
    _as(world["owner"])
    before = client.get(f"/api/v1/assets/{world['asset_x']}").json()
    assert before["detected_classifications"] == []
    assert before["detected_classifications_refreshed_at"] is None, "never looked"

    _detect(client_db(client), world["asset_x"])
    body = client.get(f"/api/v1/assets/{world['asset_x']}").json()
    (entry,) = body["detected_classifications"]
    assert entry["column"] == "Contact" and entry["detector"] == "email"
    assert entry["effect"] == "masks"
    assert entry["dismissed"] is False and entry["dismissed_at"] is None
    assert entry["first_detected_at"] == entry["last_detected_at"]
    assert body["detected_classifications_refreshed_at"] is not None


def test_a_detection_under_the_columns_own_warehouse_tag_says_the_tag_decides(
    client: TestClient, world: dict[str, Any]
) -> None:
    """`effective_column_tags` never lets a detection overwrite an own verdict, so the row must
    not read "masked" when a `public` tag is in fact showing the column."""
    from backend.app.db.models import Asset

    db = client_db(client)
    asset = db.get(Asset, world["asset_x"])
    asset.column_tags = {"contact": "public"}
    db.commit()
    _detect(db, world["asset_x"])
    _as(world["owner"])
    (entry,) = client.get(f"/api/v1/assets/{world['asset_x']}").json()["detected_classifications"]
    assert entry["effect"] == "overridden_by_tag" and entry["dismissed"] is False


def test_dismissing_a_detection_is_admin_only(client: TestClient, world: dict[str, Any]) -> None:
    _detect(client_db(client), world["asset_x"])
    _as(world["owner"])  # the SUITE owner, not a workspace admin: dismissal loosens masking
    assert _dismiss(client, world["asset_x"], "contact", True).status_code == 403


def test_admin_dismisses_and_restores_a_detection_and_the_floor_follows(
    client: TestClient, world: dict[str, Any], make_workspace_admin: Any
) -> None:
    from sqlalchemy import select

    from backend.app.db.models import Asset, AuditEvent
    from backend.app.services.column_tags import DETECTED, effective_column_tags

    db = client_db(client)
    _detect(db, world["asset_x"])
    admin = _user(db, _ADMIN_EMAIL)
    make_workspace_admin(_ADMIN_EMAIL)
    _as(admin)
    asset = db.get(Asset, world["asset_x"])
    assert effective_column_tags(db, asset) == {"contact": DETECTED}, "precondition: masked"

    resp = _dismiss(client, world["asset_x"], "CONTACT", True)
    assert resp.status_code == 200
    body = resp.json()
    assert body["column"] == "Contact" and body["dismissed"] is True and body["dismissed_at"]
    assert body["effect"] == "dismissed"
    assert effective_column_tags(db, asset) is None, "the rung is gone from the floor"
    detail = client.get(f"/api/v1/assets/{world['asset_x']}").json()
    assert detail["detected_classifications"][0]["dismissed"] is True, "still listed, as overruled"

    restored = _dismiss(client, world["asset_x"], "contact", False).json()
    assert restored["dismissed"] is False and restored["dismissed_at"] is None
    assert restored["effect"] == "masks"
    assert effective_column_tags(db, asset) == {"contact": DETECTED}

    events = db.scalars(
        select(AuditEvent).where(AuditEvent.action == "asset.classification_update")
    ).all()
    # Order-independent: the events share one transaction timestamp in this fixture.
    assert sorted((e.before["dismissed"], e.after["dismissed"]) for e in events) == [
        (False, True),
        (True, False),
    ]
    assert all(e.actor_user_id == admin.id for e in events)


def test_dismissing_an_unknown_column_or_asset_is_404(
    client: TestClient, world: dict[str, Any], make_workspace_admin: Any
) -> None:
    admin = _user(client_db(client), _ADMIN_EMAIL)
    make_workspace_admin(_ADMIN_EMAIL)
    _as(admin)
    no_column = _dismiss(client, world["asset_x"], "nothing", True)
    assert no_column.status_code == 404
    assert no_column.json()["error"]["code"] == "classification_not_found"
    assert _dismiss(client, uuid.uuid4(), "contact", True).status_code == 404


def test_a_column_name_with_a_slash_can_be_dismissed(
    client: TestClient, world: dict[str, Any], make_workspace_admin: Any
) -> None:
    """File headers and quoted identifiers may hold `/`; the column travels in the body."""
    db = client_db(client)
    _detect(db, world["asset_x"], column="contact/email")
    admin = _user(db, _ADMIN_EMAIL)
    make_workspace_admin(_ADMIN_EMAIL)
    _as(admin)
    resp = _dismiss(client, world["asset_x"], "contact/email", True)
    assert resp.status_code == 200 and resp.json()["effect"] == "dismissed"


# ── effective owners (ADR 0056 §3) ───────────────────────────────────────────


def _owner_fields(client: TestClient, asset_id: Any) -> tuple[set[str], str, int]:
    resp = client.get(f"/api/v1/assets/{asset_id}")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    return (
        {o["email"] for o in body["owners"]},
        body["owner_source"],
        body["restricted_owner_suite_count"],
    )


def test_suite_owners_are_named_only_through_suites_the_reader_can_view(
    client: TestClient, world: dict[str, Any]
) -> None:
    db = client_db(client)
    other = _user(db, "other-owner@example.com")
    s4 = _suite(db, other, world["conn"], name="Orders other", table="ORDERS")
    assert s4.asset_id == world["asset_x"]
    reader = _user(db, "reader@example.com")
    _share(db, world["s1"], reader, "view")

    _as(world["owner"])
    as_owner = _owner_fields(client, world["asset_x"])
    _as(reader)
    as_reader = _owner_fields(client, world["asset_x"])
    _as(other)
    as_other = _owner_fields(client, world["asset_x"])

    # Withheld suites are counted, whoever owns them: the reader sees s1 only, so s2 (whose
    # owner is still named through s1) and s4 both count.
    assert as_owner == ({"owner@example.com"}, "suite", 1)
    assert as_reader == ({"owner@example.com"}, "suite", 2)
    assert as_other == ({"other-owner@example.com"}, "suite", 2)


def test_a_workspace_admin_sees_every_suite_owner(
    client: TestClient, world: dict[str, Any], make_workspace_admin: Any
) -> None:
    db = client_db(client)
    other = _user(db, "other2@example.com")
    _suite(db, other, world["conn"], name="Orders more", table="ORDERS")
    admin = _user(db, _ADMIN_EMAIL)
    make_workspace_admin(_ADMIN_EMAIL)
    _as(admin)
    assert _owner_fields(client, world["asset_x"]) == (
        {"owner@example.com", "other2@example.com"},
        "suite",
        0,
    )


def test_an_explicit_owner_wins_and_is_workspace_visible(
    client: TestClient, world: dict[str, Any]
) -> None:
    db = client_db(client)
    steward = _user(db, "steward@example.com")
    asset = db.get(Asset, world["asset_x"])
    asset.owner_user_id = steward.id
    db.commit()
    outsider = _user(db, "outsider-owner@example.com")
    _as(outsider)
    assert _owner_fields(client, world["asset_x"]) == ({"steward@example.com"}, "asset", 0)


def test_owners_follow_a_suite_transfer_at_once(client: TestClient, world: dict[str, Any]) -> None:
    db = client_db(client)
    heir = _user(db, "heir-owner@example.com")
    for suite in (world["s1"], world["s2"]):
        suite.created_by = heir.id
    db.commit()
    _as(heir)
    assert _owner_fields(client, world["asset_x"]) == ({"heir-owner@example.com"}, "suite", 0)


def test_an_asset_nobody_owns_says_none(client: TestClient, world: dict[str, Any]) -> None:
    db = client_db(client)
    for suite in (world["s1"], world["s2"]):
        suite.created_by = None
    db.commit()
    _as(world["owner"])
    assert _owner_fields(client, world["asset_x"]) == (set(), "none", 0)
