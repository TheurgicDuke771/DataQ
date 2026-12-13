"""Orchestration-poll health becomes a fact about the connection (#828)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from backend.app.db.models import Connection, User
from backend.app.services import orchestration_service
from backend.tests.support.fake_secret_store import FakeSecretStore


def _dbt_connection(db_session: Any) -> Connection:
    return _connection(
        db_session,
        "dbt",
        {"project_name": "p", "artifacts_uri": "adls://a/raw", "jobs": ["dbt"]},
    )


def _connection(db_session: Any, type_: str, config: dict[str, Any]) -> Connection:
    user = User(aad_object_id=uuid.uuid4().hex, email=f"u-{uuid.uuid4().hex[:8]}@ex")
    db_session.add(user)
    db_session.flush()
    conn = Connection(
        name=f"{type_}-{uuid.uuid4().hex[:8]}",
        type=type_,
        env="dev",
        config=config,
        secret_ref="conn-x",
        created_by=user.id,
    )
    db_session.add(conn)
    db_session.commit()
    return conn


class TestFailureBecomesVisible:
    def test_a_failed_poll_is_recorded_on_the_connection(self, db_session: Any) -> None:
        conn = _dbt_connection(db_session)
        assert conn.consecutive_poll_failures == 0
        assert conn.last_poll_error is None

        orchestration_service.record_poll_failure(
            db_session, connection_id=conn.id, exc=PermissionError("AuthenticationFailed")
        )

        db_session.refresh(conn)
        assert conn.consecutive_poll_failures == 1
        assert conn.last_poll_error  # a classified reason is present
        assert conn.last_polled_at is not None

    def test_consecutive_failures_accumulate(self, db_session: Any) -> None:
        # The counter, not a boolean — it is what lets the UI say "failing for ~6 days"
        # rather than just "failing", and what an alert threshold would ride on.
        conn = _dbt_connection(db_session)
        for _ in range(3):
            orchestration_service.record_poll_failure(
                db_session, connection_id=conn.id, exc=RuntimeError("boom")
            )
        db_session.refresh(conn)
        assert conn.consecutive_poll_failures == 3

    def test_a_success_clears_the_streak(self, db_session: Any) -> None:
        conn = _dbt_connection(db_session)
        orchestration_service.record_poll_failure(
            db_session, connection_id=conn.id, exc=RuntimeError("boom")
        )
        orchestration_service.record_poll_success(db_session, connection=conn)

        db_session.refresh(conn)
        assert conn.consecutive_poll_failures == 0
        assert conn.last_poll_error is None
        assert conn.last_polled_at is not None

    def test_a_connection_deleted_mid_sweep_does_not_explode(self, db_session: Any) -> None:
        # The poll iterates a snapshot of connections; one can be deleted underneath it.
        orchestration_service.record_poll_failure(
            db_session, connection_id=uuid.uuid4(), exc=RuntimeError("boom")
        )  # must be a no-op, not an AttributeError


class TestTheStoredReasonCannotLeakACredential:
    """The column is served by the API and rendered in the UI — raw exception text is
    not safe to put there. The real failure carried the SAS query string.
    """

    @pytest.mark.parametrize(
        "secret",
        [
            "sig=abc123DEADBEEF%2Fxyz",  # an ADLS SAS signature
            "postgresql://user:hunter2@host/db",  # a DSN with a password
            "Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig",  # a token
        ],
    )
    def test_the_secret_never_reaches_the_column(self, db_session: Any, secret: str) -> None:
        conn = _dbt_connection(db_session)
        # Exactly the shape of the real prod failure: the credential is IN the message.
        exc = PermissionError(
            f"AuthenticationFailed: Server failed to authenticate the request. {secret}"
        )

        orchestration_service.record_poll_failure(db_session, connection_id=conn.id, exc=exc)

        db_session.refresh(conn)
        stored = conn.last_poll_error or ""
        assert secret not in stored
        assert "hunter2" not in stored
        assert "sig=" not in stored
        assert len(stored) <= 512  # and it always fits the column

    def test_the_reason_is_still_useful(self, db_session: Any) -> None:
        # Redaction must not reduce it to nothing — an operator has to be able to act.
        conn = _dbt_connection(db_session)
        orchestration_service.record_poll_failure(
            db_session, connection_id=conn.id, exc=PermissionError("AuthenticationFailed")
        )
        db_session.refresh(conn)
        assert conn.last_poll_error
        assert len(conn.last_poll_error) > 3


class TestTheLineageEmptyStateStopsLying:
    def test_a_failing_dbt_poll_surfaces_as_a_failing_lineage_source(self, db_session: Any) -> None:
        from backend.app.services.asset_view_service import failing_lineage_sources

        conn = _dbt_connection(db_session)
        assert failing_lineage_sources(db_session) == []  # healthy → nothing to say

        orchestration_service.record_poll_failure(
            db_session, connection_id=conn.id, exc=PermissionError("AuthenticationFailed")
        )

        failing = failing_lineage_sources(db_session)
        assert len(failing) == 1
        assert failing[0].connection_id == conn.id
        assert failing[0].consecutive_failures == 1
        # This is what stops the UI rendering "No lineage recorded" over a broken pipe.

    @pytest.mark.parametrize("reads_manifests", [False, True])
    def test_a_provider_is_a_lineage_source_exactly_when_it_can_read_a_manifest(
        self, db_session: Any, monkeypatch: pytest.MonkeyPatch, reads_manifests: bool
    ) -> None:
        from backend.app.orchestration.airflow import AirflowProvider
        from backend.app.services.asset_view_service import failing_lineage_sources

        if reads_manifests:
            monkeypatch.setattr(
                AirflowProvider, "read_manifest", lambda *_args: None, raising=False
            )
        conn = _connection(db_session, "airflow", {"base_url": "https://airflow.example.com"})
        orchestration_service.record_poll_failure(
            db_session, connection_id=conn.id, exc=RuntimeError("boom")
        )

        reported = [source.connection_id for source in failing_lineage_sources(db_session)]
        assert reported == ([conn.id] if reads_manifests else [])

    def test_a_recovered_source_stops_being_reported(self, db_session: Any) -> None:
        from backend.app.services.asset_view_service import failing_lineage_sources

        conn = _dbt_connection(db_session)
        orchestration_service.record_poll_failure(
            db_session, connection_id=conn.id, exc=RuntimeError("boom")
        )
        assert failing_lineage_sources(db_session)

        orchestration_service.record_poll_success(db_session, connection=conn)
        assert failing_lineage_sources(db_session) == []


class TestThePollWritesHealth:
    """The wiring: the beat task must actually call the bookkeeping, and a bookkeeping
    error must never take down the sweep it is reporting on.
    """

    def test_a_raising_provider_marks_the_connection_unhealthy(
        self, db_session: Any, monkeypatch: Any
    ) -> None:
        from backend.app.worker import tasks

        conn = _dbt_connection(db_session)

        class _Provider:
            provider = "dbt"
            resource_config_key = "project_name"

            def list_recent_runs(self, config: Any, secret: str, since: Any) -> Any:
                raise PermissionError("AuthenticationFailed: SAS expired sig=LEAKME")

        monkeypatch.setattr(tasks, "get_orchestration_provider", lambda _t: _Provider())

        summary = tasks._poll_orchestration_runs(
            db_session,
            secret_store=FakeSecretStore(default="secret"),
            lookback=timedelta(minutes=15),
            now=datetime.now(UTC),
        )

        assert summary["errors"] >= 1
        db_session.refresh(conn)
        # The regression this pins (#828 AC-4): the poll no longer just logs and shrugs.
        assert conn.consecutive_poll_failures == 1
        assert conn.last_poll_error
        assert "LEAKME" not in conn.last_poll_error


def _warehouse_connection(db_session: Any, conn_type: str = "snowflake") -> Connection:
    user = User(aad_object_id=uuid.uuid4().hex, email=f"u-{uuid.uuid4().hex[:8]}@x.io")
    db_session.add(user)
    db_session.flush()
    conn = Connection(
        name=f"{conn_type}-{uuid.uuid4().hex[:8]}",
        type=conn_type,
        env="dev",
        config={"account": "ACCT"} if conn_type == "snowflake" else {"workspace_url": "https://x"},
        secret_ref="ref",
        created_by=user.id,
    )
    db_session.add(conn)
    db_session.flush()
    return conn


class TestWarehouseLineageStatusStopsLying:
    """A degraded (view-level-only) or failing warehouse-lineage source must be
    surfaced so the graph isn't shown as complete + current (#858 slice 4).
    """

    def test_never_refreshed_source_is_not_listed(self, db_session: Any) -> None:
        from backend.app.services.asset_view_service import warehouse_lineage_status

        _warehouse_connection(db_session)  # no lineage state yet
        assert warehouse_lineage_status(db_session) == []

    def test_healthy_full_tier_source_is_not_listed(self, db_session: Any) -> None:
        from datetime import UTC, datetime

        from backend.app.services.asset_view_service import warehouse_lineage_status

        conn = _warehouse_connection(db_session)
        conn.lineage_last_refresh_at = datetime.now(UTC)
        # A healthy snapshot source has PRUNED (#1236) — without the marker this fixture
        # describes a connection that has never once removed a stale edge, which is a
        # reportable state in its own right, not the healthy one this test names.
        conn.lineage_last_authoritative_refresh_at = conn.lineage_last_refresh_at
        conn.lineage_last_tier = "snowflake_get_lineage"
        conn.lineage_degraded_reason = None
        conn.lineage_last_error = None
        db_session.flush()
        # refreshed, full tier, no error → nothing to warn about
        assert warehouse_lineage_status(db_session) == []

    def test_degraded_tier_is_surfaced(self, db_session: Any) -> None:
        from datetime import UTC, datetime

        from backend.app.services.asset_view_service import warehouse_lineage_status

        conn = _warehouse_connection(db_session)
        conn.lineage_last_refresh_at = datetime.now(UTC)
        conn.lineage_last_tier = "snowflake_object_dependencies"
        conn.lineage_degraded_reason = "view-level lineage only — richer tiers need Enterprise"
        db_session.flush()

        status = warehouse_lineage_status(db_session)
        assert len(status) == 1
        assert status[0].connection_id == conn.id
        assert status[0].degraded_reason is not None
        assert "view-level" in status[0].degraded_reason
        assert status[0].last_error is None

    def test_failing_refresh_is_surfaced_with_classified_error(self, db_session: Any) -> None:
        from datetime import UTC, datetime

        from backend.app.services.asset_view_service import warehouse_lineage_status

        conn = _warehouse_connection(db_session, "unity_catalog")
        conn.lineage_last_refresh_at = datetime.now(UTC)
        conn.lineage_last_error = "the datasource could not be reached"
        db_session.flush()

        status = warehouse_lineage_status(db_session)
        assert len(status) == 1
        assert status[0].last_error == "the datasource could not be reached"


class TestWarehouseLineageStalenessSurface:
    """#1091's second defect: a source that simply STOPS refreshing — no error, no
    degraded reason — matched nothing above and rendered as healthy while serving
    9-day-old lineage. Staleness must surface independently of error/degraded.
    """

    def _enable(self, monkeypatch: pytest.MonkeyPatch, hours: str = "48") -> None:
        from backend.app.core.config import get_settings

        monkeypatch.setenv("WAREHOUSE_LINEAGE_ENABLED", "true")
        monkeypatch.setenv("LINEAGE_STALE_AFTER_HOURS", hours)
        get_settings.cache_clear()

    def test_a_silently_stopped_source_is_surfaced_as_stale(
        self, db_session: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from datetime import UTC, datetime, timedelta

        from backend.app.services.asset_view_service import warehouse_lineage_status

        self._enable(monkeypatch)
        conn = _warehouse_connection(db_session, "unity_catalog")
        # The prod shape verbatim: refreshed 9 days ago, zero errors, zero degraded.
        conn.lineage_last_refresh_at = datetime.now(UTC) - timedelta(days=9)
        db_session.flush()

        status = warehouse_lineage_status(db_session)
        assert len(status) == 1
        assert status[0].stale is True
        assert status[0].last_error is None
        assert status[0].degraded_reason is None

    def test_a_current_source_is_not_flagged_stale(
        self, db_session: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from datetime import UTC, datetime, timedelta

        from backend.app.services.asset_view_service import warehouse_lineage_status

        self._enable(monkeypatch)
        conn = _warehouse_connection(db_session)
        conn.lineage_last_refresh_at = datetime.now(UTC) - timedelta(hours=20)
        conn.lineage_last_authoritative_refresh_at = conn.lineage_last_refresh_at  # pruned (#1236)
        db_session.flush()
        assert warehouse_lineage_status(db_session) == []

    def test_staleness_is_not_asserted_while_the_feature_is_off(
        self, db_session: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """With WAREHOUSE_LINEAGE_ENABLED off there is no refresh expectation to be
        stale against — an old-but-cached refresh stamp must not banner.
        """
        from datetime import UTC, datetime, timedelta

        from backend.app.core.config import get_settings

        monkeypatch.setenv("LINEAGE_STALE_AFTER_HOURS", "48")
        # Asset-first default (2026-09): the setting is now on unless explicitly disabled,
        # so "off" must be set, not merely left unset.
        monkeypatch.setenv("WAREHOUSE_LINEAGE_ENABLED", "false")
        get_settings.cache_clear()

        from backend.app.services.asset_view_service import warehouse_lineage_status

        conn = _warehouse_connection(db_session)
        conn.lineage_last_refresh_at = datetime.now(UTC) - timedelta(days=30)
        conn.lineage_last_authoritative_refresh_at = conn.lineage_last_refresh_at  # pruned (#1236)
        db_session.flush()
        assert warehouse_lineage_status(db_session) == []

    def test_a_degraded_and_stale_source_reports_both(
        self, db_session: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from datetime import UTC, datetime, timedelta

        from backend.app.services.asset_view_service import warehouse_lineage_status

        self._enable(monkeypatch)
        conn = _warehouse_connection(db_session)
        conn.lineage_last_refresh_at = datetime.now(UTC) - timedelta(days=3)
        conn.lineage_degraded_reason = "view-level lineage only"
        db_session.flush()

        status = warehouse_lineage_status(db_session)
        assert len(status) == 1
        assert status[0].stale is True
        assert status[0].degraded_reason == "view-level lineage only"

    def test_zero_window_disables_the_staleness_condition(
        self, db_session: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from datetime import UTC, datetime, timedelta

        from backend.app.services.asset_view_service import warehouse_lineage_status

        self._enable(monkeypatch, hours="0")
        conn = _warehouse_connection(db_session)
        conn.lineage_last_refresh_at = datetime.now(UTC) - timedelta(days=30)
        conn.lineage_last_authoritative_refresh_at = conn.lineage_last_refresh_at  # pruned (#1236)
        db_session.flush()
        assert warehouse_lineage_status(db_session) == []

    def test_a_failing_and_stale_source_reports_both(
        self, db_session: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Error + stale co-occur when the refresh loop died AFTER a failing attempt (the error
        path bumps the refresh stamp per attempt, so an old stamp means no attempts at all
        since) — prod's dead-PAT connections during #1091 were exactly this. Both qualifiers
        must survive to the DTO; the error must not mask the staleness (the #987 shape).
        """
        from datetime import UTC, datetime, timedelta

        from backend.app.services.asset_view_service import warehouse_lineage_status

        self._enable(monkeypatch)
        conn = _warehouse_connection(db_session, "snowflake")
        conn.lineage_last_refresh_at = datetime.now(UTC) - timedelta(days=10)
        conn.lineage_last_error = "The run failed to execute."
        db_session.flush()

        status = warehouse_lineage_status(db_session)
        assert len(status) == 1
        assert status[0].stale is True
        assert status[0].last_error == "The run failed to execute."


