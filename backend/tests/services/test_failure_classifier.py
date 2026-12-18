"""Unit tests for the redaction-safe failure classifier (#605)."""

import pytest

from backend.app.core.secrets import SecretStoreUnavailableError
from backend.app.services.failure_classifier import (
    _MESSAGES,
    _ORCHESTRATION_MESSAGES,
    _SECRET_STORE_MESSAGES,
    FailureCategory,
    classify_failure_category,
    classify_failure_reason,
    classify_inventory_sync_error,
    classify_orchestration_poll_reason,
    classify_secret_store_reason,
)


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (RuntimeError("Incorrect username or password was specified"), FailureCategory.PERMISSION),
        (RuntimeError("Insufficient privileges to operate on schema"), FailureCategory.PERMISSION),
        (PermissionError("access denied"), FailureCategory.PERMISSION),
        (RuntimeError("HTTP 403 Forbidden"), FailureCategory.PERMISSION),
        (TimeoutError("connection timed out after 30s"), FailureCategory.CONNECTIVITY),
        (OSError("Connection refused"), FailureCategory.CONNECTIVITY),
        (RuntimeError("Temporary failure in name resolution"), FailureCategory.CONNECTIVITY),
        (RuntimeError("Table 'RAW.ORDERS' does not exist"), FailureCategory.CONFIG),
        (
            RuntimeError("No active warehouse selected in the current session"),
            FailureCategory.CONFIG,
        ),
        (KeyError("account"), FailureCategory.CONFIG),
        (ValueError("something entirely unexpected"), FailureCategory.UNKNOWN),
        # ADLS service principal / OneLake (#1680), shaped on the errors the SDKs raised live.
        (
            RuntimeError("Authentication failed: AADSTS7000215: Invalid client secret provided."),
            FailureCategory.PERMISSION,
        ),
        (
            RuntimeError(
                "This request is not authorized to perform this operation using this "
                "permission. ErrorCode:AuthorizationPermissionMismatch"
            ),
            FailureCategory.PERMISSION,
        ),
        (
            RuntimeError("The specified workspace was not found. ErrorCode:WorkspaceNotFound"),
            FailureCategory.CONFIG,
        ),
        (
            # A flat listing that does not reach inside a OneLake item.
            RuntimeError("Either WorkspaceId or ArtifactId are missing in the request"),
            FailureCategory.CONFIG,
        ),
        (
            # SQL Server / Azure SQL / Fabric (Msg 208), as python-tds raised it live.
            RuntimeError(
                "(pytds.tds_base.ProgrammingError) (\"Invalid object name 'Sales.Nope'.\", None)"
            ),
            FailureCategory.CONFIG,
        ),
    ],
)
def test_classifies_into_the_expected_category(exc: Exception, expected: FailureCategory) -> None:
    assert classify_failure_category(exc) == expected
    assert classify_failure_reason(exc) == _MESSAGES[expected]


def test_permission_wins_over_config_for_invalid_credentials() -> None:
    # "invalid credentials" contains no config marker, but the ordering also guarantees an auth
    # error never falls through to config even if it mentions a missing object.
    exc = RuntimeError("authentication failed: role DATAQ not found")
    assert classify_failure_category(exc) == FailureCategory.PERMISSION


def test_reason_never_echoes_the_raw_exception_text() -> None:
    """The whole point (#605): a secret/DSN/PII fragment in the exception must not
    appear in the returned reason.
    """
    secret = "snowflake://user:SUPERSECRET@acct.region/db"
    reason = classify_failure_reason(RuntimeError(f"could not connect to {secret}"))
    assert secret not in reason
    assert "SUPERSECRET" not in reason
    assert reason in _MESSAGES.values()


