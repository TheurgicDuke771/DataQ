"""Monitor kinds (ADR 0012) — the pure, datasource-agnostic core."""

from __future__ import annotations

import math
import uuid
from collections.abc import Callable, Collection
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from itertools import pairwise
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from sqlalchemy.engine import Engine
    from sqlalchemy.engine.interfaces import Dialect
    from sqlalchemy.sql import Select, TableClause

from backend.app.core.errors import SafeMonitorError
from backend.app.core.timeutil import as_utc
from backend.app.datasources.base import CheckOutcome, MonitorSpec, parse_whole_number
from backend.app.datasources.sql import core_table, folding_identifier, is_sql_identifier
from backend.app.services.failure_classifier import safe_failure_reason

FRESHNESS = "freshness"
VOLUME = "volume"
SCHEMA_DRIFT = "schema_drift"
ANOMALY = "anomaly"
AGGREGATE = "aggregate"
PII_DRIFT = "pii_drift"

_EXPECTATION_PREFIX = "monitor:"


def monitor_expectation_type(kind: str) -> str:
    """The canonical ``expectation_type`` for a monitor kind — ``monitor:<kind>``;
    single source of truth for run path, author path and frontend catalog.
    """
    return f"{_EXPECTATION_PREFIX}{kind}"


class MonitorConfigError(SafeMonitorError, ValueError):
    """A monitor check's config is missing/invalid (safe-marked: messages name
    only the user's own config). ``unparsed_value`` — a target-DATA cell — is
    deliberately never interpolated into the persisted message (#989).
    """

    def __init__(
        self, message: str, *, unparsed_value: object = None, column: str | None = None
    ) -> None:
        super().__init__(message)
        self.unparsed_value = unparsed_value
        self.column = column


# A MonitorConfigError message reaches the REST error envelope and the logs, so a
# caller-supplied value it names is echoed bounded, never verbatim (#1787).
_ECHO_MAX_CHARS = 200


def _echo(value: object) -> str:
    text = repr(value)
    return text if len(text) <= _ECHO_MAX_CHARS else text[:_ECHO_MAX_CHARS] + "…"


def _ident(name: object, *, what: str) -> str:
    """Validate a user-authored SQL identifier (no bound-param slot exists for
    identifiers) via the shared `datasources.sql` allowlist (#428).
    """
    if not isinstance(name, str) or not is_sql_identifier(name):
        raise MonitorConfigError(f"invalid {what} identifier: {_echo(name)}")
    return name


def qualified_table(
    *, table: str, schema: str | None, catalog: str | None, dialect: Dialect | None = None
) -> TableClause:
    """An identifier-validated Core table clause for a monitor's target."""
    if catalog is not None and schema is None:
        raise MonitorConfigError(
            f"monitor target {table!r} has a catalog but no schema — "
            "a catalog needs a schema (else catalog.table misresolves as schema.table)"
        )
    for part, label in ((catalog, "catalog"), (schema, "schema"), (table, "table")):
        if part is not None:
            _ident(part, what=label)
    return core_table(table=table, schema=schema, catalog=catalog, dialect=dialect)


def build_monitor_statement(
    kind: str,
    *,
    table: str,
    schema: str | None,
    catalog: str | None,
    config: dict[str, Any],
    dialect: Dialect | None = None,
) -> Select[Any]:
    """The scalar-aggregate query a SQL runner executes for this monitor."""
    strategy = _strategy(kind)
    if strategy.build_statement is None:
        raise MonitorConfigError(f"monitor kind {kind!r} has no scalar-SQL form")
    target = qualified_table(table=table, schema=schema, catalog=catalog, dialect=dialect)
    return strategy.build_statement(target, config, dialect)


def _freshness_age_hours(max_timestamp: datetime, now: datetime) -> float:
    """Hours between ``MAX(column)`` and now (clamped at 0 — a clock-skew future
    timestamp isn't 'negatively stale').
    """
    return max((now - max_timestamp).total_seconds() / 3600.0, 0.0)


def _as_aware_datetime(scalar: object, source: str, *, column: str | None = None) -> datetime:
    """Normalise a freshness scalar to a tz-aware datetime for the age math."""
    if isinstance(scalar, datetime):
        ts = scalar
    elif isinstance(scalar, date):  # a plain date (datetime is a date subclass — checked first)
        ts = datetime.combine(scalar, time.min)
    elif isinstance(scalar, str):
        try:
            ts = datetime.fromisoformat(scalar)
        except ValueError:
            # The value (target data) is NOT in the safe-marked message (#989);
            # it travels structurally so the read layer can redact it.
            raise MonitorConfigError(
                f"freshness value from {source} is not a parseable timestamp",
                unparsed_value=scalar,
                column=column,
            ) from None
    else:
        raise MonitorConfigError(
            f"freshness value from {source} is not a date/timestamp "
            f"(got {type(scalar).__name__})"
        )
    return as_utc(ts)


def freshness_age_hours(
    scalar: Any, *, now: datetime, source: str, column: str | None = None
) -> float:
    """A ``MAX(timestamp)`` scalar → hours of staleness, the ONE age computation."""
    return _freshness_age_hours(_as_aware_datetime(scalar, source, column=column), now)


def row_count_from_scalar(scalar: Any) -> int:
    """A ``COUNT(*)`` scalar → int — driver boundary (Snowflake `Decimal`,
    Databricks `int`); shared by `volume` and `anomaly` so spellings can't drift.
    """
    try:
        return int(scalar)
    except (TypeError, ValueError) as exc:
        raise MonitorConfigError(f"COUNT(*) is not an integer: {scalar!r}") from exc


def _volume_deviation_pct(row_count: int, *, min_rows: int | None, max_rows: int | None) -> float:
    """Percent the row count falls **outside** the band (0 in range); a missing bound is open."""
    if min_rows is not None and row_count < min_rows:
        return (min_rows - row_count) / min_rows * 100.0 if min_rows else 100.0
    if max_rows is not None and row_count > max_rows:
        return (row_count - max_rows) / max_rows * 100.0 if max_rows else 100.0
    return 0.0


def _volume_bound(config: dict[str, Any], key: str) -> int | None:
    if key not in config or config[key] is None:
        return None
    value = config[key]
    # bool is an int subclass: `{"min_rows": true}` must not pass as 1.
    if isinstance(value, bool):
        raise MonitorConfigError(f"volume {key} must be a whole number, not {value!r}")
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError) as exc:  # OverflowError: JSON 1e400 is inf
        raise MonitorConfigError(f"volume {key} must be a whole number: {_echo(config)}") from exc
    if number != value and not (isinstance(value, str) and value.strip() == str(number)):
        raise MonitorConfigError(f"volume {key} must be a whole number: {_echo(config)}")
    if number < 0:
        raise MonitorConfigError(f"volume {key} must be 0 or more: {_echo(config)}")
    return number


