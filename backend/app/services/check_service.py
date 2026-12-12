"""Check CRUD — checks are GX expectations nested under a suite."""

from __future__ import annotations

import enum
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Final
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import func, null, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from backend.app.core import usage_telemetry
from backend.app.core.errors import DataQError
from backend.app.core.logging import get_logger
from backend.app.datasources.base import FLAT_FILE_TYPES
from backend.app.datasources.databricks_dqx import (
    DQX_ENGINE,
    DQX_EXPECTATION_TYPES,
    DQX_KINDS,
    DqxConfigError,
    build_dqx_rule,
)
from backend.app.datasources.engines import engines_for
from backend.app.datasources.expectation_allowlist import (
    ALLOWED_EXPECTATION_TYPES,
    DATAFRAME_ONLY_EXPECTATION_TYPES,
    UNBANDED_EXPECTATION_TYPES,
    is_allowed,
)
from backend.app.datasources.monitors import (
    AGGREGATE,
    AGGREGATE_MEDIAN,
    ANOMALY,
    FRESHNESS,
    MONITOR_KINDS,
    PII_DRIFT,
    SCHEMA_DRIFT,
    WHOLE_TABLE_YEARLY_METRICS,
    MonitorConfigError,
    anomaly_params,
    monitor_expectation_type,
    validate_monitor_config,
)
from backend.app.datasources.sampling import (
    SAMPLING_ROW_COUNT_CONFLICT,
    is_row_count_expectation,
)
from backend.app.datasources.snowflake_dmf import (
    DMF_ACCEPTED_VALUES,
    DMF_CONFIG_KEYS,
    DMF_CUSTOM,
    DMF_ENGINE,
    DMF_EXPECTATION_TYPES,
    DMF_KINDS,
    DMF_UNBANDABLE_TYPES,
    build_accepted_values_scan,
    build_custom_dmf_statement,
)
from backend.app.datasources.sql import is_sql_identifier
from backend.app.datasources.sql_engines import sql_engine
from backend.app.db.models import (
    CHECK_ENGINES,
    CHECK_ORDER,
    COMPARISON_KIND,
    DQ_DIMENSIONS,
    GX_ENGINE,
    IMPORTED_ORIGIN,
    ORCHESTRATION_PROVIDERS,
    Check,
    CheckVersion,
    Connection,
    Result,
    Run,
    Suite,
)
from backend.app.services import (
    audit_scrub,
    audit_service,
    coverage_settings_service,
    import_guard,
    result_rollup,
    suggestion_claims,
    tag_service,
    version_redaction,
)
from backend.app.services.check_dimension import is_valid_dimension, resolve_dimension
from backend.app.services.custom_sql import (
    SQL_QUERYABLE_TYPES,
    TSQL_CTE_IN_DERIVED_TABLE,
    CustomSqlInvalidError,
    is_custom_sql,
    starts_with_cte,
    validate_custom_sql_check,
    validate_query,
)
from backend.app.services.monitor_baseline import get_baseline as _get_monitor_baseline
from backend.app.services.run_target import SuiteTargetInvalidError, resolve_target
from backend.app.services.suite_service import get_suite
from backend.app.services.value_set_guard import reject_masked_value_set

log = get_logger(__name__)

# Authorable kinds: GX expectations, every registered monitor kind (ADR 0012 — freshness/volume,
# schema_drift #592, anomaly #593), and `comparison` (ADR 0015).
_V1_SUPPORTED_KINDS = {"expectation", *MONITOR_KINDS, COMPARISON_KIND}

# Canonical expectation_types for a comparison check (mirrors `monitor:<kind>`).
COMPARISON_EXPECTATION_TYPE = "comparison:records"
COMPARISON_EXPECTATION_TYPES = ("comparison:records", "comparison:columns")

# The flat-file datasources.
FILE_TYPES = FLAT_FILE_TYPES

# Datasources whose runner implements `run_monitors` (a `MonitorRunner`) — the author-time gate for
# freshness/volume checks.
MONITOR_CAPABLE_TYPES = frozenset({*SQL_QUERYABLE_TYPES, "iceberg", *FILE_TYPES})

# schema_drift (#592) introspects the target's column shape through the baseline-diff executor
# (`services/schema_drift.py`) — not the runner.
SCHEMA_DRIFT_CAPABLE_TYPES = MONITOR_CAPABLE_TYPES

# anomaly (#593) is stateful like schema_drift, but it does not reach the runner EITHER.
ANOMALY_CAPABLE_TYPES = frozenset(SQL_QUERYABLE_TYPES)

# Each stateful kind's capability set; scalar kinds all use MONITOR_CAPABLE_TYPES.
# pii_drift (ADR 0049 phase 2) profiles the target through the profiler, which covers exactly the
# monitor-capable set (every SQL type, Iceberg and the flat-file stores).
PII_DRIFT_CAPABLE_TYPES = frozenset(MONITOR_CAPABLE_TYPES)

_CAPABLE_TYPES_BY_KIND: dict[str, frozenset[str]] = {
    SCHEMA_DRIFT: SCHEMA_DRIFT_CAPABLE_TYPES,
    ANOMALY: ANOMALY_CAPABLE_TYPES,
    PII_DRIFT: PII_DRIFT_CAPABLE_TYPES,
}


class CheckNotFoundError(DataQError):
    status_code = 404
    code = "check_not_found"


class CheckConfigInvalidError(DataQError):
    status_code = 422
    code = "check_config_invalid"


class CheckVersionNotFoundError(DataQError):
    status_code = 404
    code = "check_version_not_found"


class CheckVersionIsCurrentError(DataQError):
    # The newest snapshot IS the check's saved state, which the check itself shows — redacting it
    # would hide nothing. Edit the check first (a new version), then redact.
    status_code = 409
    code = "check_version_current"


class CheckVersionRedactedError(DataQError):
    # Raised both for a second redaction and for a restore: an emptied config is not a config.
    status_code = 409
    code = "check_version_redacted"


# The unique-constraint name on `check_versions(check_id, version_no)` — the concurrency backstop a
# racing double-edit trips.
_VERSION_UNIQUE_CONSTRAINT = "uq_check_versions_check_version"


class CheckEditConflictError(DataQError):
    # A concurrent edit of the same check raced on the `(check_id, version_no)` snapshot backstop
    # (#309-adjacent C3): a benign write-write collision, so 409 (reload + retry).
    status_code = 409
    code = "check_edit_conflict"


def _connection_type(session: Session, suite: Suite) -> str:
    """The datasource type of the suite's connection — for custom-SQL gating."""
    connection = session.get(Connection, suite.connection_id)
    assert connection is not None
    return connection.type


def _connection_config(session: Session, suite: Suite) -> dict[str, Any]:
    """The suite's connection config — for gaps that depend on where it points."""
    connection = session.get(Connection, suite.connection_id)
    assert connection is not None
    return dict(connection.config or {})


def validate_kind(kind: str) -> None:
    """Reject an unsupported check kind (422). Shared by CRUD and suite import."""
    if kind not in _V1_SUPPORTED_KINDS:
        raise CheckConfigInvalidError(
            f"check kind {kind!r} is not supported in v1",
            detail={"kind": kind, "supported": sorted(_V1_SUPPORTED_KINDS)},
        )


def validate_engine(engine: str, *, connection_type: str) -> None:
    """Reject an engine the suite's connection doesn't offer (422, ADR 0036 §5)."""
    if engine not in CHECK_ENGINES:
        raise CheckConfigInvalidError(
            f"check engine {engine!r} is not recognised",
            detail={"engine": engine, "known": sorted(CHECK_ENGINES)},
        )
    offered = engines_for(connection_type)
    if engine not in offered:
        raise CheckConfigInvalidError(
            f"engine {engine!r} is not offered by this suite's connection "
            f"(type {connection_type!r}) — ADR 0036 anchors native engines to "
            "the connection that can run them",
            detail={
                "engine": engine,
                "connection_type": connection_type,
                "offered": sorted(offered),
            },
        )


def _validate_dqx(*, kind: str, expectation_type: str, config: dict[str, Any]) -> None:
    """The dqx matrix: expectation kind, a curated `dqx:*` type, and a config the rule builder
    accepts — the same builder the run path uses, so authoring and running cannot disagree."""
    if kind not in DQX_KINDS:
        raise CheckConfigInvalidError(
            f"the dqx engine cannot evaluate kind {kind!r} — it evaluates the dqx:* checks",
            detail={"engine": DQX_ENGINE, "kind": kind, "supported_kinds": sorted(DQX_KINDS)},
        )
    if expectation_type not in DQX_EXPECTATION_TYPES:
        raise CheckConfigInvalidError(
            f"expectation_type {expectation_type!r} is not a dqx check",
            detail={"engine": DQX_ENGINE, "supported_types": sorted(DQX_EXPECTATION_TYPES)},
        )
    try:
        build_dqx_rule(expectation_type, config)
    except DqxConfigError as exc:
        raise CheckConfigInvalidError(
            exc.message, detail={"expectation_type": expectation_type}
        ) from exc


