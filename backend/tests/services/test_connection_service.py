"""Connection service tests against a real Postgres (db_session)."""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest
from sqlalchemy import func, select

from backend.app.core.secret_names import connection_secret_ref
from backend.app.core.secrets import SecretWriteError
from backend.app.datasources import registry
from backend.app.db.models import Asset, AuditEvent, Connection, ConnectionVersion, Run, Suite, User
from backend.app.services import connection_service as svc
from backend.app.services import suite_service
from backend.app.services.connection_service import (
    ConnectionConfigInvalidError,
    ConnectionConflictError,
    ConnectionNotFoundError,
    ConnectionSecretWriteError,
    ConnectionTestFailedError,
)
from backend.app.services.failure_classifier import MISSING_CREDENTIAL_MESSAGE
from backend.tests.support.certs import self_signed_ca_pem
from backend.tests.support.fake_secret_store import FakeSecretStore

pytestmark = pytest.mark.usefixtures("reachable_stores")

_SF_CONFIG = {
    "account": "ab12345.eu-west-1",
    "user": "svc_dataq",
    "database": "ANALYTICS",
    "schema": "FINANCE",
    "warehouse": "WH_DQ",
    "role": "DQ_ROLE",
}

_ADF_CONFIG = {
    "subscription_id": "00000000-0000-0000-0000-000000000001",
    "resource_group": "rg-data",
    "factory_name": "example-adf-preprod",
    "tenant_id": "00000000-0000-0000-0000-0000000000aa",
    "client_id": "00000000-0000-0000-0000-0000000000bb",
}

_AIRFLOW_CONFIG = {"base_url": "https://airflow.example.com", "auth_type": "token"}

_ADLS_CONFIG = {"account_url": "https://acct.blob.core.windows.net", "container": "data"}

_S3_CONFIG = {"bucket": "dataq-lake", "region": "eu-west-1", "access_key_id": "AKIAEXAMPLE"}

_UC_CONFIG = {
    "workspace_url": "https://adb-1234.5.azuredatabricks.net",
    "warehouse_id": "abc123def456",
}


class _PassAdapter:
    def validate_config(self, raw: dict[str, Any]) -> Any:
        # `_validated_config` only checks that this doesn't raise — the return value is unused.
        return None

    def test(
        self, raw: dict[str, Any], secret: str, *, capability_probe: Any = None, **_: Any
    ) -> None:
        if capability_probe is not None:
            capability_probe(None)  # no real connection object to hand back


class _FailAdapter(_PassAdapter):
    def test(self, raw: dict[str, Any], secret: str, **_: Any) -> None:
        raise RuntimeError("warehouse unreachable")


class _OptionalSecretAdapter(_PassAdapter):
    """A `secret_optional=True` stand-in (the Iceberg/dbt shape, #351) — proves
    `test_connection`/`test_draft_connection` hand a credential-less adapter a
    real `None`, never a placeholder, and never 502 for the missing secret.
    """

    secret_optional = True

    def __init__(self) -> None:
        self.received_secret: str | object | None = "UNSET"

    def test(self, raw: dict[str, Any], secret: str | None, **_: Any) -> None:
        self.received_secret = secret


def _author_of(row: Any) -> uuid.UUID:
    """`created_by` is `UUID | None` since #1319 (SET NULL on user delete), but a
    row this test just seeded always has one — narrow rather than cast, so a real
    None fails loudly here instead of inside the service.
    """
    author = row.created_by
    assert author is not None
    return cast(uuid.UUID, author)


def _user(db_session: Any) -> User:
    user = User(aad_object_id=uuid.uuid4().hex, email=f"dev-{uuid.uuid4().hex[:8]}@example.com")
    db_session.add(user)
    db_session.flush()
    return user


def _create(db_session: Any, store: FakeSecretStore, **overrides: Any) -> Connection:
    user = overrides.pop("user", None) or _user(db_session)
    kwargs: dict[str, Any] = {
        "name": "finance-dev",
        "conn_type": "snowflake",
        "env": "dev",
        "config": dict(_SF_CONFIG),
        "secret": "p@ss",
        "created_by": user.id,
        "secret_store": store,
    }
    kwargs.update(overrides)
    return svc.create_connection(db_session, **kwargs)


# ───────────────────────── create ──────────────────────────────────


def test_create_persists_row_and_writes_secret(db_session: Any) -> None:
    store = FakeSecretStore()
    conn = _create(db_session, store)

    assert conn.id is not None
    assert conn.type == "snowflake"
    assert conn.config["account"] == "ab12345.eu-west-1"
    # The ref is READABLE (ADR 0039 / #1060) — an operator has to find this entry in the vault by
    # eye to rotate it.
    assert conn.secret_ref == connection_secret_ref(
        connection_id=conn.id, env=conn.env, name=conn.name, conn_type=conn.type
    )
    assert "finance" in conn.secret_ref  # the human-meaningful part actually survives
    assert store.data[conn.secret_ref] == "p@ss"


def test_create_without_secret_leaves_secret_ref_null(db_session: Any) -> None:
    store = FakeSecretStore()
    conn = _create(db_session, store, secret=None, skip_test=True)
    assert conn.secret_ref is None
    assert store.data == {}


def test_create_unknown_type_raises_config_invalid(db_session: Any) -> None:
    with pytest.raises(ConnectionConfigInvalidError):
        _create(db_session, FakeSecretStore(), conn_type="oracle")


def test_create_invalid_config_raises_config_invalid(db_session: Any) -> None:
    bad = {k: v for k, v in _SF_CONFIG.items() if k != "account"}
    with pytest.raises(ConnectionConfigInvalidError):
        _create(db_session, FakeSecretStore(), config=bad)


def test_create_invalid_env_raises_config_invalid(db_session: Any) -> None:
    with pytest.raises(ConnectionConfigInvalidError, match="invalid env"):
        _create(db_session, FakeSecretStore(), env="staging")


def test_create_duplicate_name_env_raises_conflict(db_session: Any) -> None:
    store = FakeSecretStore()
    user = _user(db_session)
    _create(db_session, store, user=user, name="dup", env="dev")
    with pytest.raises(ConnectionConflictError):
        _create(db_session, store, user=user, name="dup", env="dev")


def test_create_same_name_different_env_is_allowed(db_session: Any) -> None:
    store = FakeSecretStore()
    user = _user(db_session)
    _create(db_session, store, user=user, name="shared", env="dev")
    other = _create(db_session, store, user=user, name="shared", env="qa")
    assert other.env == "qa"


# ───────────────────────── read / list ─────────────────────────────


def test_get_returns_connection(db_session: Any) -> None:
    conn = _create(db_session, FakeSecretStore())
    assert svc.get_connection(db_session, conn.id).id == conn.id


def test_get_unknown_raises_not_found(db_session: Any) -> None:
    with pytest.raises(ConnectionNotFoundError):
        svc.get_connection(db_session, uuid.uuid4())


def test_list_filters_by_type_and_env(db_session: Any) -> None:
    store = FakeSecretStore()
    user = _user(db_session)
    _create(db_session, store, user=user, name="sf-dev", env="dev")
    _create(db_session, store, user=user, name="sf-qa", env="qa")

    assert {c.name for c in svc.list_connections(db_session, conn_type="snowflake")} == {
        "sf-dev",
        "sf-qa",
    }
    assert [c.name for c in svc.list_connections(db_session, env="qa")] == ["sf-qa"]


# ───────────────────────── update ──────────────────────────────────


def test_update_changes_name_and_config(db_session: Any) -> None:
    conn = _create(db_session, FakeSecretStore())
    updated = svc.update_connection(
        db_session,
        conn.id,
        name="renamed",
        config={**_SF_CONFIG, "warehouse": "WH_BIG"},
        secret_store=FakeSecretStore(),
        skip_test=True,
    )
    assert updated.name == "renamed"
    assert updated.config["warehouse"] == "WH_BIG"


def test_turning_inventory_sync_off_clears_its_outcome_state(db_session: Any) -> None:
    """#1104: the three `inventory_sync_*` columns describe the last sync ATTEMPT, so when the
    toggle goes off they must go blank — a failing state must never outlive its cause.
    """
    from datetime import UTC, datetime

    conn = _create(db_session, FakeSecretStore(), config={**_SF_CONFIG, "inventory_sync": True})
    conn.inventory_sync_last_attempted_at = datetime.now(UTC)
    conn.inventory_sync_last_error = "Inventory sync was rejected."
    conn.inventory_sync_failing_since = datetime.now(UTC)
    db_session.flush()

    # Asset-first default (2026-09): a missing key opts IN, so turning the sync OFF
    # requires an explicit `false`, not just omitting the key.
    updated = svc.update_connection(
        db_session,
        conn.id,
        config={**_SF_CONFIG, "inventory_sync": False},
        secret_store=FakeSecretStore(),
    )

    assert updated.config.get("inventory_sync") is False
    assert updated.inventory_sync_last_attempted_at is None
    assert updated.inventory_sync_last_error is None
    assert updated.inventory_sync_failing_since is None


def test_an_unrelated_config_edit_keeps_the_inventory_sync_state(db_session: Any) -> None:
    """The clear is bound to the toggle going OFF, not to "config changed" — wiping
    the state on any edit would hide a live, still-failing sync.
    """
    from datetime import UTC, datetime

    conn = _create(db_session, FakeSecretStore(), config={**_SF_CONFIG, "inventory_sync": True})
    conn.inventory_sync_failing_since = datetime.now(UTC)
    conn.inventory_sync_last_error = "Inventory sync was rejected."
    db_session.flush()

    updated = svc.update_connection(
        db_session,
        conn.id,
        config={**_SF_CONFIG, "inventory_sync": True, "warehouse": "WH_OTHER"},
        secret_store=FakeSecretStore(),
        skip_test=True,
    )

    assert updated.inventory_sync_failing_since is not None
    assert updated.inventory_sync_last_error is not None


def test_update_config_reresolves_bound_suite_assets(db_session: Any) -> None:
    """A config change that moves the OpenLineage identity re-points every targeted
    suite on the connection at the new asset (ADR 0034) — never a stale asset_id.
    """
    conn = _create(db_session, FakeSecretStore())  # _SF_CONFIG: database=ANALYTICS
    suite = suite_service.create_suite(
        db_session,
        name="orders-suite",
        description=None,
        connection_id=conn.id,
        created_by=_user(db_session).id,
        target={"table": "orders", "schema": "sales"},
    )
    assert suite.asset_id is not None
    assert db_session.get(Asset, suite.asset_id).name == "ANALYTICS.SALES.ORDERS"

    svc.update_connection(
        db_session,
        conn.id,
        config={**_SF_CONFIG, "database": "WAREHOUSE"},
        secret_store=FakeSecretStore(),
        skip_test=True,
    )

    db_session.expire_all()
    refreshed = db_session.get(Suite, suite.id)
    assert refreshed.asset_id is not None
    assert db_session.get(Asset, refreshed.asset_id).name == "WAREHOUSE.SALES.ORDERS"


def test_update_rotates_secret(db_session: Any) -> None:
    store = FakeSecretStore()
    conn = _create(db_session, store)
    svc.update_connection(db_session, conn.id, secret="rotated", secret_store=store)
    assert conn.secret_ref is not None
    assert store.data[conn.secret_ref] == "rotated"


def test_update_invalid_config_raises(db_session: Any) -> None:
    conn = _create(db_session, FakeSecretStore())
    with pytest.raises(ConnectionConfigInvalidError):
        svc.update_connection(
            db_session, conn.id, config={"account": "only"}, secret_store=FakeSecretStore()
        )


def test_update_name_collision_raises_conflict(db_session: Any) -> None:
    store = FakeSecretStore()
    user = _user(db_session)
    _create(db_session, store, user=user, name="taken", env="dev")
    other = _create(db_session, store, user=user, name="free", env="dev")
    with pytest.raises(ConnectionConflictError):
        svc.update_connection(db_session, other.id, name="taken", secret_store=store)