class TestInventorySyncClassification:
    """#1104 — a grant failure on the inventory-sync enumeration query must get a
    SPECIFIC, connection-type-aware reason (naming the known system schema), not
    the generic PERMISSION message every other failure gets.
    """

    def test_uc_grant_error_names_the_schema(self) -> None:
        exc = RuntimeError(
            "Insufficient privileges to SELECT on Schema 'system.information_schema'"
        )
        reason = classify_inventory_sync_error(exc, "unity_catalog", during_enumeration=True)
        assert "system.information_schema" in reason
        # Specific, not the generic bucket message every other permission failure gets.
        assert reason != _MESSAGES[FailureCategory.PERMISSION]

    def test_snowflake_grant_error_names_the_schema(self) -> None:
        exc = RuntimeError(
            "SQL access control error: Insufficient privileges to operate"
            " on schema 'INFORMATION_SCHEMA'"
        )
        reason = classify_inventory_sync_error(exc, "snowflake", during_enumeration=True)
        assert "INFORMATION_SCHEMA" in reason
        assert reason != _MESSAGES[FailureCategory.PERMISSION]

    def test_uc_and_snowflake_grant_messages_differ(self) -> None:
        exc = PermissionError("access denied")
        assert classify_inventory_sync_error(
            exc, "unity_catalog", during_enumeration=True
        ) != classify_inventory_sync_error(exc, "snowflake", during_enumeration=True)

    def test_non_permission_failure_falls_back_to_the_generic_reason(self) -> None:
        exc = TimeoutError("connection timed out after 30s")
        reason = classify_inventory_sync_error(exc, "unity_catalog", during_enumeration=True)
        assert reason == classify_failure_reason(exc)
        assert reason == _MESSAGES[FailureCategory.CONNECTIVITY]

    def test_unknown_connection_type_falls_back_to_the_generic_permission_message(self) -> None:
        # No known schema mapping for this type — must not raise, must not fabricate
        # a schema name; falls back to the generic classified reason.
        exc = PermissionError("access denied")
        assert (
            classify_inventory_sync_error(exc, "some_future_type", during_enumeration=True)
            == _MESSAGES[FailureCategory.PERMISSION]
        )

    @pytest.mark.parametrize(
        "exc",
        [
            # A sealed/again-403 secret store, reading the credential BEFORE the
            # warehouse is ever contacted — the driver never ran a query at all.
            RuntimeError("HTTP 403 from the secret store while reading conn-uc-prod"),
            # The driver handshake itself: the warehouse is reachable, the
            # credential is not accepted. Still not a missing SELECT grant.
            RuntimeError("failed to authenticate: token expired"),
        ],
    )
    def test_a_permission_failure_before_enumeration_never_claims_a_missing_grant(
        self, exc: Exception
    ) -> None:
        """The misdiagnosis this gate exists to prevent: an admin granting SELECT on
        a system schema that was never the problem, while the real fault (a sealed
        vault, an expired token) stays undiagnosed.
        """
        reason = classify_inventory_sync_error(exc, "unity_catalog", during_enumeration=False)
        assert reason == _MESSAGES[FailureCategory.PERMISSION]
        assert "information_schema" not in reason.lower()
        assert "grant select" not in reason.lower()

    def test_the_enumeration_message_hedges_rather_than_asserting_the_cause(self) -> None:
        """Even in the right phase the driver's own text is only a substring match, so
        the reason must read as the most likely cause plus a next step — never as a
        certainty that leaves the reader with nowhere to go if the grant is present.
        """
        exc = PermissionError("access denied")
        reason = classify_inventory_sync_error(exc, "snowflake", during_enumeration=True)
        assert "most likely" in reason.lower()
        assert "credential" in reason.lower()

    @pytest.mark.parametrize(
        "exc",
        [
            RuntimeError("Object 'DATAQ_DB' does not exist or not authorized"),
            ValueError("something entirely unexpected"),
        ],
    )
    def test_the_reason_never_describes_the_failure_as_a_run(self, exc: Exception) -> None:
        """The generic messages are written for a RUN — `CONFIG` sends the reader to "the suite's
        run target" (an inventory sync has none) and `UNKNOWN` says "the run failed to execute.
        See the server logs", which is the answer #1104 was filed to replace. Rendering either
        in the connection's tooltip would describe a run that does not exist.
        """
        reason = classify_inventory_sync_error(exc, "snowflake", during_enumeration=True)
        assert "run target" not in reason
        assert "The run failed to execute" not in reason
        assert "inventory" in reason.lower()

    def test_connectivity_keeps_the_shared_datasource_wording(self) -> None:
        """Not every category needs its own copy — `CONNECTIVITY` already describes the
        datasource rather than the run, so it stays shared (one message to keep true).
        """
        exc = TimeoutError("connection timed out after 30s")
        assert (
            classify_inventory_sync_error(exc, "snowflake", during_enumeration=True)
            == _MESSAGES[FailureCategory.CONNECTIVITY]
        )

    def test_the_grant_message_also_points_at_role_and_warehouse_privileges(self) -> None:
        """Phase narrows the claim to "the warehouse rejected OUR query" — no further.
        A Snowflake role that lost USAGE on its warehouse is rejected at exactly the
        same point and reads identically, so the message must not assert the SELECT
        grant as the cause and leave that reader with nowhere to go.
        """
        reason = classify_inventory_sync_error(
            PermissionError("access denied"), "snowflake", during_enumeration=True
        )
        assert "role" in reason.lower()
        assert "warehouse" in reason.lower()

    def test_never_echoes_the_raw_exception_text(self) -> None:
        secret = "token dq_pat_SUPERSECRET"  # a marker string, not a real credential
        exc = RuntimeError(f"access denied: {secret}")
        for phase in (True, False):
            reason = classify_inventory_sync_error(exc, "unity_catalog", during_enumeration=phase)
            assert secret not in reason
            assert "SUPERSECRET" not in reason


