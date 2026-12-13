"""dbt orchestration provider (ADR 0029) — artifact-poll + HMAC callback."""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import datetime
from typing import Any, ClassVar, Literal
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, StrictBool, field_validator, model_validator

from backend.app.core.artifacts import ArtifactTooLargeError, load_json_artifact
from backend.app.core.credential_expiry import azure_sas_expiry
from backend.app.core.errors import SafeMonitorError
from backend.app.core.logging import get_logger
from backend.app.core.s3_endpoint import (
    S3AddressingStyle,
    addressing_config_kwargs,
    normalize_addressing_style,
    normalize_endpoint_url,
)
from backend.app.datasources.adls import AdlsConfig, blob_service_client
from backend.app.lineage.dbt_manifest import ManifestParseError, ManifestTest, parse_manifest
from backend.app.orchestration.base import (
    ExternalTestBatch,
    ExternalTestResult,
    ExternalTestsUnavailable,
    MalformedEventError,
    PipelineRunRef,
    RunUpdate,
    WebhookAuthDescriptor,
)

log = get_logger(__name__)

# Fail fast rather than hang the request/beat thread on an unreachable store.
_READ_TIMEOUT_SECONDS = 10.0

# The stable per-job artifact pointers the producer (upload_artifacts.py) overwrites
# every build; `runs/<UTC-ts>/` copies are retained alongside for audit/#596.
_RUN_RESULTS_RELPATH = "latest/run_results.json"
# The sibling model dependency graph, read for lineage (ADR 0034 slice 2, #759).
_MANIFEST_RELPATH = "latest/manifest.json"

# dbt node result statuses that mean the build failed (models: 'error'; tests: 'fail'/'error'; any:
# 'runtime error').
_DBT_FAILURE_STATUSES = frozenset({"error", "fail", "runtime error"})

# Overall-status words the callback may send (we own the snippet, but accept both
# dbt-native and DataQ-native spellings). Maps to PIPELINE_RUN_STATUSES.
_EVENT_STATUS_MAP = {
    "success": "succeeded",
    "succeeded": "succeeded",
    # "pass" here is a dbt result status, not a password.
    "pass": "succeeded",  # nosec B105
    "error": "failed",
    "fail": "failed",
    "failed": "failed",
}