def validate_engine_compatibility(
    engine: str,
    *,
    kind: str,
    expectation_type: str,
    config: dict[str, Any],
    warn_threshold: Decimal | None,
    fail_threshold: Decimal | None,
    critical_threshold: Decimal | None,
) -> None:
    """The engine's supported matrix (ADR 0036 §4) — 422 for a kind/type/config
    the engine cannot evaluate. Shared by create, update, restore and suite
    import (the one-gate-per-rule discipline).
    """
    if engine == DQX_ENGINE:
        _validate_dqx(kind=kind, expectation_type=expectation_type, config=config)
        return
    if engine != DMF_ENGINE:
        return
    if kind not in DMF_KINDS:
        raise CheckConfigInvalidError(
            f"the dmf engine cannot evaluate kind {kind!r} — it evaluates "
            "freshness and the dmf:* column metrics",
            detail={"engine": engine, "kind": kind, "supported_kinds": sorted(DMF_KINDS)},
        )
    if kind != "expectation":
        return  # freshness/volume config is the monitor validators' job
    if expectation_type not in DMF_EXPECTATION_TYPES:
        raise CheckConfigInvalidError(
            f"expectation_type {expectation_type!r} is not a dmf metric",
            detail={"engine": engine, "supported_types": sorted(DMF_EXPECTATION_TYPES)},
        )
    keys = DMF_CONFIG_KEYS[expectation_type]
    unknown_keys = sorted(set(config) - keys)
    if unknown_keys:
        raise CheckConfigInvalidError(
            f"a {expectation_type} config takes exactly {sorted(keys)}; unknown keys: "
            f"{', '.join(unknown_keys)}",
            detail={"expectation_type": expectation_type, "unknown_keys": unknown_keys},
        )
    if expectation_type == DMF_ACCEPTED_VALUES:
        try:
            build_accepted_values_scan(config, table="t", schema=None)
        except MonitorConfigError as exc:
            raise CheckConfigInvalidError(
                str(exc), detail={"expectation_type": expectation_type}
            ) from exc
    if expectation_type == DMF_CUSTOM:
        # The run path's own builder, so authoring and running cannot disagree on what is valid.
        try:
            build_custom_dmf_statement(config, table="t", schema=None)
        except MonitorConfigError as exc:
            raise CheckConfigInvalidError(
                str(exc), detail={"expectation_type": expectation_type}
            ) from exc
    elif not is_sql_identifier(config.get("column")):
        raise CheckConfigInvalidError(
            "a dmf column metric needs a valid 'column' identifier in config",
            detail={"expectation_type": expectation_type},
        )
    thresholds_set = any(
        t is not None for t in (warn_threshold, fail_threshold, critical_threshold)
    )
    if expectation_type in DMF_UNBANDABLE_TYPES:
        if thresholds_set:
            raise CheckConfigInvalidError(
                f"{expectation_type} does not accept thresholds: severity bands treat a "
                "higher metric as worse, but a unique count degrades DOWNWARD — a "
                "threshold would invert its meaning. It records the metric for trends.",
                detail={"expectation_type": expectation_type},
            )
    elif not _has_positive_threshold(fail_threshold, critical_threshold):
        raise CheckConfigInvalidError(
            f"a {expectation_type} check needs a positive fail or critical threshold — "
            "without one it can never fail (no threshold) or always fails (zero)",
            detail={"expectation_type": expectation_type},
        )


def validate_dimension(dimension: str | None) -> str | None:
    """Reject a DQ dimension outside the seven canonical ones (422), ADR 0038."""
    if dimension is not None and not is_valid_dimension(dimension):
        raise CheckConfigInvalidError(
            f"unknown DQ dimension {str(dimension)[:_ERROR_ECHO_MAX_CHARS]!r}",
            detail={
                "dimension": str(dimension)[:_ERROR_ECHO_MAX_CHARS],
                "supported": sorted(DQ_DIMENSIONS),
            },
        )
    return dimension


# Mirrors the `checks.name` / `checks.expectation_type` column widths (db/models.py) and the REST
# `CheckCreate`/`CheckUpdate` Field bounds (api/v1/checks.py).
_NAME_MAX_LEN = 256
_EXPECTATION_TYPE_MAX_LEN = 128


def validate_lengths(*, name: str | None, expectation_type: str | None) -> None:
    if name is not None and not (1 <= len(name) <= _NAME_MAX_LEN):
        raise CheckConfigInvalidError(
            f"name must be 1-{_NAME_MAX_LEN} characters",
            detail={"field": "name", "length": len(name), "max": _NAME_MAX_LEN},
        )
    if expectation_type is not None and not (
        1 <= len(expectation_type) <= _EXPECTATION_TYPE_MAX_LEN
    ):
        raise CheckConfigInvalidError(
            f"expectation_type must be 1-{_EXPECTATION_TYPE_MAX_LEN} characters",
            detail={
                "field": "expectation_type",
                "length": len(expectation_type),
                "max": _EXPECTATION_TYPE_MAX_LEN,
            },
        )


def validate_threshold_ordering(
    *,
    warn_threshold: Decimal | None,
    fail_threshold: Decimal | None,
    critical_threshold: Decimal | None,
) -> None:
    """Reject negative or out-of-order severity thresholds at author time (422)."""
    for field, value in (
        ("warn_threshold", warn_threshold),
        ("fail_threshold", fail_threshold),
        ("critical_threshold", critical_threshold),
    ):
        if value is not None and value < 0:
            raise CheckConfigInvalidError(
                f"{field} must be non-negative, not {value}",
                detail={"field": field, "value": str(value)},
            )
    pairs = (
        ("warn_threshold", warn_threshold, "fail_threshold", fail_threshold),
        ("fail_threshold", fail_threshold, "critical_threshold", critical_threshold),
        ("warn_threshold", warn_threshold, "critical_threshold", critical_threshold),
    )
    for lower_field, lower, upper_field, upper in pairs:
        if lower is not None and upper is not None and lower > upper:
            raise CheckConfigInvalidError(
                f"{lower_field} ({lower}) must be <= {upper_field} ({upper}) — "
                "severity thresholds band an increasingly bad metric, so they "
                "must be non-decreasing",
                detail={lower_field: str(lower), upper_field: str(upper)},
            )


def validate_monitor_check(
    kind: str,
    config: dict[str, Any],
    *,
    expectation_type: str,
    connection_type: str,
    warn_threshold: Decimal | None,
    fail_threshold: Decimal | None,
    critical_threshold: Decimal | None,
    session: Session | None = None,
) -> None:
    """Validate a monitor check of any kind at author time (create/update). ``session`` lets
    an anomaly check's attached seasonal periods be looked up; without it only their shape
    is checked."""
    # Same #651 string-size cap as expectation/comparison checks (#1787).
    _reject_oversized_config(config)
    capable = _CAPABLE_TYPES_BY_KIND.get(kind, MONITOR_CAPABLE_TYPES)
    if connection_type not in capable:
        raise CheckConfigInvalidError(
            f"{kind} monitor checks are not supported on a {connection_type!r} datasource",
            detail={
                "connection_type": connection_type,
                "supported": sorted(capable),
            },
        )
    expected_type = monitor_expectation_type(kind)
    if expectation_type != expected_type:
        raise CheckConfigInvalidError(
            f"a {kind} monitor's expectation_type must be {expected_type!r}, not "
            f"{expectation_type!r}",
            detail={"kind": kind, "expectation_type": expectation_type},
        )
    try:
        validate_monitor_config(kind, config)
    except MonitorConfigError as exc:
        # The envelope is echoed to the client and logged: never round-trip the caller's config
        # through it — the message already names the offending field (#1787).
        raise CheckConfigInvalidError(str(exc)[:500], detail={"kind": kind}) from exc
    # A column-less freshness monitor measures ARRIVAL time, which only a datasource with a native
    # per-object timestamp can answer (#520).
    if kind == FRESHNESS and config.get("column") is None and connection_type not in FILE_TYPES:
        raise CheckConfigInvalidError(
            f"a freshness monitor on {connection_type!r} needs a timestamp column — "
            "only flat-file datasources can measure freshness from file arrival time",
            detail={"kind": kind, "connection_type": connection_type},
        )
    if kind == FRESHNESS and not _has_positive_threshold(fail_threshold, critical_threshold):
        raise CheckConfigInvalidError(
            "a freshness monitor needs a positive fail or critical age threshold (hours) — "
            "without one it can never fail (no threshold) or always fails (zero)",
            detail={"kind": kind},
        )
    if kind == ANOMALY and not _has_positive_threshold(fail_threshold, critical_threshold):
        raise CheckConfigInvalidError(
            "an anomaly monitor needs a positive fail or critical z-score threshold "
            "(standard deviations from the learned baseline) — without one it can never "
            "fail (no threshold) or always fails (zero)",
            detail={"kind": kind},
        )
    if kind == ANOMALY and session is not None:
        require_seasonal_periods(session, config)
    if kind == AGGREGATE:
        _validate_aggregate_check(
            config,
            connection_type=connection_type,
            thresholds=(warn_threshold, fail_threshold, critical_threshold),
        )


def require_seasonal_periods(
    session: Session, config: dict[str, Any], *, lock: bool = True
) -> None:
    """Every calendar entry an anomaly config attaches must exist (ADR 0048 decision 5). On
    a save the rows are share-locked for the caller's transaction, so a delete cannot land
    between this check and the commit; a preview passes ``lock=False``. The ids are written
    back in their canonical spelling, which is what the delete guard searches for."""
    from backend.app.services import seasonal_period_service

    ids = anomaly_params(config, authoring=True).seasonal_periods
    if config.get(seasonal_period_service.CONFIG_KEY) is not None:
        config[seasonal_period_service.CONFIG_KEY] = [str(i) for i in ids]
    unknown = seasonal_period_service.unknown_ids(session, ids, lock=lock)
    if unknown:
        raise CheckConfigInvalidError(
            "seasonal_periods names calendar entries that do not exist: "
            + ", ".join(str(i) for i in unknown),
            detail={"kind": ANOMALY, "unknown_seasonal_periods": [str(i) for i in unknown]},
        )


def _validate_aggregate_check(
    config: dict[str, Any],
    *,
    connection_type: str,
    thresholds: tuple[Decimal | None, Decimal | None, Decimal | None],
) -> None:
    if any(t is not None for t in thresholds):
        raise CheckConfigInvalidError(
            "an aggregate monitor takes no warn/fail/critical threshold: those band a metric "
            "that only gets worse upward, and an aggregate fails too low as well as too high. "
            "Set its two-sided bands in config instead (min_value/max_value, "
            "warn_min/warn_max, critical_min/critical_max)",
            detail={"kind": AGGREGATE},
        )
    spec = sql_engine(connection_type)
    if config.get("aggregate") == AGGREGATE_MEDIAN and spec is not None and not spec.exact_median:
        raise CheckConfigInvalidError(
            f"{spec.display_name} has no exact median aggregate (only an approximate "
            "percentile), so a median monitor can't be computed there — use mean, or a "
            "custom-SQL check with the engine's approximate percentile",
            detail={"kind": AGGREGATE, "connection_type": connection_type},
        )


def _has_positive_threshold(fail: Decimal | None, critical: Decimal | None) -> bool:
    """Whether a fail or critical threshold is set to a positive value."""
    return (fail is not None and fail > 0) or (critical is not None and critical > 0)