class TestPollReasonSpeaksOrchestration:
    """#1285 — the reason written to `last_poll_error` must describe an ORCHESTRATION
    failure, not a datasource run.
    """

    def test_a_stopped_host_does_not_send_the_operator_to_a_warehouse(
        self, db_session: Any
    ) -> None:
        conn = _dbt_connection(db_session)
        # The literal prod failure: httpx raise_for_status() on the 404 that Container
        # Apps returns for a Stopped app.
        exc = RuntimeError("Client error '404 Not Found' for url 'https://airflow.example'")

        orchestration_service.record_poll_failure(db_session, connection_id=conn.id, exc=exc)

        db_session.refresh(conn)
        stored = (conn.last_poll_error or "").lower()
        assert stored
        for noun in ("warehouse", "role", "table/path", "run target", "datasource"):
            assert noun not in stored, f"{noun!r} in an orchestration poll reason: {stored}"
        # …and it still says something actionable about what DID fail.
        assert "pipeline/dag" in stored


class TestWarehouseLineagePruneSuspensionSurface:
    """#1236: a source that has stopped pruning must be REPORTABLE, with an age — the
    difference between "blipped once last night" and "has not pruned in three weeks".
    """

    def test_a_suspended_prune_is_surfaced_with_its_age(self, db_session: Any) -> None:
        from datetime import UTC, datetime, timedelta

        from backend.app.services.asset_view_service import warehouse_lineage_status

        conn = _warehouse_connection(db_session)
        pruned_at = datetime.now(UTC) - timedelta(days=21)
        conn.lineage_last_authoritative_refresh_at = pruned_at
        conn.lineage_last_refresh_at = datetime.now(UTC)
        db_session.flush()

        status = warehouse_lineage_status(db_session)
        assert len(status) == 1
        assert status[0].prune_suspended is True
        assert status[0].prune_suspended_since == pruned_at
        # It is a suspension, NOT a failure or a staleness — those must stay distinct.
        assert status[0].last_error is None
        assert status[0].stale is False

    def test_a_never_pruned_source_reports_a_null_age_rather_than_a_recent_one(
        self, db_session: Any
    ) -> None:
        """NULL means never. Defaulting it to the refresh time would answer "how long has
        this been suspended?" with "a moment ago" about a graph that has never been cleaned.
        """
        from datetime import UTC, datetime

        from backend.app.services.asset_view_service import warehouse_lineage_status

        conn = _warehouse_connection(db_session)
        conn.lineage_last_refresh_at = datetime.now(UTC)
        db_session.flush()

        status = warehouse_lineage_status(db_session)
        assert len(status) == 1
        assert status[0].prune_suspended is True
        assert status[0].prune_suspended_since is None

    def test_an_incremental_source_is_never_reported_as_suspended(self, db_session: Any) -> None:
        """Unity Catalog is a log source: it prunes nothing by design, so "has not pruned"
        would put a permanent warning on a connection that is working correctly.
        """
        from datetime import UTC, datetime

        from backend.app.services.asset_view_service import warehouse_lineage_status

        conn = _warehouse_connection(db_session, "unity_catalog")
        conn.lineage_last_refresh_at = datetime.now(UTC)
        db_session.flush()

        assert warehouse_lineage_status(db_session) == []

    def test_a_pruning_source_is_not_reported(self, db_session: Any) -> None:
        from datetime import UTC, datetime, timedelta

        from backend.app.services.asset_view_service import warehouse_lineage_status

        conn = _warehouse_connection(db_session)
        conn.lineage_last_refresh_at = datetime.now(UTC) - timedelta(hours=1)
        conn.lineage_last_authoritative_refresh_at = conn.lineage_last_refresh_at
        db_session.flush()

        assert warehouse_lineage_status(db_session) == []

    def test_a_failing_and_suspended_source_reports_both(self, db_session: Any) -> None:
        """The #987 shape: a failing source is also a non-pruning one, and folding either
        into the other hides a real qualifier behind another real qualifier.
        """
        from datetime import UTC, datetime, timedelta

        from backend.app.services.asset_view_service import warehouse_lineage_status

        conn = _warehouse_connection(db_session)
        conn.lineage_last_authoritative_refresh_at = datetime.now(UTC) - timedelta(days=5)
        conn.lineage_last_refresh_at = datetime.now(UTC)
        conn.lineage_last_error = "The run failed to execute."
        db_session.flush()

        status = warehouse_lineage_status(db_session)
        assert len(status) == 1
        assert status[0].prune_suspended is True
        assert status[0].last_error == "The run failed to execute."

    def test_an_incremental_source_listed_for_another_reason_still_reports_no_suspension(
        self, db_session: Any
    ) -> None:
        """The row-level guard, not the query-level one. A degraded Unity Catalog source IS
        listed — and must carry `prune_suspended=False`, because it prunes nothing by design.
        Without a listed incremental row, the two guards are indistinguishable and deleting
        the row-level one leaves the suite green.
        """
        from datetime import UTC, datetime

        from backend.app.services.asset_view_service import warehouse_lineage_status

        conn = _warehouse_connection(db_session, "unity_catalog")
        conn.lineage_last_refresh_at = datetime.now(UTC)
        conn.lineage_degraded_reason = "column pairs unavailable"
        db_session.flush()

        status = warehouse_lineage_status(db_session)
        assert len(status) == 1
        assert status[0].prune_suspended is False
        assert status[0].prune_suspended_since is None