class DbtConfig(BaseModel):
    """Non-secret dbt orchestration-connection config (credential comes from secrets)."""

    model_config = ConfigDict(extra="forbid")

    project_name: str
    artifacts_uri: str
    jobs: list[str]
    # S3-only (non-secret half of the credential).
    region: str | None = None
    access_key_id: str | None = None
    endpoint_url: str | None = None
    addressing_style: S3AddressingStyle = "auto"
    # ADLS-only: how the artifacts store is read, as on the ADLS datasource connection. `key` is
    # the stored secret used as-is (a SAS for ADLS, the secret key for S3, nothing for file://).
    auth_type: Literal["key", "service_principal"] = "key"
    tenant_id: str | None = None
    client_id: str | None = None
    # ADLS-only: an ADLS-compatible Blob endpoint in place of `https://<account>.blob.core.
    # windows.net`. For Fabric OneLake the workspace is the container:
    # `adls://onelake/<workspace>/<lakehouse>.Lakehouse/Files/...`.
    account_url: str | None = None
    # Optional operator override for the lineage anchor namespace (ADR 0034, #759): dbt's manifest
    # has no namespace, so DataQ normally infers it from existing assets.
    lineage_namespace: str | None = None
    # ADR 0057: import the job's data-test results as read-only results on their assets. Off by
    # default; only an admin edits a connection. Strict: the stored config is read by key, so a
    # "true" string would otherwise validate here and still read as off.
    import_test_results: StrictBool = False

    @field_validator("project_name")
    @classmethod
    def _non_blank_project(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("project_name must be a non-empty string")
        return value

    @field_validator("artifacts_uri")
    @classmethod
    def _known_scheme(cls, value: str) -> str:
        scheme = urlparse(value).scheme
        if scheme not in ("adls", "s3", "file"):
            raise ValueError("artifacts_uri must start with adls://, s3://, or file://")
        return value.rstrip("/")

    @field_validator("endpoint_url")
    @classmethod
    def _endpoint(cls, value: str | None) -> str | None:
        return normalize_endpoint_url(value)

    @field_validator("addressing_style", mode="before")
    @classmethod
    def _style(cls, value: Any) -> Any:
        return normalize_addressing_style(value)

    @field_validator("lineage_namespace")
    @classmethod
    def _non_empty_namespace(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("lineage_namespace, when set, must be a non-empty string")
        return value.strip() if value is not None else None

    @field_validator("jobs")
    @classmethod
    def _non_empty_jobs(cls, value: list[str]) -> list[str]:
        if not value or any(not j for j in value):
            raise ValueError("jobs must be a non-empty list of non-empty job names")
        return value

    @field_validator("auth_type", mode="before")
    @classmethod
    def _blank_auth_is_key(cls, value: Any) -> Any:
        return "key" if value is None or (isinstance(value, str) and not value.strip()) else value

    @field_validator("tenant_id", "client_id", "account_url", mode="before")
    @classmethod
    def _blank_is_unset(cls, value: Any) -> Any:
        return None if isinstance(value, str) and not value.strip() else value

    @model_validator(mode="after")
    def _s3_needs_access_key(self) -> DbtConfig:
        if urlparse(self.artifacts_uri).scheme == "s3" and not (self.access_key_id and self.region):
            raise ValueError("s3:// artifacts_uri requires access_key_id and region")
        return self

    @model_validator(mode="after")
    def _adls_auth(self) -> DbtConfig:
        adls = urlparse(self.artifacts_uri).scheme == "adls"
        if not adls and (
            self.auth_type != "key"
            or self.tenant_id is not None
            or self.client_id is not None
            or self.account_url is not None
        ):
            raise ValueError(
                "auth_type, tenant_id, client_id and account_url apply only to an adls:// "
                "artifacts_uri"
            )
        if adls:
            # The ADLS datasource's own rules, so the two can never disagree on what is valid.
            self.adls_config(container="probe")
        return self

    def requires_secret(self) -> bool:
        """A service principal cannot authenticate without its client secret; every other
        store may read anonymously (a public container, a local path)."""
        return self.auth_type == "service_principal"

    def adls_config(self, *, container: str) -> AdlsConfig:
        """The `AdlsConfig` that reads this project's artifacts from ``container``."""
        account = urlparse(self.artifacts_uri).netloc
        return AdlsConfig.model_validate(
            {
                "account_url": self.account_url or f"https://{account}.blob.core.windows.net",
                "container": container,
                "auth_type": "sas" if self.auth_type == "key" else "service_principal",
                "tenant_id": self.tenant_id,
                "client_id": self.client_id,
            }
        )


def _read_artifact(
    config: DbtConfig,
    job: str,
    secret: str | None,
    relpath: str = _RUN_RESULTS_RELPATH,
    *,
    fresh_token: bool = False,
) -> bytes | None:
    """Read ``<artifacts_uri>/<job>/<relpath>``; None if absent."""
    parsed = urlparse(config.artifacts_uri)
    scheme = parsed.scheme

    if scheme == "file":
        from pathlib import Path

        path = Path(parsed.path) / job / relpath
        return path.read_bytes() if path.exists() else None

    if scheme == "adls":
        from azure.core.exceptions import ResourceNotFoundError

        if config.auth_type == "service_principal" and not secret:
            raise ValueError("a service principal needs its client secret to read the artifacts")
        container, _, prefix = parsed.path.lstrip("/").partition("/")
        blob = f"{prefix}/{job}/{relpath}" if prefix else f"{job}/{relpath}"
        # The ADLS datasource's one credential factory — a service principal's token outlives the
        # client. Bound socket connect/read like its adapter: `test()` runs this synchronously in
        # the request thread, so an unreachable account must fail fast, not hang.
        # No secret under `key` is an anonymous read of a public container, as before.
        client = blob_service_client(
            config.adls_config(container=container),
            secret,  # type: ignore[arg-type]
            fresh_token=fresh_token,
            connection_timeout=int(_READ_TIMEOUT_SECONDS),
            read_timeout=int(_READ_TIMEOUT_SECONDS),
        )
        try:
            blob_bytes: bytes = (
                client.get_blob_client(container, blob)
                .download_blob(timeout=int(_READ_TIMEOUT_SECONDS))
                .readall()
            )
            return blob_bytes
        except ResourceNotFoundError:
            return None
        finally:
            client.close()

    # s3
    import boto3
    from botocore.config import Config
    from botocore.exceptions import ClientError

    bucket = parsed.netloc
    prefix = parsed.path.lstrip("/")
    key = f"{prefix}/{job}/{relpath}" if prefix else f"{job}/{relpath}"
    client = boto3.client(
        "s3",
        region_name=config.region,
        aws_access_key_id=config.access_key_id,
        aws_secret_access_key=secret,
        # S3-compatible store when set, AWS when None (#1063) — same resolution as the datasource
        # adapter.
        endpoint_url=config.endpoint_url,
        # Bound connect/read like the S3 datasource adapter — `test()` runs this in
        # the request thread; boto3's ~60s defaults would hang on a blackholed host.
        config=Config(
            connect_timeout=int(_READ_TIMEOUT_SECONDS),
            read_timeout=int(_READ_TIMEOUT_SECONDS),
            **addressing_config_kwargs(config.endpoint_url, config.addressing_style),
        ),
    )
    try:
        data: bytes = client.get_object(Bucket=bucket, Key=key)["Body"].read()
        return data
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") in ("NoSuchKey", "404"):
            return None
        raise


def _parse_dt(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _status_from_results(results: list[dict[str, Any]]) -> str:
    """Overall run status: failed if any node failed, else succeeded (ADR 0029)."""
    for node in results:
        if str(node.get("status", "")).lower() in _DBT_FAILURE_STATUSES:
            return "failed"
    return "succeeded"


#: dbt's result status for a test, as one of `EXTERNAL_TEST_STATUSES`. Anything else (a
#: ``runtime error``, a word a later dbt adds) is an error: the test did not give a verdict.
_TEST_STATUS_MAP = {
    "pass": "pass",  # nosec B105 - a dbt test status, not a credential
    "warn": "warn",
    "fail": "fail",
    "error": "error",
    "skipped": "skipped",
}


#: The dimension a dbt test type measures (ADR 0057 §8). Anything else stays unclassified.
TEST_TYPE_DIMENSIONS: dict[str, str] = {
    "not_null": "completeness",
    "unique": "uniqueness",
    "accepted_values": "validity",
    "relationships": "integrity",
    "dbt_utils.not_null_proportion": "completeness",
    "dbt_utils.not_empty_string": "completeness",
    "dbt_utils.at_least_one": "completeness",
    "dbt_utils.unique_combination_of_columns": "uniqueness",
    "dbt_utils.accepted_range": "validity",
    "dbt_utils.expression_is_true": "validity",
    "dbt_utils.not_constant": "validity",
    "dbt_utils.relationships_where": "integrity",
    "dbt_utils.recency": "timeliness",
    "dbt_utils.sequential_values": "consistency",
    "dbt_utils.equal_rowcount": "consistency",
    "dbt_utils.fewer_rows_than": "consistency",
    "dbt_utils.cardinality_equality": "consistency",
    "dbt_expectations.expect_column_values_to_not_be_null": "completeness",
    "dbt_expectations.expect_column_values_to_be_unique": "uniqueness",
    "dbt_expectations.expect_compound_columns_to_be_unique": "uniqueness",
    "dbt_expectations.expect_column_values_to_be_in_set": "validity",
    "dbt_expectations.expect_column_values_to_be_between": "validity",
    "dbt_expectations.expect_column_values_to_match_regex": "validity",
    "dbt_expectations.expect_row_values_to_have_recent_data": "timeliness",
    "dbt_expectations.expect_table_row_count_to_equal_other_table": "consistency",
}


def _test_result(test: ManifestTest, entry: dict[str, Any]) -> ExternalTestResult:
    """dbt's free-text ``message`` is not read: it can quote compiled SQL and row values
    (ADR 0057 §7)."""
    failures = entry.get("failures")
    elapsed = entry.get("execution_time")
    started_at, completed_at = _execute_timing(entry)
    return ExternalTestResult(
        unique_id=test.unique_id,
        name=test.name,
        test_type=test.test_type,
        column=test.column,
        attached_to=test.attached_to,
        severity=test.severity,
        dimension=TEST_TYPE_DIMENSIONS.get(test.test_type),
        status=_TEST_STATUS_MAP.get(str(entry.get("status", "")).lower(), "error"),
        failures=failures if isinstance(failures, int) and not isinstance(failures, bool) else None,
        execution_time_s=(
            float(elapsed)
            if isinstance(elapsed, (int, float)) and not isinstance(elapsed, bool)
            else None
        ),
        started_at=started_at,
        completed_at=completed_at,
    )


def _execute_timing(entry: dict[str, Any]) -> tuple[datetime | None, datetime | None]:
    """The span of the test's ``execute`` step; compiling is not running the test."""
    timing = entry.get("timing")
    for step in timing if isinstance(timing, list) else []:
        if isinstance(step, dict) and step.get("name") == "execute":
            return _parse_dt(step.get("started_at")), _parse_dt(step.get("completed_at"))
    return None, None


class DbtConnectionAdapter:
    """`ConnectionAdapter` for dbt — config validation + an artifacts-read probe."""

    # #1401: `artifacts_uri` is the store the credential reads from, and
    # `endpoint_url` (#1063) overrides the S3 host it is signed against.
    destination_fields: ClassVar[dict[str, tuple[str, ...]]] = {
        "secret": (
            "artifacts_uri",
            "endpoint_url",
            "account_url",
            "auth_type",
            "tenant_id",
            "client_id",
        )
    }

    # A local `file://` artifacts path needs no credential (the class docstring above) — mirrored by
    # the frontend's `optionalSecret: true` for `dbt` in `connectionFormSpec.ts`.
    secret_optional = True

    def validate_config(self, raw: dict[str, Any]) -> DbtConfig:
        return DbtConfig.model_validate(raw)

    def credential_expiry(self, raw: dict[str, Any], secret: str, **_: Any) -> datetime | None:
        """When the artifacts-store credential stops working (#838), or ``None``."""
        config = self.validate_config(raw)
        # A client secret carries no readable lifetime (its expiry lives in Entra).
        if urlparse(config.artifacts_uri).scheme != "adls" or config.auth_type != "key":
            return None
        return azure_sas_expiry(secret)

    def test(self, raw: dict[str, Any], secret: str | None, **_: Any) -> None:
        """Read the first job's `latest/run_results.json`; raise on any failure, absence included.

        A mistyped `artifacts_uri` or job reads as absent, and the poller would then find nothing
        forever while the connection showed green (#2215).
        """
        config = self.validate_config(raw)
        job = config.jobs[0]
        # A cached token would keep a revoked client secret testing green.
        if _read_artifact(config, job, secret, fresh_token=True) is None:
            raise DbtArtifactNotFoundError(
                f"no run_results.json at {config.artifacts_uri}/{job}/{_RUN_RESULTS_RELPATH}. "
                "Check artifacts_uri and the job name, or run the job once so it publishes "
                "its artifacts."
            )


class DbtArtifactNotFoundError(SafeMonitorError):
    """The artifacts store answered, but holds no run_results.json where the config points."""


class DbtProvider:
    """`OrchestrationProvider` for dbt — signed-callback parse + artifacts poll."""

    provider = "dbt"
    display_name = "dbt"
    resource_config_key = "project_name"
    pipelines_config_key: str | None = "jobs"
    multiple_per_env = True
    # Signed-callback (HMAC) auth scheme — ADR 0029.
    webhook_auth = WebhookAuthDescriptor(
        mode="hmac",
        secret_setting="dbt_webhook_secret_name",  # noqa: S106  # nosec B106 -- Settings attr name, not a secret
    )

    def parse_event(self, payload: bytes, headers: Mapping[str, str]) -> RunUpdate:
        try:
            body = json.loads(payload)
        except (ValueError, TypeError) as exc:
            raise MalformedEventError("event body is not valid JSON") from exc
        if not isinstance(body, dict):
            raise MalformedEventError("event body must be a JSON object")

        project_name = body.get("project_name")
        job_name = body.get("job_name")
        invocation_id = body.get("invocation_id")
        raw_status = body.get("status")
        missing = [
            name
            for name, value in (
                ("project_name", project_name),
                ("job_name", job_name),
                ("invocation_id", invocation_id),
                ("status", raw_status),
            )
            if not value
        ]
        if missing:
            raise MalformedEventError(
                "event missing required field(s)", detail={"missing": missing}
            )

        status = _EVENT_STATUS_MAP.get(str(raw_status).lower())
        if status is None:
            raise MalformedEventError("unrecognised dbt run status", detail={"status": raw_status})

        return RunUpdate(
            provider_run_id=str(invocation_id),
            pipeline_or_dag_id=str(job_name),
            resource_name=str(project_name),
            status=status,
            started_at=_parse_dt(body.get("started_at")),
            finished_at=_parse_dt(body.get("finished_at")),
            failure_reason=str(body["error"]) if status == "failed" and body.get("error") else None,
        )

    def fetch_run_detail(
        self, config: Mapping[str, Any], secret: str, provider_run_id: str
    ) -> RunUpdate:
        # The signed callback / artifact is authoritative; nothing to enrich. The
        # persistence layer treats NotImplementedError as "skip enrichment".
        raise NotImplementedError("dbt artifacts are authoritative; no REST enrichment")

    def read_manifest(self, config: dict[str, Any], secret: str, job: str) -> bytes | None:
        """Read a job's ``latest/manifest.json`` for lineage (ADR 0034, #759)."""
        cfg = DbtConfig.model_validate(dict(config))
        return _read_artifact(cfg, job, secret, _MANIFEST_RELPATH)

    def read_test_results(
        self, config: Mapping[str, Any], secret: str | None, run: PipelineRunRef
    ) -> ExternalTestBatch | ExternalTestsUnavailable:
        """The data-test outcomes of one dbt invocation (ADR 0057 §1), from the job's
        ``latest/run_results.json`` and ``latest/manifest.json``. Both must carry the run's
        ``invocation_id``: dbt rewrites the manifest on any invocation, so artifacts from
        another one are ``stale``, never attributed to this run."""
        cfg = DbtConfig.model_validate(dict(config))
        job = run.pipeline_or_dag_id
        raw_results = _read_artifact(cfg, job, secret)
        if raw_results is None:
            return ExternalTestsUnavailable("missing", "run_results.json")
        try:
            doc = load_json_artifact(raw_results, context=f"dbt run_results job={job}")
            invocation_id = str(doc["metadata"]["invocation_id"])
            generated_at = _parse_dt(doc["metadata"].get("generated_at"))
            entries = doc.get("results")
        except (ArtifactTooLargeError, ValueError, TypeError, KeyError, UnicodeDecodeError):
            return ExternalTestsUnavailable("malformed", "run_results.json")
        if invocation_id != run.provider_run_id:
            return ExternalTestsUnavailable("stale", "run_results.json", generated_at)
        raw_manifest = _read_artifact(cfg, job, secret, _MANIFEST_RELPATH)
        if raw_manifest is None:
            return ExternalTestsUnavailable("missing", "manifest.json")
        try:
            graph = parse_manifest(raw_manifest, include_tests=True)
        except ManifestParseError as exc:
            return ExternalTestsUnavailable("malformed", f"manifest.json: {exc}")
        if graph.invocation_id != run.provider_run_id:
            return ExternalTestsUnavailable("stale", "manifest.json")
        results = tuple(
            _test_result(graph.tests[entry["unique_id"]], entry)
            for entry in (entries if isinstance(entries, list) else [])
            if isinstance(entry, dict)
            and isinstance(entry.get("unique_id"), str)
            and entry["unique_id"] in graph.tests
        )
        return ExternalTestBatch(
            provider_run_id=run.provider_run_id,
            pipeline_or_dag_id=job,
            generated_at=generated_at,
            adapter_type=graph.adapter_type,
            datasets=graph.nodes,
            virtual_nodes=graph.ephemeral,
            results=results,
            known_tests=frozenset(graph.tests),
        )

    def list_recent_runs(
        self, config: Mapping[str, Any], secret: str, since: datetime
    ) -> list[RunUpdate]:
        """Poll each configured job's `latest/run_results.json`, newest-only."""
        cfg = DbtConfig.model_validate(dict(config))
        updates: list[RunUpdate] = []
        for job in cfg.jobs:
            raw = _read_artifact(cfg, job, secret)
            if raw is None:
                continue
            try:
                # Shared capped+logged loader — the poll path must not `json.loads`
                # an unbounded artifact any more than the manifest parser does (#759).
                doc = load_json_artifact(raw, context=f"dbt run_results job={job}")
                metadata = doc["metadata"]
                invocation_id = metadata["invocation_id"]
                results = doc.get("results", [])
            except (ArtifactTooLargeError, ValueError, TypeError, KeyError, UnicodeDecodeError):
                # A malformed / oversized artifact for one job skips that job — but
                # now log it (the review: the silent `continue` hid a bad payload).
                log.warning("dbt_run_results_skipped", job=job, project=cfg.project_name)
                continue
            finished_at = _parse_dt(metadata.get("generated_at"))
            # `since` is always aware (UTC); only compare when generated_at parsed to an aware
            # datetime too.
            if finished_at is not None and finished_at.tzinfo is not None and finished_at < since:
                continue
            updates.append(
                RunUpdate(
                    provider_run_id=str(invocation_id),
                    pipeline_or_dag_id=job,
                    resource_name=cfg.project_name,
                    status=_status_from_results(results),
                    started_at=_parse_dt(metadata.get("invocation_started_at")),
                    finished_at=finished_at,
                )
            )
        return updates