def _volume_bounds(config: dict[str, Any]) -> tuple[int | None, int | None]:
    """The ``min_rows`` / ``max_rows`` band from a volume check's config. Either bound may be left
    out for a one-sided check ("at least N rows" is the common case, #2374); at least one is
    required, and when both are set ``min_rows <= max_rows``."""
    min_rows = _volume_bound(config, "min_rows")
    max_rows = _volume_bound(config, "max_rows")
    if min_rows is None and max_rows is None:
        raise MonitorConfigError(
            f"volume needs min_rows, max_rows, or both (a whole number of rows): {_echo(config)}"
        )
    if min_rows is not None and max_rows is not None and max_rows < min_rows:
        raise MonitorConfigError(f"volume range must be min_rows <= max_rows: {_echo(config)}")
    return min_rows, max_rows


def validate_monitor_config(kind: str, config: dict[str, Any]) -> None:
    """Static (DB-free) structural validation of a monitor check's ``config``;
    raises :class:`MonitorConfigError`. Config-shape only — threshold policy and
    the SQL-datasource gate live in the service layer.
    """
    _strategy(kind).validate_config(config)


def monitor_outcome(
    kind: str, *, scalar: Any, config: dict[str, Any], now: datetime
) -> CheckOutcome:
    """Turn a monitor's scalar aggregate result into a ``CheckOutcome``."""
    return _strategy(kind).outcome(scalar, config, now)


# ───────────────────── per-kind strategies (#726) ─────────────────────
# Adding a kind = one MONITOR_KIND_REGISTRY entry, never a parallel if-chain.
# Nothing builds SQL strings — quoting is the dialect's job at execution (#476).


def freshness_column(config: dict[str, Any]) -> str | None:
    """The freshness column, or ``None`` for **arrival-time** freshness (#520)."""
    column = config.get("column")
    return None if column is None else _ident(column, what="freshness column")


def _validate_freshness(config: dict[str, Any]) -> None:
    freshness_column(config)


def _freshness_statement(
    target: TableClause, config: dict[str, Any], dialect: Dialect | None = None
) -> Select[Any]:
    from sqlalchemy import column as sql_column
    from sqlalchemy import func, select

    # Required: a SQL table has no arrival time to fall back to.
    name = _ident(config.get("column"), what="freshness column")
    return select(func.max(sql_column(folding_identifier(name, dialect)))).select_from(target)


def _freshness_outcome(scalar: Any, config: dict[str, Any], now: datetime) -> CheckOutcome:
    expectation_type = monitor_expectation_type(FRESHNESS)
    column = freshness_column(config)
    source = f"MAX({column})" if column is not None else "file arrival time"
    expected: dict[str, Any] = {"monitor": FRESHNESS}
    expected["column" if column is not None else "source"] = column or "file_modified_time"
    if scalar is None:
        return CheckOutcome(
            expectation_type=expectation_type,
            success=False,
            errored=True,
            error_message=f"{source} is unavailable, freshness can't be assessed",
            expected_value=expected,
        )
    max_ts = _as_aware_datetime(scalar, source, column=column)
    age_hours = _freshness_age_hours(max_ts, now)
    # NOTE: "stale" is only defined by a threshold, so a freshness check without
    # one always resolves pass — the check-create path MUST require a threshold.
    return CheckOutcome(
        expectation_type=expectation_type,
        success=True,  # binary fallback when no thresholds; thresholds band the age
        metric_value=age_hours,
        observed_value={"max_timestamp": max_ts.isoformat(), "age_hours": round(age_hours, 3)},
        expected_value=expected,
    )


def _validate_volume(config: dict[str, Any]) -> None:
    _volume_bounds(config)


def _volume_statement(
    target: TableClause, config: dict[str, Any], dialect: Dialect | None = None
) -> Select[Any]:
    from sqlalchemy import func, select

    return select(func.count()).select_from(target)


def _volume_outcome(scalar: Any, config: dict[str, Any], now: datetime) -> CheckOutcome:
    min_rows, max_rows = _volume_bounds(config)
    row_count = row_count_from_scalar(scalar)
    deviation = _volume_deviation_pct(row_count, min_rows=min_rows, max_rows=max_rows)
    return CheckOutcome(
        expectation_type=monitor_expectation_type(VOLUME),
        success=deviation == 0.0,  # in range → pass; thresholds band the deviation
        metric_value=deviation,
        observed_value={"row_count": row_count, "deviation_pct": round(deviation, 3)},
        # An open side is omitted, never reported as a bound of None.
        expected_value={
            "monitor": VOLUME,
            **({"min_rows": min_rows} if min_rows is not None else {}),
            **({"max_rows": max_rows} if max_rows is not None else {}),
        },
    )


def _validate_schema_drift(config: dict[str, Any]) -> None:
    """No required config; optional ``ignore_columns`` must be plain identifiers
    (never interpolated into SQL — the allowlist just keeps garbage out early).
    """
    ignore = config.get("ignore_columns")
    if ignore is None:
        return
    if not isinstance(ignore, list):
        raise MonitorConfigError(f"ignore_columns must be a list of column names: {_echo(ignore)}")
    for name in ignore:
        _ident(name, what="ignored column")


def _schema_drift_outcome(scalar: Any, config: dict[str, Any], now: datetime) -> CheckOutcome:
    """Band a schema diff (#592); ``scalar`` is the payload from
    `services/schema_drift.py`. ``metric_value`` = drifted-column count.
    """
    if not isinstance(scalar, dict):
        raise MonitorConfigError(f"schema_drift expects a diff payload dict: {scalar!r}")
    expectation_type = monitor_expectation_type(SCHEMA_DRIFT)
    if scalar.get("baseline_captured"):
        return CheckOutcome(
            expectation_type=expectation_type,
            success=True,  # nothing to compare yet — the baseline is the reference
            metric_value=0.0,
            observed_value=dict(scalar),
            expected_value={"monitor": SCHEMA_DRIFT},
        )
    added = list(scalar.get("added", ()))
    removed = list(scalar.get("removed", ()))
    type_changed = list(scalar.get("type_changed", ()))
    drifted = len(added) + len(removed) + len(type_changed)
    return CheckOutcome(
        expectation_type=expectation_type,
        success=drifted == 0,  # binary fallback; thresholds band the count
        metric_value=float(drifted),
        observed_value=dict(scalar),
        expected_value={"monitor": SCHEMA_DRIFT, "drifted_columns": 0},
    )


# ───────────────────────── pii_drift (ADR 0049 phase 2) ─────────────────────────
# Stateful like schema_drift: `services/pii_drift.py` profiles the target, feeds the profiler
# classification source and hands the diff payload here. ``metric_value`` = the number of
# columns that newly look like personal data and that nobody has classified.