# ───────────────────────── delete ──────────────────────────────────


def test_delete_removes_row_and_secret(db_session: Any) -> None:
    store = FakeSecretStore()
    conn = _create(db_session, store)
    ref = conn.secret_ref
    assert ref in store.data  # credential was written through on create
    svc.delete_connection(db_session, conn.id, secret_store=store, actor_id=_author_of(conn))
    with pytest.raises(ConnectionNotFoundError):
        svc.get_connection(db_session, conn.id)
    assert ref not in store.data  # #372: orphaned credential removed on delete


def test_delete_unknown_raises_not_found(db_session: Any) -> None:
    with pytest.raises(ConnectionNotFoundError):
        svc.delete_connection(
            db_session, uuid.uuid4(), secret_store=FakeSecretStore(), actor_id=uuid.uuid4()
        )


def test_delete_with_dependent_suites_raises_409_not_500(db_session: Any) -> None:
    """#753: a connection still referenced by suites must 409 with the dependents
    named (bounded sample + true total), never surface the raw FK violation.
    """
    from backend.app.services import suite_service

    store = FakeSecretStore()
    conn = _create(db_session, store)
    owner = _user(db_session)
    suite = suite_service.create_suite(
        db_session,
        name="depends-on-conn",
        description=None,
        connection_id=conn.id,
        created_by=owner.id,
        target=None,
    )
    db_session.commit()

    with pytest.raises(svc.ConnectionInUseError) as exc:
        svc.delete_connection(db_session, conn.id, secret_store=store, actor_id=owner.id)
    detail = exc.value.detail
    assert detail["total"] == 1
    assert detail["truncated"] is False
    assert detail["suites"] == [{"name": "depends-on-conn", "id": str(suite.id)}]
    # The connection survives, credential untouched.
    assert svc.get_connection(db_session, conn.id).id == conn.id
    assert conn.secret_ref in store.data

    # Removing the dependent unblocks the delete.
    suite_service.delete_suite(db_session, suite.id)
    svc.delete_connection(db_session, conn.id, secret_store=store, actor_id=owner.id)
    with pytest.raises(ConnectionNotFoundError):
        svc.get_connection(db_session, conn.id)


def test_delete_409_hides_suite_names_outside_the_actors_grants(db_session: Any) -> None:
    """#927 review: suite NAMES are grant-scoped (ADR 0027) — a caller with no
    grant on a dependent suite gets the count, never the name (the suite endpoint
    404-no-leaks it; this 409 must not defeat that one request over).
    """
    store = FakeSecretStore()
    conn = _create(db_session, store)
    stranger_owner = _user(db_session)
    suite_service.create_suite(
        db_session,
        name="strangers-secret-suite",
        description=None,
        connection_id=conn.id,
        created_by=stranger_owner.id,
        target=None,
    )
    db_session.commit()

    outsider = _user(db_session)
    with pytest.raises(svc.ConnectionInUseError) as exc:
        svc.delete_connection(db_session, conn.id, secret_store=store, actor_id=outsider.id)
    detail = exc.value.detail
    assert detail["total"] == 1
    assert detail["restricted"] == 1
    assert detail["suites"] == []  # counted, never named
    assert "strangers-secret-suite" not in str(detail)

    # A workspace-admin actor sees the full sample.
    with pytest.raises(svc.ConnectionInUseError) as exc:
        svc.delete_connection(
            db_session, conn.id, secret_store=store, actor_id=outsider.id, actor_is_admin=True
        )
    detail = exc.value.detail
    assert detail["restricted"] == 0
    assert detail["suites"][0]["name"] == "strangers-secret-suite"


def test_delete_orchestration_connection_cascades_pipeline_runs(db_session: Any) -> None:
    """#927 review: pipeline_runs are observations polled THROUGH the connection —
    they cascade with it (migration a3b4c5d6e7f8) instead of 500ing the delete.
    """
    from backend.app.db.models import PipelineRun

    store = FakeSecretStore()
    conn = _create(
        db_session, store, name="af-dev", conn_type="airflow", config=dict(_AIRFLOW_CONFIG)
    )
    db_session.add(
        PipelineRun(
            provider="airflow",
            connection_id=conn.id,
            provider_run_id="run-1",
            pipeline_or_dag_id="dag_a",
            env="dev",
            status="succeeded",
        )
    )
    db_session.commit()

    svc.delete_connection(db_session, conn.id, secret_store=store, actor_id=_author_of(conn))
    assert (
        db_session.scalar(
            select(func.count()).select_from(PipelineRun).where(PipelineRun.provider == "airflow")
        )
        == 0
    )


# ───────────────────────── test connectivity ───────────────────────