class TestOrchestrationPollReason:
    """#1285 — an orchestration connection is NOT a datasource (CLAUDE.md §4), so its
    poll failures must not be described in warehouse/role/table/run-target nouns.
    """

    # The exact exception an Airflow poll raises against a stopped Container App:
    # httpx `raise_for_status()` on the ingress's 404.
    STOPPED_HOST = RuntimeError("Client error '404 Not Found' for url 'https://airflow.example'")

    @pytest.mark.parametrize(
        "exc",
        [
            STOPPED_HOST,
            RuntimeError("connection refused"),
            PermissionError("access denied"),
            RuntimeError("something entirely unrecognised"),
        ],
    )
    def test_no_reason_uses_datasource_or_run_vocabulary(self, exc: Exception) -> None:
        """The property that actually failed in prod, asserted over every category —
        not just the one that happened to break.
        """
        reason = classify_orchestration_poll_reason(exc).lower()
        # "the run failed to execute" is the generic UNKNOWN text — it describes a RUN, which a poll
        # is not, so it belongs on this list too.
        for noun in ("warehouse", "role", "table/path", "run target", "datasource", "the run"):
            assert noun not in reason, f"{noun!r} leaked into an orchestration reason: {reason}"

    def test_every_category_has_an_orchestration_message(self) -> None:
        """A category added later without a message here would KeyError in the poll
        path — the one place that must never raise (it runs inside the failure
        handler itself).
        """
        for category in FailureCategory:
            assert category in _ORCHESTRATION_MESSAGES

    def test_a_stopped_host_names_both_plausible_causes(self) -> None:
        """A 404 cannot distinguish "DAG deleted" from "host stopped" — Container Apps
        answers for a stopped app with the same shape. So the message must name both
        rather than assert one, per the #1104 hedging precedent.
        """
        reason = classify_orchestration_poll_reason(self.STOPPED_HOST).lower()
        assert "pipeline/dag" in reason
        assert "no longer" in reason  # the "it's gone" cause
        assert "connection" in reason  # …and the "you're pointed elsewhere" cause

    def test_no_message_assumes_one_provider_s_shape(self) -> None:
        """The three providers are shaped differently: Airflow polls a REST host,
        ADF polls Azure by subscription/resource-group/factory, and dbt contacts no
        host at all — it reads a run_results.json artifact from ADLS/S3/file. Telling
        a dbt operator to check a "base URL" is this very bug, one provider over.
        """
        for category, reason in _ORCHESTRATION_MESSAGES.items():
            low = reason.lower()
            for airflow_only in ("base url", "the host answered", "rest api"):
                assert airflow_only not in low, f"{category}: provider-specific {airflow_only!r}"

    def test_no_message_claims_the_provider_answered(self) -> None:
        """The exception can be raised before any request leaves DataQ — a sealed
        secret store while resolving the credential, an unknown provider, a config
        validation error. Asserting "it answered" would be unsupportable.
        """
        for reason in _ORCHESTRATION_MESSAGES.values():
            assert "answered" not in reason.lower()

    @pytest.mark.parametrize(
        "message",
        [
            "Server error '502 Bad Gateway' for url 'https://airflow.example'",
            "Server error '503 Service Unavailable' for url 'https://airflow.example'",
            "Server error '504 Gateway Timeout' for url 'https://airflow.example'",
            "upstream connect error: no healthy upstream",
        ],
    )
    def test_upstream_down_statuses_classify_as_connectivity_not_config(self, message: str) -> None:
        """Unlike a 404, a gateway saying its backend is missing or overloaded is an
        unambiguous connectivity fact. Before #1285 these fell through to CONFIG and
        told the reader their configuration was wrong.
        """
        assert classify_failure_category(RuntimeError(message)) is FailureCategory.CONNECTIVITY

    @pytest.mark.parametrize(
        ("message", "expected"),
        [
            # A sealed vault is not a datasource outage.
            (
                "SecretStoreUnavailableError: could not serve 'conn-sf-dev' "
                "(HTTP 503 — vault sealed or standby)",
                FailureCategory.UNKNOWN,
            ),
            # A column position that happens to read 504.
            (
                "ProgrammingError: error line 1 at position 504 invalid identifier 'X'",
                FailureCategory.CONFIG,
            ),
            # A CSV line number that happens to read 502.
            ("ParserError: Expected 3 fields in line 5023, saw 5", FailureCategory.UNKNOWN),
        ],
    )
    def test_bare_status_digits_do_not_capture_unrelated_errors(
        self, message: str, expected: FailureCategory
    ) -> None:
        """`_MARKERS` is shared by EVERY caller — runs, dry-runs, monitors, comparison,
        UC, lineage refresh, inventory sync — and CONNECTIVITY is matched before
        CONFIG. Matching a bare "502"/"503"/"504" would have quietly reclassified all
        of these as a network problem, which is why the markers are reason PHRASES.
        """
        assert classify_failure_category(RuntimeError(message)) is expected

    def test_never_echoes_the_raw_exception_text(self) -> None:
        secret = "bearer dq_live_SUPERSECRET"  # a marker string, not a real credential
        reason = classify_orchestration_poll_reason(RuntimeError(f"401 unauthorized: {secret}"))
        assert secret not in reason
        assert "SUPERSECRET" not in reason