def _validate_pii_drift(config: dict[str, Any]) -> None:
    """No required config; optional ``ignore_columns`` must be plain identifiers."""
    _validate_schema_drift(config)


def _pii_drift_outcome(scalar: Any, config: dict[str, Any], now: datetime) -> CheckOutcome:
    """Band a PII-drift payload; ``scalar`` is the payload from `services/pii_drift.py`."""
    if not isinstance(scalar, dict):
        raise MonitorConfigError(f"pii_drift expects a diff payload dict: {scalar!r}")
    expectation_type = monitor_expectation_type(PII_DRIFT)
    expected: dict[str, Any] = {"monitor": PII_DRIFT, "new_unclassified_columns": 0}
    if scalar.get("baseline_captured"):
        # The first run learns what already looks like personal data; it judges nothing, and a
        # `skip` says so where a pass would read as "nothing drifted".
        return CheckOutcome(
            expectation_type=expectation_type,
            success=True,  # not a verdict — `skipped` is what the status reads
            skipped=True,
            observed_value=dict(scalar),
            expected_value=expected,
        )
    new_columns = list(scalar.get("new_columns", ()))
    return CheckOutcome(
        expectation_type=expectation_type,
        success=not new_columns,  # binary fallback; thresholds band the count
        metric_value=float(len(new_columns)),
        observed_value=dict(scalar),
        expected_value=expected,
    )


# ───────────────────────── anomaly (#593) ─────────────────────────
# Deliberately simple/explainable: rolling z-score over the check's own history,
# optional day-of-week seasonality; every input to the verdict is in observed_value.

ROW_COUNT_METRIC = "row_count"
FRESHNESS_AGE_METRIC = "freshness_age_hours"
# Every column's null % and distinct count in one query, each baselined separately (ADR 0047).
COLUMN_PROFILE_METRIC = "column_profile"
# RAW quantities, not other monitors' banded metrics — an anomaly check is
# self-contained and never depends on a sibling check.
# A value per calendar period, bucketed by a date column (ADR 0048): the rows in the period,
# or the sum of a numeric column over them.
PERIOD_ROW_COUNT_METRIC = "period_row_count"
PERIOD_SUM_METRIC = "period_sum"
PERIOD_METRICS = (PERIOD_ROW_COUNT_METRIC, PERIOD_SUM_METRIC)
#: The metrics ``yearly`` is offered on: one number per run (ADR 0048 decision 4). The
#: whole-table ones keep a one-a-day series beside their run-by-run points for it.
WHOLE_TABLE_YEARLY_METRICS = (ROW_COUNT_METRIC, FRESHNESS_AGE_METRIC)
YEARLY_METRICS = (*WHOLE_TABLE_YEARLY_METRICS, *PERIOD_METRICS)
#: Spread floors (#3102), so a steady series is not failed for a trivial change: a count or a
#: sum is scored as if its spread were never below this percent of its mean, a freshness age as
#: if never below this many hours. Kept low, since a floor also delays a real incident on a
#: large or fast-loading table. A check sets its own with the key named for the unit.
SPREAD_FLOOR_PCT_DEFAULT = 0.2
SPREAD_FLOOR_HOURS_DEFAULT = 0.25
SPREAD_FLOOR_PCT_KEY = "spread_floor_pct"
SPREAD_FLOOR_HOURS_KEY = "spread_floor_hours"
_SPREAD_FLOOR_BOUNDS = {SPREAD_FLOOR_PCT_KEY: 100.0, SPREAD_FLOOR_HOURS_KEY: 720.0}
ANOMALY_TARGET_METRICS = (
    ROW_COUNT_METRIC,
    FRESHNESS_AGE_METRIC,
    COLUMN_PROFILE_METRIC,
    *PERIOD_METRICS,
)
PERIOD_UNITS = ("day", "week")
_PERIOD_KEYS = (
    "date_column",
    "period",
    "value_column",
    "timezone",
    "settle_hours",
    "backfill",
    "seasonal_periods",
)
#: The per-period keys a whole-table metric takes too, with ``yearly`` on: the zone its days
#: are kept in, and the calendar entries that apply.
_DAILY_KEYS = ("timezone", "seasonal_periods")
#: Declared calendar entries one check may attach (ADR 0048 decision 5).
SEASONAL_PERIODS_MAX = 20
#: How much history a per-period check keeps, and how far back its seeding reads (ADR 0048).
PERIOD_HISTORY_YEARS = 3
_SETTLE_HOURS_DEFAULT = 6
#: A week: a longer wait is a different check schedule, not a settle delay.
_SETTLE_HOURS_MAX = 168
#: Columns one column_profile run measures (first N by table order; the rest are reported).
COLUMN_PROFILE_MAX_COLUMNS = 100

_ANOMALY_DEFAULT_WINDOW = 14
_ANOMALY_DEFAULT_MIN_POINTS = 7
_ANOMALY_MIN_WINDOW = 3
_ANOMALY_MAX_WINDOW = 90
# Every observation the baseline may retain, seasonal case: `window` per weekday.
_ANOMALY_SEASONAL_WEEKDAYS = 7

# Z reported when the history has zero spread and this run differs.
ANOMALY_DEGENERATE_Z = 99.0


@dataclass(frozen=True)
class PeriodSpec:
    """How a per-period metric buckets its table (ADR 0048)."""

    date_column: str
    #: ``day`` or ``week`` (Monday to Sunday).
    unit: str
    #: The summed column for ``period_sum``; ``None`` counts rows.
    value_column: str | None
    #: Decides which periods are complete. Rows are bucketed by the date the warehouse
    #: returns, which this does not change.
    timezone: str
    #: A period is judged only once it has been closed this long.
    settle_hours: int
    #: Seed the history from the table's own rows on the first run.
    backfill: bool = True

    @property
    def length(self) -> timedelta:
        return timedelta(days=7 if self.unit == "week" else 1)

    @property
    def history_periods(self) -> int:
        """Periods in the years of history kept (366-day years, 53-week years: never short)."""
        return PERIOD_HISTORY_YEARS * (53 if self.unit == "week" else 366)

    def start_of(self, day: date) -> date:
        """The first day of the period ``day`` falls in."""
        return day - timedelta(days=day.weekday()) if self.unit == "week" else day

    def settled(self, now: datetime) -> tuple[date, date]:
        """``[start, end)`` of the most recent period closed for at least ``settle_hours``."""
        from zoneinfo import ZoneInfo

        zone = UTC if self.timezone == "UTC" else ZoneInfo(self.timezone)
        # The delay is taken off in absolute time, then read on the local calendar, so a
        # daylight-saving change cannot move the cut by an hour.
        cutoff = (now - timedelta(hours=self.settle_hours)).astimezone(zone)
        end = self.start_of(cutoff.date())
        return end - self.length, end