def _validate_comparison_keys(keys: Any) -> None:
    """`config.keys` — the join keys the diff matches rows on (ADR 0015 §1)."""
    if not isinstance(keys, list) or not keys:
        raise CheckConfigInvalidError(
            "a comparison check needs config.keys — a non-empty list of join key columns",
            detail={"field": "config.keys"},
        )
    for i, key in enumerate(keys):
        if isinstance(key, str) and key.strip():
            continue
        if (
            isinstance(key, dict)
            and isinstance(key.get("source"), str)
            and key["source"].strip()
            and isinstance(key.get("target"), str)
            and key["target"].strip()
        ):
            continue
        raise CheckConfigInvalidError(
            "each comparison join key must be a column name or a "
            '{"source": ..., "target": ...} mapping of non-empty names',
            detail={"field": f"config.keys[{i}]"},
        )


def _validate_side_query(query: Any, *, connection_type: str, field: str) -> None:
    """A per-side SQL projection must be read-only (ADR 0019 rules) and its side's
    connection must be SQL-queryable (Iceberg/flat-file reads are native, not SQL).
    """
    if connection_type not in SQL_QUERYABLE_TYPES:
        raise CheckConfigInvalidError(
            f"{field}: a comparison SQL query requires a SQL datasource, "
            f"not {connection_type!r}",
            detail={"field": field, "supported": sorted(SQL_QUERYABLE_TYPES)},
        )
    try:
        validate_query(query, connection_type=connection_type)
    except CustomSqlInvalidError as exc:
        raise CheckConfigInvalidError(
            f"invalid comparison query in {field}: {exc.message}",
            detail={"field": field, **(exc.detail or {})},
        ) from exc
    if connection_type == "mssql" and starts_with_cte(query, connection_type):
        raise CheckConfigInvalidError(
            f"invalid comparison query in {field}: {TSQL_CTE_IN_DERIVED_TABLE}",
            detail={"field": field},
        )


def _reject_oversized_config(config: dict[str, Any]) -> None:
    """422 when any config string (keys included) exceeds the #651 cap."""
    oversized = _find_oversized_string(config)
    if oversized is not None:
        # Bound the WHOLE path, not just each segment: deep nesting grows the accumulated path ~200
        # chars per level.
        if len(oversized) > _ERROR_ECHO_MAX_CHARS:
            oversized = oversized[:_ERROR_ECHO_MAX_CHARS] + "…"
        raise CheckConfigInvalidError(
            f"config value at {oversized} exceeds {_CONFIG_STRING_MAX_CHARS} characters",
            detail={"path": oversized, "max_chars": _CONFIG_STRING_MAX_CHARS},
        )


def validate_comparison_check(
    session: Session,
    *,
    config: dict[str, Any],
    expectation_type: str,
    source_connection_id: uuid.UUID | None,
    suite_connection_type: str,
) -> None:
    """Author-time validation for `kind='comparison'` checks (ADR 0015). All 422s."""
    # Same #651 string-size cap as expectation checks — no kind may persist a
    # config every GET / version snapshot / export re-emits unbounded.
    _reject_oversized_config(config)
    if expectation_type not in COMPARISON_EXPECTATION_TYPES:
        raise CheckConfigInvalidError(
            "a comparison check's expectation_type must be one of "
            f"{', '.join(COMPARISON_EXPECTATION_TYPES)}, not "
            f"{expectation_type[:_ERROR_ECHO_MAX_CHARS]!r}",
            detail={"expectation_type": expectation_type[:_ERROR_ECHO_MAX_CHARS]},
        )
    if source_connection_id is None:
        raise CheckConfigInvalidError(
            "a comparison check needs source_connection_id — the baseline connection "
            "the suite's dataset is compared against",
            detail={"field": "source_connection_id"},
        )
    source_conn = session.get(Connection, source_connection_id)
    if source_conn is None:
        raise CheckConfigInvalidError(
            "source connection not found",
            detail={"source_connection_id": str(source_connection_id)},
        )
    if source_conn.type in ORCHESTRATION_PROVIDERS:
        # Orchestration providers are never queryable datasources (CLAUDE.md §4).
        raise CheckConfigInvalidError(
            "orchestration providers cannot be a comparison source; pick a datasource "
            "connection",
            detail={"source_connection_id": str(source_connection_id), "type": source_conn.type},
        )

    source_spec = config.get("source")
    if not isinstance(source_spec, dict):
        raise CheckConfigInvalidError(
            "a comparison check needs config.source — the source dataset spec "
            "(same shape as a suite target)",
            detail={"field": "config.source"},
        )
    if "query" in source_spec:
        _validate_side_query(
            source_spec["query"], connection_type=source_conn.type, field="config.source.query"
        )
    else:
        if "sampling" in source_spec:
            # `resolve_target` below would happily ACCEPT a sampling block on a capable source type.
            raise CheckConfigInvalidError(
                "a comparison source does not support 'sampling' — decided, not "
                "just unbuilt, see ADR 0015's 2026-09-16 amendment (#1331): two "
                "independent samples of the two sides would share almost no keys "
                "and report a confidently wrong reconciliation. Narrow the source "
                "with config.source.query, or set config.max_rows deliberately.",
                detail={"field": "config.source.sampling"},
            )
        try:
            resolve_target(source_conn.type, source_spec)
        except SuiteTargetInvalidError as exc:
            raise CheckConfigInvalidError(
                f"invalid config.source for a {source_conn.type} source: {exc.message}",
                detail={"field": "config.source", **(exc.detail or {})},
            ) from exc

    if "target_query" in config:
        _validate_side_query(
            config["target_query"],
            connection_type=suite_connection_type,
            field="config.target_query",
        )

    _validate_comparison_keys(config.get("keys"))

    if "tolerance" in config:
        # Same shape check the engine applies at run time (defence in depth) —
        # surfaced as the authoring 422 code.
        from backend.app.datasources.comparison import ComparisonInputError, parse_tolerance

        try:
            parse_tolerance(config["tolerance"])
        except ComparisonInputError as exc:
            raise CheckConfigInvalidError(exc.message, detail=exc.detail) from exc

    max_rows = config.get("max_rows")
    # bool is an int subclass: {"max_rows": true} would otherwise pass as 1 and
    # silently cap the diff to a single row when the #794 runner lands.
    if max_rows is not None and (
        isinstance(max_rows, bool) or not isinstance(max_rows, int) or max_rows <= 0
    ):
        raise CheckConfigInvalidError(
            "config.max_rows must be a positive integer when set",
            detail={"field": "config.max_rows"},
        )


# Longest string allowed anywhere in an expectation config (keys AND values).
_CONFIG_STRING_MAX_CHARS = 10_000

# The reported path/type in a 422 is bounded too — the error envelope is echoed
# to the client and logged, so it must not round-trip the oversized input.
_ERROR_ECHO_MAX_CHARS = 200


def _find_oversized_string(value: Any, path: str = "config") -> str | None:
    """Depth-first search for a string over the cap (dict keys included);
    returns its (bounded) path, or None.
    """
    if isinstance(value, str):
        return path if len(value) > _CONFIG_STRING_MAX_CHARS else None
    if isinstance(value, dict):
        for key, item in value.items():
            # str() first: JSON transports only produce string keys, but a
            # direct Python caller may not — slicing an int key would TypeError.
            key_repr = str(key)[:_ERROR_ECHO_MAX_CHARS]
            if isinstance(key, str) and len(key) > _CONFIG_STRING_MAX_CHARS:
                return f"{path}.{key_repr}… (key)"
            found = _find_oversized_string(item, f"{path}.{key_repr}")
            if found:
                return found
    if isinstance(value, list):
        for i, item in enumerate(value):
            found = _find_oversized_string(item, f"{path}[{i}]")
            if found:
                return found
    return None


def reject_row_count_on_sampled_suite(
    session: Session, suite: Suite, expectation_type: str
) -> None:
    """422 for a row-count expectation on a suite whose target samples (#595 C6)."""
    if not is_row_count_expectation(expectation_type) or not suite.target:
        return
    connection_type = _connection_type(session, suite)
    try:
        sampling = resolve_target(connection_type, suite.target).sampling
    except SuiteTargetInvalidError:
        # A target that no longer resolves is its own (separate) problem, and it is not this gate's
        # job to report it.
        return
    if sampling is not None:
        raise CheckConfigInvalidError(
            SAMPLING_ROW_COUNT_CONFLICT,
            detail={"expectation_type": expectation_type, "field": "expectation_type"},
        )


def reject_thresholds_on_unbanded(
    expectation_type: str,
    *,
    warn_threshold: Decimal | None,
    fail_threshold: Decimal | None,
    critical_threshold: Decimal | None,
) -> None:
    """422 for severity thresholds on a type whose result has no `unexpected_percent` —
    they could never fire, so refuse rather than store an inert knob (#1607).
    """
    if expectation_type not in UNBANDED_EXPECTATION_TYPES:
        return
    if warn_threshold is None and fail_threshold is None and critical_threshold is None:
        return
    raise CheckConfigInvalidError(
        f"{expectation_type} compares the column's distinct-value SET — its result has no "
        "unexpected-% for severity bands to read, so thresholds can never fire and are "
        "refused rather than stored inert. Remove them; the result is binary pass/fail.",
        detail={"expectation_type": expectation_type, "field": "thresholds"},
    )


def config_refused_expectation_types(
    connection_type: str, connection_config: dict[str, Any] | None
) -> list[str]:
    """The expectation types refused on THIS connection because of where it points (a Fabric
    SQL endpoint's temp-table types) — what the check editor hides. Type-wide refusals are the
    frontend catalog's own `unsupportedOn`; an unvalidatable config refuses nothing extra."""
    from backend.app.datasources.sql_engines import sql_engine

    spec = sql_engine(connection_type)
    if spec is None or spec.config_unsupported_expectation_types is None:
        return []
    try:
        validated = spec.validate_config(dict(connection_config or {}))
    except ValueError:
        return []
    types, _reason = spec.config_unsupported_expectation_types(validated)
    return sorted(types)


