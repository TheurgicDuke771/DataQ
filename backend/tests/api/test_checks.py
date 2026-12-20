"""Check endpoint tests against a real Postgres (db_session) via TestClient."""

import json
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update
from sqlalchemy.engine.default import DefaultDialect
from sqlalchemy.exc import StatementError

from backend.app.core.auth import get_current_user
from backend.app.datasources.base import CheckOutcome, SuiteOutcome
from backend.app.db.models import (
    AuditEvent,
    Check,
    CheckVersion,
    Connection,
    MonitorBaseline,
    Result,
    Run,
    Suite,
    User,
)
from backend.app.db.session import get_db
from backend.app.main import app
from backend.app.services import dryrun_service


@pytest.fixture
def client(db_session: Any) -> Iterator[TestClient]:
    app.dependency_overrides[get_db] = lambda: db_session
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


def _suite_id(
    client: TestClient,
    db_session: Any,
    conn_type: str = "snowflake",
    target: dict[str, Any] | None = None,
    config: dict[str, Any] | None = None,
) -> str:
    """Create a connection (ORM) + suite (API) and return the suite id."""
    owner = User(aad_object_id=uuid.uuid4().hex, email=f"owner-{uuid.uuid4().hex[:8]}@example.com")
    db_session.add(owner)
    db_session.flush()
    if config is None:
        config = {"account": "ab12345.eu-west-1"} if conn_type == "snowflake" else {}
    conn = Connection(
        name=f"{conn_type}-{uuid.uuid4().hex[:8]}",
        type=conn_type,
        env="dev",
        config=config,
        created_by=owner.id,
    )
    db_session.add(conn)
    db_session.commit()
    body: dict[str, Any] = {"name": "finance", "description": None, "connection_id": str(conn.id)}
    if target is not None:
        body["target"] = target
    resp = client.post("/api/v1/suites", json=body)
    return str(resp.json()["id"])


def _payload(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "name": "orders not null",
        "expectation_type": "expect_column_values_to_not_be_null",
        "config": {"column": "order_id"},
    }
    body.update(overrides)
    return body


# ───────────────────────── create ──────────────────────────────────


_UNBANDED = {
    "expectation_type": "expect_column_distinct_values_to_be_in_set",
    "config": {"column": "status", "value_set": ["a", "b"]},
}


def test_create_rejects_thresholds_on_an_unbanded_set_relation(
    client: TestClient, db_session: Any
) -> None:
    # No unexpected-% in the result (live-verified on Snowflake): thresholds are refused.
    sid = _suite_id(client, db_session)
    resp = client.post(f"/api/v1/suites/{sid}/checks", json=_payload(**_UNBANDED, warn_threshold=5))
    assert resp.status_code == 422
    assert "can never fire" in resp.json()["error"]["message"]

    ok = client.post(f"/api/v1/suites/{sid}/checks", json=_payload(**_UNBANDED))
    assert ok.status_code == 201


def test_threshold_only_patch_rejected_on_an_unbanded_set_relation(
    client: TestClient, db_session: Any
) -> None:
    # A threshold-only PATCH must not slip an inert band onto the type.
    sid = _suite_id(client, db_session)
    cid = client.post(f"/api/v1/suites/{sid}/checks", json=_payload(**_UNBANDED)).json()["id"]
    resp = client.patch(f"/api/v1/suites/{sid}/checks/{cid}", json={"fail_threshold": 10})
    assert resp.status_code == 422
    assert "can never fire" in resp.json()["error"]["message"]


def test_create_returns_201_with_defaults(client: TestClient, db_session: Any) -> None:
    sid = _suite_id(client, db_session)
    resp = client.post(f"/api/v1/suites/{sid}/checks", json=_payload())
    assert resp.status_code == 201
    body = resp.json()
    assert body["suite_id"] == sid
    assert body["kind"] == "expectation"  # default
    assert body["expectation_type"] == "expect_column_values_to_not_be_null"
    assert body["config"] == {"column": "order_id"}
    assert body["warn_threshold"] is None