@dataclass(frozen=True)
class AnomalyParams:
    """A validated `anomaly` check config."""

    target_metric: str
    column: str | None
    window: int
    min_points: int
    seasonality: bool
    #: Set exactly for the per-period metrics.
    period: PeriodSpec | None = None
    #: Compare with the same time in earlier years as well (ADR 0048). ``YEARLY_METRICS``.
    yearly: bool = False
    #: The zone a calendar day is taken in: the period's for a per-period metric; for a
    #: whole-table one, the zone its one-a-day series is kept in.
    timezone: str = "UTC"
    #: Declared calendar entries attached to the check (ADR 0048 decision 5); needs ``yearly``.
    seasonal_periods: tuple[uuid.UUID, ...] = ()

    #: Keep the seasonal horizon even with seasonality off (ADR 0047): a check that inherits its
    #: shape must not lose history when an Admin switches seasonality off and on again.
    retain_seasonal_horizon: bool = False
    #: The spread floor in the metric's floor unit (``spread_floor_unit``); 0 scores the series'
    #: own spread alone.
    spread_floor: float = 0.0

    @property
    def spread_floor_key(self) -> str | None:
        """The config key that sets this metric's floor; ``None`` where none applies."""
        return _spread_floor_key(self.target_metric)

    def spread_floor_at(self, centre: float) -> float:
        """The least spread a run is scored against, in the metric's units."""
        if self.spread_floor_key == SPREAD_FLOOR_PCT_KEY:
            return self.spread_floor / 100 * abs(centre)
        return self.spread_floor

    @property
    def retained_observations(self) -> int:
        """Raw observations kept: ``window``, or ``window * 7`` seasonal. A per-period check
        keeps its years of history on top (ADR 0048)."""
        seasonal = self.seasonality or self.retain_seasonal_horizon
        rolling = self.window * (_ANOMALY_SEASONAL_WEEKDAYS if seasonal else 1)
        return rolling + (self.period.history_periods if self.period is not None else 0)


def _anomaly_int(config: dict[str, Any], key: str, default: int, *, low: int, high: int) -> int:
    """One bounded integer from an anomaly config. ``bool`` rejected (int
    subclass — ``True`` would pass as 1); integral floats accepted (JSON clients).
    """
    raw = parse_whole_number(
        config.get(key, default), what=f"anomaly {key}", error=MonitorConfigError, echo=_echo
    )
    if not low <= raw <= high:
        raise MonitorConfigError(f"anomaly {key} must be between {low} and {high}: {raw}")
    return raw


def _spread_floor_key(target_metric: str) -> str | None:
    if target_metric == FRESHNESS_AGE_METRIC:
        return SPREAD_FLOOR_HOURS_KEY
    if target_metric in (ROW_COUNT_METRIC, *PERIOD_METRICS):
        return SPREAD_FLOOR_PCT_KEY
    return None


def _spread_floor(config: dict[str, Any], target_metric: str) -> float:
    """The check's spread floor: its own, or the metric's default. A floor key on a metric it
    does not fit is refused: no stored check has one, and ignoring it would mislead."""
    key = _spread_floor_key(target_metric)
    for other in _SPREAD_FLOOR_BOUNDS:
        if other != key and config.get(other) is not None:
            fits = f"use {key!r}" if key else "it has its own spread floors"
            raise MonitorConfigError(
                f"anomaly {other} does not apply to target_metric={target_metric!r}: {fits}"
            )
    if key is None:
        return 0.0
    raw = config.get(key)
    if raw is None:
        return (
            SPREAD_FLOOR_HOURS_DEFAULT
            if key == SPREAD_FLOOR_HOURS_KEY
            else SPREAD_FLOOR_PCT_DEFAULT
        )
    # NaN is refused before the bounds, which it would slip past; an int is compared as is,
    # since converting a huge one to float overflows.
    if (
        isinstance(raw, bool)
        or not isinstance(raw, (int, float))
        or (isinstance(raw, float) and not math.isfinite(raw))
    ):
        raise MonitorConfigError(f"anomaly {key} must be a number: {_echo(raw)}")
    high = _SPREAD_FLOOR_BOUNDS[key]
    if not 0 <= raw <= high:
        raise MonitorConfigError(f"anomaly {key} must be between 0 and {high:g}: {raw}")
    return float(raw)


def anomaly_params(config: dict[str, Any], *, authoring: bool = False) -> AnomalyParams:
    """Parse + validate an `anomaly` config (single parse shared by author gate,
    run executor and dry-run — a config that saves is a config that runs).

    ``authoring`` adds the one refusal a stored check must not start failing on: a per-period
    key on a metric that takes none. Unknown keys were ignored before those keys existed, so
    a check saved then still runs; a save or a preview now names the key.
    """
    target_metric = config.get("target_metric")
    if target_metric not in ANOMALY_TARGET_METRICS:
        raise MonitorConfigError(
            f"anomaly target_metric must be one of {', '.join(ANOMALY_TARGET_METRICS)}: "
            f"{_echo(target_metric)}"
        )
    column = config.get("column")
    if target_metric == FRESHNESS_AGE_METRIC:
        # Required — SQL tables have no arrival-time fallback; missing column
        # must 422 at author time, not error every night.
        column = _ident(column, what="anomaly freshness column")
    elif column is not None:
        # Known key, inapplicable metric — silently ignoring would mislead the
        # author about what is watched.
        raise MonitorConfigError(
            f"anomaly column applies only to target_metric={FRESHNESS_AGE_METRIC!r}; "
            f"{target_metric!r} takes no column"
        )
    else:
        column = None
    window = _anomaly_int(
        config, "window", _ANOMALY_DEFAULT_WINDOW, low=_ANOMALY_MIN_WINDOW, high=_ANOMALY_MAX_WINDOW
    )
    # Upper-bounded by window: a higher min_points would skip forever.
    min_points = _anomaly_int(
        config,
        "min_points",
        min(_ANOMALY_DEFAULT_MIN_POINTS, window),
        low=_ANOMALY_MIN_WINDOW,
        high=window,
    )
    seasonality = config.get("seasonality", False)
    if not isinstance(seasonality, bool):
        raise MonitorConfigError(f"anomaly seasonality must be true or false: {_echo(seasonality)}")
    yearly = False if config.get("yearly") is None else config["yearly"]
    if not isinstance(yearly, bool):
        raise MonitorConfigError(f"anomaly yearly must be true or false: {_echo(yearly)}")
    if yearly and target_metric not in YEARLY_METRICS:
        # The column profile is hundreds of series a check: three years of each is a warehouse.
        raise MonitorConfigError(
            f"anomaly yearly is available only for target_metric "
            f"{', '.join(repr(m) for m in YEARLY_METRICS)}, not {target_metric!r}"
        )
    period = _period_spec(config, str(target_metric), authoring=authoring, yearly=yearly)
    if period is not None:
        timezone = period.timezone
    elif target_metric in WHOLE_TABLE_YEARLY_METRICS and yearly:
        timezone = _timezone(config)
    else:
        timezone = "UTC"
    return AnomalyParams(
        target_metric=str(target_metric),
        column=column,
        window=window,
        min_points=min_points,
        seasonality=seasonality,
        period=period,
        yearly=yearly,
        timezone=timezone,
        # A whole-table check that inherits its shape can have ``yearly`` switched off under
        # it (ADR 0047): its attachments then lie idle rather than error every run.
        seasonal_periods=(
            _seasonal_period_ids(config, yearly=yearly)
            if period is not None
            or (target_metric in WHOLE_TABLE_YEARLY_METRICS and (yearly or authoring))
            else ()
        ),
        spread_floor=_spread_floor(config, str(target_metric)),
    )