def reject_dataframe_only_expectation(
    expectation_type: str,
    *,
    connection_type: str,
    connection_config: dict[str, Any] | None = None,
) -> None:
    """422 for an expectation GX cannot evaluate on this connection's SQL batch (#1509) — a
    dataframe-only type, or one the engine's dialect has no translation for (#1679: regex on
    SQL Server).

    Hiding it in the editor is not enough — the API, MCP and suite import all reach the same
    rows, and the alternative is a check that saves cleanly and errors on every run. Takes the
    connection type rather than a Suite so import (which has no Suite yet) shares this gate
    instead of hand-rolling a second copy.
    """
    from backend.app.datasources.sql_engines import SQL_BATCH_CONNECTION_TYPES, sql_engine

    spec = sql_engine(connection_type)
    if spec is not None and expectation_type in spec.unsupported_expectation_types:
        raise CheckConfigInvalidError(
            f"{expectation_type} cannot run against a {spec.display_name} connection: "
            f"{spec.unsupported_reason}",
            detail={"expectation_type": expectation_type, "field": "expectation_type"},
        )
    if (
        spec is not None
        and connection_config is not None
        and spec.config_unsupported_expectation_types is not None
    ):
        try:
            validated = spec.validate_config(connection_config)
        except ValueError:
            validated = None  # an unvalidatable stored config is the connection's problem
        if validated is not None:
            types, reason = spec.config_unsupported_expectation_types(validated)
            if expectation_type in types:
                raise CheckConfigInvalidError(
                    f"{expectation_type} cannot run against this {spec.display_name} "
                    f"connection: {reason}",
                    detail={"expectation_type": expectation_type, "field": "expectation_type"},
                )
    if expectation_type not in DATAFRAME_ONLY_EXPECTATION_TYPES:
        return
    if connection_type not in SQL_BATCH_CONNECTION_TYPES:
        return
    raise CheckConfigInvalidError(
        f"{expectation_type} has no SQL implementation in Great Expectations, so it can never "
        f"run against a {connection_type} connection. Use a custom-SQL check instead.",
        detail={"expectation_type": expectation_type, "field": "expectation_type"},
    )


def validate_expectation_check(
    expectation_type: str,
    config: dict[str, Any],
    *,
    permitted_stored_type: str | None = None,
) -> None:
    """Author-time validation for `kind='expectation'` checks (#651, allowlisted in #1510).

    `permitted_stored_type`: a type already stored on the row being edited/restored —
    retaining it bypasses the allowlist (a legacy row must stay editable and restorable);
    GX resolvability and config validation still apply.
    """
    _reject_oversized_config(config)

    # Lazy: importing great_expectations is heavy (seconds), and the API process
    # only needs it on the authoring paths — same pattern as the vault client.
    import great_expectations.expectations as gxe
    from great_expectations.expectations.expectation import Expectation

    from backend.app.datasources.gx_runner import _expectation_class_name

    class_name = _expectation_class_name(expectation_type)
    expectation_cls = getattr(gxe, class_name, None)
    # The issubclass guard keeps a crafted type from resolving to a non-expectation
    # module attribute via the title-casing getattr.
    resolves_to_gx = isinstance(expectation_cls, type) and issubclass(expectation_cls, Expectation)
    if not is_allowed(expectation_type) and expectation_type != permitted_stored_type:
        # Bounded echo: REST caps expectation_type at 128 chars, but the MCP tools don't — never
        # round-trip an unbounded string through the 422 envelope and the error log.
        echoed = expectation_type[:_ERROR_ECHO_MAX_CHARS]
        # The two refusals are NOT the same problem, and saying so is the difference between
        # "fix your typo" and "this one is real, DataQ just doesn't run it".
        message = (
            f"expectation_type {echoed!r} is a Great Expectations expectation but is not in "
            "DataQ's vetted set, so it cannot be authored here — see `supported`, or express "
            "the rule as a custom-SQL check"
            if resolves_to_gx
            else f"unknown expectation_type {echoed!r} — not a Great Expectations expectation"
        )
        raise CheckConfigInvalidError(
            message,
            detail={
                "expectation_type": echoed,
                "recognised_by_great_expectations": resolves_to_gx,
                "supported": sorted(ALLOWED_EXPECTATION_TYPES),
            },
        )
    if not (isinstance(expectation_cls, type) and issubclass(expectation_cls, Expectation)):
        # Allowlisted and yet unresolvable: a GX upgrade renamed or dropped it. The parity test
        # catches that at build time; this keeps the run-time answer a 422 rather than a
        # "NoneType is not callable" 500. (Repeats resolves_to_gx's condition inline so the
        # type-checker narrows expectation_cls for the construction below.)
        raise CheckConfigInvalidError(
            f"expectation_type {expectation_type[:_ERROR_ECHO_MAX_CHARS]!r} is enabled in DataQ "
            "but the installed Great Expectations no longer provides it",
            detail={"expectation_type": expectation_type[:_ERROR_ECHO_MAX_CHARS]},
        )
    try:
        expectation_cls(**config)
    except Exception as exc:
        # pydantic ValidationError (missing/wrong-typed/extra kwargs) or a GX
        # root-validator error; the message is user-actionable, so surface it.
        raise CheckConfigInvalidError(
            f"invalid config for {expectation_type[:_ERROR_ECHO_MAX_CHARS]}: {str(exc)[:500]}",
            detail={"expectation_type": expectation_type[:_ERROR_ECHO_MAX_CHARS]},
        ) from exc


def record_check_version(
    session: Session, check: Check, *, actor_id: uuid.UUID | None
) -> CheckVersion:
    """Append an immutable snapshot of `check`'s current state as its next version (a per-check
    sequence starting at 1). The caller commits — this only adds the row, so the snapshot and
    the create/update it records commit atomically.
    """
    # MAX over no rows is NULL → None; `or 0` makes the first version 1.
    current_max = session.scalar(
        select(func.max(CheckVersion.version_no)).where(CheckVersion.check_id == check.id)
    )
    next_no = (current_max or 0) + 1
    version = CheckVersion(
        check_id=check.id,
        version_no=next_no,
        name=check.name,
        kind=check.kind,
        engine=check.engine,
        expectation_type=check.expectation_type,
        dimension=check.dimension,
        source_connection_id=check.source_connection_id,
        config=check.config,
        warn_threshold=check.warn_threshold,
        fail_threshold=check.fail_threshold,
        critical_threshold=check.critical_threshold,
        enabled=check.enabled,
        changed_by=actor_id,
    )
    session.add(version)
    return version


def next_check_ordinal(session: Session, suite_id: uuid.UUID) -> int:
    """The position a new check takes: after every check the suite has.

    A check with no ordinal (written by a release that predates the column, or inserted
    directly) is numbered first, in the order it lists today, so the new check does not jump
    ahead of it. Two creates racing can draw the same number; `CHECK_ORDER` then falls back
    to ``created_at, id``.
    """
    highest = session.scalar(select(func.max(Check.ordinal)).where(Check.suite_id == suite_id)) or 0
    unnumbered = session.scalars(
        select(Check)
        .where(Check.suite_id == suite_id, Check.ordinal.is_(None))
        .order_by(*CHECK_ORDER)
    )
    for check in unnumbered:
        highest += 1
        check.ordinal = highest
    return highest + 1


def create_check(
    session: Session,
    *,
    suite_id: uuid.UUID,
    name: str,
    kind: str,
    expectation_type: str,
    config: dict[str, Any],
    warn_threshold: Decimal | None,
    fail_threshold: Decimal | None,
    critical_threshold: Decimal | None,
    source_connection_id: uuid.UUID | None = None,
    dimension: str | None = None,
    engine: str = GX_ENGINE,
    actor_id: uuid.UUID | None = None,
    origin: str = "user",
    machine_write: bool = False,
    unclassified: bool = False,
    enabled: bool = True,
    tags: Sequence[str] | None = None,
) -> Check:
    """Create a check in a suite, recording its first version (#280).

    ``unclassified`` stores no dimension instead of deriving one — the caller has an
    explicit "leave this unclassified" (a document's ``dimension: null``, ADR 0038), which
    ``dimension=None`` cannot say because it already means "derive".

    ``machine_write`` (the coverage loop, ADR 0047) keeps the write out of the audit log, which
    records deliberate acts by a principal only (ADR 0041 §2.1).
    """
    suite = get_suite(session, suite_id)  # 404 if the suite is missing
    import_guard.refuse_imported_suite(suite, action="add a check")
    if origin == IMPORTED_ORIGIN:
        raise import_guard.ImportedReadOnlyError(
            "only the test-results import creates imported checks", detail={"origin": origin}
        )
    validate_kind(kind)
    reject_masked_value_set(config)
    try:
        coverage_settings_service.validate_new_check(config, kind=kind, origin=origin)
    except coverage_settings_service.InheritEditError as exc:
        raise CheckConfigInvalidError(str(exc), detail={"kind": kind}) from exc
    validate_engine(engine, connection_type=_connection_type(session, suite))
    validate_engine_compatibility(
        engine,
        kind=kind,
        expectation_type=expectation_type,
        config=config,
        warn_threshold=warn_threshold,
        fail_threshold=fail_threshold,
        critical_threshold=critical_threshold,
    )
    validate_lengths(name=name, expectation_type=expectation_type)
    validate_threshold_ordering(
        warn_threshold=warn_threshold,
        fail_threshold=fail_threshold,
        critical_threshold=critical_threshold,
    )
    if kind != COMPARISON_KIND and source_connection_id is not None:
        raise CheckConfigInvalidError(
            "only comparison checks carry a source connection (ADR 0015)",
            detail={"kind": kind, "field": "source_connection_id"},
        )
    if kind in MONITOR_KINDS:
        validate_monitor_check(
            kind,
            config,
            expectation_type=expectation_type,
            connection_type=_connection_type(session, suite),
            warn_threshold=warn_threshold,
            fail_threshold=fail_threshold,
            critical_threshold=critical_threshold,
            session=session,
        )
    elif kind == COMPARISON_KIND:
        validate_comparison_check(
            session,
            config=config,
            expectation_type=expectation_type,
            source_connection_id=source_connection_id,
            suite_connection_type=_connection_type(session, suite),
        )
    elif is_custom_sql(expectation_type):
        validate_custom_sql_check(
            expectation_type=expectation_type,
            config=config,
            connection_type=_connection_type(session, suite),
        )
    elif engine in (DMF_ENGINE, DQX_ENGINE):
        # A dmf:* column metric — its whole config was validated by validate_engine_compatibility
        # above; it is not a GX expectation.
        pass
    else:
        validate_expectation_check(expectation_type, config)
        reject_row_count_on_sampled_suite(session, suite, expectation_type)
        reject_dataframe_only_expectation(
            expectation_type,
            connection_type=_connection_type(session, suite),
            connection_config=_connection_config(session, suite),
        )
    reject_thresholds_on_unbanded(
        expectation_type,
        warn_threshold=warn_threshold,
        fail_threshold=fail_threshold,
        critical_threshold=critical_threshold,
    )

    check = Check(
        suite_id=suite_id,
        name=name,
        kind=kind,
        engine=engine,
        expectation_type=expectation_type,
        dimension=(
            None
            if unclassified
            else resolve_dimension(
                expectation_type=expectation_type,
                kind=kind,
                explicit=validate_dimension(dimension),
            )
        ),
        source_connection_id=source_connection_id,
        config=config,
        warn_threshold=warn_threshold,
        fail_threshold=fail_threshold,
        critical_threshold=critical_threshold,
        origin=origin,
        ordinal=next_check_ordinal(session, suite_id),
        enabled=enabled,
    )
    session.add(check)
    session.flush()  # assign check.id so the v1 snapshot can reference it
    if tags:
        tag_service.set_tags(session, check, tags)
    record_check_version(session, check, actor_id=actor_id)
    if origin == "user" and not machine_write:
        # A rule waiting in the suite's review queue that a person has now authored directly
        # is decided, not still pending.
        suggestion_claims.claim_for_created_check(session, check, actor_id=actor_id)
    if not machine_write:
        audit_service.record_entity_change(
            session,
            action="check.create",
            entity_type="check",
            entity=check,
            actor=actor_id,
        )
    session.commit()
    session.refresh(check)
    log.info("check_created", check_id=str(check.id), suite_id=str(suite_id))
    usage_telemetry.emit(
        usage_telemetry.UsageEvent.CHECK_CREATED,
        session=session,
        kind=kind,
        engine=engine,
        datasource_type=_connection_type(session, suite),
        origin=origin,
    )
    return check