def test_create_stores_thresholds_as_numbers(client: TestClient, db_session: Any) -> None:
    sid = _suite_id(client, db_session)
    resp = client.post(
        f"/api/v1/suites/{sid}/checks",
        json=_payload(warn_threshold=0.5, fail_threshold=0.9, critical_threshold=0.95),
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["warn_threshold"] == 0.5
    assert body["fail_threshold"] == 0.9
    assert body["critical_threshold"] == 0.95


def test_create_rejects_an_unknown_kind(client: TestClient, db_session: Any) -> None:
    # Every kind in the schema CHECK is now authorable — #593 shipped the last reserved one — so the
    # gate is pinned with a kind that exists nowhere.
    sid = _suite_id(client, db_session)
    resp = client.post(f"/api/v1/suites/{sid}/checks", json=_payload(kind="telepathy"))
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "check_config_invalid"


def test_create_rejects_a_monitor_kind_with_a_mismatched_expectation_type(
    client: TestClient, db_session: Any
) -> None:
    # The kind↔type pairing gate: the run path keys off `kind`, so a junk type
    # would still execute but mislabel every result row.
    sid = _suite_id(client, db_session)
    resp = client.post(f"/api/v1/suites/{sid}/checks", json=_payload(kind="schema_drift"))
    assert resp.status_code == 422
    assert "monitor:schema_drift" in resp.json()["error"]["message"]


def test_create_in_unknown_suite_returns_404(client: TestClient) -> None:
    resp = client.post(f"/api/v1/suites/{uuid.uuid4()}/checks", json=_payload())
    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "suite_not_found"


def test_create_blank_name_or_expectation_returns_422(client: TestClient, db_session: Any) -> None:
    sid = _suite_id(client, db_session)
    blank_name = client.post(f"/api/v1/suites/{sid}/checks", json=_payload(name=""))
    assert blank_name.status_code == 422
    blank_type = client.post(f"/api/v1/suites/{sid}/checks", json=_payload(expectation_type=""))
    assert blank_type.status_code == 422


# ───────────────────────── threshold ordering (#568) ───────────────


def test_create_rejects_inverted_thresholds(client: TestClient, db_session: Any) -> None:
    # derive_status assumes warn <= fail <= critical; a fully inverted set
    # (90/50/10) must 422 at author time, not silently persist as 201.
    sid = _suite_id(client, db_session)
    resp = client.post(
        f"/api/v1/suites/{sid}/checks",
        json=_payload(warn_threshold=90, fail_threshold=50, critical_threshold=10),
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "check_config_invalid"


def test_create_rejects_fail_greater_than_critical(client: TestClient, db_session: Any) -> None:
    sid = _suite_id(client, db_session)
    resp = client.post(
        f"/api/v1/suites/{sid}/checks",
        json=_payload(fail_threshold=10, critical_threshold=5),
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "check_config_invalid"


def test_create_rejects_negative_threshold(client: TestClient, db_session: Any) -> None:
    sid = _suite_id(client, db_session)
    resp = client.post(f"/api/v1/suites/{sid}/checks", json=_payload(warn_threshold=-1))
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "check_config_invalid"


def test_create_accepts_equal_thresholds(client: TestClient, db_session: Any) -> None:
    # Equal is a valid (if unusual) boundary, not "inverted".
    sid = _suite_id(client, db_session)
    resp = client.post(
        f"/api/v1/suites/{sid}/checks",
        json=_payload(warn_threshold=5, fail_threshold=5, critical_threshold=5),
    )
    assert resp.status_code == 201


def test_create_accepts_partially_set_ascending_thresholds(
    client: TestClient, db_session: Any
) -> None:
    # warn unset — only fail <= critical needs to hold, and does.
    sid = _suite_id(client, db_session)
    resp = client.post(
        f"/api/v1/suites/{sid}/checks",
        json=_payload(fail_threshold=5, critical_threshold=20),
    )
    assert resp.status_code == 201


def test_update_rejects_inverted_thresholds(client: TestClient, db_session: Any) -> None:
    sid = _suite_id(client, db_session)
    cid = client.post(
        f"/api/v1/suites/{sid}/checks",
        json=_payload(warn_threshold=1, fail_threshold=5, critical_threshold=20),
    ).json()["id"]
    resp = client.patch(
        f"/api/v1/suites/{sid}/checks/{cid}",
        json={"warn_threshold": 25},  # merged: 25 > fail(5) and 25 > critical(20)
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "check_config_invalid"
    # The rejected PATCH must not have persisted the bad value.
    unchanged = client.get(f"/api/v1/suites/{sid}/checks/{cid}")
    assert unchanged.json()["warn_threshold"] == 1


def test_update_rejects_when_only_touching_one_field_breaks_the_merged_state(
    client: TestClient, db_session: Any
) -> None:
    # A PATCH that never mentions warn_threshold can still violate ordering once merged with the
    # check's EXISTING warn_threshold — the effective post-patch state is what's validated.
    sid = _suite_id(client, db_session)
    cid = client.post(
        f"/api/v1/suites/{sid}/checks",
        json=_payload(warn_threshold=10, fail_threshold=20),
    ).json()["id"]
    resp = client.patch(f"/api/v1/suites/{sid}/checks/{cid}", json={"fail_threshold": 5})
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "check_config_invalid"


def test_update_accepts_valid_ordering(client: TestClient, db_session: Any) -> None:
    sid = _suite_id(client, db_session)
    cid = client.post(f"/api/v1/suites/{sid}/checks", json=_payload()).json()["id"]
    resp = client.patch(
        f"/api/v1/suites/{sid}/checks/{cid}",
        json={"warn_threshold": 1, "fail_threshold": 5, "critical_threshold": 20},
    )
    assert resp.status_code == 200


def test_create_freshness_monitor_rejects_inverted_thresholds(
    client: TestClient, db_session: Any
) -> None:
    # The generic ordering guard is kind-agnostic — it applies to freshness/
    # volume monitor checks too, not just plain expectations.
    sid = _suite_id(client, db_session, conn_type="snowflake")
    resp = client.post(
        f"/api/v1/suites/{sid}/checks",
        json=_freshness_payload(fail_threshold=50, critical_threshold=10),
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "check_config_invalid"


# ───────────────────────── expectation-kind validation (#651) ──────


def test_create_rejects_unknown_expectation_type(client: TestClient, db_session: Any) -> None:
    # Not a GX expectation → 422, never 201 (previously persisted silently).
    sid = _suite_id(client, db_session)
    resp = client.post(
        f"/api/v1/suites/{sid}/checks",
        json=_payload(expectation_type="expect_totally_made_up_thing"),
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "check_config_invalid"
    assert "expect_totally_made_up_thing" in resp.json()["error"]["message"]


def test_create_rejects_missing_required_config_keys(client: TestClient, db_session: Any) -> None:
    # expect_column_values_to_be_between with an empty config lacks the
    # required `column` (and both bounds) — GX construction fails → 422.
    sid = _suite_id(client, db_session)
    resp = client.post(
        f"/api/v1/suites/{sid}/checks",
        json=_payload(expectation_type="expect_column_values_to_be_between", config={}),
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "check_config_invalid"


def test_create_rejects_both_bounds_missing(client: TestClient, db_session: Any) -> None:
    # GX's own root validator: min_value and max_value cannot both be None.
    sid = _suite_id(client, db_session)
    resp = client.post(
        f"/api/v1/suites/{sid}/checks",
        json=_payload(
            expectation_type="expect_column_values_to_be_between", config={"column": "amount"}
        ),
    )
    assert resp.status_code == 422


def test_create_rejects_wrong_typed_config_values(client: TestClient, db_session: Any) -> None:
    sid = _suite_id(client, db_session)
    resp = client.post(
        f"/api/v1/suites/{sid}/checks",
        json=_payload(
            expectation_type="expect_column_values_to_be_between",
            config={"column": "amount", "min_value": "not-a-number", "max_value": []},
        ),
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "check_config_invalid"


def test_create_rejects_unknown_config_keys(client: TestClient, db_session: Any) -> None:
    # GX expectations forbid extra kwargs — a typo'd key must not persist.
    sid = _suite_id(client, db_session)
    resp = client.post(
        f"/api/v1/suites/{sid}/checks",
        json=_payload(config={"column": "order_id", "colunm_typo": "x"}),
    )
    assert resp.status_code == 422


def test_create_rejects_oversized_config_string(client: TestClient, db_session: Any) -> None:
    # A 100KB "column name" previously persisted; the size cap 422s it —
    # including when nested inside a list (value_set-style).
    sid = _suite_id(client, db_session)
    huge = "x" * 100_000
    flat = client.post(f"/api/v1/suites/{sid}/checks", json=_payload(config={"column": huge}))
    assert flat.status_code == 422
    nested = client.post(
        f"/api/v1/suites/{sid}/checks",
        json=_payload(
            expectation_type="expect_column_values_to_be_in_set",
            config={"column": "order_id", "value_set": ["ok", huge]},
        ),
    )
    assert nested.status_code == 422


def test_update_revalidates_expectation_config(client: TestClient, db_session: Any) -> None:
    # PATCH must apply the same gate on the post-patch state: a valid check
    # cannot be edited into garbage, and a rejected PATCH persists nothing.
    sid = _suite_id(client, db_session)
    created = client.post(f"/api/v1/suites/{sid}/checks", json=_payload())
    cid = created.json()["id"]

    bad_type = client.patch(
        f"/api/v1/suites/{sid}/checks/{cid}", json={"expectation_type": "expect_nonsense"}
    )
    assert bad_type.status_code == 422
    bad_config = client.patch(
        f"/api/v1/suites/{sid}/checks/{cid}", json={"config": {"column": "order_id", "bogus": 1}}
    )
    assert bad_config.status_code == 422
    unchanged = client.get(f"/api/v1/suites/{sid}/checks/{cid}").json()
    assert unchanged["expectation_type"] == "expect_column_values_to_not_be_null"
    assert unchanged["config"] == {"column": "order_id"}


def test_create_accepts_long_but_legitimate_config_string(
    client: TestClient, db_session: Any
) -> None:
    # A ~2k-char value-set member (or regex) runs fine on the worker, so the size cap must not
    # reject it — it exists to block junk.
    sid = _suite_id(client, db_session)
    resp = client.post(
        f"/api/v1/suites/{sid}/checks",
        json=_payload(
            expectation_type="expect_column_values_to_be_in_set",
            config={"column": "order_id", "value_set": ["ok", "x" * 2_000]},
        ),
    )
    assert resp.status_code == 201


def test_create_rejects_oversized_config_dict_key(client: TestClient, db_session: Any) -> None:
    # Dict KEYS are strings too — a 100KB key is the same junk class as a 100KB
    # value and must 422 (#651 follow-up: the walk originally skipped keys).
    sid = _suite_id(client, db_session)
    resp = client.post(
        f"/api/v1/suites/{sid}/checks",
        json=_payload(config={"column": "order_id", "k" * 100_000: "x"}),
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "check_config_invalid"
    # The envelope must not round-trip the oversized key back to the client.
    assert len(resp.text) < 5_000


def test_oversized_string_422_does_not_echo_the_input(client: TestClient, db_session: Any) -> None:
    # The 422 envelope is returned AND logged — a 100KB offending value (or a 100KB key on the path
    # to a nested offender) must come back as a bounded path, never the input itself.
    sid = _suite_id(client, db_session)
    huge = "v" * 100_000
    flat = client.post(f"/api/v1/suites/{sid}/checks", json=_payload(config={"column": huge}))
    assert flat.status_code == 422
    assert len(flat.text) < 5_000
    nested_under_huge_key = client.post(
        f"/api/v1/suites/{sid}/checks",
        json=_payload(config={"column": "order_id", "k" * 50_000: {"inner": huge}}),
    )
    assert nested_under_huge_key.status_code == 422
    assert len(nested_under_huge_key.text) < 5_000


def test_deeply_nested_oversized_config_echo_is_bounded(
    client: TestClient, db_session: Any
) -> None:
    # Per-segment truncation alone would still let the ACCUMULATED path grow ~200 chars per nesting
    # level — 50 levels of 1k keys would echo a ~10KB path.
    sid = _suite_id(client, db_session)
    nested: Any = "v" * 100_000
    for i in range(50):
        nested = {f"level_{i}_{'k' * 1_000}": nested}
    resp = client.post(
        f"/api/v1/suites/{sid}/checks", json=_payload(config={"column": "ok", "deep": nested})
    )
    assert resp.status_code == 422
    assert len(resp.text) < 5_000


def test_oversized_walk_tolerates_non_string_dict_keys() -> None:
    # JSON transports only produce string keys, but the MCP tools / direct callers can hand the
    # service arbitrary dicts — an int key must yield the normal 422.
    from backend.app.services.check_service import (
        CheckConfigInvalidError,
        validate_expectation_check,
    )

    with pytest.raises(CheckConfigInvalidError) as exc_info:
        validate_expectation_check(
            "expect_column_values_to_be_in_set",
            {"column": "x", "value_set": {1: "y" * 20_000}},
        )
    assert "exceeds" in str(exc_info.value)


def test_unknown_expectation_type_echo_is_bounded() -> None:
    # REST caps expectation_type at 128 chars, but the MCP tools call the service directly with no
    # such cap.
    from backend.app.services.check_service import (
        CheckConfigInvalidError,
        validate_expectation_check,
    )

    with pytest.raises(CheckConfigInvalidError) as exc_info:
        validate_expectation_check("expect_" + "z" * 5_000, {})
    assert len(str(exc_info.value)) < 500
    assert len(exc_info.value.detail["expectation_type"]) <= 200


def test_patch_not_touching_expectation_skips_gx_validation(
    client: TestClient, db_session: Any
) -> None:
    # A pre-#651 row can hold a config today's pinned GX rejects (there is no backfill).
    sid = _suite_id(client, db_session)
    cid = client.post(f"/api/v1/suites/{sid}/checks", json=_payload()).json()["id"]
    check = db_session.get(Check, uuid.UUID(cid))
    check.config = {"column": "order_id", "legacy_junk_key": 1}  # bypasses the API gate
    db_session.commit()

    rename = client.patch(f"/api/v1/suites/{sid}/checks/{cid}", json={"name": "renamed"})
    assert rename.status_code == 200
    threshold = client.patch(f"/api/v1/suites/{sid}/checks/{cid}", json={"fail_threshold": 5})
    assert threshold.status_code == 200
    # Touching the expectation itself still validates the merged state: the
    # same-value expectation_type PATCH meets the stored junk config → 422.
    touched = client.patch(
        f"/api/v1/suites/{sid}/checks/{cid}",
        json={"expectation_type": "expect_column_values_to_not_be_null"},
    )
    assert touched.status_code == 422


def test_import_rejects_invalid_expectation_check(client: TestClient, db_session: Any) -> None:
    # The import path must not smuggle in a check a direct POST would 422 —
    # and it is atomic, so the bad document writes no suite at all.
    sid = _suite_id(client, db_session)
    suite = client.get(f"/api/v1/suites/{sid}").json()
    document = {
        "version": 1,
        "name": "smuggled",
        "description": None,
        "checks": [
            {
                "name": "junk",
                "kind": "expectation",
                "expectation_type": "expect_totally_made_up_thing",
                "config": {},
            }
        ],
    }
    resp = client.post(
        "/api/v1/suites/import",
        json={"document": document, "connection_id": suite["connection_id"]},
    )
    assert resp.status_code == 422
    names = [s["name"] for s in client.get("/api/v1/suites").json()]
    assert "smuggled" not in names


def test_import_suite_service_rejects_oversized_name(db_session: Any) -> None:
    # The REST import route's `CheckDocumentIn` Pydantic model already caps name/expectation_type at
    # 256/128.
    from backend.app.services import suite_io_service
    from backend.app.services.check_service import CheckConfigInvalidError

    owner = User(aad_object_id=uuid.uuid4().hex, email="importer@example.com")
    db_session.add(owner)
    db_session.flush()
    conn = Connection(
        name=f"snowflake-{uuid.uuid4().hex[:8]}",
        type="snowflake",
        env="dev",
        config={"account": "ab12345.eu-west-1"},
        created_by=owner.id,
    )
    db_session.add(conn)
    db_session.commit()

    with pytest.raises(CheckConfigInvalidError, match="name"):
        suite_io_service.import_suite(
            db_session,
            version=1,
            name="smuggled",
            description=None,
            checks=[
                {
                    "name": "x" * 257,
                    "kind": "expectation",
                    "expectation_type": "expect_column_values_to_not_be_null",
                    "config": {"column": "email"},
                    "warn_threshold": None,
                    "fail_threshold": None,
                    "critical_threshold": None,
                }
            ],
            connection_id=conn.id,
            created_by=owner.id,
        )
    names = [s.name for s in db_session.query(Suite).all()]
    assert "smuggled" not in names


# ───────────────────────── custom-SQL (ADR 0019) ───────────────────


def _custom_sql_payload(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "name": "no negative totals",
        "expectation_type": "unexpected_rows_expectation",
        "config": {"unexpected_rows_query": "SELECT * FROM {batch} WHERE total < 0"},
    }
    body.update(overrides)
    return body


def test_create_custom_sql_on_sql_datasource_returns_201(
    client: TestClient, db_session: Any
) -> None:
    sid = _suite_id(client, db_session, conn_type="snowflake")
    resp = client.post(f"/api/v1/suites/{sid}/checks", json=_custom_sql_payload())
    assert resp.status_code == 201
    assert resp.json()["expectation_type"] == "unexpected_rows_expectation"


def test_create_custom_sql_rejects_non_readonly_query(client: TestClient, db_session: Any) -> None:
    sid = _suite_id(client, db_session, conn_type="snowflake")
    resp = client.post(
        f"/api/v1/suites/{sid}/checks",
        json=_custom_sql_payload(config={"unexpected_rows_query": "DELETE FROM {batch}"}),
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "custom_sql_invalid"


def test_create_custom_sql_on_flatfile_datasource_rejected(
    client: TestClient, db_session: Any
) -> None:
    sid = _suite_id(client, db_session, conn_type="s3")
    resp = client.post(f"/api/v1/suites/{sid}/checks", json=_custom_sql_payload())
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "custom_sql_invalid"


def test_update_custom_sql_to_non_readonly_query_rejected(
    client: TestClient, db_session: Any
) -> None:
    sid = _suite_id(client, db_session, conn_type="snowflake")
    created = client.post(f"/api/v1/suites/{sid}/checks", json=_custom_sql_payload())
    check_id = created.json()["id"]
    # PATCH only the config (query) — the effective custom-SQL check must be
    # re-validated against the post-patch state.
    resp = client.patch(
        f"/api/v1/suites/{sid}/checks/{check_id}",
        json={"config": {"unexpected_rows_query": "DROP TABLE orders"}},
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "custom_sql_invalid"


# ───────────────────────── monitors (freshness / volume, ADR 0012) ──


def _freshness_payload(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "name": "orders fresh",
        "kind": "freshness",
        "expectation_type": "monitor:freshness",
        "config": {"column": "loaded_at"},
        "fail_threshold": 48,  # hours — required so it can actually fail
    }
    body.update(overrides)
    return body


def _volume_payload(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "name": "orders volume",
        "kind": "volume",
        "expectation_type": "monitor:volume",
        "config": {"min_rows": 1000, "max_rows": 5000},
    }
    body.update(overrides)
    return body


def test_create_freshness_monitor_on_sql_datasource_returns_201(
    client: TestClient, db_session: Any
) -> None:
    sid = _suite_id(client, db_session, conn_type="snowflake")
    resp = client.post(f"/api/v1/suites/{sid}/checks", json=_freshness_payload())
    assert resp.status_code == 201
    body = resp.json()
    assert body["kind"] == "freshness"
    assert body["config"] == {"column": "loaded_at"}


def test_create_volume_monitor_on_sql_datasource_returns_201(
    client: TestClient, db_session: Any
) -> None:
    sid = _suite_id(client, db_session, conn_type="unity_catalog")
    resp = client.post(f"/api/v1/suites/{sid}/checks", json=_volume_payload())
    assert resp.status_code == 201
    assert resp.json()["kind"] == "volume"


def test_create_freshness_without_threshold_rejected(client: TestClient, db_session: Any) -> None:
    # The #426 silent-green guard: freshness needs a fail/critical age threshold.
    sid = _suite_id(client, db_session, conn_type="snowflake")
    resp = client.post(
        f"/api/v1/suites/{sid}/checks",
        json=_freshness_payload(fail_threshold=None, critical_threshold=None),
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "check_config_invalid"


def test_create_freshness_with_critical_threshold_only_returns_201(
    client: TestClient, db_session: Any
) -> None:
    # A critical (not warn/fail) threshold satisfies the "can fail" requirement.
    sid = _suite_id(client, db_session, conn_type="snowflake")
    resp = client.post(
        f"/api/v1/suites/{sid}/checks",
        json=_freshness_payload(fail_threshold=None, critical_threshold=72),
    )
    assert resp.status_code == 201


def test_create_freshness_with_zero_threshold_rejected(client: TestClient, db_session: Any) -> None:
    # The inverse footgun: fail=0 hours bands every age as a failure (always red).
    sid = _suite_id(client, db_session, conn_type="snowflake")
    resp = client.post(
        f"/api/v1/suites/{sid}/checks",
        json=_freshness_payload(fail_threshold=0, critical_threshold=None),
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "check_config_invalid"


def test_create_monitor_with_mismatched_expectation_type_rejected(
    client: TestClient, db_session: Any
) -> None:
    # A monitor's expectation_type must be the canonical monitor:<kind>; a junk /
    # mismatched type would mislabel result rows and could smuggle a custom-SQL type.
    sid = _suite_id(client, db_session, conn_type="snowflake")
    resp = client.post(
        f"/api/v1/suites/{sid}/checks",
        json=_freshness_payload(expectation_type="monitor:volume"),
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "check_config_invalid"


def test_create_freshness_missing_column_rejected(client: TestClient, db_session: Any) -> None:
    sid = _suite_id(client, db_session, conn_type="snowflake")
    resp = client.post(f"/api/v1/suites/{sid}/checks", json=_freshness_payload(config={}))
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "check_config_invalid"


def test_create_monitor_rejects_oversized_config_string(
    client: TestClient, db_session: Any
) -> None:
    # #1787: monitor kinds share the #651 cap with expectation/comparison checks — a 100KB
    # "column" / min_rows must 422 with a bounded envelope, not persist or echo back.
    sid = _suite_id(client, db_session, conn_type="snowflake")
    huge = "x" * 100_000
    fresh = client.post(
        f"/api/v1/suites/{sid}/checks", json=_freshness_payload(config={"column": huge})
    )
    assert fresh.status_code == 422
    assert fresh.json()["error"]["code"] == "check_config_invalid"
    assert len(fresh.text) < 5_000
    volume = client.post(
        f"/api/v1/suites/{sid}/checks",
        json=_volume_payload(config={"min_rows": huge, "max_rows": 5}),
    )
    assert volume.status_code == 422
    assert len(volume.text) < 5_000


def test_monitor_config_error_envelope_does_not_echo_the_config(
    client: TestClient, db_session: Any
) -> None:
    # #1787: an invalid identifier used to come back with detail.config = the ENTIRE submitted dict.
    # Every string here is under the per-string cap, so only the detail shape bounds the envelope.
    sid = _suite_id(client, db_session, conn_type="snowflake")
    wide = {f"extra_{i}": "v" * 9_000 for i in range(60)}
    resp = client.post(
        f"/api/v1/suites/{sid}/checks",
        json=_freshness_payload(config={"column": "not an identifier", **wide}),
    )
    assert resp.status_code == 422
    error = resp.json()["error"]
    assert error["code"] == "check_config_invalid"
    assert "identifier" in error["message"]
    assert "config" not in (error.get("detail") or {})
    assert len(resp.text) < 5_000


def test_create_volume_with_inverted_range_rejected(client: TestClient, db_session: Any) -> None:
    sid = _suite_id(client, db_session, conn_type="snowflake")
    resp = client.post(
        f"/api/v1/suites/{sid}/checks",
        json=_volume_payload(config={"min_rows": 5000, "max_rows": 1000}),
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "check_config_invalid"


def test_create_monitor_on_flatfile_datasource_returns_201(
    client: TestClient, db_session: Any
) -> None:
    # #520: flat files ARE monitor-capable now — the runner computes volume as the
    # resolved batch's row count. (This test asserted the opposite before #520.)
    sid = _suite_id(client, db_session, conn_type="s3")
    resp = client.post(f"/api/v1/suites/{sid}/checks", json=_volume_payload())
    assert resp.status_code == 201
    assert resp.json()["kind"] == "volume"


def test_create_freshness_without_a_column_on_flatfile_returns_201(
    client: TestClient, db_session: Any
) -> None:
    """#520's headline: a flat file can measure freshness from ARRIVAL time, which
    no SQL datasource can express. This is the case that catches "the producer
    stopped sending files" — invisible to an in-file MAX, since the newest file is
    old but its rows look fresh.
    """
    sid = _suite_id(client, db_session, conn_type="s3")
    payload = {**_freshness_payload(), "config": {}}
    resp = client.post(f"/api/v1/suites/{sid}/checks", json=payload)
    assert resp.status_code == 201, resp.text


@pytest.mark.parametrize("conn_type", ["snowflake", "unity_catalog", "iceberg"])
def test_create_freshness_without_a_column_on_non_file_datasource_rejected(
    client: TestClient, db_session: Any, conn_type: str
) -> None:
    """A table has no arrival time, so a column-less freshness monitor there can
    never be evaluated. It must fail at AUTHOR time — the shared config validator
    allows the omission (for flat files), so without this gate the check would save
    clean and then error on every run.
    """
    sid = _suite_id(client, db_session, conn_type=conn_type)
    payload = {**_freshness_payload(), "config": {}}
    resp = client.post(f"/api/v1/suites/{sid}/checks", json=payload)
    assert resp.status_code == 422
    assert "arrival time" in resp.json()["error"]["message"]


def _anomaly_payload(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "name": "orders volume anomaly",
        "kind": "anomaly",
        "expectation_type": "monitor:anomaly",
        "config": {"target_metric": "row_count"},
        "fail_threshold": 3,  # z-score — required so it can actually fail
    }
    body.update(overrides)
    return body


def test_create_anomaly_monitor_on_sql_datasource_returns_201(
    client: TestClient, db_session: Any
) -> None:
    sid = _suite_id(client, db_session, conn_type="snowflake")
    resp = client.post(f"/api/v1/suites/{sid}/checks", json=_anomaly_payload())
    assert resp.status_code == 201
    body = resp.json()
    assert body["kind"] == "anomaly"
    assert body["expectation_type"] == "monitor:anomaly"
    # ADR 0038: anomaly has no derivable dimension (it depends on the target metric, which
    # derivation cannot see).
    assert body["dimension"] is None


def test_create_anomaly_accepts_an_explicit_dimension(client: TestClient, db_session: Any) -> None:
    """Underivable is not unclassifiable: the author can still say what it measures."""
    sid = _suite_id(client, db_session, conn_type="snowflake")
    resp = client.post(
        f"/api/v1/suites/{sid}/checks", json=_anomaly_payload(dimension="completeness")
    )
    assert resp.status_code == 201
    assert resp.json()["dimension"] == "completeness"


def test_create_anomaly_without_threshold_rejected(client: TestClient, db_session: Any) -> None:
    # Same silent-green guard as freshness (#426): the z-score has no in-config
    # bound, so with no fail/critical threshold the check can never fail.
    sid = _suite_id(client, db_session, conn_type="snowflake")
    resp = client.post(
        f"/api/v1/suites/{sid}/checks",
        json=_anomaly_payload(fail_threshold=None, critical_threshold=None),
    )
    assert resp.status_code == 422
    assert "z-score" in resp.json()["error"]["message"]


def test_create_anomaly_with_zero_threshold_rejected(client: TestClient, db_session: Any) -> None:
    sid = _suite_id(client, db_session, conn_type="snowflake")
    resp = client.post(
        f"/api/v1/suites/{sid}/checks",
        json=_anomaly_payload(fail_threshold=0, critical_threshold=None),
    )
    assert resp.status_code == 422


@pytest.mark.parametrize(
    "config",
    [
        {},
        {"target_metric": "rowcount"},
        {"target_metric": "freshness_age_hours"},  # needs a column
        {"target_metric": "row_count", "column": "loaded_at"},  # column inapplicable
        {"target_metric": "row_count", "window": 200},
        {"target_metric": "row_count", "window": 5, "min_points": 6},
    ],
)
def test_create_anomaly_with_malformed_config_rejected(
    client: TestClient, db_session: Any, config: dict[str, Any]
) -> None:
    sid = _suite_id(client, db_session, conn_type="snowflake")
    resp = client.post(f"/api/v1/suites/{sid}/checks", json=_anomaly_payload(config=config))
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "check_config_invalid"


@pytest.mark.parametrize("conn_type", ["iceberg", "s3", "adls_gen2"])
def test_create_anomaly_on_a_non_sql_datasource_rejected(
    client: TestClient, db_session: Any, conn_type: str
) -> None:
    """Iceberg and flat files ARE monitor-capable for freshness/volume — they compute those scalars
    natively inside their runners. A stateful kind never reaches a runner, and the anomaly
    executor measures over a live SQL connection, so the pairing is refused at author time
    rather than saved and then erroring on every scheduled run.
    """
    sid = _suite_id(client, db_session, conn_type=conn_type)
    resp = client.post(f"/api/v1/suites/{sid}/checks", json=_anomaly_payload())
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "check_config_invalid"


def test_update_anomaly_to_a_malformed_config_rejected(client: TestClient, db_session: Any) -> None:
    """The update path re-validates the POST-patch config, so a check cannot be
    edited into a shape that create would have refused.
    """
    sid = _suite_id(client, db_session, conn_type="snowflake")
    created = client.post(f"/api/v1/suites/{sid}/checks", json=_anomaly_payload())
    check_id = created.json()["id"]
    resp = client.patch(
        f"/api/v1/suites/{sid}/checks/{check_id}",
        json={"config": {"target_metric": "row_count", "window": 1}},
    )
    assert resp.status_code == 422


def test_rebaseline_works_for_an_anomaly_check(client: TestClient, db_session: Any) -> None:
    """The rebaseline endpoint gates on STATEFUL_MONITOR_KINDS (derived from the
    registry), so registering `anomaly` widened it with no endpoint change. 204
    whether or not a baseline exists.
    """
    sid = _suite_id(client, db_session, conn_type="snowflake")
    created = client.post(f"/api/v1/suites/{sid}/checks", json=_anomaly_payload())
    check_id = created.json()["id"]
    resp = client.post(f"/api/v1/suites/{sid}/checks/{check_id}/rebaseline")
    assert resp.status_code == 204


def test_rebaseline_still_rejects_a_non_stateful_kind(client: TestClient, db_session: Any) -> None:
    sid = _suite_id(client, db_session, conn_type="snowflake")
    created = client.post(f"/api/v1/suites/{sid}/checks", json=_volume_payload())
    check_id = created.json()["id"]
    resp = client.post(f"/api/v1/suites/{sid}/checks/{check_id}/rebaseline")
    assert resp.status_code == 422


def test_create_monitor_on_iceberg_datasource_returns_201(
    client: TestClient, db_session: Any
) -> None:
    # Iceberg computes freshness/volume natively (ADR 0030) — monitor-capable even
    # though it is NOT SQL-queryable (no custom-SQL). #716 review finding.
    sid = _suite_id(client, db_session, conn_type="iceberg")
    resp = client.post(f"/api/v1/suites/{sid}/checks", json=_volume_payload())
    assert resp.status_code == 201
    assert resp.json()["kind"] == "volume"


def test_create_custom_sql_on_iceberg_datasource_rejected(
    client: TestClient, db_session: Any
) -> None:
    # The distinction: Iceberg supports monitors but is a native DataFrame read, not
    # SQL-queryable — a custom-SQL check must still 422.
    sid = _suite_id(client, db_session, conn_type="iceberg")
    resp = client.post(
        f"/api/v1/suites/{sid}/checks",
        json={
            "name": "iceberg custom sql",
            "kind": "expectation",
            "expectation_type": "unexpected_rows_expectation",
            "config": {"query": "SELECT * FROM t WHERE x IS NULL"},
        },
    )
    assert resp.status_code == 422


def test_update_volume_monitor_to_inverted_range_rejected(
    client: TestClient, db_session: Any
) -> None:
    sid = _suite_id(client, db_session, conn_type="snowflake")
    created = client.post(f"/api/v1/suites/{sid}/checks", json=_volume_payload())
    check_id = created.json()["id"]
    resp = client.patch(
        f"/api/v1/suites/{sid}/checks/{check_id}",
        json={"config": {"min_rows": 9, "max_rows": 1}},
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "check_config_invalid"


# ───────────────────────── read / list ─────────────────────────────


def test_list_returns_suite_checks(client: TestClient, db_session: Any) -> None:
    sid = _suite_id(client, db_session)
    client.post(f"/api/v1/suites/{sid}/checks", json=_payload(name="c1"))
    client.post(f"/api/v1/suites/{sid}/checks", json=_payload(name="c2"))
    resp = client.get(f"/api/v1/suites/{sid}/checks")
    assert resp.status_code == 200
    assert {c["name"] for c in resp.json()} == {"c1", "c2"}


def test_list_empty_suite_returns_empty(client: TestClient, db_session: Any) -> None:
    sid = _suite_id(client, db_session)
    resp = client.get(f"/api/v1/suites/{sid}/checks")
    assert resp.status_code == 200
    assert resp.json() == []


def test_get_returns_check(client: TestClient, db_session: Any) -> None:
    sid = _suite_id(client, db_session)
    cid = client.post(f"/api/v1/suites/{sid}/checks", json=_payload()).json()["id"]
    resp = client.get(f"/api/v1/suites/{sid}/checks/{cid}")
    assert resp.status_code == 200
    assert resp.json()["id"] == cid


def test_get_unknown_check_returns_404(client: TestClient, db_session: Any) -> None:
    sid = _suite_id(client, db_session)
    resp = client.get(f"/api/v1/suites/{sid}/checks/{uuid.uuid4()}")
    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "check_not_found"


def test_check_is_scoped_to_its_suite(client: TestClient, db_session: Any) -> None:
    sid_a = _suite_id(client, db_session)
    sid_b = _suite_id(client, db_session)
    cid = client.post(f"/api/v1/suites/{sid_a}/checks", json=_payload()).json()["id"]
    # the check exists, but not under suite B's path
    cross = client.get(f"/api/v1/suites/{sid_b}/checks/{cid}")
    assert cross.status_code == 404
    resp = client.get(f"/api/v1/suites/{sid_a}/checks/{cid}")
    assert resp.status_code == 200


# ───────────────────────── update / delete ─────────────────────────


def test_patch_updates_fields(client: TestClient, db_session: Any) -> None:
    sid = _suite_id(client, db_session)
    cid = client.post(f"/api/v1/suites/{sid}/checks", json=_payload()).json()["id"]
    resp = client.patch(
        f"/api/v1/suites/{sid}/checks/{cid}",
        json={
            "name": "renamed",
            "expectation_type": "expect_column_values_to_be_unique",
            "config": {"column": "amount"},
            "warn_threshold": 1.5,
            "fail_threshold": 3,
            "critical_threshold": 5,
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["name"] == "renamed"
    assert body["expectation_type"] == "expect_column_values_to_be_unique"
    assert body["config"] == {"column": "amount"}
    assert body["warn_threshold"] == 1.5
    assert body["fail_threshold"] == 3
    assert body["critical_threshold"] == 5


def test_patch_unknown_check_returns_404(client: TestClient, db_session: Any) -> None:
    sid = _suite_id(client, db_session)
    resp = client.patch(f"/api/v1/suites/{sid}/checks/{uuid.uuid4()}", json={"name": "x"})
    assert resp.status_code == 404


def test_delete_returns_204_then_404(client: TestClient, db_session: Any) -> None:
    sid = _suite_id(client, db_session)
    cid = client.post(f"/api/v1/suites/{sid}/checks", json=_payload()).json()["id"]
    deleted = client.delete(f"/api/v1/suites/{sid}/checks/{cid}")
    assert deleted.status_code == 204
    resp = client.get(f"/api/v1/suites/{sid}/checks/{cid}")
    assert resp.status_code == 404


# ───────────────────────── access enforcement (PR-E2) ──────────────


def _as(user: User) -> None:
    app.dependency_overrides[get_current_user] = lambda: user


def _owner_b_e_suite(db_session: Any) -> tuple[User, User, User, str]:
    """owner + B + E and a suite owned by `owner` (checks are added per-test)."""
    owner = User(aad_object_id=uuid.uuid4().hex, email="owner@ex")
    b = User(aad_object_id=uuid.uuid4().hex, email="b@ex")
    e = User(aad_object_id=uuid.uuid4().hex, email="e@ex")
    db_session.add_all([owner, b, e])
    db_session.flush()
    conn = Connection(
        name=f"sf-{uuid.uuid4().hex[:8]}",
        type="snowflake",
        env="dev",
        config={"account": "x"},
        created_by=owner.id,
    )
    db_session.add(conn)
    db_session.flush()
    suite = Suite(name="s", connection_id=conn.id, created_by=owner.id)
    db_session.add(suite)
    db_session.commit()
    return owner, b, e, str(suite.id)


def _grant(client: TestClient, owner: User, sid: str, target: User, perm: str) -> None:
    _as(owner)
    granted = client.post(
        f"/api/v1/suites/{sid}/shares", json={"user_id": str(target.id), "permission": perm}
    )
    assert granted.status_code == 201


def test_viewer_reads_checks_but_cannot_write(client: TestClient, db_session: Any) -> None:
    owner, b, _e, sid = _owner_b_e_suite(db_session)
    _as(owner)  # author the check as the owner first
    cid = client.post(f"/api/v1/suites/{sid}/checks", json=_payload()).json()["id"]
    _grant(client, owner, sid, b, "view")
    _as(b)
    resp = client.get(f"/api/v1/suites/{sid}/checks")
    assert resp.status_code == 200
    resp = client.get(f"/api/v1/suites/{sid}/checks/{cid}")
    assert resp.status_code == 200
    created = client.post(f"/api/v1/suites/{sid}/checks", json=_payload(name="c2"))
    assert created.status_code == 403
    patched = client.patch(f"/api/v1/suites/{sid}/checks/{cid}", json={"name": "x"})
    assert patched.status_code == 403
    deleted = client.delete(f"/api/v1/suites/{sid}/checks/{cid}")
    assert deleted.status_code == 403


def test_editor_can_write_checks(client: TestClient, db_session: Any) -> None:
    owner, b, _e, sid = _owner_b_e_suite(db_session)
    _grant(client, owner, sid, b, "edit")
    _as(b)
    created = client.post(f"/api/v1/suites/{sid}/checks", json=_payload())
    assert created.status_code == 201


def test_outsider_cannot_see_checks(client: TestClient, db_session: Any) -> None:
    _owner, _b, e, sid = _owner_b_e_suite(db_session)
    _as(e)
    resp = client.get(f"/api/v1/suites/{sid}/checks")
    assert resp.status_code == 404


# ───────────────────────── version history (#280) ──────────────────


def test_create_records_initial_version(client: TestClient, db_session: Any) -> None:
    sid = _suite_id(client, db_session)
    cid = client.post(f"/api/v1/suites/{sid}/checks", json=_payload()).json()["id"]

    resp = client.get(f"/api/v1/suites/{sid}/checks/{cid}/versions")
    assert resp.status_code == 200
    versions = resp.json()
    assert len(versions) == 1
    v1 = versions[0]
    assert v1["version_no"] == 1
    assert v1["expectation_type"] == "expect_column_values_to_not_be_null"
    assert v1["config"] == {"column": "order_id"}
    assert v1["changed_by_name"]  # the dev-bypass actor authored it


def test_a_version_snapshot_carries_the_checks_enabled_state(
    client: TestClient, db_session: Any
) -> None:
    """A release that cannot toggle a check yet must still not record a disabled one as
    enabled in its history (#2369: the column ships before the code that sets it)."""
    from sqlalchemy import select

    sid = _suite_id(client, db_session)
    cid = client.post(f"/api/v1/suites/{sid}/checks", json=_payload()).json()["id"]
    db_session.execute(update(Check).where(Check.id == uuid.UUID(cid)).values(enabled=False))
    db_session.expire_all()

    client.patch(f"/api/v1/suites/{sid}/checks/{cid}", json={"config": {"column": "amount"}})

    snapshots = db_session.execute(
        select(CheckVersion.version_no, CheckVersion.enabled)
        .where(CheckVersion.check_id == uuid.UUID(cid))
        .order_by(CheckVersion.version_no)
    ).all()
    assert [tuple(row) for row in snapshots] == [(1, True), (2, False)]


def test_update_appends_version_newest_first(client: TestClient, db_session: Any) -> None:
    sid = _suite_id(client, db_session)
    cid = client.post(f"/api/v1/suites/{sid}/checks", json=_payload()).json()["id"]
    client.patch(
        f"/api/v1/suites/{sid}/checks/{cid}",
        json={"config": {"column": "amount"}, "warn_threshold": 0.9},
    )

    versions = client.get(f"/api/v1/suites/{sid}/checks/{cid}/versions").json()
    assert [v["version_no"] for v in versions] == [2, 1]  # newest first
    # v2 is the post-update state; v1 still carries the original config (the
    # whole point — "see previous config before overwriting").
    assert versions[0]["config"] == {"column": "amount"}
    assert versions[0]["warn_threshold"] == 0.9
    assert versions[1]["config"] == {"column": "order_id"}
    assert versions[1]["warn_threshold"] is None


def test_noop_update_does_not_append_a_version(client: TestClient, db_session: Any) -> None:
    sid = _suite_id(client, db_session)
    cid = client.post(f"/api/v1/suites/{sid}/checks", json=_payload()).json()["id"]
    # A PATCH that changes nothing (resends the current name) must not mint a
    # duplicate version — history stays at v1.
    resp = client.patch(f"/api/v1/suites/{sid}/checks/{cid}", json={"name": "orders not null"})
    assert resp.status_code == 200
    resp = client.patch(f"/api/v1/suites/{sid}/checks/{cid}", json={})
    assert resp.status_code == 200

    versions = client.get(f"/api/v1/suites/{sid}/checks/{cid}/versions").json()
    assert [v["version_no"] for v in versions] == [1]


def test_version_records_its_author(client: TestClient, db_session: Any) -> None:
    owner = User(aad_object_id=uuid.uuid4().hex, email="ed@ex", display_name="Ed Editor")
    db_session.add(owner)
    db_session.flush()
    conn = Connection(
        name=f"sf-{uuid.uuid4().hex[:8]}",
        type="snowflake",
        env="dev",
        config={"account": "x"},
        created_by=owner.id,
    )
    db_session.add(conn)
    db_session.commit()
    _as(owner)
    sid = client.post(
        "/api/v1/suites", json={"name": "s", "description": None, "connection_id": str(conn.id)}
    ).json()["id"]
    cid = client.post(f"/api/v1/suites/{sid}/checks", json=_payload()).json()["id"]

    v1 = client.get(f"/api/v1/suites/{sid}/checks/{cid}/versions").json()[0]
    assert v1["changed_by"] == str(owner.id)
    assert v1["changed_by_name"] == "Ed Editor"


# ───────────────────────── restore a version (#283) ─────────────────


def test_restore_creates_a_new_version_with_the_snapshotted_config(
    client: TestClient, db_session: Any
) -> None:
    sid = _suite_id(client, db_session)
    cid = client.post(f"/api/v1/suites/{sid}/checks", json=_payload()).json()["id"]
    client.patch(
        f"/api/v1/suites/{sid}/checks/{cid}",
        json={"config": {"column": "amount"}, "warn_threshold": 0.9},
    )  # -> v2: current config is now {"column": "amount"}, warn 0.9

    resp = client.post(f"/api/v1/suites/{sid}/checks/{cid}/versions/1/restore")
    assert resp.status_code == 200
    body = resp.json()
    assert body["config"] == {"column": "order_id"}
    assert body["warn_threshold"] is None

    # Restore is additive: v1 and v2 both survive, and a NEW v3 (identical to
    # v1's content) is appended — never a renumber/overwrite of history.
    versions = client.get(f"/api/v1/suites/{sid}/checks/{cid}/versions").json()
    assert [v["version_no"] for v in versions] == [3, 2, 1]
    assert versions[0]["config"] == {"column": "order_id"}
    assert versions[0]["warn_threshold"] is None
    assert versions[1]["config"] == {"column": "amount"}
    assert versions[2]["config"] == {"column": "order_id"}


def test_restore_of_the_current_version_is_a_noop(client: TestClient, db_session: Any) -> None:
    """Restoring the already-current version mints no duplicate — the same
    `session.is_modified` no-op-PATCH gating `update_check` already applies to a
    manual no-op edit (see `test_noop_update_does_not_append_a_version`).
    """
    sid = _suite_id(client, db_session)
    cid = client.post(f"/api/v1/suites/{sid}/checks", json=_payload()).json()["id"]

    resp = client.post(f"/api/v1/suites/{sid}/checks/{cid}/versions/1/restore")
    assert resp.status_code == 200

    versions = client.get(f"/api/v1/suites/{sid}/checks/{cid}/versions").json()
    assert [v["version_no"] for v in versions] == [1]


def test_restore_unknown_version_returns_404(client: TestClient, db_session: Any) -> None:
    sid = _suite_id(client, db_session)
    cid = client.post(f"/api/v1/suites/{sid}/checks", json=_payload()).json()["id"]
    resp = client.post(f"/api/v1/suites/{sid}/checks/{cid}/versions/99/restore")
    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "check_version_not_found"


def test_restore_unknown_check_returns_404(client: TestClient, db_session: Any) -> None:
    sid = _suite_id(client, db_session)
    resp = client.post(f"/api/v1/suites/{sid}/checks/{uuid.uuid4()}/versions/1/restore")
    assert resp.status_code == 404


def test_restore_requires_edit_permission(client: TestClient, db_session: Any) -> None:
    owner, b, e, sid = _owner_b_e_suite(db_session)
    _as(owner)
    cid = client.post(f"/api/v1/suites/{sid}/checks", json=_payload()).json()["id"]
    client.patch(f"/api/v1/suites/{sid}/checks/{cid}", json={"config": {"column": "amount"}})
    _grant(client, owner, sid, b, "view")
    _as(b)
    resp = client.post(f"/api/v1/suites/{sid}/checks/{cid}/versions/1/restore")
    assert resp.status_code == 403

    _as(e)  # not owner, not shared — existence is hidden
    resp = client.post(f"/api/v1/suites/{sid}/checks/{cid}/versions/1/restore")
    assert resp.status_code == 404


def test_editor_can_restore(client: TestClient, db_session: Any) -> None:
    owner, b, _e, sid = _owner_b_e_suite(db_session)
    _as(owner)
    cid = client.post(f"/api/v1/suites/{sid}/checks", json=_payload()).json()["id"]
    client.patch(f"/api/v1/suites/{sid}/checks/{cid}", json={"config": {"column": "amount"}})
    _grant(client, owner, sid, b, "edit")
    _as(b)
    resp = client.post(f"/api/v1/suites/{sid}/checks/{cid}/versions/1/restore")
    assert resp.status_code == 200
    assert resp.json()["config"] == {"column": "order_id"}


# ───────────────────────── version redaction (#685) ─────────────────


def _check_with_history(client: TestClient, sid: str) -> str:
    """v1 holds a literal pasted into the config by mistake, v2 edits it out (v2 is current)."""
    pasted = _payload(
        expectation_type="expect_column_values_to_be_in_set",
        config={"column": "status", "value_set": ["PASTED_LITERAL"]},
    )
    cid = client.post(f"/api/v1/suites/{sid}/checks", json=pasted).json()["id"]
    client.patch(
        f"/api/v1/suites/{sid}/checks/{cid}",
        json={"config": {"column": "status", "value_set": ["open", "closed"]}},
    )
    return str(cid)


def test_redact_check_version_empties_the_config_and_blocks_restore(
    client: TestClient, db_session: Any
) -> None:
    sid = _suite_id(client, db_session)
    cid = _check_with_history(client, sid)

    resp = client.delete(f"/api/v1/suites/{sid}/checks/{cid}/versions/1")
    assert resp.status_code == 200
    body = resp.json()
    assert body["version_no"] == 1 and body["redacted"] is True
    # The tested column stays — the result's identity, read by masking and data-subject
    # searches — and every other config value is gone.
    assert body["config"] == {"column": "status"} and body["redacted_by_name"] is not None
    assert body["expectation_type"] == "expect_column_values_to_be_in_set"

    versions = client.get(f"/api/v1/suites/{sid}/checks/{cid}/versions").json()
    assert [(v["version_no"], v["redacted"]) for v in versions] == [(2, False), (1, True)]
    assert "PASTED_LITERAL" not in json.dumps(versions)

    # An emptied config is not a config: the restore is refused and the check is untouched.
    resp = client.post(f"/api/v1/suites/{sid}/checks/{cid}/versions/1/restore")
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "check_version_redacted"
    resp = client.get(f"/api/v1/suites/{sid}/checks/{cid}")
    assert resp.json()["config"] == {"column": "status", "value_set": ["open", "closed"]}
    resp = client.get(f"/api/v1/suites/{sid}/checks/{cid}/versions")
    assert len(resp.json()) == 2

    events = db_session.scalars(
        select(AuditEvent).where(
            AuditEvent.action == "check.version_redact", AuditEvent.entity_id == uuid.UUID(cid)
        )
    ).all()
    assert len(events) == 1
    assert events[0].after["version_nos"] == [1]
    assert "PASTED_LITERAL" not in json.dumps(events[0].after)


def test_a_config_imitating_a_redaction_marker_is_not_redacted(
    client: TestClient, db_session: Any
) -> None:
    """The redaction flag is the `redacted_at` column, never content inside `config`: a custom-SQL
    literal or a config value shaped like the old marker must not hide a version or block its
    restore."""
    sid = _suite_id(client, db_session)
    cid = client.post(f"/api/v1/suites/{sid}/checks", json=_payload()).json()["id"]
    client.patch(f"/api/v1/suites/{sid}/checks/{cid}", json={"config": {"column": "amount"}})
    v1 = db_session.query(CheckVersion).filter_by(check_id=uuid.UUID(cid), version_no=1).one()
    v1.config = {"column": "order_id", "redacted": True, "redacted_at": "2026-10-25T09:30:00Z"}
    db_session.flush()

    versions = client.get(f"/api/v1/suites/{sid}/checks/{cid}/versions").json()
    assert [(v["version_no"], v["redacted"]) for v in versions] == [(2, False), (1, False)]
    assert versions[1]["config"]["column"] == "order_id"
    # A restore may still fail validation on those extra keys, but never as "redacted".
    resp = client.post(f"/api/v1/suites/{sid}/checks/{cid}/versions/1/restore")
    assert resp.json().get("error", {}).get("code") != "check_version_redacted"


def test_redact_check_version_refuses_current_and_unknown(
    client: TestClient, db_session: Any
) -> None:
    sid = _suite_id(client, db_session)
    cid = _check_with_history(client, sid)
    resp = client.delete(f"/api/v1/suites/{sid}/checks/{cid}/versions/2")
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "check_version_current"
    resp = client.delete(f"/api/v1/suites/{sid}/checks/{cid}/versions/9")
    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "check_version_not_found"
    first = client.delete(f"/api/v1/suites/{sid}/checks/{cid}/versions/1")
    # A retried redaction is a no-op that returns the row, not an error.
    resp = client.delete(f"/api/v1/suites/{sid}/checks/{cid}/versions/1")
    assert resp.status_code == 200
    assert resp.json()["redacted_at"] == first.json()["redacted_at"]


def test_redact_check_version_requires_owner_not_an_edit_share(
    client: TestClient, db_session: Any
) -> None:
    """Destroying history is gated above editing it: an `edit` share may restore a version but
    not redact one; the suite's owner may."""
    owner, b, e, sid = _owner_b_e_suite(db_session)
    _as(owner)
    cid = _check_with_history(client, sid)
    _grant(client, owner, sid, b, "view")
    _as(b)
    resp = client.get(f"/api/v1/suites/{sid}/checks/{cid}/versions")
    assert resp.status_code == 200
    resp = client.delete(f"/api/v1/suites/{sid}/checks/{cid}/versions/1")
    assert resp.status_code == 403
    _as(e)  # not owner, not shared — existence is hidden
    resp = client.delete(f"/api/v1/suites/{sid}/checks/{cid}/versions/1")
    assert resp.status_code == 404
    _grant(client, owner, sid, e, "edit")
    _as(e)
    redact = client.delete(f"/api/v1/suites/{sid}/checks/{cid}/versions/1")
    assert redact.status_code == 403
    restore = client.post(f"/api/v1/suites/{sid}/checks/{cid}/versions/1/restore")
    assert restore.status_code == 200
    _as(owner)
    resp = client.delete(f"/api/v1/suites/{sid}/checks/{cid}/versions/1")
    assert resp.status_code == 200


def test_legacy_unvetted_type_stays_editable_and_restorable(
    client: TestClient, db_session: Any
) -> None:
    """#1510 review: the allowlist gates authoring a type, not retaining one. A pre-#1510
    row holding a real-but-unvetted GX type must accept a config-only PATCH and a version
    restore; only CHANGING to an unvetted type is refused.
    """
    sid = _suite_id(client, db_session)
    cid = client.post(f"/api/v1/suites/{sid}/checks", json=_payload()).json()["id"]
    legacy = "expect_column_max_to_be_between"
    legacy_config = {"column": "amount", "min_value": 1, "max_value": 100}
    check = db_session.get(Check, uuid.UUID(cid))
    check.expectation_type = legacy
    check.config = legacy_config
    version = db_session.query(CheckVersion).filter_by(check_id=uuid.UUID(cid), version_no=1).one()
    version.expectation_type = legacy
    version.config = legacy_config
    db_session.commit()

    resp = client.patch(
        f"/api/v1/suites/{sid}/checks/{cid}",
        json={"config": {"column": "amount", "min_value": 5, "max_value": 100}},
    )
    assert resp.status_code == 200

    resp = client.post(f"/api/v1/suites/{sid}/checks/{cid}/versions/1/restore")
    assert resp.status_code == 200
    assert resp.json()["expectation_type"] == legacy

    resp = client.patch(
        f"/api/v1/suites/{sid}/checks/{cid}",
        json={"expectation_type": "expect_column_mean_to_be_between"},
    )
    assert resp.status_code == 422
    assert "not in DataQ's vetted set" in resp.json()["error"]["message"]


def test_restore_rejects_a_snapshot_invalid_under_current_threshold_ordering(
    client: TestClient, db_session: Any
) -> None:
    """A version recorded before #568's ordering gate existed could hold reversed
    thresholds. Restoring it must re-validate against TODAY's rules and 422,
    leaving the live check exactly as it was — not silently reinstate a
    configuration today's authoring path would refuse to create.
    """
    sid = _suite_id(client, db_session)
    cid = client.post(
        f"/api/v1/suites/{sid}/checks",
        json=_payload(warn_threshold=1, fail_threshold=5, critical_threshold=10),
    ).json()["id"]
    db_session.add(
        CheckVersion(
            check_id=uuid.UUID(cid),
            version_no=2,
            name="orders not null",
            kind="expectation",
            expectation_type="expect_column_values_to_not_be_null",
            config={"column": "order_id"},
            warn_threshold=90,
            fail_threshold=50,
            critical_threshold=10,
        )
    )
    db_session.commit()

    resp = client.post(f"/api/v1/suites/{sid}/checks/{cid}/versions/2/restore")
    assert resp.status_code == 422

    check = client.get(f"/api/v1/suites/{sid}/checks/{cid}").json()
    assert check["warn_threshold"] == 1.0
    assert check["fail_threshold"] == 5.0
    assert check["critical_threshold"] == 10.0
    versions = client.get(f"/api/v1/suites/{sid}/checks/{cid}/versions").json()
    assert [v["version_no"] for v in versions] == [2, 1]  # no v3 minted


def test_restore_rejects_a_snapshot_invalid_under_current_custom_sql_gating(
    client: TestClient, db_session: Any
) -> None:
    """A legacy snapshot with a non-read-only query must not be reinstated —
    ADR 0019 gating is re-applied by the same `update_check` path a manual PATCH
    goes through (see `test_update_custom_sql_to_non_readonly_query_rejected`).
    """
    sid = _suite_id(client, db_session, conn_type="snowflake")
    cid = client.post(f"/api/v1/suites/{sid}/checks", json=_custom_sql_payload()).json()["id"]
    db_session.add(
        CheckVersion(
            check_id=uuid.UUID(cid),
            version_no=2,
            name="no negative totals",
            kind="expectation",
            expectation_type="unexpected_rows_expectation",
            config={"unexpected_rows_query": "DELETE FROM {batch}"},
        )
    )
    db_session.commit()

    resp = client.post(f"/api/v1/suites/{sid}/checks/{cid}/versions/2/restore")
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "custom_sql_invalid"

    versions = client.get(f"/api/v1/suites/{sid}/checks/{cid}/versions").json()
    assert [v["version_no"] for v in versions] == [2, 1]  # untouched, no v3 minted


# ───────────────────────── result history (trend, ADR 0022) ─────────


def _run_with_result(
    db_session: Any,
    suite_id: str,
    check_id: str,
    *,
    status: str,
    metric_value: float | None,
    age_days: float,
) -> None:
    when = datetime.now(UTC) - timedelta(days=age_days)
    run = Run(suite_id=uuid.UUID(suite_id), status="succeeded", created_at=when)
    db_session.add(run)
    db_session.flush()
    db_session.add(
        Result(
            run_id=run.id,
            check_id=uuid.UUID(check_id),
            status=status,
            metric_value=metric_value,
            created_at=when,
        )
    )
    db_session.commit()


def test_history_returns_results_oldest_first(client: TestClient, db_session: Any) -> None:
    sid = _suite_id(client, db_session)
    cid = client.post(f"/api/v1/suites/{sid}/checks", json=_payload()).json()["id"]
    _run_with_result(db_session, sid, cid, status="pass", metric_value=0.0, age_days=2)
    _run_with_result(db_session, sid, cid, status="warn", metric_value=2.5, age_days=0)

    history = client.get(f"/api/v1/suites/{sid}/checks/{cid}/history").json()
    assert [p["status"] for p in history] == ["pass", "warn"]  # chronological
    assert [p["metric_value"] for p in history] == [0.0, 2.5]


def test_history_empty_for_check_with_no_runs(client: TestClient, db_session: Any) -> None:
    sid = _suite_id(client, db_session)
    cid = client.post(f"/api/v1/suites/{sid}/checks", json=_payload()).json()["id"]
    resp = client.get(f"/api/v1/suites/{sid}/checks/{cid}/history")
    assert resp.json() == []


def test_history_honours_limit_keeping_most_recent(client: TestClient, db_session: Any) -> None:
    sid = _suite_id(client, db_session)
    cid = client.post(f"/api/v1/suites/{sid}/checks", json=_payload()).json()["id"]
    for age in (3, 2, 1):
        _run_with_result(db_session, sid, cid, status="pass", metric_value=age, age_days=age)

    history = client.get(f"/api/v1/suites/{sid}/checks/{cid}/history?limit=2").json()
    # Latest 2 by run time, returned chronologically: age=2 then age=1.
    assert [p["metric_value"] for p in history] == [2.0, 1.0]
    resp = client.get(f"/api/v1/suites/{sid}/checks/{cid}/history?limit=0")
    assert resp.status_code == 422


def test_history_unknown_check_returns_404(client: TestClient, db_session: Any) -> None:
    sid = _suite_id(client, db_session)
    resp = client.get(f"/api/v1/suites/{sid}/checks/{uuid.uuid4()}/history")
    assert resp.status_code == 404


def test_history_outsider_cannot_read(client: TestClient, db_session: Any) -> None:
    owner, _b, e, sid = _owner_b_e_suite(db_session)
    _as(owner)
    cid = client.post(f"/api/v1/suites/{sid}/checks", json=_payload()).json()["id"]
    _as(e)  # not owner, not shared
    # An outsider gets 404, not 403 — the suite's existence is hidden from
    # non-members (same as `test_outsider_cannot_see_checks`).
    resp = client.get(f"/api/v1/suites/{sid}/checks/{cid}/history")
    assert resp.status_code == 404


def _result_observed(
    db_session: Any, check_id: str, observed: dict[str, Any] | None, *, per_period: bool = True
) -> None:
    row = db_session.scalars(select(Result).where(Result.check_id == uuid.UUID(check_id))).one()
    row.observed_value = observed
    if per_period:
        check = db_session.get(Check, uuid.UUID(check_id))
        check.kind = "anomaly"
        check.config = {"target_metric": "period_row_count", "date_column": "ordered_at"}
    db_session.commit()


def test_history_reads_a_per_period_result_as_its_seasonal_point(
    client: TestClient, db_session: Any
) -> None:
    sid = _suite_id(client, db_session)
    cid = client.post(f"/api/v1/suites/{sid}/checks", json=_payload()).json()["id"]
    _run_with_result(db_session, sid, cid, status="pass", metric_value=5100.0, age_days=1)
    _result_observed(
        db_session,
        cid,
        {
            "period": {"start": "2026-11-27", "end": "2026-11-27", "unit": "day"},
            "z_score": 0.4,
            "mean": 5050.0,
            "stddev": 125.0,
            "yearly": {"applied": True, "level": 1000.0, "index": 5.0, "expected": 5000.0},
            "declared": {
                "inside": {"name": "Black Friday", "banded": True},
                "verdict_without": "fail",
                "verdict_changed": True,
            },
        },
    )

    [point] = client.get(f"/api/v1/suites/{sid}/checks/{cid}/history").json()
    assert point["seasonal"] == {
        "period_start": "2026-11-27",
        "day": None,
        "value": None,
        "mean": 5050.0,
        "stddev": 125.0,
        "yearly_applied": True,
        "yearly_reason": None,
        "expected": 5000.0,
        "declared_name": "Black Friday",
        "banded": True,
        "verdict_changed": True,
    }


def test_history_seasonal_point_says_why_yearly_was_not_applied(
    client: TestClient, db_session: Any
) -> None:
    sid = _suite_id(client, db_session)
    cid = client.post(f"/api/v1/suites/{sid}/checks", json=_payload()).json()["id"]
    _run_with_result(db_session, sid, cid, status="pass", metric_value=10.0, age_days=1)
    _result_observed(
        db_session,
        cid,
        {
            "period": {"start": "2026-10-01"},
            "mean": 9.0,
            "stddev": 1.0,
            "yearly": {"applied": False, "reason": "no_earlier_year", "expected": 3.0},
        },
    )

    seasonal = client.get(f"/api/v1/suites/{sid}/checks/{cid}/history").json()[0]["seasonal"]
    assert seasonal["yearly_applied"] is False
    assert seasonal["yearly_reason"] == "no_earlier_year"
    assert seasonal["expected"] is None
    assert seasonal["verdict_changed"] is None
    assert seasonal["declared_name"] is None


def _whole_table(db_session: Any, check_id: str, observed: dict[str, Any], **config: Any) -> None:
    row = db_session.scalars(select(Result).where(Result.check_id == uuid.UUID(check_id))).one()
    row.observed_value = observed
    row.created_at = datetime(2026, 11, 27, 23, 30, tzinfo=UTC)
    check = db_session.get(Check, uuid.UUID(check_id))
    check.kind = "anomaly"
    check.config = {"target_metric": "row_count", "yearly": True, **config}
    db_session.commit()


_WHOLE_TABLE_RESULT: dict[str, Any] = {
    "target_metric": "row_count",
    "value": 2400.0,
    "z_score": 0.5,
    "mean": 2350.0,
    "stddev": 100.0,
    "yearly": {"applied": True, "level": 980.0, "index": 2.4, "expected": 2350.0},
    "declared": {"inside": {"name": "Black Friday", "banded": True}, "verdict_changed": False},
}


def test_history_reads_a_whole_table_yearly_result_by_its_day(
    client: TestClient, db_session: Any
) -> None:
    sid = _suite_id(client, db_session)
    cid = client.post(f"/api/v1/suites/{sid}/checks", json=_payload()).json()["id"]
    _run_with_result(db_session, sid, cid, status="pass", metric_value=0.5, age_days=1)
    daily = {"timezone": "Europe/Berlin", "day": "2026-11-28", "days": 400, "first": "2025-10-01"}
    _whole_table(db_session, cid, {**_WHOLE_TABLE_RESULT, "daily": daily})

    [point] = client.get(f"/api/v1/suites/{sid}/checks/{cid}/history").json()

    assert point["seasonal"] == {
        "period_start": None,
        "day": "2026-11-28",
        "value": 2400.0,
        "mean": 2350.0,
        "stddev": 100.0,
        "yearly_applied": True,
        "yearly_reason": None,
        "expected": 2350.0,
        "declared_name": "Black Friday",
        "banded": True,
        "verdict_changed": False,
    }


@pytest.mark.parametrize(
    ("daily", "day"),
    [
        # 23:30 UTC is already the next day in Berlin.
        ({"timezone": "Europe/Berlin", "days": 3}, "2026-11-28"),
        ({"timezone": "UTC", "days": 3}, "2026-11-27"),
        ({"timezone": "Not/AZone", "days": 3}, "2026-11-27"),
    ],
)
def test_a_whole_table_result_stored_without_its_day_is_dated_in_its_zone(
    client: TestClient, db_session: Any, daily: dict[str, Any], day: str
) -> None:
    sid = _suite_id(client, db_session)
    cid = client.post(f"/api/v1/suites/{sid}/checks", json=_payload()).json()["id"]
    _run_with_result(db_session, sid, cid, status="pass", metric_value=0.5, age_days=1)
    observed = {**_WHOLE_TABLE_RESULT, "yearly": {"applied": False, "reason": "no_earlier_year"}}
    _whole_table(db_session, cid, {**observed, "daily": daily})

    [point] = client.get(f"/api/v1/suites/{sid}/checks/{cid}/history").json()

    assert point["seasonal"]["day"] == day
    assert point["seasonal"]["yearly_reason"] == "no_earlier_year"
    assert point["seasonal"]["expected"] is None


def test_a_whole_table_result_scored_without_yearly_has_no_seasonal_point(
    client: TestClient, db_session: Any
) -> None:
    sid = _suite_id(client, db_session)
    cid = client.post(f"/api/v1/suites/{sid}/checks", json=_payload()).json()["id"]
    _run_with_result(db_session, sid, cid, status="pass", metric_value=0.5, age_days=1)
    ordinary = {k: v for k, v in _WHOLE_TABLE_RESULT.items() if k not in ("yearly", "declared")}
    _whole_table(db_session, cid, ordinary, yearly=False)

    history = client.get(f"/api/v1/suites/{sid}/checks/{cid}/history").json()

    assert history[0]["seasonal"] is None


def test_history_has_no_seasonal_point_off_a_per_period_result(
    client: TestClient, db_session: Any
) -> None:
    sid = _suite_id(client, db_session)
    cid = client.post(f"/api/v1/suites/{sid}/checks", json=_payload()).json()["id"]
    _run_with_result(db_session, sid, cid, status="pass", metric_value=1.0, age_days=1)
    _result_observed(db_session, cid, {"observed_value": 3, "mean": 2.0})

    history = client.get(f"/api/v1/suites/{sid}/checks/{cid}/history").json()
    assert history[0]["seasonal"] is None


def test_history_reads_no_payload_off_a_per_period_check(
    client: TestClient, db_session: Any
) -> None:
    sid = _suite_id(client, db_session)
    cid = client.post(f"/api/v1/suites/{sid}/checks", json=_payload()).json()["id"]
    _run_with_result(db_session, sid, cid, status="pass", metric_value=1.0, age_days=1)
    _result_observed(
        db_session, cid, {"period": {"start": "2026-10-01"}, "mean": 2.0}, per_period=False
    )

    history = client.get(f"/api/v1/suites/{sid}/checks/{cid}/history").json()
    assert history[0]["seasonal"] is None


def test_versions_unknown_check_returns_404(client: TestClient, db_session: Any) -> None:
    sid = _suite_id(client, db_session)
    resp = client.get(f"/api/v1/suites/{sid}/checks/{uuid.uuid4()}/versions")
    assert resp.status_code == 404


# ───────────────────── baseline read (trend overlay, #594) ──────────


def test_baseline_absent_returns_null(client: TestClient, db_session: Any) -> None:
    # A fresh check (never run, or a non-stateful kind) has no baseline row yet —
    # that's "nothing to overlay", not a 404.
    sid = _suite_id(client, db_session)
    cid = client.post(f"/api/v1/suites/{sid}/checks", json=_payload()).json()["id"]
    resp = client.get(f"/api/v1/suites/{sid}/checks/{cid}/baseline")
    assert resp.status_code == 200
    assert resp.json() is None


def test_baseline_returns_stored_payload(client: TestClient, db_session: Any) -> None:
    sid = _suite_id(client, db_session)
    cid = client.post(f"/api/v1/suites/{sid}/checks", json=_payload()).json()["id"]
    payload = {
        "version": 1,
        "target_metric": "row_count",
        "window": 14,
        "seasonality": False,
        "observations": [{"ts": "2026-07-30T02:00:00+00:00", "value": 32840.0}],
    }
    db_session.add(MonitorBaseline(check_id=uuid.UUID(cid), kind="anomaly", baseline=payload))
    db_session.commit()

    resp = client.get(f"/api/v1/suites/{sid}/checks/{cid}/baseline")
    assert resp.status_code == 200
    body = resp.json()
    assert body["kind"] == "anomaly"
    assert body["baseline"] == payload
    assert body["captured_at"] is not None


def test_baseline_unknown_check_returns_404(client: TestClient, db_session: Any) -> None:
    sid = _suite_id(client, db_session)
    resp = client.get(f"/api/v1/suites/{sid}/checks/{uuid.uuid4()}/baseline")
    assert resp.status_code == 404


def test_baseline_outsider_cannot_read(client: TestClient, db_session: Any) -> None:
    owner, _b, e, sid = _owner_b_e_suite(db_session)
    _as(owner)
    cid = client.post(f"/api/v1/suites/{sid}/checks", json=_payload()).json()["id"]
    _as(e)  # not owner, not shared
    resp = client.get(f"/api/v1/suites/{sid}/checks/{cid}/baseline")
    assert resp.status_code == 404


def test_viewer_reads_baseline_outsider_cannot(client: TestClient, db_session: Any) -> None:
    """Mirrors `test_viewer_reads_versions_outsider_cannot`: a suite-scoped
    `view` share is enough to read the baseline (same `require_permission`
    dependency as `/history` and `/versions`), while a non-member gets 404 —
    the suite's existence is hidden from outsiders, not just its baseline.
    """
    owner, b, e, sid = _owner_b_e_suite(db_session)
    _as(owner)
    cid = client.post(f"/api/v1/suites/{sid}/checks", json=_payload()).json()["id"]
    _grant(client, owner, sid, b, "view")

    _as(b)  # a viewer can read the baseline (null here — the check never ran)
    resp = client.get(f"/api/v1/suites/{sid}/checks/{cid}/baseline")
    assert resp.status_code == 200
    assert resp.json() is None
    _as(e)  # an outsider sees the suite as nonexistent (404, not 403)
    resp = client.get(f"/api/v1/suites/{sid}/checks/{cid}/baseline")
    assert resp.status_code == 404


def test_viewer_reads_versions_outsider_cannot(client: TestClient, db_session: Any) -> None:
    owner, b, e, sid = _owner_b_e_suite(db_session)
    _as(owner)
    cid = client.post(f"/api/v1/suites/{sid}/checks", json=_payload()).json()["id"]
    _grant(client, owner, sid, b, "view")

    _as(b)  # a viewer can read history
    resp = client.get(f"/api/v1/suites/{sid}/checks/{cid}/versions")
    assert resp.status_code == 200
    _as(e)  # an outsider sees the suite as nonexistent (404, not 403)
    resp = client.get(f"/api/v1/suites/{sid}/checks/{cid}/versions")
    assert resp.status_code == 404


def test_import_records_initial_version_per_check(client: TestClient, db_session: Any) -> None:
    owner = User(aad_object_id=uuid.uuid4().hex, email="imp@ex")
    db_session.add(owner)
    db_session.flush()
    conn = Connection(
        name=f"sf-{uuid.uuid4().hex[:8]}",
        type="snowflake",
        env="dev",
        config={"account": "x"},
        created_by=owner.id,
    )
    db_session.add(conn)
    db_session.commit()
    _as(owner)
    resp = client.post(
        "/api/v1/suites/import",
        json={
            "connection_id": str(conn.id),
            "document": {
                "name": "imported",
                "checks": [
                    {
                        "name": "a",
                        "expectation_type": "expect_column_values_to_not_be_null",
                        "config": {"column": "x"},
                    },
                    {
                        "name": "b",
                        "expectation_type": "expect_column_values_to_be_unique",
                        "config": {"column": "y"},
                    },
                ],
            },
        },
    )
    assert resp.status_code == 201
    sid = resp.json()["id"]
    for check in client.get(f"/api/v1/suites/{sid}/checks").json():
        versions = client.get(f"/api/v1/suites/{sid}/checks/{check['id']}/versions").json()
        assert len(versions) == 1
        assert versions[0]["version_no"] == 1


# ───────────────────────── dry-run (preview, no persistence) ────────


class _FakeRunner:
    def __init__(
        self,
        outcome: SuiteOutcome | None = None,
        raises: Exception | None = None,
        native_outcome: CheckOutcome | None = None,
        supported_native_engines: frozenset[str] = frozenset(),
    ) -> None:
        self._outcome = outcome
        self._raises = raises
        self.called_with: dict[str, Any] | None = None
        self._native_outcome = native_outcome
        self.supported_native_engines = supported_native_engines
        self.native_called_with: dict[str, Any] | None = None

    def run_checks(
        self,
        *,
        table: str,
        schema: str | None,
        checks: list[Any],
        index_columns: list[str] | None = None,
    ) -> SuiteOutcome:
        self.called_with = {"table": table, "schema": schema, "checks": checks}
        if self._raises is not None:
            raise self._raises
        assert self._outcome is not None
        return self._outcome

    def run_native_check(
        self,
        *,
        kind: str,
        expectation_type: str,
        config: dict[str, Any],
        table: str,
        schema: str | None,
    ) -> CheckOutcome:
        self.native_called_with = {
            "kind": kind,
            "expectation_type": expectation_type,
            "config": config,
            "table": table,
            "schema": schema,
        }
        if self._raises is not None:
            raise self._raises
        assert self._native_outcome is not None
        return self._native_outcome


def _patch_runner(
    monkeypatch: pytest.MonkeyPatch, runner: _FakeRunner, calls: list[dict[str, Any]] | None = None
) -> None:
    """Patch the runner registry so dry-run gets the fake runner for any datasource.
    When ``calls`` is given, it captures the kwargs `build_check_runner` was called
    with (e.g. to assert the UC ``catalog`` is threaded through).
    """

    def _fake_build(**kw: Any) -> _FakeRunner:
        if calls is not None:
            calls.append(kw)
        return runner

    monkeypatch.setattr(dryrun_service, "build_check_runner", _fake_build)


def _dryrun_body(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "expectation_type": "expect_column_values_to_not_be_null",
        "config": {"column": "order_id"},
    }
    body.update(overrides)
    return body


_SF_TARGET = {"table": "ORDERS"}


def test_dryrun_returns_pass_preview(
    client: TestClient, db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    sid = _suite_id(client, db_session, target=_SF_TARGET)
    _patch_runner(
        monkeypatch,
        _FakeRunner(
            SuiteOutcome(
                success=True,
                checks=[CheckOutcome("x", success=True, observed_value={"observed_value": 5})],
            )
        ),
    )
    resp = client.post(f"/api/v1/suites/{sid}/checks/dryrun", json=_dryrun_body())
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "pass"
    assert body["observed_value"] == {"observed_value": 5}


def _dmf_dryrun_body(**overrides: Any) -> dict[str, Any]:
    body = _dryrun_body(
        expectation_type="dmf:null_count",
        config={"column": "order_id"},
        engine="dmf",
        # dmf:null_count is a banded metric (unlike dmf:unique_count) — needs a threshold.
        fail_threshold=1,
    )
    body.update(overrides)
    return body


def test_dryrun_dmf_engine_routes_to_native_check_not_gx(
    client: TestClient, db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # #1530: an engine="dmf" preview must go through `run_native_check`, never build a GX
    # CheckSpec and 502 blaming the datasource.
    sid = _suite_id(client, db_session, target=_SF_TARGET)
    runner = _FakeRunner(
        native_outcome=CheckOutcome(
            "dmf:null_count", success=True, observed_value={"observed_value": 0}
        ),
        supported_native_engines=frozenset({"dmf"}),
    )
    _patch_runner(monkeypatch, runner)
    resp = client.post(f"/api/v1/suites/{sid}/checks/dryrun", json=_dmf_dryrun_body())
    assert resp.status_code == 200
    assert resp.json()["status"] == "pass"
    assert runner.native_called_with is not None
    assert runner.called_with is None  # the GX path was never invoked


def test_dryrun_rejects_unknown_engine(client: TestClient, db_session: Any) -> None:
    sid = _suite_id(client, db_session, target=_SF_TARGET)
    resp = client.post(
        f"/api/v1/suites/{sid}/checks/dryrun", json=_dryrun_body(engine="not-a-real-engine")
    )
    assert resp.status_code == 422


def test_dryrun_rejects_engine_the_connection_does_not_offer(
    client: TestClient, db_session: Any
) -> None:
    # s3 doesn't offer dmf (engines.py) — a preview must 422 the same way a save would,
    # not fall through to the GX runner.
    sid = _suite_id(client, db_session, conn_type="s3", target={"path": "s3://b/orders.csv"})
    resp = client.post(f"/api/v1/suites/{sid}/checks/dryrun", json=_dmf_dryrun_body())
    assert resp.status_code == 422


def test_dryrun_rejects_engine_kind_mismatch(client: TestClient, db_session: Any) -> None:
    # A gx-shaped expectation_type with engine="dmf" must be refused before hitting a runner.
    sid = _suite_id(client, db_session, target=_SF_TARGET)
    resp = client.post(
        f"/api/v1/suites/{sid}/checks/dryrun",
        json=_dryrun_body(
            expectation_type="expect_column_values_to_not_be_null",
            config={"column": "order_id"},
            engine="dmf",
        ),
    )
    assert resp.status_code == 422


def test_dryrun_native_engine_unavailable_on_runner(
    client: TestClient, db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The connection offers dmf (engines.py) but the runner the registry actually builds
    # doesn't advertise it — the defensive branch, not the save-time 422.
    sid = _suite_id(client, db_session, target=_SF_TARGET)
    runner = _FakeRunner(supported_native_engines=frozenset())
    _patch_runner(monkeypatch, runner)
    resp = client.post(f"/api/v1/suites/{sid}/checks/dryrun", json=_dmf_dryrun_body())
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "dry_run_unsupported"


def test_dryrun_dmf_freshness_kind_is_previewable(
    client: TestClient, db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A dmf freshness preview is the one exception to "monitor kinds have no dry-run" (unlike
    # gx, DMF_KINDS includes freshness) — found stale-docstring-wise by /code-review on #1868's
    # MCP dryrun_check docstring; this proves the REST path really does support it.
    sid = _suite_id(client, db_session, target=_SF_TARGET)
    runner = _FakeRunner(
        native_outcome=CheckOutcome(
            "monitor:freshness", success=True, observed_value={"age_hours": 1.0}
        ),
        supported_native_engines=frozenset({"dmf"}),
    )
    _patch_runner(monkeypatch, runner)
    resp = client.post(
        f"/api/v1/suites/{sid}/checks/dryrun",
        json=_dryrun_body(
            kind="freshness",
            expectation_type="monitor:freshness",
            config={"column": "updated_at"},
            engine="dmf",
            fail_threshold=48,
        ),
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "pass"
    assert runner.native_called_with is not None


def test_dryrun_rejects_inverted_thresholds(
    client: TestClient, db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # #568: a preview must never accept a threshold set a save would reject.
    sid = _suite_id(client, db_session, target=_SF_TARGET)
    resp = client.post(
        f"/api/v1/suites/{sid}/checks/dryrun",
        json=_dryrun_body(warn_threshold=90, fail_threshold=50, critical_threshold=10),
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "check_config_invalid"


def test_dryrun_rejects_thresholds_on_an_unbanded_set_relation(
    client: TestClient, db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A preview must not accept what a save refuses.
    sid = _suite_id(client, db_session, target=_SF_TARGET)
    resp = client.post(
        f"/api/v1/suites/{sid}/checks/dryrun",
        json=_dryrun_body(**_UNBANDED, warn_threshold=5),
    )
    assert resp.status_code == 422
    assert "can never fire" in resp.json()["error"]["message"]


def test_dryrun_rejects_an_expectation_outside_the_allowlist(
    client: TestClient, db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1510, the fourth door — and the only author-time one that EXECUTES the expectation against
    live data. Previewing something that can never be saved is a dead end either way.
    """
    sid = _suite_id(client, db_session, target=_SF_TARGET)
    resp = client.post(
        f"/api/v1/suites/{sid}/checks/dryrun",
        json=_dryrun_body(
            expectation_type="expect_column_max_to_be_between",
            config={"column": "amount", "min_value": 1, "max_value": 100},
        ),
    )
    assert resp.status_code == 422
    assert "not in DataQ's vetted set" in resp.json()["error"]["message"]


def test_dryrun_rejects_inverted_thresholds_for_schema_drift(
    client: TestClient, db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # #568 follow-up (code review on PR #1113): schema_drift dry-run branches to
    # `_dry_run_schema_drift` BEFORE the ordering guard used to run.
    sid = _suite_id(client, db_session, target=_SF_TARGET)
    resp = client.post(
        f"/api/v1/suites/{sid}/checks/dryrun",
        json=_dryrun_body(
            kind="schema_drift", warn_threshold=90, fail_threshold=50, critical_threshold=10
        ),
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "check_config_invalid"


def test_dryrun_derives_tier_from_thresholds(
    client: TestClient, db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    sid = _suite_id(client, db_session, target=_SF_TARGET)
    _patch_runner(
        monkeypatch,
        _FakeRunner(
            SuiteOutcome(
                success=False,
                checks=[
                    CheckOutcome("x", success=False, sample_failures={"unexpected_percent": 7.5})
                ],
            )
        ),
    )
    resp = client.post(
        f"/api/v1/suites/{sid}/checks/dryrun",
        json=_dryrun_body(warn_threshold=1, fail_threshold=5, critical_threshold=20),
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "fail"  # 7.5 ≥ fail(5), < critical(20)
    assert body["metric_value"] == 7.5


def test_dryrun_previews_error_for_unevaluable_check(
    client: TestClient, db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A check GX can't evaluate previews as `error` — not a misleading `fail`
    tag — so the editor preview matches what a persisted run would record (#122).
    """
    sid = _suite_id(client, db_session, target=_SF_TARGET)
    _patch_runner(
        monkeypatch,
        _FakeRunner(
            SuiteOutcome(
                success=False,
                checks=[
                    CheckOutcome(
                        "x", success=False, errored=True, error_message="column does not exist"
                    )
                ],
            )
        ),
    )
    resp = client.post(f"/api/v1/suites/{sid}/checks/dryrun", json=_dryrun_body())
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "error"
    assert body["metric_value"] is None
    assert body["observed_value"] == {"error": "column does not exist"}


def test_dryrun_error_preview_carries_no_statement_or_parameter_echo(
    client: TestClient, db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1203 on the authoring path: the dry-run preview surfaces the runner's error
    message straight to the check editor, so it needs the same strip the persisted
    path got. A broken custom-SQL check errors HERE first — leaving this raw would
    have kept the leak alive on the surface a user hits before ever saving.
    """
    statement_error = StatementError(
        "(snowflake.connector.errors.ProgrammingError) invalid identifier 'NOPE'",
        "SELECT * FROM RETAIL.ORDERS WHERE CUSTOMER_REF = %(ref)s",
        {"ref": "alice@example.com"},
        Exception("orig"),
    )
    assert "alice@example.com" in str(statement_error)  # the premise, not an artefact
    sid = _suite_id(client, db_session, target=_SF_TARGET)
    _patch_runner(
        monkeypatch,
        _FakeRunner(
            SuiteOutcome(
                success=False,
                checks=[
                    CheckOutcome(
                        "x", success=False, errored=True, error_message=str(statement_error)
                    )
                ],
            )
        ),
    )
    resp = client.post(f"/api/v1/suites/{sid}/checks/dryrun", json=_dryrun_body())
    assert resp.status_code == 200
    observed = resp.json()["observed_value"]
    assert "alice@example.com" not in observed["error"]
    assert "[SQL:" not in observed["error"] and "[parameters:" not in observed["error"]
    assert observed == {
        "error": "(snowflake.connector.errors.ProgrammingError) invalid identifier 'NOPE'"
    }


def test_dryrun_sanitizes_nan_observed_value(
    client: TestClient, db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    sid = _suite_id(client, db_session, target=_SF_TARGET)
    _patch_runner(
        monkeypatch,
        _FakeRunner(
            SuiteOutcome(
                success=True,
                checks=[
                    CheckOutcome("x", success=True, observed_value={"observed_value": float("nan")})
                ],
            )
        ),
    )
    resp = client.post(f"/api/v1/suites/{sid}/checks/dryrun", json=_dryrun_body())
    assert resp.status_code == 200
    assert resp.json()["observed_value"] == {"observed_value": None}


def test_dryrun_rejects_a_kind_with_no_preview_shape(client: TestClient, db_session: Any) -> None:
    sid = _suite_id(client, db_session, target=_SF_TARGET)
    resp = client.post(f"/api/v1/suites/{sid}/checks/dryrun", json=_dryrun_body(kind="freshness"))
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "dry_run_unsupported"


def _patch_anomaly_scalar(monkeypatch: pytest.MonkeyPatch, scalar: Any) -> None:
    from contextlib import contextmanager

    from backend.app.services import anomaly

    class _Conn:
        dialect = DefaultDialect()

        @staticmethod
        def execute(statement: Any) -> Any:
            class _Res:
                @staticmethod
                def scalar() -> Any:
                    return scalar

            return _Res()

    @contextmanager
    def fake_open(connection: Any, secret_store: Any) -> Any:
        yield _Conn()

    monkeypatch.setattr(anomaly, "_open_connection", fake_open)


def test_dryrun_anomaly_previews_the_cold_start_with_the_real_measurement(
    client: TestClient, db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dry-run has no check row, so it can never have a baseline — the honest
    preview is the cold-start `skip`, carrying the value actually measured. A
    fabricated z-score off an empty history would be the exact silent-green the
    kind exists to avoid.
    """
    _patch_anomaly_scalar(monkeypatch, 32840)
    sid = _suite_id(client, db_session, target=_SF_TARGET)
    resp = client.post(
        f"/api/v1/suites/{sid}/checks/dryrun",
        json=_dryrun_body(
            kind="anomaly",
            expectation_type="monitor:anomaly",
            config={"target_metric": "row_count"},
        ),
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "skip"
    assert body["metric_value"] is None
    assert body["observed_value"]["value"] == 32840.0
    assert body["observed_value"]["insufficient_history"] is True
    assert body["observed_value"]["dry_run"] is True


def test_dryrun_anomaly_writes_no_baseline(
    client: TestClient, db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:

    _patch_anomaly_scalar(monkeypatch, 10)
    sid = _suite_id(client, db_session, target=_SF_TARGET)
    client.post(
        f"/api/v1/suites/{sid}/checks/dryrun",
        json=_dryrun_body(
            kind="anomaly",
            expectation_type="monitor:anomaly",
            config={"target_metric": "row_count"},
        ),
    )
    assert db_session.query(MonitorBaseline).count() == 0


def test_dryrun_anomaly_rejects_a_malformed_config(client: TestClient, db_session: Any) -> None:
    sid = _suite_id(client, db_session, target=_SF_TARGET)
    resp = client.post(
        f"/api/v1/suites/{sid}/checks/dryrun",
        json=_dryrun_body(
            kind="anomaly", expectation_type="monitor:anomaly", config={"target_metric": "nope"}
        ),
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "dry_run_unsupported"


def test_dryrun_anomaly_on_an_empty_table_is_a_clear_failure(
    client: TestClient, db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A missing MAX has no age; the preview must say so rather than report 0
    hours, which would read as "perfectly fresh".
    """
    _patch_anomaly_scalar(monkeypatch, None)
    sid = _suite_id(client, db_session, target=_SF_TARGET)
    resp = client.post(
        f"/api/v1/suites/{sid}/checks/dryrun",
        json=_dryrun_body(
            kind="anomaly",
            expectation_type="monitor:anomaly",
            config={"target_metric": "freshness_age_hours", "column": "loaded_at"},
        ),
    )
    assert resp.status_code == 502
    assert "unavailable" in resp.json()["error"]["message"]


def _ok_runner() -> _FakeRunner:
    return _FakeRunner(
        SuiteOutcome(
            success=True,
            checks=[CheckOutcome("x", success=True, observed_value={"observed_value": 1})],
        )
    )


def test_dryrun_supports_flatfile_suite(
    client: TestClient, db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # #532: flat-file (S3/local) suites are now previewable via the runner registry.
    sid = _suite_id(client, db_session, conn_type="s3", target={"path": "s3://b/orders.csv"})
    runner = _ok_runner()
    _patch_runner(monkeypatch, runner)
    resp = client.post(f"/api/v1/suites/{sid}/checks/dryrun", json=_dryrun_body())
    assert resp.status_code == 200
    assert resp.json()["status"] == "pass"
    # The materialized flat-file path is handed to the runner as its `table`.
    assert runner.called_with is not None
    assert runner.called_with["table"] == "s3://b/orders.csv"


def test_dryrun_supports_unity_catalog_suite(
    client: TestClient, db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # #532: Unity Catalog suites are previewable, and the suite's catalog is
    # threaded into the runner build (as the real run path does).
    sid = _suite_id(
        client,
        db_session,
        conn_type="unity_catalog",
        target={"table": "ORDERS", "schema": "SALES", "catalog": "MAIN"},
    )
    calls: list[dict[str, Any]] = []
    _patch_runner(monkeypatch, _ok_runner(), calls=calls)
    resp = client.post(f"/api/v1/suites/{sid}/checks/dryrun", json=_dryrun_body())
    assert resp.status_code == 200
    assert resp.json()["status"] == "pass"
    assert calls and calls[0]["catalog"] == "MAIN"


def test_dryrun_supports_iceberg_suite(
    client: TestClient, db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # #721: Iceberg suites are previewable via the runner registry.
    sid = _suite_id(
        client, db_session, conn_type="iceberg", target={"table": "ORDERS", "namespace": "sales"}
    )
    runner = _ok_runner()
    _patch_runner(monkeypatch, runner)
    resp = client.post(f"/api/v1/suites/{sid}/checks/dryrun", json=_dryrun_body())
    assert resp.status_code == 200
    assert resp.json()["status"] == "pass"
    assert runner.called_with is not None
    assert runner.called_with["table"] == "sales.ORDERS"


def test_dryrun_targetless_suite_returns_422(client: TestClient, db_session: Any) -> None:
    # No run target on the suite → a clean 422 (not a 500), resolved by run_target.
    sid = _suite_id(client, db_session)  # no target
    resp = client.post(f"/api/v1/suites/{sid}/checks/dryrun", json=_dryrun_body())
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "suite_target_invalid"


def test_dryrun_flatfile_batch_not_landed_returns_422(
    client: TestClient, db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A batch flat-file target whose file hasn't landed is a clean 422 (no data),
    # not a 500 or a misleading datasource failure.
    from backend.app.datasources.flatfile import BatchNotFoundError
    from backend.app.services import run_target

    sid = _suite_id(
        client,
        db_session,
        conn_type="s3",
        target={"pattern": r"orders_(\d+)\.csv", "strategy": "latest"},
    )
    _patch_runner(monkeypatch, _ok_runner())

    def _raise_not_found(*_a: Any, **_k: Any) -> str:
        raise BatchNotFoundError("no file")

    # dryrun_service calls `run_target.materialize_path` on this same module object.
    monkeypatch.setattr(run_target, "materialize_path", _raise_not_found)
    resp = client.post(f"/api/v1/suites/{sid}/checks/dryrun", json=_dryrun_body())
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "dry_run_no_data"


def test_dryrun_rejects_non_readonly_custom_sql_before_running(
    client: TestClient, db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Dry-run executes the query, so the custom-SQL guardrail must apply here too (ADR 0019 review):
    # a non-read-only query is a 422 and the runner is never reached.
    sid = _suite_id(client, db_session, target=_SF_TARGET)
    runner = _FakeRunner(outcome=SuiteOutcome(success=True, checks=[]))
    _patch_runner(monkeypatch, runner)
    resp = client.post(
        f"/api/v1/suites/{sid}/checks/dryrun",
        json=_dryrun_body(
            expectation_type="unexpected_rows_expectation",
            config={"unexpected_rows_query": "DELETE FROM {batch}"},
        ),
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "custom_sql_invalid"
    assert runner.called_with is None  # rejected before the runner ran


def test_dryrun_runner_failure_returns_502(
    client: TestClient, db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    sid = _suite_id(client, db_session, target=_SF_TARGET)
    _patch_runner(monkeypatch, _FakeRunner(raises=RuntimeError("warehouse unreachable")))
    resp = client.post(f"/api/v1/suites/{sid}/checks/dryrun", json=_dryrun_body())
    assert resp.status_code == 502
    assert resp.json()["error"]["code"] == "dry_run_failed"


def test_dryrun_blocked_by_another_validation_returns_503_not_a_datasource_failure(
    client: TestClient, db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from backend.app.datasources.gx_runner import GxContextBusyError

    sid = _suite_id(client, db_session, target=_SF_TARGET)
    _patch_runner(monkeypatch, _FakeRunner(raises=GxContextBusyError("busy")))
    resp = client.post(f"/api/v1/suites/{sid}/checks/dryrun", json=_dryrun_body())
    assert resp.status_code == 503
    assert resp.json()["error"]["code"] == "validation_busy"


def test_dryrun_runner_build_failure_returns_502(
    client: TestClient, db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The runner builders resolve the secret eagerly — a missing/unreadable
    # credential fails at build time and must be a clean 502, not a 500.
    sid = _suite_id(client, db_session, target=_SF_TARGET)

    def _boom(**_kw: Any) -> Any:
        raise RuntimeError("secret not found in key vault")

    monkeypatch.setattr(dryrun_service, "build_check_runner", _boom)
    resp = client.post(f"/api/v1/suites/{sid}/checks/dryrun", json=_dryrun_body())
    assert resp.status_code == 502
    assert resp.json()["error"]["code"] == "dry_run_failed"


def test_dryrun_requires_edit_permission(client: TestClient, db_session: Any) -> None:
    owner, b, _e, sid = _owner_b_e_suite(db_session)
    _grant(client, owner, sid, b, "view")  # viewer cannot author/dry-run
    _as(b)
    resp = client.post(f"/api/v1/suites/{sid}/checks/dryrun", json=_dryrun_body())
    assert resp.status_code == 403


# ───────────────────────── snooze (suppression) ────────────────────


def _make_check(client: TestClient, sid: str, **overrides: Any) -> str:
    resp = client.post(f"/api/v1/suites/{sid}/checks", json=_payload(**overrides))
    assert resp.status_code == 201
    return str(resp.json()["id"])


def test_snooze_sets_future_until_and_clear_resets(client: TestClient, db_session: Any) -> None:
    sid = _suite_id(client, db_session)
    cid = _make_check(client, sid)
    # Fresh check is not snoozed.
    resp = client.get(f"/api/v1/suites/{sid}/checks/{cid}")
    assert resp.json()["alert_snoozed_until"] is None

    snoozed = client.post(f"/api/v1/suites/{sid}/checks/{cid}/snooze", json={"hours": 4})
    assert snoozed.status_code == 200
    until = snoozed.json()["alert_snoozed_until"]
    assert until is not None
    assert datetime.fromisoformat(until) > datetime.now(UTC)

    cleared = client.request("DELETE", f"/api/v1/suites/{sid}/checks/{cid}/snooze")
    assert cleared.status_code == 200
    assert cleared.json()["alert_snoozed_until"] is None


def test_snooze_does_not_create_a_version(client: TestClient, db_session: Any) -> None:
    # Snooze is operational state, not config — it must not churn version history.
    sid = _suite_id(client, db_session)
    cid = _make_check(client, sid)
    before = client.get(f"/api/v1/suites/{sid}/checks/{cid}/versions").json()
    client.post(f"/api/v1/suites/{sid}/checks/{cid}/snooze", json={"hours": 1})
    after = client.get(f"/api/v1/suites/{sid}/checks/{cid}/versions").json()
    assert len(after) == len(before) == 1  # create made v1; snooze added none


@pytest.mark.parametrize("hours", [0, -3, 721])
def test_snooze_rejects_out_of_range_hours(
    client: TestClient, db_session: Any, hours: float
) -> None:
    sid = _suite_id(client, db_session)
    cid = _make_check(client, sid)
    resp = client.post(f"/api/v1/suites/{sid}/checks/{cid}/snooze", json={"hours": hours})
    assert resp.status_code == 422


def test_snooze_unknown_check_returns_404(client: TestClient, db_session: Any) -> None:
    sid = _suite_id(client, db_session)
    resp = client.post(f"/api/v1/suites/{sid}/checks/{uuid.uuid4()}/snooze", json={"hours": 1})
    assert resp.status_code == 404


def test_snooze_requires_edit_permission(client: TestClient, db_session: Any) -> None:
    owner, b, _e, sid = _owner_b_e_suite(db_session)
    _as(owner)
    cid = _make_check(client, sid)
    _grant(client, owner, sid, b, "view")  # viewer cannot snooze
    _as(b)
    resp = client.post(f"/api/v1/suites/{sid}/checks/{cid}/snooze", json={"hours": 1})
    assert resp.status_code == 403


# ───────────────────────── concurrent-edit conflict (C3) ────────────────────


def test_concurrent_check_edit_returns_409_not_500(
    client: TestClient, db_session: Any, monkeypatch: Any
) -> None:
    """A version-snapshot collision on a concurrent edit is a benign 409, not a 500."""
    from backend.app.services import check_service

    sid = _suite_id(client, db_session)
    cid = client.post(f"/api/v1/suites/{sid}/checks", json=_payload()).json()["id"]

    def _colliding_version(session: Any, check: Any, *, actor_id: Any) -> CheckVersion:
        # version_no=1 already exists (minted on create) → IntegrityError on commit
        version = CheckVersion(
            check_id=check.id,
            version_no=1,
            name=check.name,
            kind=check.kind,
            expectation_type=check.expectation_type,
            config=check.config,
            warn_threshold=check.warn_threshold,
            fail_threshold=check.fail_threshold,
            critical_threshold=check.critical_threshold,
            changed_by=actor_id,
        )
        session.add(version)
        return version

    monkeypatch.setattr(check_service, "record_check_version", _colliding_version)

    resp = client.patch(f"/api/v1/suites/{sid}/checks/{cid}", json={"name": "renamed"})
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "check_edit_conflict"


def test_update_check_other_integrity_error_not_mislabelled_409(
    client: TestClient, db_session: Any, monkeypatch: Any
) -> None:
    """Only the version-backstop collision is a 409; a *different* IntegrityError
    raised at the same commit must re-raise (not be mislabelled 'edited
    concurrently'), exercising the narrowed `except` branch.
    """
    from sqlalchemy.exc import IntegrityError

    from backend.app.services import check_service

    sid = _suite_id(client, db_session)
    cid = client.post(f"/api/v1/suites/{sid}/checks", json=_payload()).json()["id"]

    def _bad_fk_version(session: Any, check: Any, *, actor_id: Any) -> CheckVersion:
        # Bogus check_id → a foreign-key IntegrityError at commit (NOT the version
        # unique backstop), so the narrowed catch must re-raise it.
        version = CheckVersion(
            check_id=uuid.uuid4(),
            version_no=1,
            name=check.name,
            kind=check.kind,
            expectation_type=check.expectation_type,
            config=check.config,
            changed_by=actor_id,
        )
        session.add(version)
        return version

    monkeypatch.setattr(check_service, "record_check_version", _bad_fk_version)

    # The non-version IntegrityError is re-raised (not mapped to a 409); FastAPI's
    # TestClient propagates an unhandled server exception to the caller.
    with pytest.raises(IntegrityError):
        client.patch(f"/api/v1/suites/{sid}/checks/{cid}", json={"name": "renamed"})


# ───────────────── DQ dimension (ADR 0038, #124) ────────────────────


def test_create_derives_the_dimension_when_unspecified(client: TestClient, db_session: Any) -> None:
    """The common path: nobody should hand-classify a not-null check."""
    sid = _suite_id(client, db_session)
    resp = client.post(f"/api/v1/suites/{sid}/checks", json=_payload())
    assert resp.status_code == 201
    assert resp.json()["dimension"] == "completeness"


def test_create_honours_an_explicit_dimension_over_the_derived_one(
    client: TestClient, db_session: Any
) -> None:
    sid = _suite_id(client, db_session)
    resp = client.post(f"/api/v1/suites/{sid}/checks", json=_payload(dimension="accuracy"))
    assert resp.status_code == 201
    assert resp.json()["dimension"] == "accuracy"


def test_create_leaves_an_underivable_check_unclassified(
    client: TestClient, db_session: Any
) -> None:
    """NULL is a real state (ADR 0038 §3), not a failure — a custom-SQL predicate
    genuinely cannot be classified, and the scorecard must see the gap.
    """
    sid = _suite_id(client, db_session)
    resp = client.post(
        f"/api/v1/suites/{sid}/checks",
        json=_payload(
            name="custom",
            expectation_type="unexpected_rows_expectation",
            config={"unexpected_rows_query": "SELECT 1 WHERE false"},
        ),
    )
    assert resp.status_code == 201
    assert resp.json()["dimension"] is None


@pytest.mark.parametrize("bad", ["Completeness", "timeliness ", "freshness", "nonsense"])
def test_create_rejects_a_non_canonical_dimension(
    client: TestClient, db_session: Any, bad: str
) -> None:
    """The vocabulary is closed so coverage reporting can be truthful — a typo'd
    'timeliness ' would make "you have no Timeliness checks" a lie. Note
    'freshness' is a KIND, not a dimension: the axes are easy to confuse.
    """
    sid = _suite_id(client, db_session)
    resp = client.post(f"/api/v1/suites/{sid}/checks", json=_payload(dimension=bad))
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "check_config_invalid"


def test_dimension_is_reclassifiable_by_patch(client: TestClient, db_session: Any) -> None:
    """ADR 0038 §2 — derivation is a guess about intent, so the override must be
    changeable after creation, not only at authoring time.
    """
    sid = _suite_id(client, db_session)
    cid = client.post(f"/api/v1/suites/{sid}/checks", json=_payload()).json()["id"]
    resp = client.patch(f"/api/v1/suites/{sid}/checks/{cid}", json={"dimension": "integrity"})
    assert resp.status_code == 200
    assert resp.json()["dimension"] == "integrity"


def test_patch_rejects_a_non_canonical_dimension(client: TestClient, db_session: Any) -> None:
    sid = _suite_id(client, db_session)
    cid = client.post(f"/api/v1/suites/{sid}/checks", json=_payload()).json()["id"]
    resp = client.patch(f"/api/v1/suites/{sid}/checks/{cid}", json={"dimension": "nope"})
    assert resp.status_code == 422
    resp = client.get(f"/api/v1/suites/{sid}/checks/{cid}")
    assert resp.json()["dimension"] == (
        "completeness"
    )  # unchanged — a rejected PATCH must leave nothing dirty


def test_patch_without_a_dimension_does_not_clear_it(client: TestClient, db_session: Any) -> None:
    """PATCH convention: None = "not provided". A rename must not silently wipe
    the classification.
    """
    sid = _suite_id(client, db_session)
    cid = client.post(f"/api/v1/suites/{sid}/checks", json=_payload(dimension="accuracy")).json()[
        "id"
    ]
    resp = client.patch(f"/api/v1/suites/{sid}/checks/{cid}", json={"name": "renamed"})
    assert resp.status_code == 200
    assert resp.json()["dimension"] == "accuracy"


def test_version_history_snapshots_the_dimension(client: TestClient, db_session: Any) -> None:
    """Without the snapshot, history would show the CURRENT classification against
    an OLD config — and a future restore would silently reclassify.
    """
    sid = _suite_id(client, db_session)
    cid = client.post(f"/api/v1/suites/{sid}/checks", json=_payload()).json()["id"]
    client.patch(f"/api/v1/suites/{sid}/checks/{cid}", json={"dimension": "validity"})
    versions = client.get(f"/api/v1/suites/{sid}/checks/{cid}/versions").json()
    # Newest first: v2 carries the override, v1 the derived default.
    assert [v["dimension"] for v in versions] == ["validity", "completeness"]


def test_monitor_kinds_derive_their_dimension(client: TestClient, db_session: Any) -> None:
    sid = _suite_id(client, db_session)
    fresh = client.post(f"/api/v1/suites/{sid}/checks", json=_freshness_payload())
    vol = client.post(f"/api/v1/suites/{sid}/checks", json=_volume_payload())
    assert fresh.json()["dimension"] == "timeliness"
    assert vol.json()["dimension"] == "completeness"


# ── #595 C6/C7: sampling gates at author time ────────────────────────────────

_SAMPLED_TARGET = {
    "path": "raw/orders.csv",
    "sampling": {"strategy": "head", "rows": 100},
}


def test_a_row_count_expectation_is_refused_on_a_sampled_suite(
    client: TestClient, db_session: Any
) -> None:
    """C6, save-time half. Against a sampled frame the expectation observes the
    SAMPLE and reports it as the dataset's size — a healthy 5M-row file with
    `min_value=4M` failing critically forever. Refused where the author is, not
    silently mismeasured every night.
    """
    suite_id = _suite_id(client, db_session, conn_type="s3", target=_SAMPLED_TARGET)
    resp = client.post(
        f"/api/v1/suites/{suite_id}/checks",
        json={
            "name": "row count",
            "expectation_type": "expect_table_row_count_to_be_between",
            "config": {"min_value": 4_000_000},
        },
    )
    assert resp.status_code == 422
    assert "sampled dataset" in resp.json()["error"]["message"]


def test_the_same_expectation_saves_fine_on_an_unsampled_suite(
    client: TestClient, db_session: Any
) -> None:
    """The gate is scoped to sampling: unsampled, the count IS the dataset's."""
    suite_id = _suite_id(client, db_session, conn_type="s3", target={"path": "raw/orders.csv"})
    resp = client.post(
        f"/api/v1/suites/{suite_id}/checks",
        json={
            "name": "row count",
            "expectation_type": "expect_table_row_count_to_be_between",
            "config": {"min_value": 1},
        },
    )
    assert resp.status_code == 201


def test_turning_sampling_on_under_a_row_count_check_is_refused(
    client: TestClient, db_session: Any
) -> None:
    """The OTHER direction. Without this the combination is reachable simply by
    doing it in the other order, and the check would start measuring the sample
    while the suite still read as a healthy configuration.
    """
    suite_id = _suite_id(client, db_session, conn_type="s3", target={"path": "raw/orders.csv"})
    created = client.post(
        f"/api/v1/suites/{suite_id}/checks",
        json={
            "name": "rows in range",
            "expectation_type": "expect_table_row_count_to_be_between",
            "config": {"min_value": 1},
        },
    )
    assert created.status_code == 201

    resp = client.patch(f"/api/v1/suites/{suite_id}", json={"target": _SAMPLED_TARGET})
    assert resp.status_code == 422
    body = resp.json()["error"]
    assert "sampled dataset" in body["message"]
    # The message names the obstacle — "one of your checks conflicts" would send
    # an author hunting through a long suite.
    assert "rows in range" in body["message"]


def test_turning_sampling_on_is_allowed_when_no_row_count_check_exists(
    client: TestClient, db_session: Any
) -> None:
    suite_id = _suite_id(client, db_session, conn_type="s3", target={"path": "raw/orders.csv"})
    client.post(
        f"/api/v1/suites/{suite_id}/checks",
        json={
            "name": "not null",
            "expectation_type": "expect_column_values_to_not_be_null",
            "config": {"column": "id"},
        },
    )
    resp = client.patch(f"/api/v1/suites/{suite_id}", json={"target": _SAMPLED_TARGET})
    assert resp.status_code == 200


def test_dryrun_surfaces_a_scan_cap_refusal_verbatim(
    client: TestClient, db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#595 C5. The preview must refuse for the same reason a real run does, same remedy."""
    from backend.app.datasources.sampling import ScanTooLargeError

    sid = _suite_id(client, db_session, target=_SF_TARGET)
    _patch_runner(
        monkeypatch,
        _FakeRunner(
            raises=ScanTooLargeError(
                "file 'raw/huge.csv' is 999,000,000 bytes, over the scan cap of "
                "134,217,728. Set a sampling strategy, or raise RUN_MAX_SCAN_BYTES."
            )
        ),
    )

    resp = client.post(f"/api/v1/suites/{sid}/checks/dryrun", json=_dryrun_body())

    assert resp.status_code == 502
    reason = resp.json()["error"]["detail"]["reason"]
    assert "RUN_MAX_SCAN_BYTES" in reason
    assert "sampling strategy" in reason


def test_dryrun_still_classifies_an_ordinary_driver_error(
    client: TestClient, db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The exemption stays narrow — a driver message can echo a DSN or a bound
    cell value, so it is read only to pick a category.
    """
    sid = _suite_id(client, db_session, target=_SF_TARGET)
    _patch_runner(
        monkeypatch,
        _FakeRunner(raises=RuntimeError("login failed for user 'svc' at acct.example")),
    )

    resp = client.post(f"/api/v1/suites/{sid}/checks/dryrun", json=_dryrun_body())

    reason = resp.json()["error"]["detail"]["reason"]
    assert "svc" not in reason and "acct.example" not in reason


# ── live-probe disclosure seam (#1419 / #1479) ──────────────────────────────── The destination
# rule: an author's own preview panel is INTERACTIVE.


def _pii_preview(
    client: TestClient, db_session: Any, monkeypatch: pytest.MonkeyPatch, policy: dict[str, Any]
) -> Any:
    """Dry-run a check on a column the suite's policy marks PII."""
    sid = _suite_id(client, db_session, target=_SF_TARGET)
    suite = db_session.get(Suite, uuid.UUID(sid))
    suite.column_policy = policy
    db_session.flush()
    _patch_runner(
        monkeypatch,
        _FakeRunner(
            SuiteOutcome(
                success=False,
                checks=[
                    CheckOutcome(
                        "x",
                        success=False,
                        # `observed_value` as a LIST is the shape the redactor acts on.
                        observed_value={"observed_value": ["ada@example.com"]},
                    )
                ],
            )
        ),
    )
    return client.post(
        f"/api/v1/suites/{sid}/checks/dryrun",
        json=_dryrun_body(config={"column": "email"}),
    )


def test_dryrun_keeps_values_for_the_author_and_audits_the_disclosure(
    client: TestClient, db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1419: the preview must NOT lose the offending value to a policy artifact."""
    resp = _pii_preview(client, db_session, monkeypatch, {"pii_columns": ["email"]})
    assert resp.status_code == 200
    assert resp.json()["observed_value"] == {"observed_value": ["ada@example.com"]}

    events = db_session.query(AuditEvent).filter_by(action="check.dryrun").all()
    assert len(events) == 1
    assert events[0].action_class == "access"
    # `exposed` is the field an investigator filters on — a shown value must not
    # be recorded as if nothing were surfaced.
    assert events[0].after["exposed"] is True
    assert events[0].after["destination"] == "interactive"
    assert events[0].after["masked"] is False


def test_dryrun_masks_under_fail_closed_and_says_so_in_the_audit(
    client: TestClient, db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """G3 fail-closed still wins — the operator chose assurance over capability."""
    resp = _pii_preview(
        client, db_session, monkeypatch, {"pii_columns": ["email"], "require_classification": True}
    )
    assert resp.status_code == 200
    assert resp.json()["observed_value"] == {"observed_value": ["<redacted>"]}

    event = db_session.query(AuditEvent).filter_by(action="check.dryrun").one()
    # A masked probe is still RECORDED: "profiled it and saw nothing" is a
    # different fact from "nobody profiled it", and only one of them is true.
    assert event.after["masked"] is True
    assert event.after["exposed"] is False


# ───────────────────── engine (ADR 0036, #895 slice 1) ─────────────────────


def test_create_defaults_engine_to_gx(client: TestClient, db_session: Any) -> None:
    sid = _suite_id(client, db_session)
    resp = client.post(f"/api/v1/suites/{sid}/checks", json=_payload())
    assert resp.status_code == 201
    assert resp.json()["engine"] == "gx"
    row = db_session.get(Check, uuid.UUID(resp.json()["id"]))
    assert row.engine == "gx"


def test_create_rejects_an_unoffered_engine_naming_the_offer(
    client: TestClient, db_session: Any
) -> None:
    # 'dqx' is vocabulary-valid but trigger-gated (ADR 0036 §6): the 422 must
    # carry what IS offered — which since slice 2 includes dmf on snowflake.
    sid = _suite_id(client, db_session)
    resp = client.post(f"/api/v1/suites/{sid}/checks", json=_payload(engine="dqx"))
    assert resp.status_code == 422
    detail = resp.json()["error"]["detail"]
    assert detail["engine"] == "dqx"
    assert detail["offered"] == ["dmf", "gx"]


def test_create_rejects_an_unknown_engine(client: TestClient, db_session: Any) -> None:
    sid = _suite_id(client, db_session)
    resp = client.post(f"/api/v1/suites/{sid}/checks", json=_payload(engine="sparkles"))
    assert resp.status_code == 422
    assert "not recognised" in resp.json()["error"]["message"]


def test_update_validates_engine_and_leaves_it_unchanged_when_omitted(
    client: TestClient, db_session: Any
) -> None:
    sid = _suite_id(client, db_session)
    created = client.post(f"/api/v1/suites/{sid}/checks", json=_payload()).json()
    cid = created["id"]

    # Omitted engine (PATCH convention) → unchanged.
    resp = client.patch(f"/api/v1/suites/{sid}/checks/{cid}", json={"name": "renamed"})
    assert resp.status_code == 200
    assert resp.json()["engine"] == "gx"

    # A provided-but-unoffered engine 422s AND leaves the check untouched.
    resp = client.patch(f"/api/v1/suites/{sid}/checks/{cid}", json={"engine": "dmf"})
    assert resp.status_code == 422
    db_session.expire_all()
    assert db_session.get(Check, uuid.UUID(cid)).engine == "gx"


def test_version_snapshot_carries_the_engine(client: TestClient, db_session: Any) -> None:
    # Restore must reproduce the evaluator, so the snapshot records it (ADR 0036).
    sid = _suite_id(client, db_session)
    created = client.post(f"/api/v1/suites/{sid}/checks", json=_payload()).json()
    version = db_session.query(CheckVersion).filter_by(check_id=uuid.UUID(created["id"])).one()
    assert version.engine == "gx"


def test_version_history_api_shows_the_engine(client: TestClient, db_session: Any) -> None:
    # Restore applies version.engine unconditionally, so the history the user
    # decides from must show which evaluator a restore would reinstate.
    sid = _suite_id(client, db_session)
    cid = client.post(f"/api/v1/suites/{sid}/checks", json=_payload()).json()["id"]
    versions = client.get(f"/api/v1/suites/{sid}/checks/{cid}/versions").json()
    assert versions[0]["engine"] == "gx"


def test_create_a_dmf_check_end_to_end(client: TestClient, db_session: Any) -> None:
    # Slice 2 (#895): dmf is offered on a snowflake connection — a dmf column
    # metric authors through the real API and reads back with its engine.
    sid = _suite_id(client, db_session)
    resp = client.post(
        f"/api/v1/suites/{sid}/checks",
        json=_payload(
            name="null count via dmf",
            engine="dmf",
            expectation_type="dmf:null_count",
            config={"column": "order_id"},
            fail_threshold=10,
        ),
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["engine"] == "dmf"
    assert body["expectation_type"] == "dmf:null_count"


def test_create_dmf_with_a_gx_type_rejected_by_the_matrix(
    client: TestClient, db_session: Any
) -> None:
    sid = _suite_id(client, db_session)
    resp = client.post(f"/api/v1/suites/{sid}/checks", json=_payload(engine="dmf"))
    assert resp.status_code == 422
    assert "dmf:null_count" in str(resp.json()["error"]["detail"].get("supported_types"))


def test_gx_engine_rejects_a_dmf_type(client: TestClient, db_session: Any) -> None:
    # The inverse door: a dmf: type under engine=gx must fail GX validation, not
    # slip through as an unknown expectation.
    sid = _suite_id(client, db_session)
    resp = client.post(
        f"/api/v1/suites/{sid}/checks",
        json=_payload(expectation_type="dmf:null_count"),
    )
    assert resp.status_code == 422


def test_repointing_a_dmf_check_to_gx_revalidates_under_gx(
    client: TestClient, db_session: Any
) -> None:
    # Review catch: an engine-only PATCH (dmf -> gx) used to skip GX validation,
    # minting a gx check with a dmf:* type whose next run fails the whole suite.
    sid = _suite_id(client, db_session)
    created = client.post(
        f"/api/v1/suites/{sid}/checks",
        json=_payload(
            engine="dmf",
            expectation_type="dmf:null_count",
            config={"column": "order_id"},
            fail_threshold=10,
        ),
    ).json()
    resp = client.patch(f'/api/v1/suites/{sid}/checks/{created["id"]}', json={"engine": "gx"})
    assert resp.status_code == 422
    db_session.expire_all()
    assert db_session.get(Check, uuid.UUID(created["id"])).engine == "dmf"


def test_dmf_check_derives_its_dimension_in_the_response(
    client: TestClient, db_session: Any
) -> None:
    sid = _suite_id(client, db_session)
    resp = client.post(
        f"/api/v1/suites/{sid}/checks",
        json=_payload(
            engine="dmf",
            expectation_type="dmf:duplicate_count",
            config={"column": "order_id"},
            fail_threshold=100,
        ),
    )
    assert resp.status_code == 201
    assert resp.json()["dimension"] == "uniqueness"


# ─────────────── DataFrame-only expectations on a SQL datasource (#1509) ───────────────

_STRFTIME_PAYLOAD: dict[str, Any] = {
    "name": "order date format",
    "expectation_type": "expect_column_values_to_match_strftime_format",
    "config": {"column": "order_ts", "strftime_format": "%Y-%m-%d"},
}


def test_a_dataframe_only_expectation_is_refused_on_a_sql_datasource(
    client: TestClient, db_session: Any
) -> None:
    """GX has no SqlAlchemy provider for it, so on Snowflake it would save cleanly and error on
    every run. The editor hides it; this is the gate that closes the API, MCP and import doors.
    """
    sid = _suite_id(client, db_session, conn_type="snowflake")
    resp = client.post(f"/api/v1/suites/{sid}/checks", json=_STRFTIME_PAYLOAD)
    assert resp.status_code == 422
    message = resp.json()["error"]["message"]
    assert "no SQL implementation" in message
    assert "snowflake" in message


def test_the_same_expectation_saves_on_a_dataframe_datasource(
    client: TestClient, db_session: Any
) -> None:
    """The gate is scoped to the SQL-batch runners — flat files read into pandas."""
    sid = _suite_id(client, db_session, conn_type="s3")
    resp = client.post(f"/api/v1/suites/{sid}/checks", json=_STRFTIME_PAYLOAD)
    assert resp.status_code == 201
    assert resp.json()["dimension"] == "validity"


def test_patching_a_check_into_a_dataframe_only_type_is_refused_too(
    client: TestClient, db_session: Any
) -> None:
    """The second door: create is not the only way to reach the unrunnable state."""
    sid = _suite_id(client, db_session, conn_type="snowflake")
    created = client.post(f"/api/v1/suites/{sid}/checks", json=_payload()).json()
    resp = client.patch(
        f'/api/v1/suites/{sid}/checks/{created["id"]}',
        json={
            "expectation_type": _STRFTIME_PAYLOAD["expectation_type"],
            "config": _STRFTIME_PAYLOAD["config"],
        },
    )
    assert resp.status_code == 422
    db_session.expire_all()
    stored = db_session.get(Check, uuid.UUID(created["id"]))
    assert stored.expectation_type == "expect_column_values_to_not_be_null"


_REGEX_PAYLOAD: dict[str, Any] = {
    "name": "email shape",
    "expectation_type": "expect_column_values_to_match_regex",
    "config": {"column": "email", "regex": "@"},
}


def test_regex_is_refused_on_sql_server_and_names_the_alternative(
    client: TestClient, db_session: Any
) -> None:
    """T-SQL has no regex operator GX can translate to — live-verified: the check errors on every
    run. Refused at author time on create AND patch (#1679); still fine on other SQL engines.
    """
    sid = _suite_id(client, db_session, conn_type="mssql")
    resp = client.post(f"/api/v1/suites/{sid}/checks", json=_REGEX_PAYLOAD)
    assert resp.status_code == 422
    message = resp.json()["error"]["message"]
    assert "SQL Server" in message and "LIKE or PATINDEX" in message
    created = client.post(f"/api/v1/suites/{sid}/checks", json=_payload()).json()
    patched = client.patch(
        f'/api/v1/suites/{sid}/checks/{created["id"]}',
        json={
            "expectation_type": _REGEX_PAYLOAD["expectation_type"],
            "config": _REGEX_PAYLOAD["config"],
        },
    )
    assert patched.status_code == 422
    postgres = _suite_id(client, db_session, conn_type="postgres")
    on_postgres = client.post(f"/api/v1/suites/{postgres}/checks", json=_REGEX_PAYLOAD)
    assert on_postgres.status_code == 201


def test_temp_table_types_are_refused_on_a_fabric_connection(
    client: TestClient, db_session: Any
) -> None:
    """GX builds a #temp table for uniqueness on SQL Server; a Fabric SQL endpoint refuses it
    (live-found, error 15816). Refused at author time for a Fabric host only (#1679).
    """
    fabric = {
        "host": "abc.datawarehouse.fabric.microsoft.com",
        "database": "wh",
        "auth_type": "entra_service_principal",
        "tenant_id": "11111111-2222-3333-4444-555555555555",
        "client_id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
    }
    unique = {
        "name": "u",
        "expectation_type": "expect_column_values_to_be_unique",
        "config": {"column": "id"},
    }
    sid = _suite_id(client, db_session, conn_type="mssql", config=fabric)
    refused = client.post(f"/api/v1/suites/{sid}/checks", json=unique)
    assert refused.status_code == 422
    assert "temporary table" in refused.json()["error"]["message"]
    azure = _suite_id(
        client, db_session, conn_type="mssql", config={**fabric, "host": "srv.database.windows.net"}
    )
    allowed = client.post(f"/api/v1/suites/{azure}/checks", json=unique)
    assert allowed.status_code == 201


# ─────────────── server-side expectation_type allowlist (#1510) ───────────────

#: A real GX built-in DataQ deliberately does not enable (#1602 — a scalar aggregate).
_UNVETTED_GX_TYPE = "expect_column_max_to_be_between"

_UNVETTED_PAYLOAD: dict[str, Any] = {
    "name": "amount ceiling",
    "expectation_type": _UNVETTED_GX_TYPE,
    "config": {"column": "amount", "min_value": 1, "max_value": 100},
}


def test_create_refuses_a_gx_expectation_outside_the_allowlist(
    client: TestClient, db_session: Any
) -> None:
    sid = _suite_id(client, db_session)
    resp = client.post(f"/api/v1/suites/{sid}/checks", json=_UNVETTED_PAYLOAD)
    assert resp.status_code == 422
    error = resp.json()["error"]
    # The honest distinction: this one is REAL, DataQ just does not run it. Reporting it the way a
    # typo is reported would send the author hunting for a misspelling that isn't there.
    assert (
        "is a Great Expectations expectation but is not in DataQ's vetted set" in error["message"]
    )
    assert error["detail"]["recognised_by_great_expectations"] is True
    assert "expect_column_values_to_not_be_null" in error["detail"]["supported"]
    assert _UNVETTED_GX_TYPE not in error["detail"]["supported"]


def test_an_unknown_type_still_reports_the_typo_message(
    client: TestClient, db_session: Any
) -> None:
    """The other branch: not a GX expectation at all."""
    sid = _suite_id(client, db_session)
    resp = client.post(
        f"/api/v1/suites/{sid}/checks",
        json=_payload(expectation_type="expect_column_values_to_be_purple", config={"column": "a"}),
    )
    assert resp.status_code == 422
    error = resp.json()["error"]
    assert "not a Great Expectations expectation" in error["message"]
    assert error["detail"]["recognised_by_great_expectations"] is False


def test_patching_a_check_onto_an_unallowlisted_type_is_refused(
    client: TestClient, db_session: Any
) -> None:
    """The second door."""
    sid = _suite_id(client, db_session)
    created = client.post(f"/api/v1/suites/{sid}/checks", json=_payload()).json()
    resp = client.patch(
        f'/api/v1/suites/{sid}/checks/{created["id"]}',
        json={"expectation_type": _UNVETTED_GX_TYPE, "config": _UNVETTED_PAYLOAD["config"]},
    )
    assert resp.status_code == 422
    db_session.expire_all()
    stored = db_session.get(Check, uuid.UUID(created["id"]))
    assert stored.expectation_type == "expect_column_values_to_not_be_null"


def test_an_allowlist_only_type_is_authorable_over_the_api(
    client: TestClient, db_session: Any
) -> None:
    """`ALLOWLIST_ONLY_TYPES` is a real capability, not a comment: the editor has no widget for a
    list of value PAIRS, but a JSON caller (REST here, MCP and import equally) can author it.
    """
    sid = _suite_id(client, db_session)
    resp = client.post(
        f"/api/v1/suites/{sid}/checks",
        json=_payload(
            expectation_type="expect_column_pair_values_to_be_in_set",
            config={
                "column_A": "region",
                "column_B": "currency",
                "value_pairs_set": [["eu", "EUR"], ["us", "USD"]],
            },
        ),
    )
    assert resp.status_code == 201
    assert resp.json()["dimension"] == "validity"


def test_a_stored_check_outside_the_allowlist_still_runs_and_deletes(
    client: TestClient, db_session: Any
) -> None:
    """No retroactive breakage. The allowlist is an AUTHOR-time gate: a check stored before its
    type left the vetted set keeps running (the runner never consults the allowlist) and stays
    deletable — a check that can neither run nor be removed is worse than an unvetted one.
    """
    from backend.app.datasources.base import CheckSpec
    from backend.app.datasources.gx_runner import _to_gx_expectation

    sid = _suite_id(client, db_session)
    created = client.post(f"/api/v1/suites/{sid}/checks", json=_payload()).json()
    stored = db_session.get(Check, uuid.UUID(created["id"]))
    # Written directly, exactly as a pre-allowlist row would have been.
    stored.expectation_type = _UNVETTED_GX_TYPE
    stored.config = {"column": "amount", "min_value": 1, "max_value": 100}
    db_session.commit()

    built = _to_gx_expectation(CheckSpec(stored.expectation_type, dict(stored.config)))
    assert type(built).__name__ == "ExpectColumnMaxToBeBetween"

    listed = client.get(f"/api/v1/suites/{sid}/checks")
    assert listed.status_code == 200
    deleted = client.delete(f'/api/v1/suites/{sid}/checks/{created["id"]}')
    assert deleted.status_code == 204


def test_dryrun_refuses_a_dqx_check_rather_than_waiting_on_a_workspace_job(
    client: TestClient, db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A DQX check runs as a serverless job — a minute of start-up, up to its 30-minute timeout.
    A synchronous preview would hold the request (and a proxy gateway error) that long."""
    sid = _suite_id(
        client,
        db_session,
        conn_type="unity_catalog",
        target={"table": "ORDERS", "schema": "SALES", "catalog": "MAIN"},
    )
    runner = _FakeRunner(supported_native_engines=frozenset({"dqx"}))
    _patch_runner(monkeypatch, runner)
    resp = client.post(
        f"/api/v1/suites/{sid}/checks/dryrun",
        json=_dryrun_body(
            expectation_type="dqx:is_not_null", config={"column": "order_id"}, engine="dqx"
        ),
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "dry_run_unsupported"
    assert "Run the suite" in resp.json()["error"]["message"]
    assert runner.native_called_with is None


# ───────────────────────── aggregate monitor (#1602) ─────────────────────────


def _aggregate_payload(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "name": "order amount mean",
        "kind": "aggregate",
        "expectation_type": "monitor:aggregate",
        "config": {
            "aggregate": "mean",
            "column": "amount",
            "min_value": 10,
            "max_value": 90,
        },
    }
    body.update(overrides)
    return body


@pytest.mark.parametrize(
    "conn_type",
    [
        "snowflake",
        "unity_catalog",
        "postgres",
        "mysql",
        "trino",
        "mssql",
        "athena",
        "redshift",
        "iceberg",
        "s3",
        "adls_gen2",
    ],
)
def test_create_aggregate_monitor_on_every_monitor_capable_datasource(
    client: TestClient, db_session: Any, conn_type: str
) -> None:
    sid = _suite_id(client, db_session, conn_type=conn_type)
    resp = client.post(f"/api/v1/suites/{sid}/checks", json=_aggregate_payload())
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["kind"] == "aggregate"
    # ADR 0038: which dimension an aggregate speaks to depends on why it was written.
    assert body["dimension"] is None


@pytest.mark.parametrize(
    "thresholds",
    [{"warn_threshold": 1}, {"fail_threshold": 1}, {"critical_threshold": 1}],
)
def test_create_aggregate_with_a_one_sided_threshold_rejected(
    client: TestClient, db_session: Any, thresholds: dict[str, Any]
) -> None:
    sid = _suite_id(client, db_session)
    resp = client.post(f"/api/v1/suites/{sid}/checks", json=_aggregate_payload(**thresholds))
    assert resp.status_code == 422
    assert "two-sided" in resp.json()["error"]["message"]


@pytest.mark.parametrize(
    "config",
    [
        {"aggregate": "mean", "column": "amount"},
        {"aggregate": "mode", "column": "amount", "min_value": 0},
        {"aggregate": "mean", "column": "amount", "min_value": 9, "max_value": 1},
        {"aggregate": "mean", "column": "amount", "min_value": 1, "warn_min": 0},
    ],
)
def test_create_aggregate_with_malformed_config_rejected(
    client: TestClient, db_session: Any, config: dict[str, Any]
) -> None:
    sid = _suite_id(client, db_session)
    resp = client.post(f"/api/v1/suites/{sid}/checks", json=_aggregate_payload(config=config))
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "check_config_invalid"


@pytest.mark.parametrize(
    ("path", "kind", "config", "bound"),
    [
        ("checks", "aggregate", '"aggregate": "mean", "column": "amount", "min_value": ', 10**400),
        (
            "checks/dryrun",
            "aggregate",
            '"aggregate": "mean", "column": "amount", "min_value": ',
            10**400,
        ),
        ("checks", "volume", '"min_rows": ', "1e400"),
    ],
    ids=["aggregate", "aggregate dry-run", "volume"],
)
def test_a_monitor_bound_past_float_range_is_a_422(
    client: TestClient, db_session: Any, path: str, kind: str, config: str, bound: object
) -> None:
    sid = _suite_id(client, db_session, target=_SF_TARGET)
    name = '"name": "bound", ' if path == "checks" else ""
    # Raw JSON: 1e400, which the server reads as infinity, is not something the client encodes.
    resp = client.post(
        f"/api/v1/suites/{sid}/{path}",
        content=f'{{{name}"kind": "{kind}", "expectation_type": "monitor:{kind}", '
        f'"config": {{{config}{bound}}}}}',
        headers={"Content-Type": "application/json"},
    )
    assert resp.status_code == 422, resp.text
    assert "number" in resp.json()["error"]["message"]


@pytest.mark.parametrize("conn_type", ["mysql", "trino", "athena"])
def test_median_is_refused_where_the_engine_has_no_exact_median(
    client: TestClient, db_session: Any, conn_type: str
) -> None:
    sid = _suite_id(client, db_session, conn_type=conn_type)
    config = {"aggregate": "median", "column": "amount", "min_value": 0}
    resp = client.post(f"/api/v1/suites/{sid}/checks", json=_aggregate_payload(config=config))
    assert resp.status_code == 422
    assert "exact median" in resp.json()["error"]["message"]


@pytest.mark.parametrize("conn_type", ["postgres", "mssql", "redshift", "snowflake", "s3"])
def test_median_is_accepted_where_it_is_exact(
    client: TestClient, db_session: Any, conn_type: str
) -> None:
    sid = _suite_id(client, db_session, conn_type=conn_type)
    config = {"aggregate": "median", "column": "amount", "min_value": 0}
    resp = client.post(f"/api/v1/suites/{sid}/checks", json=_aggregate_payload(config=config))
    assert resp.status_code == 201, resp.text


def test_update_aggregate_into_a_threshold_is_rejected(client: TestClient, db_session: Any) -> None:
    sid = _suite_id(client, db_session)
    check_id = client.post(f"/api/v1/suites/{sid}/checks", json=_aggregate_payload()).json()["id"]
    resp = client.patch(f"/api/v1/suites/{sid}/checks/{check_id}", json={"fail_threshold": 5})
    assert resp.status_code == 422


def test_import_refuses_an_aggregate_with_a_threshold(client: TestClient, db_session: Any) -> None:
    """The import door runs the same monitor gate as create — including the warn threshold."""
    sid = _suite_id(client, db_session)
    doc = client.get(f"/api/v1/suites/{sid}/export").json()
    doc["name"] = "imported"
    doc["checks"] = [{**_aggregate_payload(), "warn_threshold": 1}]
    conn_id = db_session.get(Suite, uuid.UUID(sid)).connection_id
    resp = client.post(
        "/api/v1/suites/import", json={"document": doc, "connection_id": str(conn_id)}
    )
    assert resp.status_code == 422, resp.text


class _FakeMonitorRunner:
    supported_monitor_kinds = frozenset({"aggregate"})

    def __init__(self, scalar: Any) -> None:
        self._scalar = scalar
        self.monitors: list[Any] | None = None

    def run_checks(self, **_: Any) -> SuiteOutcome:
        raise AssertionError("an aggregate preview must not reach the GX path")

    def run_monitors(self, *, table: str, schema: str | None, monitors: list[Any]) -> list[Any]:
        from backend.app.datasources.monitors import run_monitor_specs

        self.monitors = monitors
        return run_monitor_specs(
            lambda _spec: self._scalar, monitors=monitors, now=datetime.now(UTC)
        )


@pytest.mark.parametrize(
    ("scalar", "status"),
    [(50, "pass"), (5, "fail"), (95, "fail"), (None, "error")],
)
def test_dryrun_aggregate_previews_the_two_sided_verdict(
    client: TestClient,
    db_session: Any,
    monkeypatch: pytest.MonkeyPatch,
    scalar: Any,
    status: str,
) -> None:
    sid = _suite_id(client, db_session, target=_SF_TARGET)
    runner = _FakeMonitorRunner(scalar)
    monkeypatch.setattr(dryrun_service, "build_check_runner", lambda **_: runner)
    payload = _aggregate_payload()
    body = {k: payload[k] for k in ("kind", "expectation_type", "config")}
    resp = client.post(f"/api/v1/suites/{sid}/checks/dryrun", json=body)
    assert resp.status_code == 200, resp.text
    result = resp.json()
    assert result["status"] == status
    assert runner.monitors is not None and runner.monitors[0].kind == "aggregate"
    if scalar is None:
        assert result["metric_value"] is None
        assert "is NULL" in result["observed_value"]["error"]
    else:
        assert result["metric_value"] == float(scalar)


def test_dryrun_aggregate_applies_the_author_gate(client: TestClient, db_session: Any) -> None:
    sid = _suite_id(client, db_session, target=_SF_TARGET)
    payload = _aggregate_payload(fail_threshold=1)
    body = {k: payload[k] for k in ("kind", "expectation_type", "config", "fail_threshold")}
    resp = client.post(f"/api/v1/suites/{sid}/checks/dryrun", json=body)
    assert resp.status_code == 422


# ── Clearing a threshold (#1930) ─────────────────────────────────────────────


def test_an_explicit_null_clears_a_threshold_and_omission_keeps_the_others(
    client: TestClient, db_session: Any
) -> None:
    sid = _suite_id(client, db_session)
    cid = client.post(
        f"/api/v1/suites/{sid}/checks",
        json=_payload(warn_threshold=1, fail_threshold=5, critical_threshold=20),
    ).json()["id"]

    resp = client.patch(f"/api/v1/suites/{sid}/checks/{cid}", json={"warn_threshold": None})

    assert resp.status_code == 200
    body = resp.json()
    assert body["warn_threshold"] is None
    assert (float(body["fail_threshold"]), float(body["critical_threshold"])) == (5.0, 20.0)
    stored = client.get(f"/api/v1/suites/{sid}/checks/{cid}").json()
    assert stored["warn_threshold"] is None


def test_a_patch_that_omits_the_thresholds_leaves_all_three(
    client: TestClient, db_session: Any
) -> None:
    sid = _suite_id(client, db_session)
    cid = client.post(
        f"/api/v1/suites/{sid}/checks",
        json=_payload(warn_threshold=1, fail_threshold=5, critical_threshold=20),
    ).json()["id"]

    body = client.patch(f"/api/v1/suites/{sid}/checks/{cid}", json={"name": "renamed"}).json()

    assert [float(body[f"{t}_threshold"]) for t in ("warn", "fail", "critical")] == [1.0, 5.0, 20.0]


def test_all_three_thresholds_can_be_cleared_at_once(client: TestClient, db_session: Any) -> None:
    sid = _suite_id(client, db_session)
    cid = client.post(
        f"/api/v1/suites/{sid}/checks", json=_payload(warn_threshold=1, fail_threshold=5)
    ).json()["id"]

    body = client.patch(
        f"/api/v1/suites/{sid}/checks/{cid}",
        json={"warn_threshold": None, "fail_threshold": None, "critical_threshold": None},
    ).json()

    assert (body["warn_threshold"], body["fail_threshold"], body["critical_threshold"]) == (
        None,
        None,
        None,
    )


def test_clearing_the_threshold_a_monitor_needs_is_refused_and_changes_nothing(
    client: TestClient, db_session: Any
) -> None:
    """A freshness monitor with no fail or critical threshold could never fail."""
    sid = _suite_id(client, db_session)
    cid = client.post(f"/api/v1/suites/{sid}/checks", json=_freshness_payload()).json()["id"]

    resp = client.patch(f"/api/v1/suites/{sid}/checks/{cid}", json={"fail_threshold": None})

    assert resp.status_code == 422
    unchanged = client.get(f"/api/v1/suites/{sid}/checks/{cid}")
    assert float(unchanged.json()["fail_threshold"]) == 48.0


def test_a_cleared_threshold_is_recorded_in_the_check_version(
    client: TestClient, db_session: Any
) -> None:
    sid = _suite_id(client, db_session)
    cid = client.post(
        f"/api/v1/suites/{sid}/checks", json=_payload(warn_threshold=1, fail_threshold=5)
    ).json()["id"]
    client.patch(f"/api/v1/suites/{sid}/checks/{cid}", json={"warn_threshold": None})

    versions = client.get(f"/api/v1/suites/{sid}/checks/{cid}/versions").json()

    assert versions[0]["warn_threshold"] is None
    assert float(versions[1]["warn_threshold"]) == 1.0


# ── bulk snooze / unsnooze / delete (#1669) ──────────────────────────────────


def _audit_actions(db_session: Any, check_ids: list[str]) -> list[tuple[str, str]]:
    wanted = {uuid.UUID(c) for c in check_ids}
    return sorted(
        (str(e.entity_id), e.action)
        for e in db_session.query(AuditEvent).filter(AuditEvent.entity_type == "check")
        if e.entity_id in wanted and e.action != "check.create"
    )


def test_bulk_snooze_then_unsnooze_changes_every_named_check(
    client: TestClient, db_session: Any
) -> None:
    sid = _suite_id(client, db_session)
    picked = [_make_check(client, sid, name=f"c{i}") for i in range(3)]
    untouched = _make_check(client, sid, name="left alone")

    snoozed = client.post(
        f"/api/v1/suites/{sid}/checks-bulk/snooze", json={"check_ids": picked, "hours": 4}
    )

    assert snoozed.status_code == 200, snoozed.text
    body = snoozed.json()
    assert body["affected"] == 3
    assert [c["id"] for c in body["checks"]] == picked  # request order
    untils = {c["alert_snoozed_until"] for c in body["checks"]}
    assert len(untils) == 1  # one moment for the whole batch
    (until,) = untils
    assert datetime.fromisoformat(until) > datetime.now(UTC)
    other = client.get(f"/api/v1/suites/{sid}/checks/{untouched}").json()
    assert other["alert_snoozed_until"] is None
    # The same per-check audit event a single snooze writes, and no version churn.
    assert _audit_actions(db_session, picked) == sorted((c, "check.snooze") for c in picked)
    versions = client.get(f"/api/v1/suites/{sid}/checks/{picked[0]}/versions").json()
    assert len(versions) == 1

    cleared = client.post(f"/api/v1/suites/{sid}/checks-bulk/unsnooze", json={"check_ids": picked})

    assert cleared.status_code == 200
    assert {c["alert_snoozed_until"] for c in cleared.json()["checks"]} == {None}
    assert sorted(a for _c, a in _audit_actions(db_session, picked)) == (
        ["check.snooze"] * 3 + ["check.unsnooze"] * 3
    )


def test_bulk_delete_removes_the_named_checks_with_an_audit_event_each(
    client: TestClient, db_session: Any
) -> None:
    sid = _suite_id(client, db_session)
    doomed = [_make_check(client, sid, name=f"d{i}") for i in range(2)]
    kept = _make_check(client, sid, name="kept")

    resp = client.post(f"/api/v1/suites/{sid}/checks-bulk/delete", json={"check_ids": doomed})

    assert resp.status_code == 200, resp.text
    assert resp.json() == {"affected": 2, "checks": []}
    remaining = client.get(f"/api/v1/suites/{sid}/checks").json()
    assert [c["id"] for c in remaining] == [kept]
    deletes = [
        e
        for e in db_session.query(AuditEvent).filter(AuditEvent.action == "check.delete")
        if (e.before or {}).get("name") in {"d0", "d1"}
    ]
    assert len(deletes) == 2


@pytest.mark.parametrize("action", ["snooze", "unsnooze", "delete"])
def test_bulk_refuses_the_whole_request_when_one_id_is_not_in_the_suite(
    client: TestClient, db_session: Any, action: str
) -> None:
    """A check of ANOTHER suite the caller owns is as foreign as an unknown id: the
    route's permission check was for this suite only."""
    sid = _suite_id(client, db_session)
    mine = _make_check(client, sid, name="mine")
    other_suite = _suite_id(client, db_session)
    foreign = _make_check(client, other_suite, name="foreign")
    body: dict[str, Any] = {"check_ids": [mine, foreign]}
    if action == "snooze":
        body["hours"] = 1

    resp = client.post(f"/api/v1/suites/{sid}/checks-bulk/{action}", json=body)

    assert resp.status_code == 404
    assert resp.json()["error"]["detail"]["missing_check_ids"] == [foreign]
    # Nothing was changed — not even the check that WAS in the suite.
    after = client.get(f"/api/v1/suites/{sid}/checks/{mine}")
    assert after.status_code == 200
    assert after.json()["alert_snoozed_until"] is None
    still_there = client.get(f"/api/v1/suites/{other_suite}/checks/{foreign}")
    assert still_there.status_code == 200
    assert _audit_actions(db_session, [mine, foreign]) == []


def test_bulk_counts_a_repeated_id_once(client: TestClient, db_session: Any) -> None:
    sid = _suite_id(client, db_session)
    cid = _make_check(client, sid)

    resp = client.post(
        f"/api/v1/suites/{sid}/checks-bulk/snooze", json={"check_ids": [cid, cid], "hours": 1}
    )

    assert resp.json()["affected"] == 1
    assert _audit_actions(db_session, [cid]) == [(cid, "check.snooze")]


@pytest.mark.parametrize(
    "body",
    [
        {"check_ids": [], "hours": 1},
        {"check_ids": [str(uuid.uuid4())], "hours": 0},
        {"check_ids": [str(uuid.uuid4())], "hours": 721},
        {"check_ids": [str(uuid.uuid4())]},
        {"check_ids": [str(uuid.uuid4()) for _ in range(501)], "hours": 1},
        {"check_ids": ["not-a-uuid"], "hours": 1},
    ],
)
def test_bulk_snooze_rejects_a_bad_request_shape(
    client: TestClient, db_session: Any, body: dict[str, Any]
) -> None:
    sid = _suite_id(client, db_session)
    resp = client.post(f"/api/v1/suites/{sid}/checks-bulk/snooze", json=body)
    assert resp.status_code == 422


@pytest.mark.parametrize("action", ["snooze", "unsnooze", "delete"])
def test_bulk_requires_edit_permission(client: TestClient, db_session: Any, action: str) -> None:
    owner, b, _e, sid = _owner_b_e_suite(db_session)
    _as(owner)
    cid = _make_check(client, sid)
    _grant(client, owner, sid, b, "view")
    _as(b)
    body: dict[str, Any] = {"check_ids": [cid]}
    if action == "snooze":
        body["hours"] = 1

    resp = client.post(f"/api/v1/suites/{sid}/checks-bulk/{action}", json=body)

    assert resp.status_code == 403
    _as(owner)
    unchanged = client.get(f"/api/v1/suites/{sid}/checks/{cid}")
    assert unchanged.status_code == 200
    assert unchanged.json()["alert_snoozed_until"] is None


# ── bulk thresholds (#2370) ──────────────────────────────────────────────────


def _thresholds(client: TestClient, sid: str, cid: str) -> tuple[Any, Any, Any]:
    body = client.get(f"/api/v1/suites/{sid}/checks/{cid}").json()
    return body["warn_threshold"], body["fail_threshold"], body["critical_threshold"]


def test_bulk_thresholds_sets_the_named_tiers_and_keeps_or_clears_the_rest(
    client: TestClient, db_session: Any
) -> None:
    sid = _suite_id(client, db_session)
    plain = _make_check(client, sid, name="plain")
    banded = _make_check(client, sid, name="banded", warn_threshold=1, critical_threshold=50)
    untouched = _make_check(client, sid, name="untouched", fail_threshold=3)

    # fail is set, critical is cleared, warn is left out → each check keeps its own warn.
    resp = client.post(
        f"/api/v1/suites/{sid}/checks-bulk/thresholds",
        json={"check_ids": [plain, banded], "fail_threshold": 10, "critical_threshold": None},
    )

    assert resp.status_code == 200, resp.text
    assert resp.json()["affected"] == 2
    assert _thresholds(client, sid, plain) == (None, 10, None)
    assert _thresholds(client, sid, banded) == (1, 10, None)
    assert _thresholds(client, sid, untouched) == (None, 3, None)
    # One new version and one audit event per changed check, like a single edit.
    for cid in (plain, banded):
        versions = client.get(f"/api/v1/suites/{sid}/checks/{cid}/versions").json()
        assert len(versions) == 2
    assert _audit_actions(db_session, [plain, banded, untouched]) == sorted(
        (c, "check.update") for c in (plain, banded)
    )


def test_bulk_thresholds_refuses_everything_when_one_check_cannot_take_them(
    client: TestClient, db_session: Any
) -> None:
    """One check already has a warn above the new fail; one type takes no thresholds at
    all. Both are named, and the check that WOULD have been fine is left alone."""
    sid = _suite_id(client, db_session)
    fine = _make_check(client, sid, name="fine")
    high_warn = _make_check(client, sid, name="high warn", warn_threshold=20)
    unbanded = _make_check(client, sid, name="unbanded", **_UNBANDED)

    resp = client.post(
        f"/api/v1/suites/{sid}/checks-bulk/thresholds",
        json={"check_ids": [fine, high_warn, unbanded], "fail_threshold": 5},
    )

    assert resp.status_code == 422
    detail = resp.json()["error"]["detail"]
    assert detail["problem_count"] == 2
    assert {p["name"] for p in detail["problems"]} == {"high warn", "unbanded"}
    assert _thresholds(client, sid, fine) == (None, None, None)
    assert _thresholds(client, sid, high_warn) == (20, None, None)
    assert _audit_actions(db_session, [fine, high_warn, unbanded]) == []
    versions = client.get(f"/api/v1/suites/{sid}/checks/{fine}/versions").json()
    assert len(versions) == 1


def test_bulk_thresholds_refuses_a_selection_that_mixes_check_kinds(
    client: TestClient, db_session: Any
) -> None:
    sid = _suite_id(client, db_session)
    percent = _make_check(client, sid, name="percent unexpected")
    hours = _make_check(
        client,
        sid,
        name="hours stale",
        kind="freshness",
        expectation_type="monitor:freshness",
        config={"column": "updated_at"},
        fail_threshold=48,
    )

    resp = client.post(
        f"/api/v1/suites/{sid}/checks-bulk/thresholds",
        json={"check_ids": [percent, hours], "fail_threshold": 5},
    )

    assert resp.status_code == 422
    assert resp.json()["error"]["detail"]["kinds"] == ["expectation", "freshness"]
    assert _thresholds(client, sid, hours) == (None, 48, None)
    assert _thresholds(client, sid, percent) == (None, None, None)


def test_bulk_thresholds_writes_no_version_for_a_check_already_at_the_values(
    client: TestClient, db_session: Any
) -> None:
    sid = _suite_id(client, db_session)
    already = _make_check(client, sid, name="already", fail_threshold=5)
    changes = _make_check(client, sid, name="changes")

    resp = client.post(
        f"/api/v1/suites/{sid}/checks-bulk/thresholds",
        json={"check_ids": [already, changes], "fail_threshold": 5},
    )

    assert resp.status_code == 200
    assert _audit_actions(db_session, [already, changes]) == [(changes, "check.update")]
    versions = client.get(f"/api/v1/suites/{sid}/checks/{already}/versions").json()
    assert len(versions) == 1


@pytest.mark.parametrize(
    "body",
    [
        {},  # no threshold named at all
        {"fail_threshold": -1},
        {"warn_threshold": 9, "fail_threshold": 2},
        {"surprise": 1, "fail_threshold": 2},
    ],
)
def test_bulk_thresholds_rejects_a_bad_request(
    client: TestClient, db_session: Any, body: dict[str, Any]
) -> None:
    sid = _suite_id(client, db_session)
    cid = _make_check(client, sid)
    resp = client.post(
        f"/api/v1/suites/{sid}/checks-bulk/thresholds", json={"check_ids": [cid], **body}
    )
    assert resp.status_code == 422
    assert _thresholds(client, sid, cid) == (None, None, None)


def test_bulk_thresholds_requires_edit_permission(client: TestClient, db_session: Any) -> None:
    owner, b, _e, sid = _owner_b_e_suite(db_session)
    _as(owner)
    cid = _make_check(client, sid)
    _grant(client, owner, sid, b, "view")
    _as(b)

    resp = client.post(
        f"/api/v1/suites/{sid}/checks-bulk/thresholds",
        json={"check_ids": [cid], "fail_threshold": 5},
    )

    assert resp.status_code == 403


# ── enable / disable (#2369) ─────────────────────────────────────────────────


def _enabled(client: TestClient, sid: str, cid: str) -> bool:
    return bool(client.get(f"/api/v1/suites/{sid}/checks/{cid}").json()["enabled"])


def test_a_new_check_is_enabled_and_can_be_created_switched_off(
    client: TestClient, db_session: Any
) -> None:
    sid = _suite_id(client, db_session)
    on = client.post(f"/api/v1/suites/{sid}/checks", json=_payload(name="on"))
    off = client.post(f"/api/v1/suites/{sid}/checks", json=_payload(name="off", enabled=False))

    assert (on.json()["enabled"], off.json()["enabled"]) == (True, False)
    v1 = client.get(f"/api/v1/suites/{sid}/checks/{off.json()['id']}/versions").json()
    assert [v["enabled"] for v in v1] == [False]


def test_disabling_a_check_is_a_versioned_audited_update_and_keeps_everything_else(
    client: TestClient, db_session: Any
) -> None:
    sid = _suite_id(client, db_session)
    cid = _make_check(client, sid, warn_threshold=1)
    before = client.get(f"/api/v1/suites/{sid}/checks/{cid}").json()

    resp = client.patch(f"/api/v1/suites/{sid}/checks/{cid}", json={"enabled": False})

    assert resp.status_code == 200, resp.text
    assert resp.json() == {**before, "enabled": False}
    versions = client.get(f"/api/v1/suites/{sid}/checks/{cid}/versions").json()
    assert [(v["version_no"], v["enabled"]) for v in versions] == [(2, False), (1, True)]
    (event,) = [
        e
        for e in db_session.query(AuditEvent).filter(AuditEvent.entity_type == "check")
        if e.entity_id == uuid.UUID(cid) and e.action == "check.update"
    ]
    assert (event.before["enabled"], event.after["enabled"]) == (True, False)


def test_setting_enabled_to_what_it_already_is_writes_nothing(
    client: TestClient, db_session: Any
) -> None:
    sid = _suite_id(client, db_session)
    cid = _make_check(client, sid)

    resp = client.patch(f"/api/v1/suites/{sid}/checks/{cid}", json={"enabled": True})

    assert resp.status_code == 200
    versions = client.get(f"/api/v1/suites/{sid}/checks/{cid}/versions").json()
    assert len(versions) == 1
    assert _audit_actions(db_session, [cid]) == []


def test_an_edit_that_omits_enabled_leaves_a_disabled_check_disabled(
    client: TestClient, db_session: Any
) -> None:
    sid = _suite_id(client, db_session)
    cid = _make_check(client, sid)
    client.patch(f"/api/v1/suites/{sid}/checks/{cid}", json={"enabled": False})

    client.patch(f"/api/v1/suites/{sid}/checks/{cid}", json={"name": "renamed"})

    assert _enabled(client, sid, cid) is False


def test_restoring_a_version_never_switches_the_check_on_or_off(
    client: TestClient, db_session: Any
) -> None:
    """v1 was recorded enabled. Restoring it brings back the config, not the switch."""
    sid = _suite_id(client, db_session)
    cid = _make_check(client, sid)
    client.patch(f"/api/v1/suites/{sid}/checks/{cid}", json={"config": {"column": "amount"}})
    client.patch(f"/api/v1/suites/{sid}/checks/{cid}", json={"enabled": False})

    restored = client.post(f"/api/v1/suites/{sid}/checks/{cid}/versions/1/restore")

    assert restored.status_code == 200, restored.text
    assert restored.json()["config"] == {"column": "order_id"}
    assert restored.json()["enabled"] is False
    versions = client.get(f"/api/v1/suites/{sid}/checks/{cid}/versions").json()
    assert versions[0]["enabled"] is False  # the restore's own snapshot says what it is NOW


def test_bulk_enabled_changes_only_the_checks_not_already_in_that_state(
    client: TestClient, db_session: Any
) -> None:
    sid = _suite_id(client, db_session)
    picked = [_make_check(client, sid, name=f"c{i}") for i in range(3)]
    untouched = _make_check(client, sid, name="left alone")
    client.patch(f"/api/v1/suites/{sid}/checks/{picked[0]}", json={"enabled": False})

    off = client.post(
        f"/api/v1/suites/{sid}/checks-bulk/enabled", json={"check_ids": picked, "enabled": False}
    )

    assert off.status_code == 200, off.text
    body = off.json()
    assert body["affected"] == 2  # picked[0] was already off
    assert [(c["id"], c["enabled"]) for c in body["checks"]] == [(c, False) for c in picked]
    assert _enabled(client, sid, untouched) is True
    # One update each: the single PATCH on picked[0], one from the bulk call on the others.
    assert _audit_actions(db_session, picked) == sorted((c, "check.update") for c in picked)
    version_counts = [
        len(client.get(f"/api/v1/suites/{sid}/checks/{c}/versions").json()) for c in picked
    ]
    assert version_counts == [2, 2, 2]

    on = client.post(
        f"/api/v1/suites/{sid}/checks-bulk/enabled", json={"check_ids": picked, "enabled": True}
    )

    assert on.json()["affected"] == 3
    assert {c["enabled"] for c in on.json()["checks"]} == {True}


def test_bulk_enabled_refuses_everything_when_one_id_is_foreign(
    client: TestClient, db_session: Any
) -> None:
    sid = _suite_id(client, db_session)
    mine = _make_check(client, sid, name="mine")
    foreign = _make_check(client, _suite_id(client, db_session), name="foreign")

    resp = client.post(
        f"/api/v1/suites/{sid}/checks-bulk/enabled",
        json={"check_ids": [mine, foreign], "enabled": False},
    )

    assert resp.status_code == 404
    assert _enabled(client, sid, mine) is True
    assert _audit_actions(db_session, [mine, foreign]) == []


@pytest.mark.parametrize(
    "body",
    [
        {"check_ids": []},
        {"check_ids": [str(uuid.uuid4())]},  # no `enabled`: never guess a direction
        {"check_ids": [str(uuid.uuid4())], "enabled": "maybe"},
        {"check_ids": [str(uuid.uuid4()) for _ in range(501)], "enabled": False},
    ],
)
def test_bulk_enabled_rejects_a_bad_request_shape(
    client: TestClient, db_session: Any, body: dict[str, Any]
) -> None:
    sid = _suite_id(client, db_session)
    resp = client.post(f"/api/v1/suites/{sid}/checks-bulk/enabled", json=body)
    assert resp.status_code == 422


def test_switching_a_check_off_needs_edit_permission(client: TestClient, db_session: Any) -> None:
    owner, b, _e, sid = _owner_b_e_suite(db_session)
    _as(owner)
    cid = _make_check(client, sid)
    _grant(client, owner, sid, b, "view")
    _as(b)

    single = client.patch(f"/api/v1/suites/{sid}/checks/{cid}", json={"enabled": False})
    bulk = client.post(
        f"/api/v1/suites/{sid}/checks-bulk/enabled", json={"check_ids": [cid], "enabled": False}
    )

    assert (single.status_code, bulk.status_code) == (403, 403)
    _as(owner)
    assert _enabled(client, sid, cid) is True


def test_a_check_whose_stored_definition_no_longer_validates_can_still_be_switched_off(
    client: TestClient, db_session: Any
) -> None:
    """The check most worth switching off is the one erroring every run. A rename of it
    is refused for its thresholds; the switch touches no definition and is not."""
    sid = _suite_id(client, db_session)
    cid = _make_check(client, sid, warn_threshold=1, fail_threshold=5)
    # A row from before threshold ordering was enforced.
    db_session.execute(
        update(Check).where(Check.id == uuid.UUID(cid)).values(warn_threshold=9, fail_threshold=5)
    )
    db_session.commit()
    rename = client.patch(f"/api/v1/suites/{sid}/checks/{cid}", json={"name": "renamed"})
    assert rename.status_code == 422, "precondition: the stored definition is refused"

    off = client.patch(f"/api/v1/suites/{sid}/checks/{cid}", json={"enabled": False})

    assert off.status_code == 200, off.text
    assert off.json()["enabled"] is False
    versions = client.get(f"/api/v1/suites/{sid}/checks/{cid}/versions").json()
    assert [(v["version_no"], v["enabled"]) for v in versions] == [(2, False), (1, True)]