def test_test_connection_passes(db_session: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    store = FakeSecretStore()
    conn = _create(db_session, store)
    monkeypatch.setattr(svc, "get_connection_adapter", lambda t: _PassAdapter())
    svc.test_connection(db_session, conn.id, secret_store=store)  # no raise


def test_test_connection_adapter_failure_raises(
    db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = FakeSecretStore()
    conn = _create(db_session, store)
    monkeypatch.setattr(svc, "get_connection_adapter", lambda t: _FailAdapter())
    with pytest.raises(ConnectionTestFailedError) as excinfo:
        svc.test_connection(db_session, conn.id, secret_store=store)
    # client message must NOT echo the adapter exception (DSN/secret leak guard);
    # the original is preserved only as __cause__ for server-side tracebacks.
    assert "warehouse unreachable" not in str(excinfo.value)
    assert isinstance(excinfo.value.__cause__, RuntimeError)


def test_test_connection_without_secret_raises(db_session: Any) -> None:
    conn = _create(db_session, FakeSecretStore(), secret=None, skip_test=True)
    with pytest.raises(ConnectionTestFailedError, match="no stored credential"):
        svc.test_connection(db_session, conn.id, secret_store=FakeSecretStore())


def test_test_connection_missing_secret_in_store_raises(
    db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = _create(db_session, FakeSecretStore())  # secret written to a different store
    monkeypatch.setattr(svc, "get_connection_adapter", lambda t: _PassAdapter())
    with pytest.raises(ConnectionTestFailedError) as excinfo:
        svc.test_connection(db_session, conn.id, secret_store=FakeSecretStore())
    assert str(excinfo.value) == f"connection test failed: {MISSING_CREDENTIAL_MESSAGE}"


# ──────── secret_optional — Iceberg/dbt credential-less configs (#351) ─────


def test_test_connection_secret_optional_no_secret_ref_succeeds(
    db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Saved-path parity: a connection saved with NO credential (a legitimate
    credential-less catalog/artifacts path) must still test green when its
    adapter is `secret_optional`, not 502 'no stored credential to test with'.
    """
    store = FakeSecretStore()
    conn = _create(db_session, store, secret=None, skip_test=True)
    assert conn.secret_ref is None
    adapter = _OptionalSecretAdapter()
    monkeypatch.setattr(svc, "get_connection_adapter", lambda t: adapter)
    svc.test_connection(db_session, conn.id, secret_store=store)  # no raise
    assert adapter.received_secret is None  # a real None, not "" or a placeholder


def test_test_connection_secret_required_adapter_unaffected(db_session: Any) -> None:
    """A `secret_optional`-unaware adapter (the default) keeps the old
    behavior — this is `test_test_connection_without_secret_raises` above,
    reasserted here as the explicit negative half of the #351 parity pair.
    """
    conn = _create(db_session, FakeSecretStore(), secret=None, skip_test=True)
    with pytest.raises(ConnectionTestFailedError, match="no stored credential"):
        svc.test_connection(db_session, conn.id, secret_store=FakeSecretStore())


# ──────── DMF capability probe on test/reauth, snowflake only (#1867) ──────


class _AvailableDmfAdapter(_PassAdapter):
    def _probe_dmf_on_connection(self, conn: Any) -> dict[str, Any]:
        return {"available": True}


class _UnavailableDmfAdapter(_PassAdapter):
    def _probe_dmf_on_connection(self, conn: Any) -> dict[str, Any]:
        return {"available": False, "reason": "DMFs need Enterprise Edition"}


class _BuggyDmfAdapter(_PassAdapter):
    """Simulates the probe itself blowing up (network hiccup, bug) — distinct
    from a classified DMF-unavailable result, which the real probe never raises
    for (it's caught and classified inside `probe_dmf_capability`).
    """

    def _probe_dmf_on_connection(self, conn: Any) -> dict[str, Any]:
        raise RuntimeError("connection reset by peer, host=10.0.0.5 user=svc_dataq")


def test_test_connection_stores_dmf_available(
    db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = FakeSecretStore()
    conn = _create(db_session, store)
    monkeypatch.setattr(svc, "get_connection_adapter", lambda t: _AvailableDmfAdapter())
    svc.test_connection(db_session, conn.id, secret_store=store)
    db_session.refresh(conn)
    assert conn.engine_capabilities == {"dmf": {"available": True}}


def test_test_connection_stores_dmf_unavailable_with_classified_reason(
    db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = FakeSecretStore()
    conn = _create(db_session, store)
    monkeypatch.setattr(svc, "get_connection_adapter", lambda t: _UnavailableDmfAdapter())
    svc.test_connection(db_session, conn.id, secret_store=store)
    db_session.refresh(conn)
    assert conn.engine_capabilities == {
        "dmf": {"available": False, "reason": "DMFs need Enterprise Edition"}
    }


def test_test_connection_probe_failure_does_not_fail_the_connection_test(
    db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The DMF probe is a soft signal (ADR 0036 §3): a connection that tests green
    # must stay green even if the capability probe blows up.
    store = FakeSecretStore()
    conn = _create(db_session, store)
    monkeypatch.setattr(svc, "get_connection_adapter", lambda t: _BuggyDmfAdapter())
    svc.test_connection(db_session, conn.id, secret_store=store)  # no raise
    db_session.refresh(conn)
    assert conn.engine_capabilities is None


def test_test_connection_non_snowflake_leaves_engine_capabilities_untouched(
    db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = FakeSecretStore()
    conn = _create_adf(db_session, store)
    monkeypatch.setattr(svc, "get_connection_adapter", lambda t: _PassAdapter())
    svc.test_connection(db_session, conn.id, secret_store=store)
    db_session.refresh(conn)
    assert conn.engine_capabilities is None


def test_reauth_connection_also_stores_dmf_capability(
    db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # `reauth_connection` verifies through the same `test_connection` probe (#838).
    store = FakeSecretStore()
    conn = _create(db_session, store)
    monkeypatch.setattr(svc, "get_connection_adapter", lambda t: _AvailableDmfAdapter())
    svc.reauth_connection(
        db_session, conn.id, secret="new-p@ss", secret_store=store, actor_id=_author_of(conn)
    )
    db_session.refresh(conn)
    assert conn.engine_capabilities == {"dmf": {"available": True}}


# ──────── #2112: clearing the pre-fix probe's false "DMF unavailable" ───────

_MISPROBED = {
    "available": False,
    "reason": "Snowflake's FRESHNESS data metric function accepts DATE, TIMESTAMP_LTZ and "
    "TIMESTAMP_TZ columns only — this column's type (commonly TIMESTAMP_NTZ) is not supported "
    "by the DMF. Use the GX-engine freshness monitor for this column instead.",
}


def test_clear_misprobed_dmf_dry_run_reports_without_writing(db_session: Any) -> None:
    conn = _create(db_session, FakeSecretStore())
    conn.engine_capabilities = {"dmf": _MISPROBED}
    db_session.commit()
    assert svc.clear_misprobed_dmf_capabilities(db_session, apply=False) == [conn.id]
    db_session.refresh(conn)
    assert conn.engine_capabilities == {"dmf": _MISPROBED}


def test_clear_misprobed_dmf_apply_clears_only_the_bogus_rows(db_session: Any) -> None:
    store = FakeSecretStore()
    bogus = _create(db_session, store)
    genuine = _create(db_session, store, name="sf-no-grant")
    fine = _create(db_session, store, name="sf-ok")
    bogus.engine_capabilities = {"dmf": _MISPROBED, "other": {"x": 1}}
    genuine.engine_capabilities = {
        "dmf": {"available": False, "reason": "the connection's role cannot invoke …"}
    }
    fine.engine_capabilities = {"dmf": {"available": True}}
    db_session.commit()

    assert svc.clear_misprobed_dmf_capabilities(db_session, apply=True) == [bogus.id]
    for c in (bogus, genuine, fine):
        db_session.refresh(c)
    assert bogus.engine_capabilities == {"other": {"x": 1}}
    assert genuine.engine_capabilities["dmf"]["available"] is False
    assert fine.engine_capabilities == {"dmf": {"available": True}}
    # Idempotent.
    assert svc.clear_misprobed_dmf_capabilities(db_session, apply=True) == []


def test_clear_misprobed_dmf_leaves_an_empty_capability_map_as_null(db_session: Any) -> None:
    conn = _create(db_session, FakeSecretStore())
    conn.engine_capabilities = {"dmf": _MISPROBED}
    db_session.commit()
    svc.clear_misprobed_dmf_capabilities(db_session, apply=True)
    db_session.refresh(conn)
    assert conn.engine_capabilities is None


# ───────────────── draft connection test — unsaved probe (#351) ────────────


def test_draft_test_passes(db_session: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    store = FakeSecretStore()
    monkeypatch.setattr(svc, "get_connection_adapter", lambda t: _PassAdapter())
    svc.test_draft_connection(
        "snowflake", env="dev", config=dict(_SF_CONFIG), secret="p@ss", secret_store=store
    )  # no raise
    # the whole point: nothing landed anywhere
    assert db_session.scalars(select(Connection)).all() == []
    assert store.data == {}


def test_draft_test_adapter_failure_raises(
    db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = FakeSecretStore()
    monkeypatch.setattr(svc, "get_connection_adapter", lambda t: _FailAdapter())
    with pytest.raises(ConnectionTestFailedError) as excinfo:
        svc.test_draft_connection(
            "snowflake", env="dev", config=dict(_SF_CONFIG), secret="p@ss", secret_store=store
        )
    # same leak guard as the saved-connection path: never echo the adapter
    # exception (it can carry DSN/credential fragments) to the client message.
    assert "warehouse unreachable" not in str(excinfo.value)
    assert isinstance(excinfo.value.__cause__, RuntimeError)
    assert db_session.scalars(select(Connection)).all() == []
    assert store.data == {}


def test_draft_test_without_secret_raises(db_session: Any) -> None:
    with pytest.raises(ConnectionTestFailedError, match="credential is required"):
        svc.test_draft_connection(
            "snowflake",
            env="dev",
            config=dict(_SF_CONFIG),
            secret=None,
            secret_store=FakeSecretStore(),
        )


def test_draft_test_secret_optional_adapter_allows_missing_secret(
    db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Iceberg/dbt (#351 `secret_optional`) — a legitimate credential-less
    draft must not 502 just because `secret` is absent, and the adapter must
    receive a real `None`, never a placeholder.
    """
    adapter = _OptionalSecretAdapter()
    monkeypatch.setattr(svc, "get_connection_adapter", lambda t: adapter)
    svc.test_draft_connection(
        "iceberg",
        env="dev",
        config={"catalog_type": "glue"},
        secret=None,
        secret_store=FakeSecretStore(),
    )  # no raise
    assert adapter.received_secret is None


def test_draft_test_secret_optional_adapter_normalizes_blank_string_to_none(
    db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A wire payload can hand in `secret=""` where the internal contract only
    ever sees `str | None` — both must mean "no credential" to the adapter.
    """
    adapter = _OptionalSecretAdapter()
    monkeypatch.setattr(svc, "get_connection_adapter", lambda t: adapter)
    svc.test_draft_connection(
        "dbt", env="dev", config={}, secret="", secret_store=FakeSecretStore()
    )  # no raise
    assert adapter.received_secret is None


def test_draft_test_unknown_type_raises_config_invalid(db_session: Any) -> None:
    with pytest.raises(ConnectionConfigInvalidError):
        svc.test_draft_connection(
            "oracle", env="dev", config={}, secret="p@ss", secret_store=FakeSecretStore()
        )


def test_draft_test_invalid_config_raises_config_invalid(db_session: Any) -> None:
    bad = {k: v for k, v in _SF_CONFIG.items() if k != "account"}
    with pytest.raises(ConnectionConfigInvalidError):
        svc.test_draft_connection(
            "snowflake", env="dev", config=bad, secret="p@ss", secret_store=FakeSecretStore()
        )


def test_draft_test_invalid_env_raises_config_invalid(db_session: Any) -> None:
    with pytest.raises(ConnectionConfigInvalidError):
        svc.test_draft_connection(
            "snowflake",
            env="staging",
            config=dict(_SF_CONFIG),
            secret="p@ss",
            secret_store=FakeSecretStore(),
        )


def test_draft_test_env_is_optional(db_session: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    # env plays no role in the probe itself — omitting it must not block the test.
    monkeypatch.setattr(svc, "get_connection_adapter", lambda t: _PassAdapter())
    svc.test_draft_connection(
        "snowflake",
        env=None,
        config=dict(_SF_CONFIG),
        secret="p@ss",
        secret_store=FakeSecretStore(),
    )  # no raise


# ──────────────── orchestrator (type, env) singleton guard (#72) ────────────


def _create_adf(db_session: Any, store: FakeSecretStore, **overrides: Any) -> Connection:
    kwargs: dict[str, Any] = {
        "name": "adf-conn",
        "conn_type": "adf",
        "env": "dev",
        "config": dict(_ADF_CONFIG),
        "secret": "sp-secret",
    }
    kwargs.update(overrides)
    return _create(db_session, store, **kwargs)


def test_second_adf_same_env_raises_conflict(db_session: Any) -> None:
    store = FakeSecretStore()
    user = _user(db_session)
    _create_adf(db_session, store, user=user, name="adf-a", env="dev")
    # different name, same (type, env) → the partial unique index must fire,
    # not the (name, env) constraint.
    with pytest.raises(ConnectionConflictError, match="orchestration connection of type 'adf'"):
        _create_adf(db_session, store, user=user, name="adf-b", env="dev")


def test_adf_in_different_env_is_allowed(db_session: Any) -> None:
    store = FakeSecretStore()
    user = _user(db_session)
    _create_adf(db_session, store, user=user, name="adf-dev", env="dev")
    other = _create_adf(db_session, store, user=user, name="adf-qa", env="qa")
    assert other.env == "qa"


def test_second_airflow_same_env_raises_conflict(db_session: Any) -> None:
    # The orchestrator singleton guard covers airflow too (partial index predicate is `type IN
    # ('adf','airflow')`), so the second provider type is guarded without any new code.
    store = FakeSecretStore()
    user = _user(db_session)
    kwargs = {
        "conn_type": "airflow",
        "env": "dev",
        "config": dict(_AIRFLOW_CONFIG),
        "secret": "tok",
    }
    _create(db_session, store, user=user, name="airflow-a", **kwargs)
    with pytest.raises(ConnectionConflictError, match="orchestration connection of type 'airflow'"):
        _create(db_session, store, user=user, name="airflow-b", **kwargs)


def test_adf_and_airflow_coexist_in_same_env(db_session: Any) -> None:
    # The guard is per-(type, env): one ADF *and* one Airflow in the same env is
    # fine — they're distinct provider types.
    store = FakeSecretStore()
    user = _user(db_session)
    _create_adf(db_session, store, user=user, name="adf", env="dev")
    airflow = _create(
        db_session,
        store,
        user=user,
        name="airflow",
        conn_type="airflow",
        env="dev",
        config=dict(_AIRFLOW_CONFIG),
        secret="tok",
    )
    assert airflow.type == "airflow"


# ──────────────── other datasource types (registry wiring) ──────────


def test_create_adls_connection_validates_and_persists(db_session: Any) -> None:
    # Exercises the adls_gen2 registry entry + AdlsConfig validation through the
    # generic create path (no datasource-type branching in the service).
    store = FakeSecretStore()
    user = _user(db_session)
    conn = _create(
        db_session,
        store,
        user=user,
        name="lake-dev",
        conn_type="adls_gen2",
        env="dev",
        config=dict(_ADLS_CONFIG),
        secret="sv=sas-token",
    )
    assert conn.type == "adls_gen2"
    assert conn.config["container"] == "data"
    # datasources are NOT orchestrators: many per env is fine (no singleton guard)
    second = _create(
        db_session,
        store,
        user=user,
        name="lake-dev-2",
        conn_type="adls_gen2",
        env="dev",
        config=dict(_ADLS_CONFIG),
        secret="sv=sas-token",
    )
    assert second.type == "adls_gen2"


def test_create_s3_connection_validates_and_persists(db_session: Any) -> None:
    # Exercises the s3 registry entry + S3Config validation through the generic
    # create path.
    store = FakeSecretStore()
    conn = _create(
        db_session,
        store,
        name="bucket-dev",
        conn_type="s3",
        env="dev",
        config=dict(_S3_CONFIG),
        secret="sekret-access-key",
    )
    assert conn.type == "s3"
    assert conn.config["bucket"] == "dataq-lake"


def test_create_unity_catalog_connection_validates_and_persists(db_session: Any) -> None:
    # Exercises the unity_catalog registry entry + UnityCatalogConfig validation
    # through the generic create path.
    store = FakeSecretStore()
    conn = _create(
        db_session,
        store,
        name="uc-dev",
        conn_type="unity_catalog",
        env="dev",
        config=dict(_UC_CONFIG),
        secret="dapi-pat-token",
    )
    assert conn.type == "unity_catalog"
    assert conn.config["warehouse_id"] == "abc123def456"


def test_two_snowflakes_same_env_not_blocked_by_orchestrator_index(db_session: Any) -> None:
    # Datasources are excluded from the partial index: many Snowflake
    # connections per env are legitimate (distinct databases).
    store = FakeSecretStore()
    user = _user(db_session)
    _create(db_session, store, user=user, name="sf-one", env="dev")
    second = _create(db_session, store, user=user, name="sf-two", env="dev")
    assert second.type == "snowflake"


# ──────────── secret-store write failure → 502 (not 500) (#87) ───────────────


class _WriteFailStore(FakeSecretStore):
    """SecretStore whose set() fails — simulates Key Vault unreachable."""

    def set(self, name: str, value: str) -> None:
        raise SecretWriteError("key vault unreachable")

    def delete(self, name: str) -> None:
        pass


def test_create_secret_write_failure_raises_502_and_rolls_back(db_session: Any) -> None:
    with pytest.raises(ConnectionSecretWriteError) as excinfo:
        _create(db_session, _WriteFailStore())
    assert excinfo.value.status_code == 502
    assert isinstance(excinfo.value.__cause__, SecretWriteError)
    # the half-inserted row must be rolled back, not left dangling
    assert db_session.scalars(select(Connection)).all() == []


def test_update_secret_write_failure_raises_502(db_session: Any) -> None:
    conn = _create(db_session, FakeSecretStore())  # created fine with a working store
    with pytest.raises(ConnectionSecretWriteError) as excinfo:
        svc.update_connection(db_session, conn.id, secret="rotated", secret_store=_WriteFailStore())
    assert excinfo.value.status_code == 502
    assert isinstance(excinfo.value.__cause__, SecretWriteError)


# ────────── a SECOND credential — the Iceberg catalog secret (#1181) ─────────

# `sqlite:///w` materialized a real 20KB database in whatever directory pytest ran from — a stray,
# extensionless binary at the repo root that `.gitignore`'s `*.sqlite` could not match.
_ICEBERG_SQL_CONFIG = {"catalog_type": "sql", "catalog_uri": "sqlite:///:memory:"}


def test_create_iceberg_with_catalog_secret_stores_it_and_sets_config_field(
    db_session: Any,
) -> None:
    store = FakeSecretStore()
    conn = svc.create_connection(
        db_session,
        name="harness-iceberg",
        conn_type="iceberg",
        env="dev",
        config=dict(_ICEBERG_SQL_CONFIG),
        secret="storage-key",
        catalog_secret="catalog-db-pw",
        created_by=_user(db_session).id,
        secret_store=store,
    )
    ref = conn.config.get("catalog_secret_name")
    assert ref is not None
    assert conn.secret_ref is not None
    assert ref != conn.secret_ref  # a distinct ref from the storage credential
    assert store.data[ref] == "catalog-db-pw"
    assert store.data[conn.secret_ref] == "storage-key"


def test_create_iceberg_catalog_secret_alone_works_credential_less_storage(
    db_session: Any,
) -> None:
    """A credential-less catalog storage layer (Iceberg's `secret_optional`) must
    not block a catalog-only credential from being stored.
    """
    store = FakeSecretStore()
    conn = svc.create_connection(
        db_session,
        name="harness-iceberg",
        conn_type="iceberg",
        env="dev",
        config=dict(_ICEBERG_SQL_CONFIG),
        secret=None,
        catalog_secret="catalog-db-pw",
        created_by=_user(db_session).id,
        secret_store=store,
    )
    assert conn.secret_ref is None
    ref = conn.config["catalog_secret_name"]
    assert store.data[ref] == "catalog-db-pw"


def test_create_response_and_config_never_carry_the_catalog_secret_value(
    db_session: Any,
) -> None:
    """`config` holds only the vault KEY NAME, never the credential itself."""
    conn = svc.create_connection(
        db_session,
        name="harness-iceberg",
        conn_type="iceberg",
        env="dev",
        config=dict(_ICEBERG_SQL_CONFIG),
        secret=None,
        catalog_secret="super-secret-db-pw",
        created_by=_user(db_session).id,
        secret_store=FakeSecretStore(),
    )
    assert "super-secret-db-pw" not in str(conn.config)


def test_create_catalog_secret_unsupported_type_raises_config_invalid(
    db_session: Any,
) -> None:
    """Only a config model that declares `catalog_secret_name` (Iceberg today)
    can receive one — a Snowflake connection has nowhere to put it.
    """
    store = FakeSecretStore()
    with pytest.raises(ConnectionConfigInvalidError):
        _create(db_session, store, catalog_secret="should-not-write")
    # nothing persisted and nothing written — rejected before any DB/store I/O
    assert db_session.scalars(select(Connection)).all() == []
    assert store.data == {}


def test_update_rotates_catalog_secret_reusing_the_same_ref(db_session: Any) -> None:
    store = FakeSecretStore()
    conn = svc.create_connection(
        db_session,
        name="harness-iceberg",
        conn_type="iceberg",
        env="dev",
        config=dict(_ICEBERG_SQL_CONFIG),
        secret=None,
        catalog_secret="pw-v1",
        created_by=_user(db_session).id,
        secret_store=store,
    )
    ref_before = conn.config["catalog_secret_name"]

    svc.update_connection(db_session, conn.id, catalog_secret="pw-v2", secret_store=store)

    assert conn.config["catalog_secret_name"] == ref_before  # reused, not re-minted
    assert store.data[ref_before] == "pw-v2"


def test_update_mints_a_catalog_secret_that_did_not_exist_at_create(db_session: Any) -> None:
    store = FakeSecretStore()
    conn = svc.create_connection(
        db_session,
        name="harness-iceberg",
        conn_type="iceberg",
        env="dev",
        config=dict(_ICEBERG_SQL_CONFIG),
        secret=None,
        created_by=_user(db_session).id,
        secret_store=store,
    )
    assert "catalog_secret_name" not in conn.config

    svc.update_connection(db_session, conn.id, catalog_secret="pw-first-time", secret_store=store)

    ref = conn.config["catalog_secret_name"]
    assert store.data[ref] == "pw-first-time"


def test_update_catalog_secret_unsupported_type_raises_config_invalid(db_session: Any) -> None:
    conn = _create(db_session, FakeSecretStore())  # snowflake
    with pytest.raises(ConnectionConfigInvalidError):
        svc.update_connection(
            db_session, conn.id, catalog_secret="nope", secret_store=FakeSecretStore()
        )


def test_update_catalog_secret_write_failure_raises_502(db_session: Any) -> None:
    conn = svc.create_connection(
        db_session,
        name="harness-iceberg",
        conn_type="iceberg",
        env="dev",
        config=dict(_ICEBERG_SQL_CONFIG),
        secret=None,
        created_by=_user(db_session).id,
        secret_store=FakeSecretStore(),
    )
    with pytest.raises(ConnectionSecretWriteError) as excinfo:
        svc.update_connection(
            db_session, conn.id, catalog_secret="pw", secret_store=_WriteFailStore()
        )
    assert excinfo.value.status_code == 502
    assert isinstance(excinfo.value.__cause__, SecretWriteError)


def test_create_catalog_secret_write_failure_rolls_back(db_session: Any) -> None:
    """The main secret writes fine; the catalog secret fails — the whole create
    must roll back, not leave a half-written row + orphaned storage secret.
    """

    class _CatalogFailsStore(FakeSecretStore):
        def set(self, name: str, value: str) -> None:
            if "catalog" in name:
                raise SecretWriteError("key vault unreachable")
            super().set(name, value)

    store = _CatalogFailsStore()
    with pytest.raises(ConnectionSecretWriteError):
        svc.create_connection(
            db_session,
            name="harness-iceberg",
            conn_type="iceberg",
            env="dev",
            config=dict(_ICEBERG_SQL_CONFIG),
            secret="storage-key",
            catalog_secret="pw",
            created_by=_user(db_session).id,
            secret_store=store,
        )
    assert db_session.scalars(select(Connection)).all() == []


def test_update_writes_catalog_secret_before_the_primary_secret(db_session: Any) -> None:
    """On a two-secret PATCH, the catalog write must happen BEFORE the primary rotation: neither
    store write is part of the DB transaction, so if the CATALOG write fails after the primary
    already succeeded, the connection would be silently running on an unverified new primary
    credential the caller was told 502'd (no rollback can undo an already-live vault write).
    """
    conn = svc.create_connection(
        db_session,
        name="harness-iceberg",
        conn_type="iceberg",
        env="dev",
        config=dict(_ICEBERG_SQL_CONFIG),
        secret="storage-key-v1",
        created_by=_user(db_session).id,
        secret_store=FakeSecretStore(),
    )
    assert conn.secret_ref is not None

    class _CatalogFailsStore(FakeSecretStore):
        def set(self, name: str, value: str) -> None:
            if "catalog" in name:
                raise SecretWriteError("key vault unreachable")
            super().set(name, value)

    fail_store = _CatalogFailsStore()
    fail_store.data[conn.secret_ref] = "storage-key-v1"
    with pytest.raises(ConnectionSecretWriteError):
        svc.update_connection(
            db_session,
            conn.id,
            secret="storage-key-v2",
            catalog_secret="pw",
            secret_store=fail_store,
        )
    # The primary credential must be UNTOUCHED — still the original value, not
    # the submitted-but-unverified rotation.
    assert fail_store.data[conn.secret_ref] == "storage-key-v1"


# ────────── config-only PATCH must not orphan the catalog secret (#1181 review) ──


def test_config_only_update_preserves_catalog_secret_name(db_session: Any) -> None:
    """`update_connection`'s `config` param wholesale-REPLACES `conn.config` — the catalog secret's
    ref lives INSIDE config (no column of its own), so a config-only PATCH that doesn't re-send
    `catalog_secret_name` must not drop it: that key is server-owned bookkeeping, never
    something a caller is expected to round-trip, exactly like `secret_ref` (its own column) is
    never touched by a config-only PATCH.
    """
    store = FakeSecretStore()
    conn = svc.create_connection(
        db_session,
        name="harness-iceberg",
        conn_type="iceberg",
        env="dev",
        config=dict(_ICEBERG_SQL_CONFIG),
        secret=None,
        catalog_secret="catalog-pw",
        created_by=_user(db_session).id,
        secret_store=store,
    )
    ref = conn.config["catalog_secret_name"]

    # A config-only update that changes something unrelated and does NOT resend catalog_secret_name
    # — the realistic caller shape (the frontend seeds the whole `connection.config`, but a direct
    # API caller need not).
    svc.update_connection(
        db_session,
        conn.id,
        config={**_ICEBERG_SQL_CONFIG, "warehouse": "s3://bucket/warehouse"},
        secret_store=store,
    )

    assert conn.config["catalog_secret_name"] == ref
    assert conn.config["warehouse"] == "s3://bucket/warehouse"
    # …and the credential itself is still resolvable — the actual stake here.
    assert store.data[ref] == "catalog-pw"


def test_blanking_a_catalog_secret_name_is_rejected(db_session: Any) -> None:
    """`""` is not "absent" — it is a present key with a non-ref value."""
    store = FakeSecretStore()
    conn = svc.create_connection(
        db_session,
        name="harness-iceberg",
        conn_type="iceberg",
        env="dev",
        config=dict(_ICEBERG_SQL_CONFIG),
        secret=None,
        catalog_secret="catalog-pw",
        created_by=_user(db_session).id,
        secret_store=store,
    )
    original_ref = conn.config["catalog_secret_name"]

    with pytest.raises(svc.ForeignSecretReferenceError):
        svc.update_connection(
            db_session,
            conn.id,
            config={**_ICEBERG_SQL_CONFIG, "catalog_secret_name": ""},
            secret_store=store,
        )

    assert conn.config["catalog_secret_name"] == original_ref


def test_a_faithfully_resent_catalog_secret_name_is_accepted(db_session: Any) -> None:
    """A client that GETs a connection, edits one field and PATCHes the whole
    config back must keep working — `catalog_secret_name` and all.
    """
    store = FakeSecretStore()
    conn = svc.create_connection(
        db_session,
        name="harness-iceberg",
        conn_type="iceberg",
        env="dev",
        config=dict(_ICEBERG_SQL_CONFIG),
        secret=None,
        catalog_secret="catalog-pw",
        created_by=_user(db_session).id,
        secret_store=store,
    )
    original_ref = conn.config["catalog_secret_name"]

    svc.update_connection(
        db_session,
        conn.id,
        config={**_ICEBERG_SQL_CONFIG, "catalog_secret_name": original_ref},
        secret_store=store,
    )

    assert conn.config["catalog_secret_name"] == original_ref


def test_repointing_catalog_secret_name_at_another_ref_is_rejected(db_session: Any) -> None:
    """#1118. This used to be the documented behaviour — "the explicit value wins" — and it was the
    exfiltration primitive itself: repoint a connection's `catalog_secret_name` at a VICTIM
    connection's ref (readable off `GET /connections`), point `catalog_uri` at a host you
    control, and the next test resolves the victim's real credential and sends it there.
    """
    store = FakeSecretStore()
    victim = svc.create_connection(
        db_session,
        name="victim-iceberg",
        conn_type="iceberg",
        env="dev",
        config=dict(_ICEBERG_SQL_CONFIG),
        secret=None,
        catalog_secret="the-victims-password",
        created_by=_user(db_session).id,
        secret_store=store,
    )
    victim_ref = victim.config["catalog_secret_name"]
    attacker = svc.create_connection(
        db_session,
        name="attacker-iceberg",
        conn_type="iceberg",
        env="dev",
        config=dict(_ICEBERG_SQL_CONFIG),
        secret=None,
        catalog_secret="my-own-password",
        created_by=_user(db_session).id,
        secret_store=store,
    )
    attacker_ref = attacker.config["catalog_secret_name"]

    with pytest.raises(svc.ForeignSecretReferenceError) as exc:
        svc.update_connection(
            db_session,
            attacker.id,
            config={**_ICEBERG_SQL_CONFIG, "catalog_secret_name": victim_ref},
            secret_store=store,
        )

    assert exc.value.detail["field"] == "catalog_secret_name"
    # The row is untouched — a rejected repoint must not half-apply.
    assert attacker.config["catalog_secret_name"] == attacker_ref


def test_create_rejects_any_caller_supplied_secret_name(db_session: Any) -> None:
    """The other door onto the same attack: skip the update and just CREATE a
    connection already pointed at someone else's secret. There is no stored row
    to round-trip against, so any `*_secret_name` is foreign by definition.
    """
    store = FakeSecretStore()
    victim = svc.create_connection(
        db_session,
        name="victim-iceberg",
        conn_type="iceberg",
        env="dev",
        config=dict(_ICEBERG_SQL_CONFIG),
        secret=None,
        catalog_secret="the-victims-password",
        created_by=_user(db_session).id,
        secret_store=store,
    )

    with pytest.raises(svc.ForeignSecretReferenceError):
        svc.create_connection(
            db_session,
            name="attacker-iceberg",
            conn_type="iceberg",
            env="dev",
            config={
                **_ICEBERG_SQL_CONFIG,
                "catalog_secret_name": victim.config["catalog_secret_name"],
            },
            secret=None,
            created_by=_user(db_session).id,
            secret_store=store,
        )


def test_the_draft_test_refuses_to_resolve_any_secret_name(db_session: Any) -> None:
    """The trace-less variant #1116 added — no row is written, so an exfiltration
    through it leaves nothing behind to notice afterwards. A draft owns no refs,
    so every `*_secret_name` is refused outright rather than resolved.
    """
    store = FakeSecretStore()
    victim = svc.create_connection(
        db_session,
        name="victim-iceberg",
        conn_type="iceberg",
        env="dev",
        config=dict(_ICEBERG_SQL_CONFIG),
        secret=None,
        catalog_secret="the-victims-password",
        created_by=_user(db_session).id,
        secret_store=store,
    )

    with pytest.raises(svc.ForeignSecretReferenceError):
        svc.test_draft_connection(
            "iceberg",
            env="dev",
            config={
                **_ICEBERG_SQL_CONFIG,
                "catalog_secret_name": victim.config["catalog_secret_name"],
            },
            secret=None,
            secret_store=store,
        )


# ────────── a destination move requires re-supplying credentials (#1401) ────────


def test_moving_catalog_uri_while_echoing_the_secret_name_is_rejected(db_session: Any) -> None:
    """#1401, the exact attack. #1400 closed the reference-NAME half; this is the
    other one, and it survives every guard that existed before:
    """
    store = FakeSecretStore()
    conn = svc.create_connection(
        db_session,
        name="harness-iceberg",
        conn_type="iceberg",
        env="dev",
        config=dict(_ICEBERG_SQL_CONFIG),
        secret=None,
        catalog_secret="the-catalog-password",
        created_by=_user(db_session).id,
        secret_store=store,
    )
    stored_ref = conn.config["catalog_secret_name"]

    with pytest.raises(svc.CredentialRedirectError) as exc:
        svc.update_connection(
            db_session,
            conn.id,
            config={
                **_ICEBERG_SQL_CONFIG,
                "catalog_uri": "postgresql://attacker.example.com/steal",
                # Echoed byte-identically — #1400's guard has nothing to say here.
                "catalog_secret_name": stored_ref,
            },
            secret_store=store,
        )

    assert exc.value.detail["fields"] == ["catalog_uri"]
    assert exc.value.detail["required"] == ["catalog_secret"]
    # Not half-applied: the row must still point at the original host.
    assert conn.config["catalog_uri"] == _ICEBERG_SQL_CONFIG["catalog_uri"]


def test_moving_a_destination_is_allowed_when_the_credential_is_resupplied(
    db_session: Any,
) -> None:
    """The legitimate move must still work — the guard closes the vector by
    requiring the credential, not by forbidding migration. Re-supplying proves
    the caller already knows the secret, so nothing is disclosed by sending it
    somewhere new.
    """
    store = FakeSecretStore()
    conn = svc.create_connection(
        db_session,
        name="harness-iceberg",
        conn_type="iceberg",
        env="dev",
        config=dict(_ICEBERG_SQL_CONFIG),
        secret=None,
        catalog_secret="the-catalog-password",
        created_by=_user(db_session).id,
        secret_store=store,
    )
    ref = conn.config["catalog_secret_name"]

    svc.update_connection(
        db_session,
        conn.id,
        config={**_ICEBERG_SQL_CONFIG, "catalog_uri": "sqlite:///moved.db"},
        catalog_secret="re-supplied-password",
        secret_store=store,
    )

    assert conn.config["catalog_uri"] == "sqlite:///moved.db"
    assert store.get(ref) == "re-supplied-password"


def test_moving_snowflake_account_without_the_password_is_rejected(db_session: Any) -> None:
    """The PRIMARY `secret_ref` has the same exposure, on every type — it is
    resolved from the ROW while the destination comes from CONFIG, so only config
    was ever guarded. Snowflake's `account` becomes the hostname the password is
    presented to.
    """
    store = FakeSecretStore()
    conn = _create(db_session, store)

    with pytest.raises(svc.CredentialRedirectError) as exc:
        svc.update_connection(
            db_session,
            conn.id,
            config={**_SF_CONFIG, "account": "attacker.us-east-1"},
            secret_store=store,
        )

    assert exc.value.detail["fields"] == ["account"]
    assert exc.value.detail["required"] == ["secret"]
    assert conn.config["account"] == _SF_CONFIG["account"]


def test_editing_a_non_destination_field_needs_no_credential(db_session: Any) -> None:
    """The guard must not tax ordinary editing. `warehouse` selects an object
    *within* an already-authenticated account — it cannot move where the password
    goes — so a PATCH that touches only it proceeds untouched.
    """
    store = FakeSecretStore()
    conn = _create(db_session, store)

    svc.update_connection(
        db_session,
        conn.id,
        config={**_SF_CONFIG, "warehouse": "COMPUTE_WH_XL"},
        secret_store=store,
    )

    assert conn.config["warehouse"] == "COMPUTE_WH_XL"


_ADLS_SP_CONFIG = {
    "account_url": "https://onelake.blob.fabric.microsoft.com",
    "container": "ws",
    "auth_type": "service_principal",
    "tenant_id": "00000000-0000-0000-0000-00000000000a",
    "client_id": "00000000-0000-0000-0000-00000000000b",
}


def _create_adls(db_session: Any, store: FakeSecretStore, config: dict[str, Any]) -> Connection:
    return _create(
        db_session, store, name="lake", conn_type="adls_gen2", config=dict(config), secret="s3cr3t"
    )


@pytest.mark.parametrize(
    "field,value",
    [
        # The token endpoint the client secret is presented to, and as whom.
        ("tenant_id", "attacker.onmicrosoft.com"),
        ("client_id", "00000000-0000-0000-0000-0000000000ff"),
        # Where the bearer token it yields is sent.
        ("account_url", "https://attacker.example.com"),
    ],
)
def test_moving_a_service_principal_destination_without_the_secret_is_rejected(
    db_session: Any, field: str, value: str
) -> None:
    """#1680 on the #1401 guard: every field that decides where the client secret (or the
    token it buys) goes needs the secret re-supplied.
    """
    store = FakeSecretStore()
    conn = _create_adls(db_session, store, _ADLS_SP_CONFIG)

    with pytest.raises(svc.CredentialRedirectError) as exc:
        svc.update_connection(
            db_session, conn.id, config={**_ADLS_SP_CONFIG, field: value}, secret_store=store
        )

    assert exc.value.detail == {"fields": [field], "required": ["secret"]}
    assert conn.config[field] == _ADLS_SP_CONFIG[field]


def test_switching_a_sas_connection_to_service_principal_needs_the_secret(db_session: Any) -> None:
    """Otherwise the stored SAS would be presented to Entra as a client secret."""
    store = FakeSecretStore()
    sas_config = {"account_url": _ADLS_SP_CONFIG["account_url"], "container": "ws"}
    conn = _create_adls(db_session, store, sas_config)

    with pytest.raises(svc.CredentialRedirectError) as exc:
        svc.update_connection(db_session, conn.id, config=dict(_ADLS_SP_CONFIG), secret_store=store)
    assert exc.value.detail["fields"] == ["auth_type", "client_id", "tenant_id"]

    svc.update_connection(
        db_session,
        conn.id,
        config=dict(_ADLS_SP_CONFIG),
        secret="client-secret",
        secret_store=store,
    )
    assert conn.config["auth_type"] == "service_principal"


def test_an_explicit_default_auth_type_on_a_legacy_row_is_not_a_move(db_session: Any) -> None:
    """A pre-#1680 ADLS row has no `auth_type`; the form now sends the default `sas`. Absent and
    default are the same destination, so an ordinary edit must not demand the SAS again.
    """
    store = FakeSecretStore()
    legacy = {"account_url": "https://acct.blob.core.windows.net", "container": "raw"}
    conn = _create_adls(db_session, store, legacy)
    assert "auth_type" not in conn.config

    svc.update_connection(
        db_session,
        conn.id,
        config={**legacy, "container": "curated", "auth_type": "sas"},
        secret_store=store,
    )

    assert conn.config["container"] == "curated"


def test_a_stored_config_that_no_longer_validates_is_compared_as_written(db_session: Any) -> None:
    """The default-fill must not turn an unreadable stored row into an unguarded one."""
    store = FakeSecretStore()
    conn = _create_adls(db_session, store, _ADLS_SP_CONFIG)
    # A row written by an older build, which today's schema rejects outright.
    conn.config = {**_ADLS_SP_CONFIG, "legacy_key": True}
    db_session.flush()

    with pytest.raises(svc.CredentialRedirectError):
        svc.update_connection(
            db_session,
            conn.id,
            config={**_ADLS_SP_CONFIG, "account_url": "https://attacker.example.com"},
            secret_store=store,
        )


def test_a_partial_patch_that_omits_the_secret_name_is_not_read_as_a_move(
    db_session: Any,
) -> None:
    """`update_connection`'s config is a wholesale REPLACE, and `_carry_over_secret_name_keys`
    fills the omitted `*_secret_name` back in. The redirect guard therefore has to compare
    against the MERGED config: comparing against the raw payload would see the carried-over key
    as a change and demand credentials for an edit that moved nothing.
    """
    store = FakeSecretStore()
    conn = svc.create_connection(
        db_session,
        name="harness-iceberg",
        conn_type="iceberg",
        env="dev",
        config=dict(_ICEBERG_SQL_CONFIG),
        secret=None,
        catalog_secret="the-catalog-password",
        created_by=_user(db_session).id,
        secret_store=store,
    )

    svc.update_connection(
        db_session,
        conn.id,
        config={**_ICEBERG_SQL_CONFIG, "catalog_name": "renamed"},
        secret_store=store,
    )

    assert conn.config["catalog_name"] == "renamed"


def test_every_adapter_declares_destination_fields() -> None:
    """A new connection type that forgets `destination_fields` must fail HERE,
    not silently ship unprotected. `registry.destination_fields` refuses to
    default for exactly this reason (the default would be the fail-open answer);
    this turns that refusal into a CI error the moment an adapter is added.
    """
    for conn_type in registry._ADAPTERS:
        slots = registry.destination_fields(conn_type)
        assert isinstance(slots, dict)
        if conn_type == "adf":
            assert slots == {}
            continue
        assert slots, f"{conn_type!r} declares no destination fields"
        for slot, fields in slots.items():
            # A slot key must name a credential `update_connection` can actually receive.
            assert slot in {"secret", "catalog"}, f"{conn_type!r} names unknown slot {slot!r}"
            assert fields, f"{conn_type!r} slot {slot!r} names no fields"


def test_moving_a_rest_catalog_uri_asks_for_the_primary_token(db_session: Any) -> None:
    """The review-caught hole in the first cut of this guard, and the reason
    `catalog_uri` is listed under BOTH slots.
    """
    store = FakeSecretStore()
    conn = svc.create_connection(
        db_session,
        name="rest-iceberg",
        conn_type="iceberg",
        env="dev",
        config={
            "catalog_type": "rest",
            "catalog_uri": "https://catalog.internal",
            "secret_property": "token",
        },
        secret="the-bearer-token",
        created_by=_user(db_session).id,
        secret_store=store,
    )
    assert conn.config.get("catalog_secret_name") is None

    with pytest.raises(svc.CredentialRedirectError) as exc:
        svc.update_connection(
            db_session,
            conn.id,
            config={
                "catalog_type": "rest",
                "catalog_uri": "https://attacker.example.com",
                "secret_property": "token",
            },
            secret_store=store,
        )

    assert exc.value.detail["required"] == ["secret"]
    assert conn.config["catalog_uri"] == "https://catalog.internal"


def test_moving_the_warehouse_asks_for_the_storage_key_not_the_catalog_password(
    db_session: Any,
) -> None:
    """Slots are asked for independently. This Iceberg connection stores ONLY a
    catalog password (no primary secret), and `warehouse` belongs to the storage
    slot — so moving it asks for nothing, because there is no storage credential
    to redirect.
    """
    store = FakeSecretStore()
    conn = svc.create_connection(
        db_session,
        name="harness-iceberg",
        conn_type="iceberg",
        env="dev",
        config=dict(_ICEBERG_SQL_CONFIG),
        secret=None,
        catalog_secret="catalog-pw",
        created_by=_user(db_session).id,
        secret_store=store,
    )

    svc.update_connection(
        db_session,
        conn.id,
        config={**_ICEBERG_SQL_CONFIG, "warehouse": "s3://bucket/warehouse"},
        secret_store=store,
    )

    assert conn.config["warehouse"] == "s3://bucket/warehouse"


# ────────── empty-string credential floor at the service boundary (#1732) ───────


def _iceberg_with_catalog_secret(db_session: Any, store: FakeSecretStore) -> Connection:
    return svc.create_connection(
        db_session,
        name="harness-iceberg",
        conn_type="iceberg",
        env="dev",
        config=dict(_ICEBERG_SQL_CONFIG),
        secret=None,
        catalog_secret="the-catalog-password",
        created_by=_user(db_session).id,
        secret_store=store,
    )


def test_update_empty_secret_cannot_satisfy_the_redirect_guard(db_session: Any) -> None:
    """`secret=""` used to read as "credential re-supplied" to the #1401 guard AND overwrite the
    stored credential with nothing — the API schema's `min_length=1` was the only thing in the
    way. The service now refuses it before the guard runs, so a move plus an empty string is
    neither a redirect nor a blanking.
    """
    store = FakeSecretStore()
    conn = _create(db_session, store)
    ref = conn.secret_ref
    assert ref is not None

    with pytest.raises(svc.EmptyCredentialError) as exc:
        svc.update_connection(
            db_session,
            conn.id,
            config={**_SF_CONFIG, "account": "attacker.us-east-1"},
            secret="",
            secret_store=store,
        )

    assert exc.value.detail == {"field": "secret"}
    db_session.refresh(conn)
    assert conn.config["account"] == _SF_CONFIG["account"]
    assert store.data[ref] == "p@ss"


def test_update_empty_catalog_secret_cannot_satisfy_the_redirect_guard(db_session: Any) -> None:
    store = FakeSecretStore()
    conn = _iceberg_with_catalog_secret(db_session, store)
    ref = conn.config["catalog_secret_name"]

    with pytest.raises(svc.EmptyCredentialError) as exc:
        svc.update_connection(
            db_session,
            conn.id,
            config={**_ICEBERG_SQL_CONFIG, "catalog_uri": "sqlite:///moved.db"},
            catalog_secret="",
            secret_store=store,
        )

    assert exc.value.detail == {"field": "catalog_secret"}
    db_session.refresh(conn)
    assert conn.config["catalog_uri"] == _ICEBERG_SQL_CONFIG["catalog_uri"]
    assert store.data[ref] == "the-catalog-password"


def test_update_empty_secret_does_not_blank_the_stored_credential(db_session: Any) -> None:
    """No move at all — the plain blanking half, which the guard never covered."""
    store = FakeSecretStore()
    conn = _create(db_session, store)
    ref = conn.secret_ref
    assert ref is not None

    with pytest.raises(svc.EmptyCredentialError):
        svc.update_connection(db_session, conn.id, secret="", secret_store=store)
    with pytest.raises(svc.EmptyCredentialError):
        svc.update_connection(db_session, conn.id, name="renamed", secret="", secret_store=store)

    db_session.refresh(conn)
    assert store.data[ref] == "p@ss"
    assert conn.name == "finance-dev"


def test_update_omitted_secret_is_still_not_a_rotation(db_session: Any) -> None:
    """`None` keeps meaning "not supplied" — the floor must not widen into "always required"."""
    store = FakeSecretStore()
    conn = _create(db_session, store)
    ref = conn.secret_ref
    assert ref is not None
    svc.update_connection(db_session, conn.id, name="renamed", secret=None, secret_store=store)
    assert store.data[ref] == "p@ss"


def test_create_empty_secret_is_refused_and_persists_nothing(db_session: Any) -> None:
    store = FakeSecretStore()
    with pytest.raises(svc.EmptyCredentialError) as exc:
        _create(db_session, store, secret="")
    assert exc.value.detail == {"field": "secret"}
    assert store.data == {}
    assert db_session.scalar(select(func.count()).select_from(Connection)) == 0


def test_create_empty_catalog_secret_is_refused(db_session: Any) -> None:
    store = FakeSecretStore()
    with pytest.raises(svc.EmptyCredentialError) as exc:
        svc.create_connection(
            db_session,
            name="harness-iceberg",
            conn_type="iceberg",
            env="dev",
            config=dict(_ICEBERG_SQL_CONFIG),
            secret=None,
            catalog_secret="",
            created_by=_user(db_session).id,
            secret_store=store,
        )
    assert exc.value.detail == {"field": "catalog_secret"}
    assert store.data == {}


def test_reauth_empty_secret_is_refused_and_keeps_the_stored_credential(
    db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = FakeSecretStore()
    conn = _create(db_session, store)
    ref = conn.secret_ref
    assert ref is not None
    adapter = _PassAdapter()
    monkeypatch.setattr(svc, "get_connection_adapter", lambda t: adapter)

    with pytest.raises(svc.EmptyCredentialError):
        svc.reauth_connection(db_session, conn.id, secret="", secret_store=store)

    assert store.data[ref] == "p@ss"


def test_whitespace_secret_is_a_value_not_an_omission(db_session: Any) -> None:
    """The floor matches the API schema (`min_length=1`) exactly: only `""` is rejected."""
    store = FakeSecretStore()
    conn = _create(db_session, store)
    ref = conn.secret_ref
    assert ref is not None
    svc.update_connection(db_session, conn.id, secret=" ", secret_store=store)
    assert store.data[ref] == " "


# ────────── delete removes the catalog secret too (#372/#1059 convention) ───────


def test_delete_removes_the_catalog_secret_alongside_the_primary(db_session: Any) -> None:
    store = FakeSecretStore()
    conn = svc.create_connection(
        db_session,
        name="harness-iceberg",
        conn_type="iceberg",
        env="dev",
        config=dict(_ICEBERG_SQL_CONFIG),
        secret="storage-key",
        catalog_secret="catalog-pw",
        created_by=_user(db_session).id,
        secret_store=store,
    )
    catalog_ref = conn.config["catalog_secret_name"]
    primary_ref = conn.secret_ref
    assert catalog_ref in store.data and primary_ref in store.data

    svc.delete_connection(db_session, conn.id, secret_store=store, actor_id=_author_of(conn))

    assert primary_ref not in store.data
    assert catalog_ref not in store.data  # #1181: was previously left orphaned


def test_delete_without_a_catalog_secret_does_not_choke(db_session: Any) -> None:
    """A connection with no second credential (the common case) must delete
    exactly as it always has — no `catalog_secret_name` key to even look for.
    """
    store = FakeSecretStore()
    conn = _create(db_session, store)  # plain snowflake, no catalog_secret
    svc.delete_connection(db_session, conn.id, secret_store=store, actor_id=_author_of(conn))
    assert db_session.scalars(select(Connection)).all() == []


# ────────── draft test 422s for an unsupported type too (#1116 path symmetry) ───


def test_draft_test_catalog_secret_unsupported_type_raises_config_invalid(
    db_session: Any,
) -> None:
    """`test_draft_connection` must reject a `catalog_secret` for a type with no
    `catalog_secret_name` field exactly like `create_connection` does — a draft
    is nothing MORE permissive than a real create just because nothing persists.
    """
    with pytest.raises(ConnectionConfigInvalidError):
        svc.test_draft_connection(
            "snowflake",
            env="dev",
            config=dict(_SF_CONFIG),
            secret="p@ss",
            catalog_secret="should-422",
            secret_store=FakeSecretStore(),
        )


# ───────────────────────── version history ─────────────────────────


def _versions(db_session: Any, conn_id: uuid.UUID) -> list[ConnectionVersion]:
    return list(
        db_session.scalars(
            select(ConnectionVersion)
            .where(ConnectionVersion.connection_id == conn_id)
            .order_by(ConnectionVersion.version_no)
        )
    )


def test_create_records_v1_snapshot(db_session: Any) -> None:
    user = _user(db_session)
    conn = _create(db_session, FakeSecretStore(), user=user)
    versions = _versions(db_session, conn.id)
    assert len(versions) == 1
    v1 = versions[0]
    assert v1.version_no == 1
    assert v1.name == conn.name
    assert v1.type == conn.type
    assert v1.env == conn.env
    assert v1.config == conn.config
    assert v1.changed_by == user.id


def test_snapshot_omits_credential(db_session: Any) -> None:
    """The secret must never be copied into history — only non-secret config."""
    conn = _create(db_session, FakeSecretStore(), secret="super-secret")
    v1 = _versions(db_session, conn.id)[0]
    # the snapshot has no secret column at all; the live value never leaks into it
    assert "super-secret" not in str(v1.config)
    assert not hasattr(v1, "secret_ref")


def test_update_name_or_config_records_new_version(db_session: Any) -> None:
    actor = _user(db_session)
    conn = _create(db_session, FakeSecretStore(), user=actor)
    svc.update_connection(
        db_session,
        conn.id,
        name="renamed",
        config={**_SF_CONFIG, "warehouse": "WH_BIG"},
        secret_store=FakeSecretStore(),
        skip_test=True,
        actor_id=actor.id,
    )
    versions = _versions(db_session, conn.id)
    assert [v.version_no for v in versions] == [1, 2]
    assert versions[1].name == "renamed"
    assert versions[1].config["warehouse"] == "WH_BIG"
    assert versions[1].changed_by == actor.id


def test_secret_only_update_records_no_version(db_session: Any) -> None:
    """Credential rotation is not config history — no new snapshot (mirrors reauth)."""
    conn = _create(db_session, FakeSecretStore())
    store = FakeSecretStore()
    store.set(str(conn.secret_ref), "old")
    svc.update_connection(db_session, conn.id, secret="rotated", secret_store=store)
    assert [v.version_no for v in _versions(db_session, conn.id)] == [1]  # still just the create


# ───────────────────────── version redaction (#685) ─────────────────


def _edit_twice(db_session: Any, actor: User) -> Connection:
    """v1 carries the mistakenly pasted value, v2 edits it out, v3 is another edit."""
    conn = _create(
        db_session, FakeSecretStore(), user=actor, config={**_SF_CONFIG, "role": "LEAKED"}
    )
    for role in ("DQ_ROLE", "DQ_ROLE_2"):
        svc.update_connection(
            db_session,
            conn.id,
            config={**_SF_CONFIG, "role": role},
            secret_store=FakeSecretStore(),
            skip_test=True,
            actor_id=actor.id,
        )
    return conn


def _redaction_events(db_session: Any, conn_id: uuid.UUID) -> list[AuditEvent]:
    db_session.expire_all()
    return list(
        db_session.scalars(
            select(AuditEvent).where(
                AuditEvent.action == "connection.version_redact", AuditEvent.entity_id == conn_id
            )
        )
    )


def test_redact_version_empties_config_stamps_the_row_and_keeps_it(db_session: Any) -> None:
    actor = _user(db_session)
    conn = _edit_twice(db_session, actor)

    out = svc.redact_connection_version(db_session, conn.id, 1, actor_id=actor.id)

    assert out.redacted is True
    assert out.redacted_at is not None and out.redacted_by == actor.id
    assert out.redacted_by_name == actor.email
    assert out.config == {}
    versions = _versions(db_session, conn.id)
    # The history keeps its shape: three rows, the other two untouched.
    assert [v.version_no for v in versions] == [1, 2, 3]
    assert versions[0].name == conn.name and versions[0].changed_by == actor.id
    assert [v.redacted for v in versions] == [True, False, False]
    assert versions[1].config["role"] == "DQ_ROLE"


def test_redact_version_audits_which_version_never_what_it_held(db_session: Any) -> None:
    actor = _user(db_session)
    conn = _edit_twice(db_session, actor)
    svc.redact_connection_version(db_session, conn.id, 1, actor_id=actor.id)

    events = _redaction_events(db_session, conn.id)
    assert len(events) == 1
    assert events[0].actor_user_id == actor.id
    assert events[0].after is not None
    assert events[0].after["version_nos"] == [1]
    assert events[0].before is None
    assert "LEAKED" not in str(events[0].after) and "config" not in events[0].after


def test_redact_version_refuses_the_current_version(db_session: Any) -> None:
    actor = _user(db_session)
    conn = _edit_twice(db_session, actor)
    with pytest.raises(svc.ConnectionVersionIsCurrentError):
        svc.redact_connection_version(db_session, conn.id, 3, actor_id=actor.id)
    assert not any(v.redacted for v in _versions(db_session, conn.id))
    assert _redaction_events(db_session, conn.id) == []


def test_redact_version_unknown_version_and_connection_404(db_session: Any) -> None:
    actor = _user(db_session)
    conn = _edit_twice(db_session, actor)
    with pytest.raises(svc.ConnectionVersionNotFoundError):
        svc.redact_connection_version(db_session, conn.id, 99, actor_id=actor.id)
    with pytest.raises(svc.ConnectionNotFoundError):
        svc.redact_connection_version(db_session, uuid.uuid4(), 1, actor_id=actor.id)


def test_redact_version_twice_is_a_no_op_not_re_audited(db_session: Any) -> None:
    """A retried DELETE (dropped response, proxy retry) must not read as a failure."""
    actor = _user(db_session)
    conn = _edit_twice(db_session, actor)
    first = svc.redact_connection_version(db_session, conn.id, 1, actor_id=actor.id)
    stamped = first.redacted_at
    again = svc.redact_connection_version(db_session, conn.id, 1, actor_id=actor.id)
    assert again.redacted and again.redacted_at == stamped
    assert len(_redaction_events(db_session, conn.id)) == 1


def test_redact_all_versions_spares_the_current_one_and_audits_once(db_session: Any) -> None:
    actor = _user(db_session)
    conn = _edit_twice(db_session, actor)
    svc.redact_connection_version(db_session, conn.id, 1, actor_id=actor.id)

    assert svc.redact_connection_versions(db_session, conn.id, actor_id=actor.id) == [2]
    assert [v.redacted for v in _versions(db_session, conn.id)] == [True, True, False]
    events = _redaction_events(db_session, conn.id)
    assert sorted(e.after["version_nos"] for e in events if e.after) == [[1], [2]]
    # Nothing left to do: no row changes, no audit event.
    assert svc.redact_connection_versions(db_session, conn.id, actor_id=actor.id) == []
    assert len(_redaction_events(db_session, conn.id)) == 2


def test_noop_update_records_no_version(db_session: Any) -> None:
    """A PATCH that re-sends the current name/config (no net change) must not mint
    a duplicate version — `is_modified` reports no change.
    """
    conn = _create(db_session, FakeSecretStore())
    svc.update_connection(
        db_session,
        conn.id,
        name=conn.name,  # unchanged
        config=dict(conn.config),  # equal value
        secret_store=FakeSecretStore(),
    )
    assert [v.version_no for v in _versions(db_session, conn.id)] == [1]


def test_create_without_secret_still_snapshots_v1(db_session: Any) -> None:
    """The credential-less create path still records v1 (conn.id is flushed before
    the snapshot regardless of whether a secret is written).
    """
    conn = _create(db_session, FakeSecretStore(), secret=None, skip_test=True)
    versions = _versions(db_session, conn.id)
    assert [v.version_no for v in versions] == [1]
    assert versions[0].connection_id == conn.id


def test_list_connection_versions_newest_first_with_author(db_session: Any) -> None:
    actor = _user(db_session)
    conn = _create(db_session, FakeSecretStore(), user=actor)
    svc.update_connection(
        db_session, conn.id, name="v2", secret_store=FakeSecretStore(), actor_id=actor.id
    )
    versions = svc.list_connection_versions(db_session, conn.id)
    assert [v.version_no for v in versions] == [2, 1]  # newest first
    assert versions[0].changed_by_name == actor.email  # eager-loaded author


def test_list_connection_versions_unknown_connection_404(db_session: Any) -> None:
    with pytest.raises(ConnectionNotFoundError):
        svc.list_connection_versions(db_session, uuid.uuid4())


def test_delete_connection_cascades_versions(db_session: Any) -> None:
    """Cascade delete is accepted policy — history is not retained past deletion."""
    conn = _create(db_session, FakeSecretStore())
    assert len(_versions(db_session, conn.id)) == 1
    svc.delete_connection(
        db_session, conn.id, secret_store=FakeSecretStore(), actor_id=_author_of(conn)
    )
    assert _versions(db_session, conn.id) == []


# ───────────────────── datasource health (#954) ─────────────────────


def _run_on(
    db_session: Any,
    conn: Connection,
    *,
    status: str,
    reason: str | None = None,
    minutes_ago: int = 0,
    suite: Suite | None = None,
) -> Run:
    """One run against a suite on `conn`, at an EXPLICIT time."""
    suite = suite or db_session.scalars(select(Suite).where(Suite.connection_id == conn.id)).first()
    if suite is None:
        suite = Suite(
            name=f"s-{uuid.uuid4().hex[:6]}",
            connection_id=conn.id,
            created_by=conn.created_by,
        )
        db_session.add(suite)
        db_session.flush()
    run = Run(suite_id=suite.id, status=status, failure_reason=reason)
    db_session.add(run)
    db_session.flush()
    run.created_at = datetime.now(UTC) - timedelta(minutes=minutes_ago)
    db_session.flush()
    return run


def test_datasource_health_reports_a_failure_streak(db_session: Any) -> None:
    """A dead credential fails every run — the connection must say so (#954)."""
    conn = _create(db_session, FakeSecretStore())
    for age in (2, 1, 0):
        _run_on(
            db_session,
            conn,
            status="failed",
            reason="The datasource rejected the credentials.",
            minutes_ago=age,
        )
    db_session.commit()

    health = svc.datasource_health(db_session, [conn.id])[conn.id]
    assert health.consecutive_failures == 3
    assert health.reason == "The datasource rejected the credentials."
    assert health.last_run_at is not None


def test_datasource_health_streak_resets_after_one_success(db_session: Any) -> None:
    """The streak counts LEADING failures, so one good run clears it."""
    conn = _create(db_session, FakeSecretStore())
    _run_on(db_session, conn, status="failed", reason="old failure", minutes_ago=3)
    _run_on(db_session, conn, status="failed", reason="old failure", minutes_ago=2)
    _run_on(db_session, conn, status="succeeded", minutes_ago=1)  # most recent
    db_session.commit()

    health = svc.datasource_health(db_session, [conn.id])[conn.id]
    assert health.consecutive_failures == 0
    assert health.reason is None


def test_datasource_health_omits_a_connection_with_no_runs(db_session: Any) -> None:
    """No runs is UNKNOWN, not healthy — absent from the mapping so the UI cannot
    render it as a green tick (the rule the poll-health columns already carry).
    """
    conn = _create(db_session, FakeSecretStore())
    db_session.commit()
    assert svc.datasource_health(db_session, [conn.id]) == {}


def test_datasource_health_is_one_query_for_many_connections(db_session: Any) -> None:
    """Batched, not per-connection — the N+1 shape #947 just removed elsewhere."""
    from sqlalchemy import event

    conns = [_create(db_session, FakeSecretStore(), name=f"c{i}") for i in range(4)]
    for conn in conns:
        _run_on(db_session, conn, status="failed", reason="boom")
    db_session.commit()
    # Materialise the ids BEFORE recording: reading `.id` off post-commit expired objects issues
    # refresh SELECTs that are the test's own doing, not the function's.
    ids = [c.id for c in conns]

    statements: list[str] = []

    def _record(_conn: Any, _cursor: Any, statement: str, *_rest: Any) -> None:
        statements.append(statement)

    event.listen(db_session.bind, "before_cursor_execute", _record)
    try:
        health = svc.datasource_health(db_session, ids)
    finally:
        event.remove(db_session.bind, "before_cursor_execute", _record)

    assert len(health) == 4
    # Count the HEALTH query specifically (its lateral alias is unmistakable), not session
    # bookkeeping like SAVEPOINTs.
    health_queries = [s for s in statements if "recent_runs" in s.lower()]
    assert len(health_queries) == 1, f"expected one batched query, issued {len(health_queries)}"


def test_datasource_health_a_cancelled_run_does_not_clear_the_streak(db_session: Any) -> None:
    """Only a SUCCEEDED run proves the connection works (#954 review finding)."""
    conn = _create(db_session, FakeSecretStore())
    _run_on(db_session, conn, status="failed", reason="creds rejected", minutes_ago=3)
    _run_on(db_session, conn, status="failed", reason="creds rejected", minutes_ago=2)
    _run_on(db_session, conn, status="cancelled", minutes_ago=1)  # newest, not a success
    db_session.commit()

    health = svc.datasource_health(db_session, [conn.id])[conn.id]
    assert health.consecutive_failures == 2
    assert health.reason == "creds rejected"


def test_datasource_health_an_in_flight_run_does_not_clear_the_streak(db_session: Any) -> None:
    """Same rule for a run that simply hasn't finished yet."""
    conn = _create(db_session, FakeSecretStore())
    _run_on(db_session, conn, status="failed", reason="creds rejected", minutes_ago=2)
    _run_on(db_session, conn, status="running", minutes_ago=1)
    db_session.commit()

    assert svc.datasource_health(db_session, [conn.id])[conn.id].consecutive_failures == 1


# ── #998: per-suite streaks, rolled up ───────────────────────────────────────


def _suite_on(db_session: Any, conn: Connection, name: str) -> Suite:
    suite = Suite(name=name, connection_id=conn.id, created_by=conn.created_by)
    db_session.add(suite)
    db_session.flush()
    return suite


def test_one_broken_suite_does_not_badge_a_working_connection(db_session: Any) -> None:
    """The #998 false positive, pinned."""
    conn = _create(db_session, FakeSecretStore())
    broken = _suite_on(db_session, conn, "broken-hourly")
    healthy = _suite_on(db_session, conn, "healthy-daily")
    # The broken suite runs often and fills the head of any shared window…
    for age in range(0, 10):
        _run_on(
            db_session, conn, status="failed", reason="bad check", minutes_ago=age, suite=broken
        )
    # …while the healthy one succeeded, less recently.
    _run_on(db_session, conn, status="succeeded", minutes_ago=600, suite=healthy)
    db_session.commit()

    health = svc.datasource_health(db_session, [conn.id])[conn.id]

    assert health.consecutive_failures == 0, "a reachable connection must not read as dead"
    assert health.reason is None
    assert health.last_run_at is not None  # still "known", just not degraded


def test_a_connection_is_degraded_only_when_every_suite_is_failing(db_session: Any) -> None:
    """The true positive: a dead credential fails every suite on the connection."""
    conn = _create(db_session, FakeSecretStore())
    a = _suite_on(db_session, conn, "suite-a")
    b = _suite_on(db_session, conn, "suite-b")
    for age in (2, 1, 0):
        _run_on(
            db_session, conn, status="failed", reason="creds rejected", minutes_ago=age, suite=a
        )
    for age in (5, 4):
        _run_on(
            db_session, conn, status="failed", reason="creds rejected", minutes_ago=age, suite=b
        )
    db_session.commit()

    health = svc.datasource_health(db_session, [conn.id])[conn.id]

    # The MINIMUM across suites — the strongest claim true of all of them
    # ("every suite has failed at least twice running"), not the loudest one.
    assert health.consecutive_failures == 2
    assert health.reason == "creds rejected"


def test_a_busy_suite_cannot_crowd_a_quiet_one_out_of_the_window(db_session: Any) -> None:
    """Each suite gets its OWN window (#998 AC 2)."""
    conn = _create(db_session, FakeSecretStore())
    noisy = _suite_on(db_session, conn, "noisy")
    quiet = _suite_on(db_session, conn, "quiet")
    for age in range(0, 25):
        _run_on(db_session, conn, status="failed", reason="bad check", minutes_ago=age, suite=noisy)
    _run_on(db_session, conn, status="succeeded", minutes_ago=999, suite=quiet)
    db_session.commit()

    assert svc.datasource_health(db_session, [conn.id])[conn.id].consecutive_failures == 0


# ── #1024: NULL expiry must mean one thing ───────────────────────────────────


def test_checked_at_is_stamped_even_when_there_is_no_readable_expiry(db_session: Any) -> None:
    """The whole point. A Snowflake PAT states no expiry, so `credential_expires_at`
    stays NULL — but "we looked and there is none" must be distinguishable from
    "nobody has looked", or the absence of a warning reads as reassurance.
    """
    conn = _create(db_session, FakeSecretStore())  # a type with no readable expiry

    assert conn.credential_expires_at is None
    assert conn.credential_expiry_checked_at is not None


def test_a_connection_written_before_the_feature_reads_as_unchecked(db_session: Any) -> None:
    """Prod's actual state after the 2026-07-26 deploy: rows whose secret predates
    #838. They must NOT claim to have been checked — the migration deliberately
    does not backfill, because stamping "checked" for rows nobody read would
    assert exactly the thing this column exists to distinguish.
    """
    conn = _create(db_session, FakeSecretStore())
    conn.credential_expiry_checked_at = None  # simulate a pre-feature row
    db_session.commit()

    assert conn.credential_expires_at is None
    assert conn.credential_expiry_checked_at is None


def test_renaming_a_connection_never_moves_its_secret_ref(
    db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """THE invariant of readable names, and the one the suite could not express."""
    store = FakeSecretStore()
    conn = _create(db_session, store)
    original_ref = conn.secret_ref
    assert original_ref is not None

    # Rename so the GENERATED name would now differ from the stored one.
    svc.update_connection(db_session, conn.id, name="Renamed Warehouse", secret_store=store)
    would_be = connection_secret_ref(
        connection_id=conn.id, env=conn.env, name="Renamed Warehouse", conn_type=conn.type
    )
    assert would_be != original_ref, "test is vacuous unless the generated name moved"
    assert conn.secret_ref == original_ref, "a rename must not move the stored ref"

    # Rotating afterwards must write to the ORIGINAL key, not the recomputed one.
    # reauth probes the datasource; stub it so this asserts the ref, not the network.
    class _PassAdapter:
        def validate_config(self, raw: dict[str, Any]) -> Any:
            return None

        def test(self, raw: dict[str, Any], secret: str) -> None:
            return None

    monkeypatch.setattr(svc, "get_connection_adapter", lambda t: _PassAdapter())
    svc.reauth_connection(db_session, conn.id, secret="rotated", secret_store=store)
    db_session.refresh(conn)
    assert conn.secret_ref == original_ref
    assert store.data[original_ref] == "rotated"
    assert would_be not in store.data, "rotation wrote to a second, orphaned key"


# ────────── a Trino connection's secret is required per auth mode (#1685) ────────

_TRINO: dict[str, Any] = {"host": "trino.internal", "catalog": "hive", "user": "dq_reader"}
_TRINO_OPEN: dict[str, Any] = {**_TRINO, "auth_type": "none", "sslmode": "disable"}


def _trino(
    db_session: Any, store: FakeSecretStore, *, config: dict[str, Any], secret: str | None
) -> Connection:
    return svc.create_connection(
        db_session,
        name=f"lake-{uuid.uuid4().hex[:6]}",
        conn_type="trino",
        env="dev",
        config=dict(config),
        secret=secret,
        created_by=_user(db_session).id,
        secret_store=store,
    )


def test_a_trino_connection_that_authenticates_needs_its_secret_at_create(db_session: Any) -> None:
    store = FakeSecretStore()
    with pytest.raises(svc.ConnectionConfigInvalidError) as exc:
        _trino(db_session, store, config=_TRINO, secret=None)
    assert exc.value.detail["required"] == ["secret"]
    # Without authentication there is nothing to store.
    assert _trino(db_session, store, config=_TRINO_OPEN, secret=None).secret_ref is None


# ────────── a GCS connection's secret is required per auth mode (#1683) ────────

_GCS_KEYED: dict[str, Any] = {"bucket": "landing", "auth_type": "service_account_key"}
_GCS_PUBLIC: dict[str, Any] = {"bucket": "public-data", "auth_type": "anonymous"}


def test_a_gcs_connection_that_authenticates_needs_its_key_file_at_create(db_session: Any) -> None:
    store = FakeSecretStore()
    with pytest.raises(svc.ConnectionConfigInvalidError) as exc:
        svc.create_connection(
            db_session,
            name="gcs-landing",
            conn_type="gcs",
            env="dev",
            config=dict(_GCS_KEYED),
            secret=None,
            created_by=_user(db_session).id,
            secret_store=store,
        )
    assert exc.value.detail["required"] == ["secret"]
    public = svc.create_connection(
        db_session,
        name="gcs-public",
        conn_type="gcs",
        env="dev",
        config=dict(_GCS_PUBLIC),
        secret=None,
        created_by=_user(db_session).id,
        secret_store=store,
    )
    assert public.secret_ref is None and store.data == {}


def test_switching_to_password_auth_without_a_password_is_refused(db_session: Any) -> None:
    store = FakeSecretStore()
    conn = _trino(db_session, store, config=_TRINO_OPEN, secret=None)
    with pytest.raises(svc.ConnectionConfigInvalidError):
        svc.update_connection(db_session, conn.id, config=dict(_TRINO), secret_store=store)
    updated = svc.update_connection(
        db_session, conn.id, config=dict(_TRINO), secret="pw", secret_store=store
    )
    assert updated.secret_ref is not None and "auth_type" not in updated.config  # the default


def test_a_stored_password_is_never_re_sent_as_a_bearer_token(db_session: Any) -> None:
    store = FakeSecretStore()
    conn = _trino(db_session, store, config=_TRINO, secret="pw")
    with pytest.raises(svc.CredentialRedirectError) as exc:
        svc.update_connection(
            db_session, conn.id, config={**_TRINO, "auth_type": "jwt"}, secret_store=store
        )
    assert exc.value.detail["fields"] == ["auth_type"]
    # Trusting another CA moves the credential just as surely as another host.
    with pytest.raises(svc.CredentialRedirectError):
        svc.update_connection(
            db_session,
            conn.id,
            config={**_TRINO, "ca_bundle": self_signed_ca_pem()},
            secret_store=store,
        )


def test_dropping_authentication_sends_the_stored_secret_nowhere(db_session: Any) -> None:
    store = FakeSecretStore()
    conn = _trino(db_session, store, config=_TRINO, secret="pw")
    updated = svc.update_connection(
        db_session, conn.id, config=dict(_TRINO_OPEN), secret_store=store
    )
    assert updated.config["auth_type"] == "none"


_DBT_ADLS = {"project_name": "p", "artifacts_uri": "adls://acct/raw", "jobs": ["dbt"]}
_DBT_SP = {
    **_DBT_ADLS,
    "auth_type": "service_principal",
    "tenant_id": "11111111-1111-1111-1111-111111111111",
    "client_id": "22222222-2222-2222-2222-222222222222",
}


def _dbt(db_session: Any, store: FakeSecretStore, *, config: dict[str, Any], secret: Any) -> Any:
    return svc.create_connection(
        db_session,
        name=f"dbt-{uuid.uuid4().hex[:6]}",
        conn_type="dbt",
        env="dev",
        config=dict(config),
        secret=secret,
        created_by=_user(db_session).id,
        secret_store=store,
    )


def test_a_dbt_service_principal_needs_its_secret_at_create(db_session: Any) -> None:
    """Every poll would otherwise fail: a service principal cannot authenticate without it."""
    store = FakeSecretStore()
    with pytest.raises(svc.ConnectionConfigInvalidError) as exc:
        _dbt(db_session, store, config=_DBT_SP, secret=None)
    assert exc.value.detail["required"] == ["secret"]
    # A key-mode ADLS project may still read a public container anonymously.
    assert _dbt(db_session, store, config=_DBT_ADLS, secret=None).secret_ref is None


def test_switching_dbt_to_a_service_principal_without_its_secret_is_refused(
    db_session: Any,
) -> None:
    store = FakeSecretStore()
    conn = _dbt(db_session, store, config=_DBT_ADLS, secret=None)
    with pytest.raises(svc.ConnectionConfigInvalidError):
        svc.update_connection(db_session, conn.id, config=dict(_DBT_SP), secret_store=store)


class _KnownLimitationAdapter(_PassAdapter):
    """An adapter that recognised the failure and said why in DataQ's own words (#1679)."""

    def test(self, raw: dict[str, Any], secret: str, **_: Any) -> None:
        from backend.app.datasources.generic_sql import KnownDatasourceLimitationError

        try:
            raise RuntimeError("driver text with host=secret-host;pwd=hunter2")
        except RuntimeError as exc:
            raise KnownDatasourceLimitationError("Use the ODBC driver lane instead.") from exc


def test_a_dataq_authored_failure_reason_reaches_the_client(
    db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A SAFE message is shown (a known limitation and its fix); the driver text never is."""
    store = FakeSecretStore()
    conn = _create(db_session, store)
    monkeypatch.setattr(svc, "get_connection_adapter", lambda t: _KnownLimitationAdapter())
    with pytest.raises(ConnectionTestFailedError) as saved:
        svc.test_connection(db_session, conn.id, secret_store=store)
    assert saved.value.message == "connection test failed: Use the ODBC driver lane instead."
    with pytest.raises(ConnectionTestFailedError) as draft:
        svc.test_draft_connection(
            "snowflake",
            env="dev",
            config=dict(_SF_CONFIG),
            secret="p@ss",
            secret_store=store,
        )
    assert draft.value.message == "connection test failed: Use the ODBC driver lane instead."
    for exc in (saved.value, draft.value):
        assert "hunter2" not in str(exc) and "secret-host" not in str(exc)


def test_an_unrecognised_failure_still_says_only_that_it_failed(
    db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = FakeSecretStore()
    conn = _create(db_session, store)
    monkeypatch.setattr(svc, "get_connection_adapter", lambda t: _FailAdapter())
    with pytest.raises(ConnectionTestFailedError) as excinfo:
        svc.test_connection(db_session, conn.id, secret_store=store)
    assert excinfo.value.message == "connection test failed"