def list_checks(session: Session, suite_id: uuid.UUID) -> list[Check]:
    """List a suite's checks (404 if the suite does not exist)."""
    get_suite(session, suite_id)
    stmt = (
        select(Check)
        .options(selectinload(Check.tags))
        .where(Check.suite_id == suite_id)
        .order_by(*CHECK_ORDER)
    )
    return list(session.scalars(stmt))


def get_check(session: Session, suite_id: uuid.UUID, check_id: uuid.UUID) -> Check:
    """Fetch a check, enforcing that it belongs to `suite_id` (else 404)."""
    check = session.get(Check, check_id)
    if check is None or check.suite_id != suite_id:
        raise CheckNotFoundError(
            "check not found",
            detail={"suite_id": str(suite_id), "check_id": str(check_id)},
        )
    return check


def _validate_kind_specific_config(
    session: Session,
    suite_id: uuid.UUID,
    check: Check,
    *,
    expectation_type: str,
    config: dict[str, Any],
    warn_threshold: Decimal | None,
    fail_threshold: Decimal | None,
    critical_threshold: Decimal | None,
    source_connection_id: uuid.UUID | None,
    validate_expectation_config: bool,
    engine: str = GX_ENGINE,
    permitted_stored_type: str | None = None,
) -> None:
    """The kind-specific validation branch shared by `update_check` and `restore_check_version`
    (#283) — factored out to ONE place so a check kind added later, or a validator tightened,
    updates both callers instead of restore silently falling behind whichever hand-picked subset
    it called.
    """
    # Outside the validate_expectation_config flag: covers a threshold-only PATCH.
    reject_thresholds_on_unbanded(
        expectation_type,
        warn_threshold=warn_threshold,
        fail_threshold=fail_threshold,
        critical_threshold=critical_threshold,
    )
    if check.kind in MONITOR_KINDS:
        suite = get_suite(session, suite_id)
        validate_monitor_check(
            check.kind,
            config,
            expectation_type=expectation_type,
            connection_type=_connection_type(session, suite),
            warn_threshold=warn_threshold,
            fail_threshold=fail_threshold,
            critical_threshold=critical_threshold,
            session=session,
        )
    elif check.kind == COMPARISON_KIND:
        suite = get_suite(session, suite_id)
        validate_comparison_check(
            session,
            config=config,
            expectation_type=expectation_type,
            source_connection_id=source_connection_id,
            suite_connection_type=_connection_type(session, suite),
        )
    elif is_custom_sql(expectation_type):
        suite = get_suite(session, suite_id)
        validate_custom_sql_check(
            expectation_type=expectation_type,
            config=config,
            connection_type=_connection_type(session, suite),
        )
    elif engine in (DMF_ENGINE, DQX_ENGINE):
        # dmf:* column metric — validated by validate_engine_compatibility at
        # the caller; never a GX expectation, so the GX gate does not apply.
        pass
    elif validate_expectation_config:
        validate_expectation_check(
            expectation_type, config, permitted_stored_type=permitted_stored_type
        )
        suite = get_suite(session, suite_id)
        reject_row_count_on_sampled_suite(session, suite, expectation_type)
        reject_dataframe_only_expectation(
            expectation_type,
            connection_type=_connection_type(session, suite),
            connection_config=_connection_config(session, suite),
        )


def _record_version_and_commit(
    session: Session,
    check: Check,
    check_id: uuid.UUID,
    actor_id: uuid.UUID | None,
    *,
    audit_action: str = "check.update",
    audit_before: dict[str, Any] | None = None,
) -> Check:
    """Snapshot-if-modified + commit + the concurrent-edit-race → 409 mapping
    shared by `update_check` and `restore_check_version` (#283): both are a
    read-modify-write against the same `(check_id, version_no)` backstop, so
    both need the identical race handling, not two copies that can drift.
    """
    # Only snapshot a real change to the DEFINITION: a no-op write (identical fields, or restoring
    # the already-current version) must not mint a duplicate version, and neither must a change
    # to the labels alone — tags are not part of what a version records (#888).
    definition_modified = session.is_modified(check, include_collections=False)
    modified = definition_modified or session.is_modified(check)
    if definition_modified:
        record_check_version(session, check, actor_id=actor_id)
    try:
        # Audited on any real change, labels included: a no-op write (identical fields, or
        # restoring the already-current version) changed nothing.
        if modified:
            audit_service.record_entity_change(
                session,
                action=audit_action,
                entity_type="check",
                entity=check,
                actor=actor_id,
                before=audit_before,
            )
        session.commit()
    except IntegrityError as exc:
        # Roll back the poisoned tx, then map ONLY the version-snapshot collision to a 409 (reload
        # + retry): two concurrent edits computed the same next `version_no` and raced on the
        # `uq_check_versions_check_version` backstop.
        session.rollback()
        if _VERSION_UNIQUE_CONSTRAINT not in str(exc.orig):
            raise
        raise CheckEditConflictError(
            "this check was edited concurrently — reload and retry",
            detail={"check_id": str(check_id)},
        ) from exc
    session.refresh(check)
    return check


def _settle_inheritance(
    session: Session,
    check: Check,
    *,
    config: dict[str, Any] | None,
    warn_threshold: Decimal | _Keep | None,
    fail_threshold: Decimal | _Keep | None,
    critical_threshold: Decimal | _Keep | None,
) -> tuple[dict[str, Any], Decimal | None, Decimal | None, Decimal | None]:
    """The post-edit config and thresholds, with an automatic baseline's inherit flag
    settled (ADR 0047): an edit to its thresholds or shape pins it."""
    sent = {
        tier: value
        for tier, value in (
            ("warn", warn_threshold),
            ("fail", fail_threshold),
            ("critical", critical_threshold),
        )
        if not isinstance(value, _Keep)
    }
    # Only an automatic baseline can inherit, so only it needs the settings read.
    coverage = (
        coverage_settings_service.for_suite(session, get_suite(session, check.suite_id))
        if check.origin == "auto" and check.kind == ANOMALY
        else None
    )
    try:
        new_config, thresholds = coverage_settings_service.settle_edit(
            check, coverage, sent_config=config, sent_thresholds=sent
        )
    except coverage_settings_service.InheritEditError as exc:
        raise CheckConfigInvalidError(
            str(exc), detail={"field": coverage_settings_service.INHERIT_KEY}
        ) from exc
    return new_config, thresholds["warn"], thresholds["fail"], thresholds["critical"]


class _Keep(enum.Enum):
    """The one value of the "leave this field as it is" marker."""

    KEEP = enum.auto()


#: Passed for a threshold the update does not touch. `None` is a real value there (no
#: threshold at that tier), so it cannot also mean "not provided".
KEEP: Final = _Keep.KEEP