class TestSecretStoreClassification:
    """#1886 — the orphan-secret sweep report: an outage must never read as "0
    orphans found" (ADR 0039), which starts with classifying the outage correctly.
    """

    # The exact message `OpenBaoSecretStore.list_secrets` raises on a sealed/standby vault
    # (`app/core/secrets.py`'s `_explain_status(503)`) — a real string, not a paraphrase.
    SEALED_OR_STANDBY = SecretStoreUnavailableError(
        "OpenBao at http://openbao:8200 could not be listed: "
        "503 — vault sealed or standby — unseal it, or point OPENBAO_ADDR at the active node"
    )

    def test_sealed_or_standby_classifies_connectivity_not_unknown(self) -> None:
        """Before this fix: none of the marker phrases match "sealed"/"standby", so
        the generic marker scan alone fell through to UNKNOWN — "check the worker
        logs" for the one outage ADR 0039 calls out by name. The type-based
        short-circuit in `classify_secret_store_reason` is what fixes it; the
        generic `classify_failure_category` this message would otherwise scan
        through is asserted UNKNOWN below to pin exactly what the short-circuit is
        rescuing.
        """
        assert classify_failure_category(self.SEALED_OR_STANDBY) == FailureCategory.UNKNOWN
        reason = classify_secret_store_reason(self.SEALED_OR_STANDBY)
        assert reason == _SECRET_STORE_MESSAGES[FailureCategory.CONNECTIVITY]
        assert "unknown" not in reason.lower()
        assert "could not classify" not in reason.lower()

    def test_a_secret_store_unavailable_error_is_connectivity_regardless_of_message(self) -> None:
        """The type alone is the classification (per the class's own docstring) — a
        message with none of the usual markers must still land CONNECTIVITY.
        """
        reason = classify_secret_store_reason(SecretStoreUnavailableError("unstructured"))
        assert reason == _SECRET_STORE_MESSAGES[FailureCategory.CONNECTIVITY]

    def test_a_non_unavailable_exception_still_falls_through_to_the_generic_classifier(
        self,
    ) -> None:
        """A plain permission-shaped error (not `SecretStoreUnavailableError`) must still
        classify PERMISSION via the ordinary marker scan — the short-circuit is additive.
        """
        reason = classify_secret_store_reason(PermissionError("access denied"))
        assert reason == _SECRET_STORE_MESSAGES[FailureCategory.PERMISSION]

    def test_every_category_has_a_secret_store_message(self) -> None:
        for category in FailureCategory:
            assert category in _SECRET_STORE_MESSAGES