def _seasonal_period_ids(config: dict[str, Any], *, yearly: bool) -> tuple[uuid.UUID, ...]:
    """The calendar entries a per-period check attaches: a short list of ids, in order,
    without repeats. Whether each id names a row is the authoring service's question."""
    raw = config.get("seasonal_periods")
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise MonitorConfigError(f"anomaly seasonal_periods must be a list of ids: {_echo(raw)}")
    if len(raw) > SEASONAL_PERIODS_MAX:
        raise MonitorConfigError(
            f"anomaly seasonal_periods takes at most {SEASONAL_PERIODS_MAX} entries, got {len(raw)}"
        )
    ids: list[uuid.UUID] = []
    for item in raw:
        try:
            parsed = item if isinstance(item, uuid.UUID) else uuid.UUID(str(item))
        except (TypeError, ValueError, AttributeError):
            raise MonitorConfigError(
                f"anomaly seasonal_periods must hold calendar entry ids: {_echo(item)}"
            ) from None
        if parsed not in ids:
            ids.append(parsed)
    if ids and not yearly:
        # The calendar lines a day up with the period's earlier occurrence, which is the
        # yearly comparison; without it an attachment would silently do nothing.
        raise MonitorConfigError("anomaly seasonal_periods needs yearly: true")
    return tuple(ids)


def _period_spec(
    config: dict[str, Any], target_metric: str, *, authoring: bool, yearly: bool = False
) -> PeriodSpec | None:
    """The bucketing of a per-period metric. At author time its keys are refused on any other
    metric, where silently ignoring one would mislead the author about what is watched (a
    whole-table metric with ``yearly`` on takes ``_DAILY_KEYS``). A key set to null is the same
    as a key left out, on every metric."""
    if target_metric not in PERIOD_METRICS:
        daily = target_metric in WHOLE_TABLE_YEARLY_METRICS
        stray = [
            key
            for key in _PERIOD_KEYS
            if config.get(key) is not None and not (daily and yearly and key in _DAILY_KEYS)
        ]
        if stray and authoring:
            if daily and stray[0] in _DAILY_KEYS:
                raise MonitorConfigError(
                    f"anomaly {stray[0]} applies to target_metric {target_metric!r} only with "
                    "yearly: true"
                )
            raise MonitorConfigError(
                f"anomaly {stray[0]} applies only to target_metric "
                f"{' or '.join(repr(m) for m in PERIOD_METRICS)}; {target_metric!r} takes none"
            )
        return None
    date_column = _ident(config.get("date_column"), what="anomaly date_column")
    unit = "day" if config.get("period") is None else config["period"]
    if unit not in PERIOD_UNITS:
        raise MonitorConfigError(
            f"anomaly period must be one of {', '.join(PERIOD_UNITS)}: {_echo(unit)}"
        )
    value_column = config.get("value_column")
    if target_metric == PERIOD_SUM_METRIC:
        value_column = _ident(value_column, what="anomaly value_column")
    elif value_column is not None:
        raise MonitorConfigError(
            f"anomaly value_column applies only to target_metric={PERIOD_SUM_METRIC!r}; "
            f"{target_metric!r} counts rows"
        )
    timezone = _timezone(config)
    settle_hours = _anomaly_int(
        {} if config.get("settle_hours") is None else config,
        "settle_hours",
        _SETTLE_HOURS_DEFAULT,
        low=0,
        high=_SETTLE_HOURS_MAX,
    )
    backfill = True if config.get("backfill") is None else config["backfill"]
    if not isinstance(backfill, bool):
        raise MonitorConfigError(f"anomaly backfill must be true or false: {_echo(backfill)}")
    return PeriodSpec(
        date_column=date_column,
        unit=str(unit),
        value_column=value_column,
        timezone=timezone,
        settle_hours=settle_hours,
        backfill=backfill,
    )


def _timezone(config: dict[str, Any]) -> str:
    timezone = "UTC" if config.get("timezone") is None else config["timezone"]
    if not isinstance(timezone, str) or not _is_timezone(timezone):
        raise MonitorConfigError(
            f"anomaly timezone must be an IANA time zone, spelled exactly, such as UTC or "
            f"Europe/London: {_echo(timezone)}"
        )
    return timezone


def _is_timezone(name: str) -> bool:
    """An exact IANA key: ``UTC`` or ``Area/Location``. Membership in the tz database's own
    key list, not "the file opens", so the answer is the same on every host: a
    case-insensitive filesystem would otherwise accept ``europe/london`` here and refuse it in
    the worker, and ``localtime`` would follow whatever zone the container happens to be in."""
    from zoneinfo import available_timezones

    # UTC needs no database, so it is valid even on a host that ships none.
    return name == "UTC" or ("/" in name and name in available_timezones())


def _period_filter(
    spec: PeriodSpec, *, start: date, end: date, prefix: str, dialect: Dialect | None
) -> tuple[Any, Any]:
    """``(day, predicates)`` selecting the rows whose date, as the warehouse casts it, falls
    in ``[start, end)``.

    The cast decides, in both the per-run query and the seeding query, so a seeded day and
    a measured day always mean the same rows (a zone-carrying timestamp casts by its own
    rule, which a comparison against midnight would not follow). The range on the bare
    column is there for the planner only: it is a day wider on each side than the cast can
    move a row, so a partition or an index on the column is still used.
    """
    from sqlalchemy import Date, and_, bindparam, cast
    from sqlalchemy import column as sql_column

    when: Any = sql_column(folding_identifier(spec.date_column, dialect))
    day = cast(when, Date)
    one_day = timedelta(days=1)
    return day, and_(
        when >= bindparam(f"{prefix}_from", start - one_day, type_=Date),
        when < bindparam(f"{prefix}_until", end + one_day, type_=Date),
        day >= bindparam(f"{prefix}_start", start, type_=Date),
        day < bindparam(f"{prefix}_end", end, type_=Date),
    )