def update_check(
    session: Session,
    suite_id: uuid.UUID,
    check_id: uuid.UUID,
    *,
    name: str | None = None,
    expectation_type: str | None = None,
    config: dict[str, Any] | None = None,
    warn_threshold: Decimal | _Keep | None = KEEP,
    fail_threshold: Decimal | _Keep | None = KEEP,
    critical_threshold: Decimal | _Keep | None = KEEP,
    source_connection_id: uuid.UUID | None = None,
    dimension: str | None = None,
    engine: str | None = None,
    enabled: bool | None = None,
    tags: Sequence[str] | None = None,
    actor_id: uuid.UUID | None = None,
) -> Check:
    """Partial update, snapshotting the post-update state as a new version (#280).

    For the other fields `None` means "not provided". The three thresholds are different:
    `KEEP` leaves one as it is and `None` clears it, because "no threshold" is a state a
    check must be able to return to.
    """
    check = get_check(session, suite_id, check_id)
    reject_masked_value_set(config)
    # Before any field below is mutated.
    audit_before = audit_service.snapshot("check", check)
    definition_untouched = all(
        v is None for v in (name, expectation_type, config, source_connection_id, dimension, engine)
    ) and all(t is KEEP for t in (warn_threshold, fail_threshold, critical_threshold))
    if import_guard.is_imported_check(check):
        # The provider owns the definition (ADR 0057 §5): only the dimension override, the
        # labels and the switch are a person's. Snoozing has its own path.
        provider_owned = all(
            v is None for v in (name, expectation_type, config, source_connection_id, engine)
        ) and all(t is KEEP for t in (warn_threshold, fail_threshold, critical_threshold))
        if not provider_owned:
            import_guard.refuse_imported_checks([check], action="change this check's definition")
        validate_dimension(dimension)
        # Labels first: `set_tags` queries, and its autoflush would hide the fields below from
        # the version snapshot's `is_modified` (#3047).
        if tags is not None:
            tag_service.set_tags(session, check, tags)
        if dimension is not None:
            check.dimension = dimension
        if enabled is not None:
            check.enabled = enabled
        check = _record_version_and_commit(
            session,
            check,
            check_id,
            actor_id,
            audit_action="check.update",
            audit_before=audit_before,
        )
        log.info("imported_check_updated", check_id=str(check.id))
        return check
    if definition_untouched and (enabled is not None or tags is not None):
        # Only the switch and/or the labels: nothing about the definition is re-validated, so a
        # check whose stored config today's validators refuse (and which is erroring every run for
        # it) can still be switched off or re-labelled. The bulk path has the same rule.
        if enabled is not None:
            check.enabled = enabled
        if tags is not None:
            tag_service.set_tags(session, check, tags)
        check = _record_version_and_commit(
            session,
            check,
            check_id,
            actor_id,
            audit_action="check.update",
            audit_before=audit_before,
        )
        if enabled is not None:
            log.info("check_enabled_set", check_id=str(check.id), enabled=enabled)
        else:
            log.info("check_tags_set", check_id=str(check.id))
        return check
    validate_lengths(name=name, expectation_type=expectation_type)
    validate_dimension(dimension)
    if engine is not None:
        validate_engine(
            engine, connection_type=_connection_type(session, get_suite(session, suite_id))
        )
    if source_connection_id is not None and check.kind != COMPARISON_KIND:
        raise CheckConfigInvalidError(
            "only comparison checks carry a source connection (ADR 0015)",
            detail={"kind": check.kind, "field": "source_connection_id"},
        )
    # Compute the effective post-patch values and validate them BEFORE touching the ORM object: a
    # rejected update must leave nothing dirty in the session (mutate-then-raise would let a later
    # commit on the same session persist the invalid state).
    new_expectation_type = (
        expectation_type if expectation_type is not None else check.expectation_type
    )
    new_config, new_warn, new_fail, new_critical = _settle_inheritance(
        session,
        check,
        config=config,
        warn_threshold=warn_threshold,
        fail_threshold=fail_threshold,
        critical_threshold=critical_threshold,
    )
    if new_config != check.config:
        # The inherit flag is server-owned, so the stored config can change on an edit that
        # sent none (a threshold edit pins the check).
        config = new_config
    # #568: validate the EFFECTIVE post-patch thresholds, not just the ones this PATCH touches —
    # same merge-then-validate shape as the monitor guard below.
    validate_threshold_ordering(
        warn_threshold=new_warn, fail_threshold=new_fail, critical_threshold=new_critical
    )
    # The engine matrix is validated on the EFFECTIVE post-patch state (ADR 0036): re-pointing a GX
    # check to dmf without also supplying a dmf config must 422 here, not at run time.
    new_engine = engine if engine is not None else (check.engine or GX_ENGINE)
    validate_engine_compatibility(
        new_engine,
        kind=check.kind,
        expectation_type=new_expectation_type,
        config=new_config,
        warn_threshold=new_warn,
        fail_threshold=new_fail,
        critical_threshold=new_critical,
    )
    _validate_kind_specific_config(
        session,
        suite_id,
        check,
        expectation_type=new_expectation_type,
        config=new_config,
        warn_threshold=new_warn,
        fail_threshold=new_fail,
        critical_threshold=new_critical,
        engine=new_engine,
        source_connection_id=(
            source_connection_id if source_connection_id is not None else check.source_connection_id
        ),
        # GX-validate a plain expectation only when the PATCH touches it: a rename or threshold
        # tweak must stay possible on a pre-#651 check whose stored config today's pinned GX
        # rejects (there is no config backfill — such a row would otherwise be un-editable until
        # delete-and-recreate).
        validate_expectation_config=(
            expectation_type is not None or config is not None or engine is not None
        ),
        # A pre-#1510 row's stored type stays editable; only CHANGING to an
        # unvetted type is refused.
        permitted_stored_type=check.expectation_type,
    )

    # Labels first: `set_tags` queries, and its autoflush would clear the fields below from
    # `is_modified`, so the definition change would get no version (#3047).
    if tags is not None:
        tag_service.set_tags(session, check, tags)
    if name is not None:
        check.name = name
    if expectation_type is not None:
        check.expectation_type = expectation_type
    if config is not None:
        check.config = config
    if source_connection_id is not None:
        check.source_connection_id = source_connection_id
    check.warn_threshold = new_warn
    check.fail_threshold = new_fail
    check.critical_threshold = new_critical
    if dimension is not None:
        check.dimension = dimension
    if engine is not None:
        check.engine = engine
    if enabled is not None:
        check.enabled = enabled
    check = _record_version_and_commit(
        session, check, check_id, actor_id, audit_action="check.update", audit_before=audit_before
    )
    log.info("check_updated", check_id=str(check.id))
    return check


def delete_check(
    session: Session,
    suite_id: uuid.UUID,
    check_id: uuid.UUID,
    *,
    actor_id: uuid.UUID | None = None,
) -> None:
    """Delete a check. An imported one is refused: the next import would bring it back."""
    check = get_check(session, suite_id, check_id)
    import_guard.refuse_imported_checks([check], action="delete this check")
    audit_before = audit_service.snapshot("check", check)
    # Before the delete: it cascades to the results the summary counted.
    result_rollup.forget_checks(session, [check.id])
    session.delete(check)
    audit_service.record_entity_change(
        session,
        action="check.delete",
        entity_type="check",
        entity=None,
        actor=actor_id,
        before=audit_before,
    )
    session.commit()
    log.info("check_deleted", check_id=str(check_id))


def snooze_check(
    session: Session,
    suite_id: uuid.UUID,
    check_id: uuid.UUID,
    *,
    hours: float,
    now: datetime | None = None,
    actor_id: uuid.UUID | None = None,
) -> Check:
    """Mute a check's alerts until ``hours`` from now (alert suppression)."""
    check = get_check(session, suite_id, check_id)
    audit_before = audit_service.snapshot("check", check)
    check.alert_snoozed_until = (now or datetime.now(UTC)) + timedelta(hours=hours)
    # Audited even though it records no `check_versions` snapshot.
    audit_service.record_entity_change(
        session,
        action="check.snooze",
        entity_type="check",
        entity=check,
        actor=actor_id,
        before=audit_before,
    )
    session.commit()
    session.refresh(check)
    log.info("check_snoozed", check_id=str(check.id), hours=hours)
    return check


def clear_check_snooze(
    session: Session,
    suite_id: uuid.UUID,
    check_id: uuid.UUID,
    *,
    actor_id: uuid.UUID | None = None,
) -> Check:
    """Clear a check's alert snooze (re-enable alerts immediately). Idempotent."""
    check = get_check(session, suite_id, check_id)
    audit_before = audit_service.snapshot("check", check)
    check.alert_snoozed_until = None
    audit_service.record_entity_change(
        session,
        action="check.unsnooze",
        entity_type="check",
        entity=check,
        actor=actor_id,
        before=audit_before,
    )
    session.commit()
    session.refresh(check)
    log.info("check_snooze_cleared", check_id=str(check.id))
    return check


# ── bulk operations (#1669) ──────────────────────────────────────────────────

#: One request's worth. Enough for "select all" on a large suite, small enough that the
#: row locks and audit writes of one transaction stay short.
BULK_CHECKS_MAX = 500


def _checks_for_bulk(
    session: Session, suite_id: uuid.UUID, check_ids: Sequence[uuid.UUID]
) -> list[Check]:
    """The suite's checks named by ``check_ids``, locked, in request order. Refuses the
    WHOLE request if any id is unknown or belongs to another suite — a bulk action that
    quietly did part of what was asked would be reported as done.
    """
    wanted = list(dict.fromkeys(check_ids))
    found = {
        c.id: c
        for c in session.scalars(
            select(Check)
            .where(Check.suite_id == suite_id, Check.id.in_(wanted))
            # One lock order for every bulk request, so two overlapping ones queue
            # instead of deadlocking.
            .order_by(Check.id)
            .with_for_update()
        )
    }
    missing = [str(i) for i in wanted if i not in found]
    if missing:
        raise CheckNotFoundError(
            f"{len(missing)} of {len(wanted)} checks were not found in this suite; "
            "nothing was changed",
            detail={"suite_id": str(suite_id), "missing_check_ids": missing[:20]},
        )
    return [found[i] for i in wanted]


def bulk_snooze_checks(
    session: Session,
    suite_id: uuid.UUID,
    check_ids: Sequence[uuid.UUID],
    *,
    hours: float | None,
    now: datetime | None = None,
    actor_id: uuid.UUID | None = None,
) -> list[Check]:
    """Snooze (``hours`` set) or unsnooze (``hours=None``) many checks in one
    transaction, writing the same audit event per check that the single-check call does.
    """
    checks = _checks_for_bulk(session, suite_id, check_ids)
    until = None if hours is None else (now or datetime.now(UTC)) + timedelta(hours=hours)
    for check in checks:
        audit_before = audit_service.snapshot("check", check)
        check.alert_snoozed_until = until
        audit_service.record_entity_change(
            session,
            action="check.unsnooze" if until is None else "check.snooze",
            entity_type="check",
            entity=check,
            actor=actor_id,
            before=audit_before,
        )
    session.commit()
    for check in checks:
        session.refresh(check)
    log.info(
        "checks_bulk_snoozed" if until is not None else "checks_bulk_snooze_cleared",
        suite_id=str(suite_id),
        count=len(checks),
        hours=hours,
    )
    return checks