def test_an_expired_snowflake_pat_is_a_credential_failure_not_unclassified() -> None:
    """#2314: the AWS deployment's expired reader PAT read "a reason DataQ could not classify"."""
    exc = RuntimeError(
        "(snowflake.connector.errors.DatabaseError) 394401 (08001): None: Failed to connect to "
        "DB: acct.snowflakecomputing.com:443. Programmatic access token is expired. "
        "[4aaa1095-075e-4448-815b-e7692952af59]"
    )
    assert classify_failure_category(exc) == FailureCategory.PERMISSION
    reason = classify_inventory_sync_error(exc, "snowflake", during_enumeration=False)
    assert "could not classify" not in reason


# ── a credential missing from the store (#3098) ──────────────────────────────


def _missing() -> Exception:
    from backend.app.core.secrets import SecretNotFoundError

    return SecretNotFoundError("OpenBao secret 'conn-mysql-local-dev-3f2a' not set")


def test_a_missing_credential_is_named_on_every_door_and_never_echoes_the_path() -> None:
    from backend.app.services import failure_classifier as fc

    wrapped = RuntimeError("could not build the runner")
    wrapped.__cause__ = _missing()
    reasons = [
        fc.classify_failure_reason(_missing()),
        fc.classify_failure_reason(wrapped),
        fc.safe_failure_reason(_missing()),
        fc.classify_orchestration_poll_reason(_missing()),
        fc.classify_inventory_sync_error(_missing(), "mysql", during_enumeration=False),
    ]
    assert set(reasons) == {fc.MISSING_CREDENTIAL_MESSAGE}
    assert "conn-mysql" not in fc.MISSING_CREDENTIAL_MESSAGE


def test_a_store_outage_is_not_a_missing_credential() -> None:
    from backend.app.core.secrets import SecretStoreUnavailableError
    from backend.app.services import failure_classifier as fc

    assert fc.classify_failure_reason(SecretStoreUnavailableError("sealed")) != (
        fc.MISSING_CREDENTIAL_MESSAGE
    )


def test_a_non_run_caller_gets_its_own_fallback_wording() -> None:
    from backend.app.services import failure_classifier as fc

    assert fc.classify_failure_reason(RuntimeError("x"), unknown="Browsing failed.") == (
        "Browsing failed."
    )
    # A classified cause keeps its message.
    assert fc.classify_failure_reason(RuntimeError("connection refused"), unknown="B") != "B"


def test_a_missing_iceberg_catalog_secret_points_to_edit_not_reauthenticate() -> None:
    """Re-authenticate rotates the main credential only; the catalog password is set by Edit."""
    from backend.app.datasources.iceberg import IcebergConfig, iceberg_credentials
    from backend.app.services import failure_classifier as fc
    from backend.tests.support.fake_secret_store import FakeSecretStore

    config = IcebergConfig.model_validate(
        {
            "catalog_type": "rest",
            "catalog_uri": "https://catalog.example.test",
            "catalog_secret_name": "conn-iceberg-catalog",
        }
    )
    store = FakeSecretStore()
    store.set("conn-iceberg-storage", "k")
    from backend.app.core.secrets import SecretNotFoundError

    with pytest.raises(SecretNotFoundError) as exc_info:
        iceberg_credentials(config, "conn-iceberg-storage", store)
    reason = fc.classify_failure_reason(exc_info.value)
    assert "second credential" in reason and "editing the connection" in reason
    assert "Re-authenticate" not in reason
    assert fc.missing_credential_message(_missing()) == fc.MISSING_CREDENTIAL_MESSAGE