def _period_measure(spec: PeriodSpec, dialect: Dialect | None) -> Any:
    from sqlalchemy import column as sql_column
    from sqlalchemy import func

    if spec.value_column is None:
        return func.count()
    return func.sum(sql_column(folding_identifier(spec.value_column, dialect)))


def period_history_statement(
    target: TableClause,
    spec: PeriodSpec,
    *,
    start: date,
    end: date,
    dialect: Dialect | None = None,
) -> Select[Any]:
    """One row per calendar day in ``[start, end)`` that has rows: the day, and its row count
    or summed column. Days, whatever the period: weeks are added up by the caller, so no
    engine's week arithmetic is involved.
    """
    from sqlalchemy import select

    day, in_range = _period_filter(spec, start=start, end=end, prefix="history", dialect=dialect)
    return (
        select(day.label("period_day"), _period_measure(spec, dialect).label("period_value"))
        .select_from(target)
        .where(in_range)
        .group_by(day)
    )


def history_day(value: Any) -> date:
    """The day of one seeding row — a driver boundary: a ``date``, a ``datetime`` (a
    connector that widens it), or ISO text."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value[:10])
        except ValueError:
            pass
    # The value is target data: only its type is named.
    raise MonitorConfigError(f"a history row's date is not a date (got {type(value).__name__})")


def period_statement(
    target: TableClause,
    spec: PeriodSpec,
    *,
    start: date,
    end: date,
    dialect: Dialect | None = None,
) -> Select[Any]:
    """One scalar: the rows, or the summed column, whose date falls in ``[start, end)``."""
    from sqlalchemy import select

    _, in_range = _period_filter(spec, start=start, end=end, prefix="period", dialect=dialect)
    return select(_period_measure(spec, dialect)).select_from(target).where(in_range)


def column_profile_statement(
    target: TableClause, columns: list[str], *, distinct: Collection[str]
) -> Select[Any]:
    """One row: ``COUNT(*)``, then per column ``COUNT(col)`` and, for the ``distinct`` columns,
    ``COUNT`` and ``COUNT(DISTINCT)`` over the column cast to a string, so a JSON or variant
    column can still be counted. The cast's own count shows whether it kept every value.
    ``columns`` are the names the table itself reported."""
    from sqlalchemy import String, cast, func, select
    from sqlalchemy import column as sql_column
    from sqlalchemy import distinct as sql_distinct

    parts: list[Any] = [func.count()]
    for name in columns:
        # Names come verbatim from the table, so the dialect decides quoting (reserved words,
        # spaces, case) — `folding_identifier` would leave a lower-case `order` bare.
        col: Any = sql_column(name)
        parts.append(func.count(col))
        if name in distinct:
            parts.append(func.count(cast(col, String)))
            parts.append(func.count(sql_distinct(cast(col, String))))
    return select(*parts).select_from(target)


def column_distinct_probe(target: TableClause, name: str) -> Select[Any]:
    """A zero-row distinct count of one column, to find a type the engine refuses to cast."""
    from sqlalchemy import String, cast, false, func, select
    from sqlalchemy import column as sql_column
    from sqlalchemy import distinct as sql_distinct

    counted = func.count(sql_distinct(cast(sql_column(name), String)))
    return select(counted).select_from(target).where(false())


def _validate_anomaly(config: dict[str, Any]) -> None:
    anomaly_params(config, authoring=True)


def _anomaly_outcome(scalar: Any, config: dict[str, Any], now: datetime) -> CheckOutcome:
    """Band an anomaly score (#593); ``scalar`` from `services/anomaly.py`."""
    if not isinstance(scalar, dict):
        raise MonitorConfigError(f"anomaly expects a score payload dict: {scalar!r}")
    params = anomaly_params(config)
    expectation_type = monitor_expectation_type(ANOMALY)
    expected: dict[str, Any] = {
        "monitor": ANOMALY,
        "target_metric": params.target_metric,
        "window": params.window,
        "min_points": params.min_points,
        "seasonality": params.seasonality,
    }
    if params.column is not None:
        expected["column"] = params.column
    if params.yearly:
        expected["yearly"] = True
        if params.period is None:
            expected["timezone"] = params.timezone
    if params.seasonal_periods:
        expected["seasonal_periods"] = [str(i) for i in params.seasonal_periods]
    if params.period is not None:
        expected["date_column"] = params.period.date_column
        expected["period"] = params.period.unit
        if params.period.value_column is not None:
            expected["value_column"] = params.period.value_column
    if scalar.get("insufficient_history") or scalar.get("within_declared_period"):
        return CheckOutcome(
            expectation_type=expectation_type,
            success=True,  # not a verdict — `skipped` is what the status reads
            skipped=True,
            observed_value=dict(scalar),
            expected_value=expected,
        )
    z_score = scalar.get("z_score")
    if not isinstance(z_score, (int, float)) or isinstance(z_score, bool):
        raise MonitorConfigError(f"anomaly payload has no numeric z_score: {z_score!r}")
    return CheckOutcome(
        expectation_type=expectation_type,
        success=True,  # like freshness: "anomalous" is defined only by a threshold
        metric_value=float(z_score),
        observed_value=dict(scalar),
        expected_value=expected,
    )


# ───────────────────────── aggregate (#1602) ─────────────────────────
# One column aggregate per check; the aggregate itself is `metric_value`, so it trends and can be
# baselined. Its bands are two-sided (too low OR too high), so they live in config, nested
# critical ⊇ fail ⊇ warn, instead of the one-sided warn ≤ fail ≤ critical threshold columns.

AGGREGATE_MEAN = "mean"
AGGREGATE_MEDIAN = "median"
AGGREGATE_SUM = "sum"
AGGREGATE_STDEV = "stdev"
AGGREGATE_MIN = "min"
AGGREGATE_MAX = "max"
AGGREGATES = (
    AGGREGATE_MEAN,
    AGGREGATE_MEDIAN,
    AGGREGATE_SUM,
    AGGREGATE_STDEV,
    AGGREGATE_MIN,
    AGGREGATE_MAX,
)
# MIN/MAX return one literal cell rather than a computed statistic, so zero-sample mode keeps
# them out of the result like GX's min/max expectations (#1486).
AGGREGATE_CELL_VALUES = frozenset({AGGREGATE_MIN, AGGREGATE_MAX})
_AGGREGATE_SQL_NAME = {
    AGGREGATE_MEAN: "AVG",
    AGGREGATE_MEDIAN: "MEDIAN",
    AGGREGATE_SUM: "SUM",
    AGGREGATE_STDEV: "STDDEV_SAMP",
    AGGREGATE_MIN: "MIN",
    AGGREGATE_MAX: "MAX",
}
# Outermost to innermost on each side: a value below `critical_min` is critical, below
# `min_value` fail, below `warn_min` warn.
AGGREGATE_LOWER_BOUNDS = ("critical_min", "min_value", "warn_min")
AGGREGATE_UPPER_BOUNDS = ("critical_max", "max_value", "warn_max")
_AGGREGATE_BOUND_TIER = {
    "critical_min": "critical",
    "critical_max": "critical",
    "min_value": "fail",
    "max_value": "fail",
    "warn_min": "warn",
    "warn_max": "warn",
}
_AGGREGATE_KEYS = frozenset({"aggregate", "column", *_AGGREGATE_BOUND_TIER})


@dataclass(frozen=True)
class AggregateParams:
    """A validated `aggregate` check config; ``bounds`` holds only the bounds that are set."""

    aggregate: str
    column: str
    bounds: dict[str, float]

    @property
    def source(self) -> str:
        return f"{_AGGREGATE_SQL_NAME[self.aggregate]}({self.column})"


def _aggregate_bound(config: dict[str, Any], key: str) -> float | None:
    raw = config.get(key)
    if raw is None:
        return None
    try:
        finite = isinstance(raw, (int, float)) and not isinstance(raw, bool) and math.isfinite(raw)
    except OverflowError:  # an int past float range
        finite = False
    if not finite:
        raise MonitorConfigError(f"aggregate {key} must be a finite number: {_echo(raw)}")
    return float(raw)


def aggregate_params(config: dict[str, Any]) -> AggregateParams:
    """Parse + validate an `aggregate` config — the one parse the author gate, the run path and
    the dry-run share, so a config that saves is a config that runs.
    """
    unknown = sorted(str(k) for k in set(config) - _AGGREGATE_KEYS)
    if unknown:
        raise MonitorConfigError(
            f"aggregate config has unknown keys {_echo(unknown)}; it takes aggregate, column and "
            f"the bounds {', '.join(AGGREGATE_LOWER_BOUNDS + AGGREGATE_UPPER_BOUNDS)}"
        )
    aggregate = config.get("aggregate")
    if aggregate not in AGGREGATES:
        raise MonitorConfigError(
            f"aggregate must be one of {', '.join(AGGREGATES)}: {_echo(aggregate)}"
        )
    column = _ident(config.get("column"), what="aggregate column")
    bounds = {
        key: value
        for key in _AGGREGATE_BOUND_TIER
        if (value := _aggregate_bound(config, key)) is not None
    }
    if not bounds:
        raise MonitorConfigError(
            "an aggregate monitor needs at least one bound (min_value / max_value, or a warn / "
            "critical bound) — without one it can never fail"
        )
    for lower_side, keys in ((True, AGGREGATE_LOWER_BOUNDS), (False, AGGREGATE_UPPER_BOUNDS)):
        present = [k for k in keys if k in bounds]
        for outer, inner in pairwise(present):
            ordered = (
                bounds[outer] <= bounds[inner] if lower_side else bounds[outer] >= bounds[inner]
            )
            if not ordered:
                raise MonitorConfigError(
                    f"aggregate {outer} ({bounds[outer]}) must be "
                    f"{'<=' if lower_side else '>='} {inner} ({bounds[inner]}) — the critical "
                    "band must contain the fail band, which must contain the warn band"
                )
    lowers = [bounds[k] for k in AGGREGATE_LOWER_BOUNDS if k in bounds]
    uppers = [bounds[k] for k in AGGREGATE_UPPER_BOUNDS if k in bounds]
    if lowers and uppers and max(lowers) > min(uppers):
        raise MonitorConfigError(
            f"aggregate lower bound {max(lowers)} is above upper bound {min(uppers)} — no value "
            "could pass"
        )
    return AggregateParams(aggregate=str(aggregate), column=column, bounds=bounds)


def aggregate_value(scalar: Any, *, source: str) -> float | None:
    """A SQL aggregate scalar → float, ``None`` kept as ``None`` (no non-NULL input). Drivers hand
    back ``Decimal`` (Snowflake, Databricks, psycopg2 NUMERIC), ``int`` or ``float``.
    """
    if scalar is None:
        return None
    if isinstance(scalar, bool) or not isinstance(scalar, (int, float, Decimal)):
        # The value is target data — never echoed, only its type.
        raise MonitorConfigError(
            f"{source} is not numeric (got {type(scalar).__name__}) — an aggregate monitor "
            "needs a numeric column"
        )
    value = float(scalar)
    if not math.isfinite(value):
        raise MonitorConfigError(f"{source} is not a finite number (NaN or infinity)")
    return value


def aggregate_of_series(series: Any, aggregate: str, *, source: str) -> float | None:
    """The aggregate of a pandas Series (flat files, Iceberg) with SQL's NULL semantics: NULLs are
    skipped, and no non-NULL input — or fewer than two for ``stdev`` — gives ``None``, never the
    ``0`` pandas returns for an empty sum.
    """
    import numpy as np
    import pandas as pd

    if pd.api.types.is_bool_dtype(series.dtype):
        raise MonitorConfigError(f"{source} is over a boolean column, not a numeric one")
    values = series.dropna()
    if pd.api.types.is_numeric_dtype(values.dtype):
        array = values.astype("float64").to_numpy()
    elif values.dtype == object and all(
        isinstance(v, (int, float, Decimal)) and not isinstance(v, bool) for v in values
    ):
        array = np.array([float(v) for v in values], dtype="float64")
    else:
        raise MonitorConfigError(
            f"{source} is over a non-numeric column (dtype {values.dtype}) — an aggregate "
            "monitor needs a numeric column"
        )
    array = array[~np.isnan(array)]
    if array.size == 0 or (aggregate == AGGREGATE_STDEV and array.size < 2):
        return None
    reducers: dict[str, Callable[[Any], Any]] = {
        AGGREGATE_MEAN: np.mean,
        AGGREGATE_MEDIAN: np.median,
        AGGREGATE_SUM: np.sum,
        AGGREGATE_STDEV: lambda a: np.std(a, ddof=1),
        AGGREGATE_MIN: np.min,
        AGGREGATE_MAX: np.max,
    }
    return aggregate_value(float(reducers[aggregate](array)), source=source)


def _aggregate_tier(value: float, bounds: dict[str, float]) -> tuple[str, str | None]:
    """The tier ``value`` falls in and the bound it breached (outermost first; inclusive)."""
    for tier in ("critical", "fail", "warn"):
        for key, bound_tier in _AGGREGATE_BOUND_TIER.items():
            if bound_tier != tier or key not in bounds:
                continue
            limit = bounds[key]
            if value < limit if key in AGGREGATE_LOWER_BOUNDS else value > limit:
                return tier, key
    return "pass", None


def _validate_aggregate(config: dict[str, Any]) -> None:
    aggregate_params(config)


def _aggregate_statement(
    target: TableClause, config: dict[str, Any], dialect: Dialect | None = None
) -> Select[Any]:
    from sqlalchemy import column as sql_column

    from backend.app.datasources.aggregate_sql import aggregate_statement

    params = aggregate_params(config)
    return aggregate_statement(
        target, params.aggregate, sql_column(folding_identifier(params.column, dialect))
    )


def _aggregate_outcome(scalar: Any, config: dict[str, Any], now: datetime) -> CheckOutcome:
    params = aggregate_params(config)
    expectation_type = monitor_expectation_type(AGGREGATE)
    expected: dict[str, Any] = {
        "monitor": AGGREGATE,
        "aggregate": params.aggregate,
        "column": params.column,
        **params.bounds,
    }
    value = aggregate_value(scalar, source=params.source)
    if value is None:
        needs = (
            " (a sample standard deviation needs at least two)"
            if params.aggregate == AGGREGATE_STDEV
            else ""
        )
        return CheckOutcome(
            expectation_type=expectation_type,
            success=False,
            errored=True,
            error_message=(
                f"{params.source} is NULL — the table is empty or {params.column} has no "
                f"non-NULL values{needs}, so the aggregate can't be assessed"
            ),
            expected_value=expected,
        )
    tier, breached = _aggregate_tier(value, params.bounds)
    observed: dict[str, Any] = {
        "aggregate": params.aggregate,
        "column": params.column,
        "observed_value": value,
    }
    if breached is not None:
        observed["breached_bound"] = breached
    return CheckOutcome(
        expectation_type=expectation_type,
        success=tier == "pass",
        metric_value=value,
        observed_value=observed,
        expected_value=expected,
        severity=tier,
    )


@dataclass(frozen=True)
class MonitorKindStrategy:
    """One monitor kind's behavior behind the #726 registry; ``build_statement``
    is ``None`` for the stateful kinds (#592/#593, own evaluation path).
    """

    kind: str
    validate_config: Callable[[dict[str, Any]], None]
    outcome: Callable[[Any, dict[str, Any], datetime], CheckOutcome]
    build_statement: Callable[[TableClause, dict[str, Any], Dialect | None], Select[Any]] | None


MONITOR_KIND_REGISTRY: dict[str, MonitorKindStrategy] = {
    FRESHNESS: MonitorKindStrategy(
        FRESHNESS, _validate_freshness, _freshness_outcome, _freshness_statement
    ),
    VOLUME: MonitorKindStrategy(VOLUME, _validate_volume, _volume_outcome, _volume_statement),
    # Stateful (#592): routed via services/schema_drift.py, never run_monitors.
    SCHEMA_DRIFT: MonitorKindStrategy(
        SCHEMA_DRIFT, _validate_schema_drift, _schema_drift_outcome, None
    ),
    # Stateful (#593): services/anomaly.py measures, scores, hands payload here.
    ANOMALY: MonitorKindStrategy(ANOMALY, _validate_anomaly, _anomaly_outcome, None),
    AGGREGATE: MonitorKindStrategy(
        AGGREGATE, _validate_aggregate, _aggregate_outcome, _aggregate_statement
    ),
    # Stateful (ADR 0049 phase 2): services/pii_drift.py profiles, diffs, hands payload here.
    PII_DRIFT: MonitorKindStrategy(PII_DRIFT, _validate_pii_drift, _pii_drift_outcome, None),
}

# Derived, never hand-maintained.
MONITOR_KINDS = tuple(MONITOR_KIND_REGISTRY)
# Run-path partition (#592): scalar kinds → runners' run_monitors; stateful
# kinds → the session-aware executor (they need the baseline store).
SCALAR_MONITOR_KINDS = tuple(
    k for k, s in MONITOR_KIND_REGISTRY.items() if s.build_statement is not None
)
STATEFUL_MONITOR_KINDS = tuple(
    k for k, s in MONITOR_KIND_REGISTRY.items() if s.build_statement is None
)


def _strategy(kind: str) -> MonitorKindStrategy:
    strategy = MONITOR_KIND_REGISTRY.get(kind)
    if strategy is None:
        raise MonitorConfigError(f"unknown monitor kind: {kind!r}")
    return strategy


def run_monitor_specs(
    scalar_for: Callable[[MonitorSpec], Any],
    *,
    monitors: list[MonitorSpec],
    now: datetime,
) -> list[CheckOutcome]:
    """Band monitors via a per-spec scalar source, one ``CheckOutcome`` each, in order."""
    outcomes: list[CheckOutcome] = []
    for spec in monitors:
        try:
            outcomes.append(
                monitor_outcome(spec.kind, scalar=scalar_for(spec), config=spec.config, now=now)
            )
        except Exception as exc:  # one bad monitor errors, never its siblings
            # Safe-marked messages persist verbatim; everything else is CLASSIFIED (#900) — the
            # logger scrubber never sees DB columns.
            observed: dict[str, Any] | None = None
            unparsed = getattr(exc, "unparsed_value", None)
            if unparsed is not None:
                observed = {"unparsed_value": unparsed, "column": getattr(exc, "column", None)}
            outcomes.append(
                CheckOutcome(
                    expectation_type=monitor_expectation_type(spec.kind),
                    success=False,
                    errored=True,
                    error_message=safe_failure_reason(exc),
                    observed_value=observed,
                )
            )
    return outcomes


def evaluate_monitors(
    fetch_scalar: Callable[[Select[Any]], Any],
    *,
    table: str,
    schema: str | None,
    catalog: str | None,
    monitors: list[MonitorSpec],
    dialect: Dialect | None = None,
) -> list[CheckOutcome]:
    """Run monitors over an already-open connection, scalars from SQL aggregates."""
    now = datetime.now(UTC)

    def scalar_for(spec: MonitorSpec) -> Any:
        statement = build_monitor_statement(
            spec.kind,
            table=table,
            schema=schema,
            catalog=catalog,
            config=spec.config,
            dialect=dialect,
        )
        return fetch_scalar(statement)

    return run_monitor_specs(scalar_for, monitors=monitors, now=now)


def run_monitors_over_engine(
    engine: Engine,
    *,
    table: str,
    schema: str | None,
    catalog: str | None,
    monitors: list[MonitorSpec],
    explain: Callable[[Exception], Exception] | None = None,
) -> list[CheckOutcome]:
    """Run monitor checks over ONE connection from ``engine`` (#428). ``explain`` maps a failed
    statement's exception to the engine's explanation of it, before the monitor errors."""
    with engine.connect() as conn:

        def fetch_scalar(statement: Select[Any]) -> Any:
            try:
                return conn.execute(statement).scalar()
            except Exception as exc:
                reason = explain(exc) if explain is not None else exc
                if reason is exc:
                    raise
                raise reason from exc

        return evaluate_monitors(
            fetch_scalar,
            table=table,
            schema=schema,
            catalog=catalog,
            monitors=monitors,
            dialect=engine.dialect,
        )