def bulk_set_enabled(
    session: Session,
    suite_id: uuid.UUID,
    check_ids: Sequence[uuid.UUID],
    *,
    enabled: bool,
    actor_id: uuid.UUID | None = None,
) -> tuple[list[Check], int]:
    """Enable or disable many checks in one transaction (#2369). Each check that actually
    changes gets the version and the ``check.update`` audit event a single PATCH writes;
    one already in the requested state is left alone. Returns the checks and how many
    of them changed.
    """
    checks = _checks_for_bulk(session, suite_id, check_ids)
    changed = 0
    for check in checks:
        if check.enabled == enabled:
            continue
        changed += 1
        audit_before = audit_service.snapshot("check", check)
        check.enabled = enabled
        record_check_version(session, check, actor_id=actor_id)
        audit_service.record_entity_change(
            session,
            action="check.update",
            entity_type="check",
            entity=check,
            actor=actor_id,
            before=audit_before,
        )
    try:
        session.commit()
    except IntegrityError as exc:
        session.rollback()
        if _VERSION_UNIQUE_CONSTRAINT not in str(exc.orig):
            raise
        raise CheckEditConflictError(
            "one of these checks was edited concurrently — reload and retry",
            detail={"suite_id": str(suite_id)},
        ) from exc
    for check in checks:
        session.refresh(check)
    log.info("checks_bulk_enabled_set", suite_id=str(suite_id), count=changed, enabled=enabled)
    return checks, changed


def bulk_delete_checks(
    session: Session,
    suite_id: uuid.UUID,
    check_ids: Sequence[uuid.UUID],
    *,
    actor_id: uuid.UUID | None = None,
) -> int:
    """Delete many checks in one transaction, one `check.delete` audit event each.
    Like the single delete, each check's results, versions and baseline go with it.
    """
    checks = _checks_for_bulk(session, suite_id, check_ids)
    import_guard.refuse_imported_checks(checks, action="delete these checks")
    # Before the deletes: they cascade to the results the summary counted.
    result_rollup.forget_checks(session, [check.id for check in checks])
    for check in checks:
        audit_before = audit_service.snapshot("check", check)
        session.delete(check)
        audit_service.record_entity_change(
            session,
            action="check.delete",
            entity_type="check",
            entity=None,
            actor=actor_id,
            before=audit_before,
        )
    session.commit()
    log.info("checks_bulk_deleted", suite_id=str(suite_id), count=len(checks))
    return len(checks)


#: How many refused checks a bulk error names; the count is always exact.
_BULK_PROBLEMS_SHOWN = 20


def bulk_set_thresholds(
    session: Session,
    suite_id: uuid.UUID,
    check_ids: Sequence[uuid.UUID],
    *,
    warn_threshold: Decimal | _Keep | None = KEEP,
    fail_threshold: Decimal | _Keep | None = KEEP,
    critical_threshold: Decimal | _Keep | None = KEEP,
    actor_id: uuid.UUID | None = None,
) -> list[Check]:
    """Set the same severity thresholds on many checks (#2370). Per threshold, `KEEP`
    leaves each check's own value and `None` clears it, as in `update_check`.

    Every check is validated against its EFFECTIVE post-change thresholds before any is
    touched; if one would be refused, the request is refused and names it. Thresholds
    mean different things on different kinds of check (percent unexpected, hours, rows),
    so a selection that mixes kinds is refused too rather than given one number.
    """
    checks = _checks_for_bulk(session, suite_id, check_ids)
    import_guard.refuse_imported_checks(checks, action="set thresholds")
    kinds = sorted({c.kind for c in checks})
    if len(kinds) > 1:
        raise CheckConfigInvalidError(
            "the selected checks are of different kinds "
            f"({', '.join(kinds)}), whose thresholds do not measure the same thing; "
            "change one kind at a time. Nothing was changed",
            detail={"kinds": kinds},
        )
    planned: list[tuple[Check, dict[str, Any], Decimal | None, Decimal | None, Decimal | None]] = []
    problems: list[dict[str, str]] = []
    for check in checks:
        try:
            new_config, new_warn, new_fail, new_critical = _settle_inheritance(
                session,
                check,
                config=None,
                warn_threshold=warn_threshold,
                fail_threshold=fail_threshold,
                critical_threshold=critical_threshold,
            )
            validate_threshold_ordering(
                warn_threshold=new_warn, fail_threshold=new_fail, critical_threshold=new_critical
            )
            validate_engine_compatibility(
                check.engine or GX_ENGINE,
                kind=check.kind,
                expectation_type=check.expectation_type,
                config=new_config,
                warn_threshold=new_warn,
                fail_threshold=new_fail,
                critical_threshold=new_critical,
            )
            _validate_kind_specific_config(
                session,
                suite_id,
                check,
                expectation_type=check.expectation_type,
                config=new_config,
                warn_threshold=new_warn,
                fail_threshold=new_fail,
                critical_threshold=new_critical,
                engine=check.engine or GX_ENGINE,
                source_connection_id=check.source_connection_id,
                # Only the thresholds change, as in a threshold-only PATCH.
                validate_expectation_config=False,
                permitted_stored_type=check.expectation_type,
            )
        except CheckConfigInvalidError as exc:
            problems.append({"check_id": str(check.id), "name": check.name, "reason": exc.message})
            continue
        planned.append((check, new_config, new_warn, new_fail, new_critical))
    if problems:
        raise CheckConfigInvalidError(
            f"{len(problems)} of {len(checks)} checks cannot take these thresholds "
            f"(first: {problems[0]['name']} — {problems[0]['reason']}). Nothing was changed",
            detail={
                "problem_count": len(problems),
                "problems": problems[:_BULK_PROBLEMS_SHOWN],
                "truncated": len(problems) > _BULK_PROBLEMS_SHOWN,
            },
        )
    for check, new_config, new_warn, new_fail, new_critical in planned:
        audit_before = audit_service.snapshot("check", check)
        if new_config != check.config:
            # Setting a threshold on an inheriting automatic baseline pins it (ADR 0047).
            check.config = new_config
        check.warn_threshold = new_warn
        check.fail_threshold = new_fail
        check.critical_threshold = new_critical
        # A check already at these values is not a change: no version, no audit event.
        if session.is_modified(check):
            record_check_version(session, check, actor_id=actor_id)
            audit_service.record_entity_change(
                session,
                action="check.update",
                entity_type="check",
                entity=check,
                actor=actor_id,
                before=audit_before,
            )
    try:
        session.commit()
    except IntegrityError as exc:
        session.rollback()
        if _VERSION_UNIQUE_CONSTRAINT not in str(exc.orig):
            raise
        raise CheckEditConflictError(
            "one of these checks was edited concurrently — reload and retry",
            detail={"suite_id": str(suite_id)},
        ) from exc
    for check in checks:
        session.refresh(check)
    log.info("checks_bulk_thresholds_set", suite_id=str(suite_id), count=len(checks))
    return checks


def list_check_versions(
    session: Session, suite_id: uuid.UUID, check_id: uuid.UUID
) -> list[CheckVersion]:
    """A check's version history, newest first (#280). 404 if the check is
    missing or doesn't belong to `suite_id`. Eager-loads each version's author
    (only query that needs it) so the API can name the editor without an N+1.
    """
    get_check(session, suite_id, check_id)  # 404 / cross-suite guard
    return list(
        session.scalars(
            select(CheckVersion)
            .where(CheckVersion.check_id == check_id)
            .options(selectinload(CheckVersion.author), selectinload(CheckVersion.redactor))
            .order_by(CheckVersion.version_no.desc())
        )
    )


def _get_check_version(
    session: Session, check_id: uuid.UUID, version_no: int, *, for_update: bool = False
) -> CheckVersion:
    if for_update:
        version = version_redaction.lock_check_version(session, check_id, version_no)
    else:
        version = session.scalar(
            select(CheckVersion).where(
                CheckVersion.check_id == check_id, CheckVersion.version_no == version_no
            )
        )
    if version is None:
        raise CheckVersionNotFoundError(
            "check version not found",
            detail={"check_id": str(check_id), "version_no": version_no},
        )
    return version


def redact_check_version(
    session: Session,
    suite_id: uuid.UUID,
    check_id: uuid.UUID,
    version_no: int,
    *,
    actor_id: uuid.UUID | None = None,
) -> CheckVersion:
    """Empty one snapshot's ``config`` (#685) — for a literal pasted into
    custom SQL or a config field by mistake and since edited out. The row stays and keeps its
    tested ``column`` (`version_redaction.KEPT_CHECK_KEYS`); the newest version is refused (it IS
    the check's current state, readable on the check). Redacting an already-redacted version
    is a no-op that returns it (a retried request must not read as a failure). The audit event
    names the version number only — never what it held.
    """
    check = get_check(session, suite_id, check_id)  # 404 / cross-suite guard
    version = _get_check_version(session, check_id, version_no, for_update=True)
    if version_no == version_redaction.latest_check_version_no(session, check_id):
        raise CheckVersionIsCurrentError(
            "the newest version is the check's current state; edit the check first, then redact "
            "this version",
            detail={"check_id": str(check_id), "version_no": version_no},
        )
    if version.redacted:
        return version  # idempotent: nothing changes, nothing is audited
    held = dict(version.config or {})
    version_redaction.redact(version, actor_id=actor_id)
    # The check events that carried the same config hold the same value (ADR 0041 §9 amendment).
    audit_scrub.scrub_matching(
        session,
        entity_type="check",
        entity_id=check.id,
        key="config",
        value=held,
        actor=actor_id,
        reason=f"check version {version_no} redacted",
    )
    audit_service.record(
        session,
        action="check.version_redact",
        entity_type="check",
        entity_id=check.id,
        actor=actor_id,
        after={"id": str(check.id), "suite_id": str(suite_id), "version_nos": [version_no]},
    )
    session.commit()
    session.refresh(version)
    log.info("check_version_redacted", check_id=str(check_id), version_no=version_no)
    return version


def restore_check_version(
    session: Session,
    suite_id: uuid.UUID,
    check_id: uuid.UUID,
    version_no: int,
    *,
    actor_id: uuid.UUID | None = None,
) -> Check:
    """Restore a check to a previous version (#283) by re-validating its frozen snapshot through
    the SAME validators `update_check` uses (`validate_lengths`, `validate_dimension`,
    `validate_threshold_ordering`, `_validate_kind_specific_config`) and then applying it.
    """
    check = get_check(session, suite_id, check_id)  # 404 / cross-suite guard
    import_guard.refuse_imported_checks([check], action="restore a version")
    audit_before = audit_service.snapshot("check", check)
    # Locked: a redaction of this version committing mid-restore must not let its config through.
    version = _get_check_version(session, check_id, version_no, for_update=True)
    if version.redacted:
        # An emptied config is not a config: applying it would turn a privacy action into a
        # broken check.
        raise CheckVersionRedactedError(
            "check version is redacted and cannot be restored",
            detail={"check_id": str(check_id), "version_no": version_no},
        )
    assert version.kind == check.kind, "a check's kind is immutable; a version can't disagree"
    assert (
        version.source_connection_id is None or check.kind == COMPARISON_KIND
    ), "only a comparison check's snapshot carries a source connection (ADR 0015)"

    validate_lengths(name=version.name, expectation_type=version.expectation_type)
    validate_dimension(version.dimension)
    # Re-validated like every other snapshot field (ADR 0036): a snapshot cut when the connection
    # offered an engine it no longer does must be refused.
    validate_engine(
        version.engine,
        connection_type=_connection_type(session, get_suite(session, suite_id)),
    )
    validate_engine_compatibility(
        version.engine,
        kind=check.kind,
        expectation_type=version.expectation_type,
        config=version.config,
        warn_threshold=version.warn_threshold,
        fail_threshold=version.fail_threshold,
        critical_threshold=version.critical_threshold,
    )
    validate_threshold_ordering(
        warn_threshold=version.warn_threshold,
        fail_threshold=version.fail_threshold,
        critical_threshold=version.critical_threshold,
    )
    _validate_kind_specific_config(
        session,
        suite_id,
        check,
        expectation_type=version.expectation_type,
        config=version.config,
        warn_threshold=version.warn_threshold,
        fail_threshold=version.fail_threshold,
        critical_threshold=version.critical_threshold,
        engine=version.engine,
        source_connection_id=version.source_connection_id,
        # Restore always re-applies both fields (never a partial touch), so
        # always GX-validate — no PATCH-style "only if touched" escape valve.
        validate_expectation_config=True,
        # Restore re-applies this check's own history, not new authoring — the
        # allowlist gated the version when it was written (#1510).
        permitted_stored_type=version.expectation_type,
    )

    # Apply the FULL snapshot unconditionally (unlike update_check's merge): restore's entire point
    # is to reproduce the version exactly.
    check.name = version.name
    check.engine = version.engine
    check.expectation_type = version.expectation_type
    check.config = version.config
    check.source_connection_id = version.source_connection_id
    check.warn_threshold = version.warn_threshold
    check.fail_threshold = version.fail_threshold
    check.critical_threshold = version.critical_threshold
    check.dimension = version.dimension

    check = _record_version_and_commit(
        session, check, check_id, actor_id, audit_action="check.restore", audit_before=audit_before
    )
    log.info("check_restored", check_id=str(check.id), version_no=version_no)
    return check


@dataclass(frozen=True)
class CheckResultPoint:
    """One past result for a check — the trend datum behind the per-check chart."""

    run_id: uuid.UUID
    status: str
    metric_value: float | None
    created_at: datetime
    #: A per-period or whole-table yearly anomaly result's period or day and what it was
    #: scored against (ADR 0048).
    seasonal: dict[str, Any] | None = None
    #: Why `metric_value` was withheld (None when it is as recorded) — #2240.
    metric_value_redaction: str | None = None


def _number(value: Any) -> float | None:
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else None


def _mapping(value: Any) -> dict[str, Any] | None:
    return value if isinstance(value, dict) else None


def _judged_day(daily: dict[str, Any] | None, created_at: datetime | None) -> str | None:
    """The local day a whole-table result was judged on: as the run recorded it, or, for a
    result stored before it did, the result's time in the zone its daily history is kept."""
    if daily is None:
        return None
    day = daily.get("day")
    if isinstance(day, str):
        return day
    if created_at is None:
        return None
    zone = daily.get("timezone")
    try:
        tz = ZoneInfo(zone) if isinstance(zone, str) and zone != "UTC" else UTC
    except (ValueError, ZoneInfoNotFoundError):
        tz = UTC
    stamp = created_at if created_at.tzinfo else created_at.replace(tzinfo=UTC)
    return stamp.astimezone(tz).date().isoformat()


def seasonal_point(observed: Any, created_at: datetime | None = None) -> dict[str, Any] | None:
    """The trend's read of an anomaly result scored with a seasonal comparison: a per-period
    result's period, or a whole-table yearly result's day (``day``, in the check's zone); the
    value measured, the centre and spread it was scored against, the yearly expected value
    and the declared entry it fell in. Every other result has none."""
    if not isinstance(observed, dict):
        return None
    period = _mapping(observed.get("period"))
    yearly = _mapping(observed.get("yearly"))
    if period is None and yearly is None:
        return None
    start = period.get("start") if period else None
    yearly = yearly or {}
    declared = _mapping(observed.get("declared"))
    inside = _mapping(declared.get("inside")) if declared else None
    applied = yearly.get("applied")
    changed = declared.get("verdict_changed") if declared else None
    reason = yearly.get("reason")
    name = inside.get("name") if inside else None
    return {
        "period_start": start if isinstance(start, str) else None,
        "day": (
            None if period is not None else _judged_day(_mapping(observed.get("daily")), created_at)
        ),
        "value": _number(observed.get("value")),
        "mean": _number(observed.get("mean")),
        "stddev": _number(observed.get("stddev")),
        "yearly_applied": applied if isinstance(applied, bool) else None,
        "yearly_reason": reason if applied is False and isinstance(reason, str) else None,
        "expected": _number(yearly.get("expected")) if applied is True else None,
        "declared_name": name if isinstance(name, str) else None,
        "banded": inside.get("banded") is not False if inside else True,
        "verdict_changed": changed if isinstance(changed, bool) else None,
    }


def list_check_result_history(
    session: Session, suite_id: uuid.UUID, check_id: uuid.UUID, *, limit: int = 30
) -> list[CheckResultPoint]:
    """A check's recent results in chronological order (oldest→newest) for the
    per-check trend (ADR 0022). 404 if the check is missing or cross-suite.
    """
    from backend.app.services import run_service

    check = get_check(session, suite_id, check_id)  # 404 / cross-suite guard
    # Only a per-period or whole-table yearly anomaly result carries a seasonal point; any
    # other check's payload (a comparison's buckets, a column profile) is not read at all.
    seasonal = check.kind == ANOMALY and (
        isinstance(check.config.get("date_column"), str)
        or check.config.get("target_metric") in WHOLE_TABLE_YEARLY_METRICS
    )
    stmt = (
        select(
            Result.status,
            Result.metric_value,
            Result.observed_value if seasonal else null(),
            Result.created_at,
            Result.observed_value["aggregate"].astext,
            Result.expected_value["aggregate"].astext,
            Run,
        )
        .join(Run, Result.run_id == Run.id)
        .where(Result.check_id == check_id, Run.suite_id == suite_id)
        .order_by(Run.created_at.desc())
        .limit(limit)
    )
    fetched = session.execute(stmt).all()
    # Masked against the check AS OF each result and the tags of the asset that run read (#2240)
    # — the ladder `GET /runs/{id}` applies to the same value.
    as_of = run_service.historical_check_snapshots_at(
        session, {i: (check_id, row[3]) for i, row in enumerate(fetched)}, {check.id: check}
    )
    suite = get_suite(session, suite_id)
    tags_by_asset: dict[uuid.UUID | None, dict[str, str] | None] = {}
    rows = []
    for i, (status, metric_value, observed, at, observed_agg, expected_agg, run) in enumerate(
        fetched
    ):
        asset_id = run.asset_id or suite.asset_id
        if asset_id not in tags_by_asset:
            tags_by_asset[asset_id] = run_service.asset_column_tags(session, suite, run)
        metric = run_service.redact_metric_value(
            metric_value,
            as_of=as_of[i],
            policy=suite.column_policy,
            tags=tags_by_asset[asset_id],
            observed={"aggregate": observed_agg} if observed_agg is not None else None,
            expected={"aggregate": expected_agg} if expected_agg is not None else None,
        )
        rows.append(
            CheckResultPoint(
                run_id=run.id,
                status=status,
                metric_value=float(metric.value) if metric.value is not None else None,
                created_at=run.created_at,
                seasonal=seasonal_point(observed, at),
                metric_value_redaction=metric.redaction,
            )
        )
    rows.reverse()  # chronological for the chart x-axis
    return rows


def count_check_results(session: Session, suite_id: uuid.UUID, check_id: uuid.UUID) -> int:
    """Total results this check has ever recorded, ignoring any `limit`."""
    get_check(session, suite_id, check_id)  # 404 / cross-suite guard, as the list does
    stmt = (
        select(func.count())
        .select_from(Result)
        .join(Run, Result.run_id == Run.id)
        .where(Result.check_id == check_id, Run.suite_id == suite_id)
    )
    return session.scalar(stmt) or 0


@dataclass(frozen=True)
class CheckBaselinePoint:
    """A stateful monitor's stored baseline row (#594) — the raw payload the
    trend chart overlays. `kind` is denormalized on the row (see
    `MonitorBaseline`) rather than re-read off the check, so this stays a
    single-row lookup.
    """

    kind: str
    baseline: dict[str, Any]
    captured_at: datetime


def get_check_baseline(
    session: Session, suite_id: uuid.UUID, check_id: uuid.UUID
) -> CheckBaselinePoint | None:
    """A check's current stored baseline (#594), or `None` when absent — a check that has never
    run, isn't a stateful kind (`schema_drift`/`anomaly`), or was just re-baselined (#592,
    delete-then-recapture) all read as "no baseline yet" rather than an error; the caller (API)
    renders that as an empty overlay, not a 404.
    """
    get_check(session, suite_id, check_id)  # 404 / cross-suite guard
    row = _get_monitor_baseline(session, check_id)
    if row is None:
        return None
    return CheckBaselinePoint(kind=row.kind, baseline=row.baseline, captured_at=row.captured_at)
