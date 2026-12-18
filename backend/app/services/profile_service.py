"""Column profiler — per-column statistics for the check editor."""

from __future__ import annotations

from collections.abc import Callable, Generator, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from sqlalchemy import column, distinct, func, literal_column, null, select, union_all
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.sql import Select

if TYPE_CHECKING:
    from sqlalchemy.engine.interfaces import Dialect

from sqlalchemy.orm import Session

from backend.app.core.errors import DataQError
from backend.app.core.jsonsafe import sanitize_json
from backend.app.core.logging import get_logger
from backend.app.core.secrets import SecretStore
from backend.app.datasources.flatfile import (
    STREAM_CHUNK,
    ObjectChangedError,
    RangeReader,
    StoreSession,
    format_from_path,
    json_schema,
    read_csv_head,
    read_csv_projected_sample,
    read_json_head,
)
from backend.app.datasources.generic_sql import ColumnCaps, SqlEngineSpec
from backend.app.datasources.iceberg import (
    IcebergConfig,
    iceberg_credentials,
    load_iceberg_table,
    read_iceberg_dataframe,
)
from backend.app.datasources.jsonfile import JsonFileError
from backend.app.datasources.registry import (
    authenticates_without_secret,
    missing_credential,
    resolve_flatfile_secret,
)
from backend.app.datasources.snowflake import (
    SnowflakeConfig,
    build_connect_args,
    build_connection_string,
)
from backend.app.datasources.sql import core_table, folding_identifier, is_sql_identifier
from backend.app.datasources.sql_engines import (
    SQL_ENGINES,
    default_schema,
)
from backend.app.datasources.unity_catalog import UnityCatalogConfig, build_databricks_url
from backend.app.datasources.unity_catalog import column_caps as uc_column_caps
from backend.app.db.models import Asset, Connection
from backend.app.services import credential_health
from backend.app.services.column_classification import ColumnClass, classify_column
from backend.app.services.failure_classifier import (
    is_missing_credential,
    missing_credential_message,
)

log = get_logger(__name__)

# Formats the profiler can actually parse.
_SUPPORTED_FORMATS = {"csv", "parquet", "json"}
# Flat-file profiling reads at most this many rows — stats are over the sample.
_SAMPLE_ROWS = 100_000
#: Public alias — the MCP layer RETURNS this value (`profile_column`'s `sample_row_limit`).
SAMPLE_ROWS = _SAMPLE_ROWS
# How many columns share one batched top-values round-trip (#327).
_TOP_VALUES_BATCH = 25


# Connector timeouts (seconds): fail fast rather than hang the request thread.
_LOGIN_TIMEOUT = 10
_NETWORK_TIMEOUT = 30


class ProfileUnsupportedError(DataQError):
    status_code = 422
    code = "profile_unsupported"


class ProfileTargetInvalidError(DataQError):
    status_code = 422
    code = "profile_target_invalid"


class ProfileIdentifierInvalidError(DataQError):
    status_code = 422
    code = "profile_identifier_invalid"


class ProfileColumnNotFoundError(DataQError):
    status_code = 422
    code = "profile_column_not_found"


class ProfileFailedError(DataQError):
    status_code = 502
    code = "profile_failed"


@dataclass(frozen=True)
class ColumnProfile:
    column: str
    null_count: int
    null_fraction: float
    distinct_count: int | None  # None when the column's values aren't hashable
    min_value: Any
    max_value: Any
    top_values: list[dict[str, Any]]  # [{"value": ..., "count": int}]


@dataclass(frozen=True)
class ProfileResult:
    """A profiled target. Identity fields are type-specific: SQL datasources set
    `table` / `schema`, flat-file datasources set `path` / `file_format`.
    """

    row_count: int
    columns: list[ColumnProfile]
    table: str | None = None
    schema: str | None = None
    catalog: str | None = None
    path: str | None = None
    file_format: str | None = None


# ───────────────────────── shared stat contract ────────────────────


def null_fraction(null_count: int, row_count: int) -> float:
    """Fraction of rows that are null, guarding the empty-target divide-by-zero."""
    return (null_count / row_count) if row_count else 0.0


# ───────────────────────── pure query builders ─────────────────────


def validate_identifier(name: str | None) -> str:
    """Validate `name` against the plain-identifier allowlist and return it."""
    if name is None or not is_sql_identifier(name):
        raise ProfileIdentifierInvalidError(
            "not a valid table/schema/column identifier", detail={"identifier": name}
        )
    return name


def _table(
    schema: str, table_name: str, catalog: str | None = None, dialect: Dialect | None = None
) -> Any:
    """A Core table clause, optionally with a 3-level namespace (Unity Catalog)."""
    validate_identifier(schema)
    validate_identifier(table_name)
    if catalog is not None:
        validate_identifier(catalog)
    return core_table(table=table_name, schema=schema, catalog=catalog, dialect=dialect)


def build_aggregate_query(
    schema: str,
    table_name: str,
    columns: list[str],
    catalog: str | None = None,
    dialect: Dialect | None = None,
    *,
    unorderable: frozenset[str] = frozenset(),
    ungroupable: frozenset[str] = frozenset(),
) -> Select[Any]:
    """One round-trip: row count + null/distinct/min/max per column.

    ``unorderable`` / ``ungroupable`` name columns whose type the engine has no MIN/MAX or no
    equality for (PostgreSQL ``boolean``/``jsonb``, ``json``, #1678): their statistic is a NULL
    literal — "unavailable", which is how the profile already reports it — rather than an
    aggregate that fails the WHOLE profile.
    """
    projection: list[Any] = [func.count().label("row_count")]
    for i, col in enumerate(columns):
        c: Any = column(folding_identifier(validate_identifier(col), dialect))
        projection.append((func.count() - func.count(c)).label(f"nulls_{i}"))
        projection.append(
            (null() if col in ungroupable else func.count(distinct(c))).label(f"distinct_{i}")
        )
        orderable = col not in unorderable
        projection.append((func.min(c) if orderable else null()).label(f"min_{i}"))
        projection.append((func.max(c) if orderable else null()).label(f"max_{i}"))
    return select(*projection).select_from(_table(schema, table_name, catalog, dialect))


# Output labels for the top-values query.
_VALUE_LABEL = "dq_value"
_FREQ_LABEL = "dq_freq"
_RANK_LABEL = "dq_rn"


def _grouped_column(col: str, dialect: Dialect | None = None) -> tuple[Any, list[Any]]:
    """The validated column expression + the ordering every top-values query uses."""
    c: Any = column(folding_identifier(validate_identifier(col), dialect))
    return c, [func.count().desc(), c]


def build_top_values_query(
    schema: str,
    table_name: str,
    col: str,
    top_n: int,
    catalog: str | None = None,
    dialect: Dialect | None = None,
) -> Select[Any]:
    """Most frequent non-null values for one column (highest count first)."""
    c, ordering = _grouped_column(col, dialect)
    return (
        select(c.label(_VALUE_LABEL), func.count().label(_FREQ_LABEL))
        .select_from(_table(schema, table_name, catalog, dialect))
        .where(c.is_not(None))
        .group_by(c)
        .order_by(*ordering)
        .limit(int(top_n))
    )


def build_batched_top_values_query(
    schema: str,
    table_name: str,
    columns: list[str],
    top_n: int,
    catalog: str | None = None,
    dialect: Dialect | None = None,
) -> Select[Any]:
    """Every column's top values in **one** round-trip (#327)."""
    if not columns:
        raise ValueError("build_batched_top_values_query needs at least one column")
    limit = int(top_n)
    if limit < 1:
        raise ValueError("build_batched_top_values_query needs a positive top_n")
    # Ranks are loop counters, not caller input — `literal_column` keeps them out of the bind-
    # parameter set and makes the driver a plain integer union, which has nothing to unify.
    ranks = union_all(
        *[select(literal_column(str(rank)).label("rn")) for rank in range(1, limit + 1)]
    ).subquery("dq_ranks")

    joined: Any = ranks
    projection: list[Any] = [ranks.c.rn.label("rn")]
    for i, col in enumerate(columns):
        _, ordering = _grouped_column(col, dialect)
        top = (
            build_top_values_query(schema, table_name, col, limit, catalog, dialect)
            .add_columns(func.row_number().over(order_by=ordering).label(_RANK_LABEL))
            .subquery(f"dq_top_{i}")
        )
        joined = joined.join(top, top.c[_RANK_LABEL] == ranks.c.rn, isouter=True)
        projection.extend([top.c[_VALUE_LABEL].label(f"v_{i}"), top.c[_FREQ_LABEL].label(f"f_{i}")])
    return select(*projection).select_from(joined).order_by(ranks.c.rn)


def collect_batched_top_values(
    rows: list[Mapping[str, Any]], columns: list[str]
) -> dict[str, list[Mapping[str, Any]]]:
    """Un-pivot `build_batched_top_values_query`'s rows into the per-column shape
    `assemble_profile` consumes — ``{column: [{"value": …, "freq": int}, …]}``.
    """
    by_index: dict[int, list[Mapping[str, Any]]] = {}
    for row in sorted(rows, key=lambda item: int(item["rn"])):
        for index in range(len(columns)):
            freq = row[f"f_{index}"]
            if freq is None:
                continue
            by_index.setdefault(index, []).append({"value": row[f"v_{index}"], "freq": freq})
    # Keyed by index then remapped, so a repeated column name collapses to one
    # entry exactly as the per-column path's dict comprehension did.
    return {columns[index]: entries for index, entries in by_index.items()}


def build_columns_query(
    schema: str, table_name: str, catalog: str | None = None, dialect: Dialect | None = None
) -> Select[Any]:
    """List a target's column names: `SELECT * FROM <target> LIMIT 0`."""
    return (
        select(literal_column("*"))
        .select_from(_table(schema, table_name, catalog, dialect))
        .limit(0)
    )


def assemble_profile(
    *,
    table: str,
    schema: str,
    columns: list[str],
    aggregate: Mapping[str, Any],
    top_values: dict[str, list[Mapping[str, Any]]],
    catalog: str | None = None,
) -> ProfileResult:
    """Build the `ProfileResult` from raw query rows (pure, warehouse-free)."""
    row_count = int(aggregate["row_count"])
    profiles: list[ColumnProfile] = []
    for i, col in enumerate(columns):
        nulls = int(aggregate[f"nulls_{i}"])
        profiles.append(
            ColumnProfile(
                column=col,
                null_count=nulls,
                null_fraction=null_fraction(nulls, row_count),
                distinct_count=(
                    None if aggregate[f"distinct_{i}"] is None else int(aggregate[f"distinct_{i}"])
                ),
                min_value=sanitize_json(aggregate[f"min_{i}"]),
                max_value=sanitize_json(aggregate[f"max_{i}"]),
                top_values=[
                    {"value": sanitize_json(r["value"]), "count": int(r["freq"])}
                    for r in top_values.get(col, [])
                ],
            )
        )
    return ProfileResult(
        table=table, schema=schema, catalog=catalog, row_count=row_count, columns=profiles
    )


# ───────────────────────── profiler registry ───────────────────────
#
# One table maps connection.type to its profiling strategy, so adding a
# datasource is a single entry here — not edits scattered across the type sets,
# `_engine_args`, and `profile_connection` (#146). SQL types carry their engine
# builder + whether they need a `catalog`; flat-file types are uniform (the
# object-store backend, S3 vs ADLS, is dispatched inside `flatfile`).


def _snowflake_engine_args(connection: Connection, secret: str) -> tuple[str, dict[str, Any]]:
    sf = SnowflakeConfig.model_validate(connection.config)
    return build_connection_string(sf, secret), {
        "login_timeout": _LOGIN_TIMEOUT,
        "network_timeout": _NETWORK_TIMEOUT,
        # Key-pair auth threads the private key in as a connect-arg (empty for password).
        **build_connect_args(sf, secret),
    }


def _unity_catalog_engine_args(connection: Connection, secret: str) -> tuple[str, dict[str, Any]]:
    cfg = UnityCatalogConfig.model_validate(connection.config)
    # Catalog is not pinned on the URL — the profiler query qualifies the full
    # catalog.schema.table namespace itself (see `_table`).
    return build_databricks_url(cfg, secret), {}


def _generic_sql_engine_args(
    spec: SqlEngineSpec,
) -> Callable[[Connection, str], tuple[str, dict[str, Any]]]:
    def _args(connection: Connection, secret: str) -> tuple[str, dict[str, Any]]:
        return spec.engine_args(spec.validate_config(connection.config), secret)

    return _args


@dataclass(frozen=True)
class _SqlProfiler:
    """SQL profiling strategy: in-warehouse aggregation over a SQLAlchemy engine."""

    engine_args: Callable[[Connection, str], tuple[str, dict[str, Any]]]
    requires_catalog: bool = False


@dataclass(frozen=True)
class _FileProfiler:
    """Flat-file profiling strategy: sample into pandas (backend handled by flatfile)."""


@dataclass(frozen=True)
class _IcebergProfiler:
    """Iceberg profiling strategy: native ``pyiceberg`` read into pandas (ADR 0030)."""


_Profiler = _SqlProfiler | _FileProfiler | _IcebergProfiler

_PROFILERS: dict[str, _Profiler] = {
    "snowflake": _SqlProfiler(_snowflake_engine_args),
    "unity_catalog": _SqlProfiler(_unity_catalog_engine_args, requires_catalog=True),
    "s3": _FileProfiler(),
    "adls_gen2": _FileProfiler(),
    "gcs": _FileProfiler(),
    "iceberg": _IcebergProfiler(),
    **{t: _SqlProfiler(_generic_sql_engine_args(spec)) for t, spec in SQL_ENGINES.items()},
}


# ───────────────────────── I/O seam (monkeypatched in tests) ────────


def _engine_args(connection: Connection, secret: str) -> tuple[str, dict[str, Any]]:
    """Build the (SQLAlchemy URL, connect_args) for a SQL datasource connection."""
    profiler = _PROFILERS.get(connection.type)
    if not isinstance(profiler, _SqlProfiler):
        raise ProfileUnsupportedError(
            f"{connection.type!r} is not a SQL profiling datasource",
            detail={"type": connection.type},
        )
    return profiler.engine_args(connection, secret)


@contextmanager
def _open_connection(connection: Connection, secret_store: SecretStore) -> Generator[Any]:
    """Yield a live SQLAlchemy connection to the datasource, disposing the engine."""
    from sqlalchemy import create_engine

    if connection.secret_ref:
        url, connect_args = _engine_args(connection, secret_store.get(connection.secret_ref))
    elif authenticates_without_secret(connection.type, connection.config):
        # A generic SQL engine configured with no authentication (Trino `auth_type: none`).
        open_spec = SQL_ENGINES[connection.type]
        url, connect_args = open_spec.engine_args(
            open_spec.validate_config(connection.config), None
        )
    else:
        raise ValueError("connection requires secret_ref for the credential")
    engine = create_engine(url, connect_args=connect_args)
    spec = SQL_ENGINES.get(connection.type)
    if spec is not None:
        spec.prepare_engine(engine)  # the engine's session statements (read-only, UTC, …)
    try:
        with engine.connect() as conn:
            yield conn
    finally:
        engine.dispose()


class _SharedConnections:
    """Live connections held open for one `shared_connection` scope, one per datasource."""

    def __init__(self) -> None:
        self._live: dict[Any, tuple[Any, AbstractContextManager[Any]]] = {}
        # A loaded Iceberg table per (connection, identifier): listing then profiling it would
        # otherwise load the catalog and the table twice (#2105).
        self.iceberg_tables: dict[tuple[Any, str], _LoadedIcebergTable] = {}
        # The resolved secret and the store client per flat-file connection: reading a
        # file's header and then its sample would otherwise read the secret and build
        # the client twice (#2235).
        self.file_stores: dict[Any, _FileStore] = {}

    @staticmethod
    def _key(connection: Connection) -> Any:
        return connection.id if connection.id is not None else id(connection)

    def acquire(self, connection: Connection, secret_store: SecretStore) -> Any:
        key = self._key(connection)
        held = self._live.get(key)
        if held is not None:
            return held[0]
        opener = _open_connection(connection, secret_store)
        conn = opener.__enter__()
        self._live[key] = (conn, opener)
        return conn

    def recover(self, connection: Connection, conn: Any) -> None:
        """After a failed statement: roll back and keep a live connection, drop a dead one.

        Liveness is probed, not read off ``invalidated``: the Snowflake and Databricks dialects
        do not classify disconnects, so a dropped session is never flagged there.
        """
        if not (getattr(conn, "invalidated", False) or getattr(conn, "closed", False)):
            _recover_transaction(conn)
            try:
                conn.execute(select(literal_column("1"))).close()
                return
            except Exception as exc:
                log.warning("profile_shared_connection_dropped", error_type=type(exc).__name__)
            # Discard without the pool's reset-on-return, which would ROLLBACK on a dead session.
            try:
                conn.invalidate()
            except Exception as exc:
                log.warning(
                    "profile_shared_connection_invalidate_failed", error_type=type(exc).__name__
                )
        held = self._live.pop(self._key(connection), None)
        if held is not None:
            self._close(held[1])

    @staticmethod
    def _close(opener: AbstractContextManager[Any]) -> None:
        try:
            opener.__exit__(None, None, None)
        except Exception as exc:
            log.warning("profile_shared_connection_close_failed", error_type=type(exc).__name__)

    def drop_file_store(self, connection: Connection) -> None:
        """Forget a flat-file store after a failed read, so the next call builds its own."""
        held = self.file_stores.pop(self._key(connection), None)
        if held is not None:
            self._close_file_store(held)

    @staticmethod
    def _close_file_store(store: _FileStore) -> None:
        try:
            store.session.close()
        except Exception as exc:
            log.warning("profile_shared_file_store_close_failed", error_type=type(exc).__name__)

    def close(self) -> None:
        while self._live:
            _, (_, opener) = self._live.popitem()
            self._close(opener)
        while self.file_stores:
            _, store = self.file_stores.popitem()
            self._close_file_store(store)


_SHARED_CONNECTIONS: ContextVar[_SharedConnections | None] = ContextVar(
    "profile_shared_connections", default=None
)


@contextmanager
def shared_connection() -> Iterator[None]:
    """Reuse one warehouse login per datasource connection for every SQL list/profile
    call inside this block (#1645). Opens lazily; nested scopes join the outer one.
    """
    if _SHARED_CONNECTIONS.get() is not None:
        yield
        return
    shared = _SharedConnections()
    token = _SHARED_CONNECTIONS.set(shared)
    try:
        yield
    finally:
        _SHARED_CONNECTIONS.reset(token)
        shared.close()


@contextmanager
def _datasource_connection(connection: Connection, secret_store: SecretStore) -> Generator[Any]:
    """`_open_connection`, or the scope's already-open one inside `shared_connection`."""
    shared = _SHARED_CONNECTIONS.get()
    if shared is None:
        with _open_connection(connection, secret_store) as conn:
            yield conn
        return
    conn = shared.acquire(connection, secret_store)
    try:
        yield conn
    except BaseException:
        shared.recover(connection, conn)
        raise


@dataclass(frozen=True)
class _FileStore:
    """A flat-file connection's resolved secret and the one store client its reads share."""

    # Kept out of the repr: the store is held for a whole scope, so a log line or an error
    # message that formats it must not carry the credential.
    secret: str | None = field(repr=False)
    session: StoreSession

    def reader_args(self, connection: Connection, path: str) -> dict[str, Any]:
        return {
            "conn_type": connection.type,
            "config": connection.config,
            "path": path,
            "secret": self.secret,
            "session": self.session,
        }


@contextmanager
def _file_store(connection: Connection, secret_store: SecretStore) -> Iterator[_FileStore]:
    """The connection's secret and store client: the scope's own inside `shared_connection`
    (read and built once, closed with the scope — #2235), otherwise built for this call and
    closed after it. A read that fails drops the scope's store rather than reuse it, and a
    reused store forgets the object sizes an earlier read saw.
    """
    shared = _SHARED_CONNECTIONS.get()
    if shared is not None:
        held = shared.file_stores.get(_SharedConnections._key(connection))
        if held is not None:
            # The client is shared across the scope's reads; the object sizes it has seen are
            # not. Each read stats afresh, so a file replaced between the listing and the
            # profile is read at its current length, as it was when each read built its own
            # session (the size memo dedups one read's count→take pair only).
            held.session.pins.clear()
            try:
                yield held
            except BaseException:
                shared.drop_file_store(connection)
                raise
            return
    secret = resolve_flatfile_secret(
        conn_type=connection.type,
        config=dict(connection.config),
        secret_ref=connection.secret_ref,
        secret_store=secret_store,
    )
    store = _FileStore(
        secret,
        StoreSession(conn_type=connection.type, config=dict(connection.config), secret=secret),
    )
    if shared is None:
        with store.session:
            yield store
        return
    shared.file_stores[_SharedConnections._key(connection)] = store
    try:
        yield store
    except BaseException:
        shared.drop_file_store(connection)
        raise


# ───────────────────────── orchestration ───────────────────────────


def resolve_profiler(
    connection: Connection,
    *,
    table: str | None,
    catalog: str | None,
    path: str | None,
) -> _Profiler:
    """Validate that `connection` is profilable and its target is well-formed,
    returning the matched profiler strategy.
    """
    profiler = _PROFILERS.get(connection.type)
    if profiler is None:
        raise ProfileUnsupportedError(
            f"column introspection is not supported for {connection.type!r} connections in v1",
            detail={"type": connection.type, "supported": sorted(_PROFILERS)},
        )
    if missing_credential(connection.type, connection.config, connection.secret_ref):
        raise ProfileTargetInvalidError(
            "connection has no stored credential (secret_ref)", detail={"type": connection.type}
        )
    if isinstance(profiler, _IcebergProfiler):
        if not table:
            raise ProfileTargetInvalidError(
                "table is required for an Iceberg table", detail={"type": connection.type}
            )
    elif isinstance(profiler, _SqlProfiler):
        if not table:
            raise ProfileTargetInvalidError(
                "table is required for a SQL datasource", detail={"type": connection.type}
            )
        if profiler.requires_catalog and not catalog:
            raise ProfileTargetInvalidError(
                "catalog is required for a Unity Catalog table", detail={"type": connection.type}
            )
    elif not path:
        raise ProfileTargetInvalidError(
            "path is required for a flat-file datasource", detail={"type": connection.type}
        )
    return profiler


def resolve_effective_schema(connection: Connection, schema: str | None) -> str:
    """The schema to qualify a SQL target with: the explicit `schema`, else the
    connection's configured default. Raises `ProfileIdentifierInvalidError` (422)
    when neither is set. Shared by `profile_table` and `list_table_columns`.
    """
    if schema is not None:
        effective_schema: Any = schema
    elif connection.type in SQL_ENGINES:
        # A generic SQL engine has a default even when the connection names none (#1678).
        effective_schema = default_schema(connection.type, connection.config)
    else:
        effective_schema = connection.config.get("schema")
    if not isinstance(effective_schema, str):
        raise ProfileIdentifierInvalidError(
            "no schema given and the connection has none", detail={"schema": effective_schema}
        )
    return effective_schema


def _top_values_per_column(
    conn: Any,
    *,
    schema: str,
    table: str,
    columns: list[str],
    top_n: int,
    catalog: str | None,
    dialect: Dialect | None,
) -> dict[str, list[Mapping[str, Any]]]:
    """The original path: one grouped-and-limited query per column, N round-trips."""
    return {
        col: [
            {"value": row[_VALUE_LABEL], "freq": row[_FREQ_LABEL]}
            for row in conn.execute(
                build_top_values_query(schema, table, col, top_n, catalog, dialect)
            ).mappings()
        ]
        for col in columns
    }


def _recover_transaction(conn: Any) -> None:
    """Roll back so the fallback can run on a usable connection (#327 review, P1)."""
    try:
        conn.rollback()
    except Exception as exc:
        log.warning("profile_top_values_rollback_failed", error_type=type(exc).__name__)


def _fetch_top_values(
    conn: Any,
    *,
    schema: str,
    table: str,
    columns: list[str],
    top_n: int,
    catalog: str | None,
    dialect: Dialect | None,
) -> dict[str, list[Mapping[str, Any]]]:
    """Top values for every column, batched, with the per-column path as fallback."""
    if not columns:
        return {}
    if int(top_n) < 1:
        # No top values were asked for.
        return {col: [] for col in columns}

    collected: dict[str, list[Mapping[str, Any]]] = {}
    for start in range(0, len(columns), _TOP_VALUES_BATCH):
        batch = columns[start : start + _TOP_VALUES_BATCH]
        # Built outside the try: a builder failure is a rejected identifier (422),
        # not a dialect disagreement, and must not be retried per column.
        statement = build_batched_top_values_query(schema, table, batch, top_n, catalog, dialect)
        try:
            rows = list(conn.execute(statement).mappings())
        except SQLAlchemyError as exc:
            log.warning(
                "profile_top_values_batch_fallback",
                error_type=type(exc).__name__,
                batch_columns=len(batch),
            )
            _recover_transaction(conn)
            collected.update(
                _top_values_per_column(
                    conn,
                    schema=schema,
                    table=table,
                    columns=batch,
                    top_n=top_n,
                    catalog=catalog,
                    dialect=dialect,
                )
            )
            continue
        collected.update(collect_batched_top_values(rows, batch))
    return collected


def _column_caps(
    connection: Connection,
    conn: Any,
    *,
    schema: str,
    table: str,
    columns: list[str],
    catalog: str | None = None,
) -> dict[str, ColumnCaps]:
    """Per-column aggregate capability, for engines that declare it (#1678); ``{}`` otherwise.
    Keyed by ``columns`` as the caller spelled them.
    """
    if connection.type == "unity_catalog" and catalog is not None:
        try:
            uc_caps = uc_column_caps(conn, catalog=catalog, schema=schema, table=table)
        except Exception as exc:
            # `hive_metastore` (and any catalog without an information_schema) has no type source:
            # profile every column, as before caps existed, rather than fail the whole profile.
            log.warning("uc_column_caps_unavailable", error_type=type(exc).__name__)
            return {}
        return {column: uc_caps[column.lower()] for column in columns if column.lower() in uc_caps}
    spec = SQL_ENGINES.get(connection.type)
    if spec is None or spec.column_caps is None:
        return {}
    if spec.column_names_case_insensitive:
        exact = spec.column_caps(conn, schema, table)
        # A case-sensitive SQL Server catalog can hold `a` and `A`: the caller's spelling wins.
        folded = {name.lower(): cap for name, cap in exact.items()}
        found = {column: exact.get(column) or folded.get(column.lower()) for column in columns}
        return {column: cap for column, cap in found.items() if cap is not None}
    if not spec.config_model.names_are_lower_case:
        return spec.column_caps(conn, schema, table)
    # An engine that folds every name (Trino) resolves `Events.Payload` as `events.payload` and
    # its catalog reports it that way — so look the names up folded, whatever the caller typed.
    caps = spec.column_caps(conn, schema.lower(), table.lower())
    return {column: caps[column.lower()] for column in columns if column.lower() in caps}


def profile_table(
    connection: Connection,
    *,
    table: str,
    schema: str | None,
    columns: list[str],
    top_n: int,
    secret_store: SecretStore,
    catalog: str | None = None,
) -> ProfileResult:
    """Profile `columns` of a SQL `table` on `connection` (dispatched here for
    SQL datasource types). `catalog` qualifies the namespace for Unity Catalog
    (`catalog.schema.table`); Snowflake leaves it `None`.
    """
    effective_schema = resolve_effective_schema(connection, schema)
    # Validate every identifier up front (422) before any query is built/run.
    if catalog is not None:
        validate_identifier(catalog)
    validate_identifier(table)
    validate_identifier(effective_schema)
    for col in columns:
        validate_identifier(col)

    try:
        with _datasource_connection(connection, secret_store) as conn:
            # The live connection's dialect quotes a catalog/schema (#936) and a reserved word.
            dialect = conn.dialect
            caps = _column_caps(
                connection,
                conn,
                schema=effective_schema,
                table=table,
                columns=columns,
                catalog=catalog,
            )
            unorderable = frozenset(c for c, cap in caps.items() if not cap.orderable)
            ungroupable = frozenset(c for c, cap in caps.items() if not cap.groupable)
            aggregate = (
                conn.execute(
                    build_aggregate_query(
                        effective_schema,
                        table,
                        columns,
                        catalog,
                        dialect,
                        unorderable=unorderable,
                        ungroupable=ungroupable,
                    )
                )
                .mappings()
                .one()
            )
            top_values = _fetch_top_values(
                conn,
                schema=effective_schema,
                table=table,
                columns=[c for c in columns if c not in ungroupable],
                top_n=top_n,
                catalog=catalog,
                dialect=dialect,
            )
    except Exception as exc:
        log.warning(
            "column_profile_failed", connection_type=connection.type, error_type=type(exc).__name__
        )
        message = (
            missing_credential_message(exc)
            if is_missing_credential(exc)
            else "column profile could not execute against the datasource"
        )
        raise ProfileFailedError(message, detail={"table": table}) from exc

    return assemble_profile(
        table=table,
        schema=effective_schema,
        catalog=catalog,
        columns=columns,
        aggregate=aggregate,
        top_values=top_values,
    )


# ───────────────────────── flat-file profiling ─────────────────────


def infer_file_format(path: str, explicit: str | None) -> str:
    """Resolve the file format from an explicit value or the path extension."""
    fmt = explicit or format_from_path(path)
    if fmt not in _SUPPORTED_FORMATS:
        raise ProfileTargetInvalidError(
            "cannot determine a supported file format; pass file_format",
            detail={"path": path, "supported": sorted(_SUPPORTED_FORMATS)},
        )
    return fmt


def _to_native(value: Any) -> Any:
    """Coerce a cell to the JSON-friendly value the SQL/warehouse path would produce —
    one root (`sanitize_json`) for every driver type (#1721/#1803/#1804); anything it
    leaves opaque (UUID, …) becomes a display string, never a 500 at the response boundary.
    """
    native = sanitize_json(value)
    if native is None or isinstance(native, bool | int | float | str):
        return native
    return str(native)


def _profile_columns(df: Any, *, columns: list[str], top_n: int) -> tuple[int, list[ColumnProfile]]:
    """Row count + per-column stats for `columns` of an in-memory dataframe."""
    missing = [c for c in columns if c not in df.columns]
    if missing:
        raise ProfileColumnNotFoundError(
            "requested column(s) not in the target",
            detail={"missing": missing, "available": [str(c) for c in df.columns][:50]},
        )
    row_count = len(df)
    profiles = [_profile_series(col, df[col], row_count=row_count, top_n=top_n) for col in columns]
    return row_count, profiles


def profile_dataframe(
    df: Any, *, columns: list[str], top_n: int, path: str, file_format: str
) -> ProfileResult:
    """Compute per-column stats from an in-memory dataframe (pure, no I/O)."""
    row_count, profiles = _profile_columns(df, columns=columns, top_n=top_n)
    return ProfileResult(path=path, file_format=file_format, row_count=row_count, columns=profiles)


def _profile_series(column: str, series: Any, *, row_count: int, top_n: int) -> ColumnProfile:
    """Per-column stats, degrading a messy column to nulls instead of 500-ing."""
    null_count = int(series.isna().sum())
    non_null = series.dropna()
    try:
        minimum = _to_native(non_null.min()) if len(non_null) else None
        maximum = _to_native(non_null.max()) if len(non_null) else None
    except Exception:
        minimum = maximum = None
    try:
        distinct: int | None = int(non_null.nunique())
    except Exception:
        distinct = None
    try:
        counts = non_null.value_counts().head(top_n)
        top = [
            {"value": sanitize_json(_to_native(value)), "count": int(count)}
            for value, count in counts.items()
        ]
    except Exception:
        top = []
    return ColumnProfile(
        column=column,
        null_count=null_count,
        null_fraction=null_fraction(null_count, row_count),
        distinct_count=distinct,
        min_value=sanitize_json(minimum),
        max_value=sanitize_json(maximum),
        top_values=top,
    )


def _read_dataframe(
    connection: Connection,
    *,
    path: str,
    file_format: str,
    columns: list[str],
    secret_store: SecretStore,
) -> Any:
    """Read `path` from the flat-file datasource into a sampled dataframe."""
    with _file_store(connection, secret_store) as store:
        reader_args = store.reader_args(connection, path)
        if file_format == "parquet":
            return _read_parquet_sample(**reader_args, columns=columns)

        if file_format == "json":
            frame = read_json_head(**reader_args, rows=_SAMPLE_ROWS)
            # Projected after the parse: a JSON line names its own fields, so there is no
            # header to project against the way the CSV reader does.
            return frame[[c for c in columns if c in frame.columns]]

        wanted = set(columns)
        return read_csv_projected_sample(
            **reader_args, rows=_SAMPLE_ROWS, usecols=lambda name: name in wanted
        )


def _read_parquet_sample(
    *,
    conn_type: str,
    config: dict[str, Any],
    path: str,
    secret: str | None,
    columns: list[str],
    session: StoreSession | None = None,
) -> Any:
    """Sample a Parquet file's projected columns without downloading it (#1001)."""
    import pandas as pd
    import pyarrow as pa
    import pyarrow.parquet as pq

    with RangeReader(
        conn_type=conn_type,
        config=config,
        path=path,
        secret=secret,
        chunk=STREAM_CHUNK,
        session=session,
    ) as reader:
        parquet_file = pq.ParquetFile(reader)
        available = set(parquet_file.schema.names)
        present = [c for c in columns if c in available]
        if not present:
            # No requested column exists in the file — `profile_dataframe` reports the missing
            # names as a clean 422 off `columns`, not off this frame.
            return pd.DataFrame()

        schema = parquet_file.schema_arrow
        batches = []
        rows = 0
        for batch in parquet_file.iter_batches(batch_size=_SAMPLE_ROWS, columns=present):
            batches.append(batch)
            rows += batch.num_rows
            if rows >= _SAMPLE_ROWS:
                break

        if batches:
            table = pa.Table.from_batches(batches)
        else:
            # A real, correctly-typed empty table (e.g. a header-only file) rather than an untyped
            # `pd.DataFrame(columns=present)`.
            table = pa.table({c: pa.array([], type=schema.field(c).type) for c in present})
        # Parquet is already Arrow on disk; dtype_backend="pyarrow" keeps the buffers zero-copy
        # instead of materialising a numpy copy.
        return table.to_pandas(types_mapper=pd.ArrowDtype).head(_SAMPLE_ROWS)


def profile_file(
    connection: Connection,
    *,
    path: str,
    file_format: str | None,
    columns: list[str],
    top_n: int,
    secret_store: SecretStore,
) -> ProfileResult:
    """Profile `columns` of a flat file on `connection` (ADLS Gen2 / S3)."""
    fmt = infer_file_format(path, file_format)
    try:
        df = _read_dataframe(
            connection, path=path, file_format=fmt, columns=columns, secret_store=secret_store
        )
    except Exception as exc:
        log.warning(
            "column_profile_failed", connection_type=connection.type, error_type=type(exc).__name__
        )
        raise ProfileFailedError(
            _file_failure("column profile could not read the file", exc), detail={"path": path}
        ) from exc

    return profile_dataframe(df, columns=columns, top_n=top_n, path=path, file_format=fmt)


# ───────────────────────── Iceberg profiling (native read) ─────────


def _iceberg_identifier(table: str, namespace: str | None) -> str:
    """Fold the optional `namespace` into the ``namespace.table`` identifier
    ``pyiceberg`` addresses a table by — mirroring `run_target.resolve_target`'s
    Iceberg branch, so the profiler and the run path resolve the same table.
    """
    folded = namespace if isinstance(namespace, str) and namespace.strip() else None
    return f"{folded}.{table}" if folded else table


@dataclass(frozen=True)
class _LoadedIcebergTable:
    config: IcebergConfig
    secret: str | None
    catalog_secret: str | None
    table: Any


def _load_iceberg(
    connection: Connection, identifier: str, secret_store: SecretStore
) -> _LoadedIcebergTable:
    """Resolve the credentials and load the table, once per `shared_connection` scope."""
    shared = _SHARED_CONNECTIONS.get()
    key = (_SharedConnections._key(connection), identifier)
    if shared is not None and key in shared.iceberg_tables:
        return shared.iceberg_tables[key]
    config = IcebergConfig.model_validate(connection.config)
    secret, catalog_secret = iceberg_credentials(config, connection.secret_ref, secret_store)
    loaded = _LoadedIcebergTable(
        config,
        secret,
        catalog_secret,
        load_iceberg_table(config, secret, identifier, catalog_secret),
    )
    if shared is not None:
        shared.iceberg_tables[key] = loaded
    return loaded


def _read_iceberg_dataframe(
    connection: Connection, *, identifier: str, columns: list[str], secret_store: SecretStore
) -> Any:
    """Resolve an Iceberg connection's config + optional secret (exactly as `build_iceberg_runner`
    does — the credential is optional), load the table ONCE, validate the requested `columns`
    against its schema *before any scan* (raising the same `ProfileColumnNotFoundError` the
    post-scan defence-in-depth check in `_profile_columns` raises — same message/detail shape —
    so an all-or-partially-invalid column list 422s without ever reading data), then materialise
    the already-loaded table as a projected, sampled DataFrame.
    """
    loaded = _load_iceberg(connection, identifier, secret_store)
    available = [field.name for field in loaded.table.schema().fields]
    missing = [c for c in columns if c not in available]
    if missing:
        raise ProfileColumnNotFoundError(
            "requested column(s) not in the target",
            detail={"missing": missing, "available": available[:50]},
        )
    return read_iceberg_dataframe(
        loaded.config,
        loaded.secret,
        identifier,
        columns=columns,
        limit=_SAMPLE_ROWS,
        table=loaded.table,
        catalog_secret=loaded.catalog_secret,
    )


def _list_iceberg_columns(
    connection: Connection, *, identifier: str, secret_store: SecretStore
) -> list[str]:
    """Resolve config + optional secret and list the target's schema field names
    (metadata only, no data scan) — the Iceberg column-listing I/O seam.
    """
    table = _load_iceberg(connection, identifier, secret_store).table
    return [field.name for field in table.schema().fields]


def profile_iceberg(
    connection: Connection,
    *,
    table: str,
    namespace: str | None,
    columns: list[str],
    top_n: int,
    secret_store: SecretStore,
) -> ProfileResult:
    """Profile `columns` of a natively-read Iceberg `table` on `connection` (#721)."""
    identifier = _iceberg_identifier(table, namespace)
    try:
        df = _read_iceberg_dataframe(
            connection, identifier=identifier, columns=columns, secret_store=secret_store
        )
    except ProfileColumnNotFoundError:
        raise  # the pre-scan column-validation 422 — not an adapter failure
    except Exception as exc:
        log.warning(
            "column_profile_failed", connection_type=connection.type, error_type=type(exc).__name__
        )
        raise ProfileFailedError(
            "column profile could not read the Iceberg table", detail={"table": identifier}
        ) from exc

    row_count, profiles = _profile_columns(df, columns=columns, top_n=top_n)
    return ProfileResult(table=identifier, row_count=row_count, columns=profiles)


def list_iceberg_columns(
    connection: Connection,
    *,
    table: str,
    namespace: str | None,
    secret_store: SecretStore,
) -> list[str]:
    """Column (field) names of an Iceberg `table` on `connection` — no data scan."""
    identifier = _iceberg_identifier(table, namespace)
    try:
        return _list_iceberg_columns(connection, identifier=identifier, secret_store=secret_store)
    except Exception as exc:
        log.warning(
            "column_list_failed", connection_type=connection.type, error_type=type(exc).__name__
        )
        raise ProfileFailedError(
            "columns could not be listed from the Iceberg table", detail={"table": identifier}
        ) from exc


def derive_column_policy(columns: list[ColumnProfile]) -> dict[str, Any]:
    """Auto-derive a failing-sample redaction policy (#415) from a column profile."""
    pii: list[str] = []
    identifiers: list[tuple[int, str]] = []  # (distinct_count, name) → pick the most unique
    for col in columns:
        values = [tv.get("value") for tv in col.top_values]
        cls = classify_column(col.column, values)
        if cls is ColumnClass.PII:
            pii.append(col.column)
        elif cls is ColumnClass.IDENTIFIER:
            identifiers.append((col.distinct_count or 0, col.column))
    policy: dict[str, Any] = {"pii_columns": pii}
    if identifiers:
        identifiers.sort(key=lambda item: (-item[0], item[1]))
        policy["identifier_column"] = identifiers[0][1]
    return policy


def profile_connection(
    connection: Connection,
    *,
    session: Session,
    columns: list[str],
    top_n: int,
    table: str | None = None,
    schema: str | None = None,
    catalog: str | None = None,
    namespace: str | None = None,
    path: str | None = None,
    file_format: str | None = None,
    secret_store: SecretStore,
    asset: Asset | None = None,
    full_profile: bool = False,
    record_credential: bool = True,
) -> ProfileResult:
    """Dispatch to the SQL, flat-file, or Iceberg profiler based on the type.

    ``record_credential=False`` skips the per-call credential-health bookkeeping, which COMMITS
    the session on success: a caller inside a worker run (the pii_drift executor) must not
    publish the run's pending rows mid-phase (#318) and has the run-level bookkeeping already.

    ``asset`` is the asset this probe reads — pass it ONLY when the target is the suite's own
    (never on an explicit table/path override, whose columns may collide by name) — and the
    profile then feeds the profiler classification source (ADR 0049): the email / encoded
    value detectors' verdicts are persisted against it, fail-soft, so a column that starts
    carrying PII-shaped values is masked everywhere from the next profile on. ``full_profile``
    says ``columns`` is the table's whole column list, which is what lets the profile stamp the
    asset as looked-at; a probe of some columns records what it saw and claims nothing more.
    """
    result = _profile_connection(
        connection,
        session=session,
        columns=columns,
        top_n=top_n,
        table=table,
        schema=schema,
        catalog=catalog,
        namespace=namespace,
        path=path,
        file_format=file_format,
        secret_store=secret_store,
        record_credential=record_credential,
    )
    if asset is not None:
        # Imported here: `column_detections` is a read-path module and must not pull this one in.
        from backend.app.services.column_detections import record_profile_detections_safely

        record_profile_detections_safely(session, asset, result.columns, full_profile=full_profile)
    return result


def _profile_connection(
    connection: Connection,
    *,
    session: Session,
    columns: list[str],
    top_n: int,
    table: str | None = None,
    schema: str | None = None,
    catalog: str | None = None,
    namespace: str | None = None,
    path: str | None = None,
    file_format: str | None = None,
    secret_store: SecretStore,
    record_credential: bool = True,
) -> ProfileResult:
    # Credential-health seam (#1697) — every profiler branch reads live data with this
    # connection's stored credential. `None` is the seam's own no-op shape.
    with credential_health.credential_use(session, connection if record_credential else None):
        profiler = resolve_profiler(connection, table=table, catalog=catalog, path=path)
        if isinstance(profiler, _IcebergProfiler):
            assert table is not None  # resolve_profiler enforced this for Iceberg
            return profile_iceberg(
                connection,
                table=table,
                namespace=namespace,
                columns=columns,
                top_n=top_n,
                secret_store=secret_store,
            )
        if isinstance(profiler, _SqlProfiler):
            assert table is not None  # resolve_profiler enforced this for SQL types
            return profile_table(
                connection,
                table=table,
                schema=schema,
                catalog=catalog,
                columns=columns,
                top_n=top_n,
                secret_store=secret_store,
            )
        assert path is not None  # resolve_profiler enforced this for flat-file types
        return profile_file(
            connection,
            path=path,
            file_format=file_format,
            columns=columns,
            top_n=top_n,
            secret_store=secret_store,
        )

    # ───────────────────────── column listing (introspection) ──────────
    #
    # A read-only "what columns does this target have?" lookup, so the check editor
    # can offer a column *dropdown* instead of free-text (#474). Reuses the same
    # connection plumbing, target dispatch, and identifier validation as the
    # profiler — it's the same target, just names instead of stats.


def list_table_columns(
    connection: Connection,
    *,
    table: str,
    schema: str | None,
    catalog: str | None = None,
    secret_store: SecretStore,
) -> list[str]:
    """Column names of a SQL `table` on `connection` (Snowflake / Unity Catalog / the
    generic SQL engines)."""
    effective_schema = resolve_effective_schema(connection, schema)
    # Validate every identifier up front (422) before any query is built/run.
    if catalog is not None:
        validate_identifier(catalog)
    validate_identifier(table)
    validate_identifier(effective_schema)

    try:
        with _datasource_connection(connection, secret_store) as conn:
            dialect = conn.dialect
            result = conn.execute(build_columns_query(effective_schema, table, catalog, dialect))
            return list(result.keys())
    except Exception as exc:
        log.warning(
            "column_list_failed", connection_type=connection.type, error_type=type(exc).__name__
        )
        raise ProfileFailedError(
            "columns could not be listed from the datasource", detail={"table": table}
        ) from exc


def list_file_columns(
    connection: Connection,
    *,
    path: str,
    file_format: str | None,
    secret_store: SecretStore,
) -> list[str]:
    """Column (header) names of a flat file on `connection` (ADLS Gen2 / S3 / GCS)."""
    fmt = infer_file_format(path, file_format)
    try:
        with _file_store(connection, secret_store) as store:
            reader_args = store.reader_args(connection, path)
            if fmt == "csv":
                return [str(c) for c in read_csv_head(**reader_args, rows=0).columns]
            if fmt == "json":
                return [str(name) for name in json_schema(**reader_args).names]
            import pyarrow.parquet as pq

            with RangeReader(**reader_args) as reader:
                return [str(name) for name in pq.ParquetFile(reader).schema.names]
    except Exception as exc:
        log.warning(
            "column_list_failed", connection_type=connection.type, error_type=type(exc).__name__
        )
        raise ProfileFailedError(
            _file_failure("columns could not be read from the file", exc), detail={"path": path}
        ) from exc


def _file_failure(generic: str, exc: Exception) -> str:
    """``generic``, or the reader's own DataQ-authored refusal when it gave one — "nested
    JSON columns", not "could not read the file", is what tells the author what to fix.
    """
    if isinstance(exc, JsonFileError | ObjectChangedError):
        return f"{generic}: {exc}"
    if is_missing_credential(exc):
        return missing_credential_message(exc)
    return generic


def list_columns(
    connection: Connection,
    *,
    session: Session,
    table: str | None = None,
    schema: str | None = None,
    catalog: str | None = None,
    namespace: str | None = None,
    path: str | None = None,
    file_format: str | None = None,
    secret_store: SecretStore,
    record_credential: bool = True,
) -> list[str]:
    """List a target's column names, dispatching on the connection type. ``record_credential``
    as on `profile_connection`."""
    # Credential-health seam (#1697) — introspection opens the datasource with this
    # connection's stored credential, on every type (SQL, flat-file, Iceberg).
    with credential_health.credential_use(session, connection if record_credential else None):
        profiler = resolve_profiler(connection, table=table, catalog=catalog, path=path)
        if isinstance(profiler, _IcebergProfiler):
            assert table is not None  # resolve_profiler enforced this for Iceberg
            return list_iceberg_columns(
                connection, table=table, namespace=namespace, secret_store=secret_store
            )
        if isinstance(profiler, _SqlProfiler):
            assert table is not None  # resolve_profiler enforced this for SQL types
            return list_table_columns(
                connection, table=table, schema=schema, catalog=catalog, secret_store=secret_store
            )
        assert path is not None  # resolve_profiler enforced this for flat-file types
        return list_file_columns(
            connection, path=path, file_format=file_format, secret_store=secret_store
        )


def suggest_policy_for_target(
    connection: Connection,
    *,
    session: Session,
    table: str | None = None,
    schema: str | None = None,
    catalog: str | None = None,
    namespace: str | None = None,
    path: str | None = None,
    file_format: str | None = None,
    top_n: int = 20,
    secret_store: SecretStore,
    asset: Asset | None = None,
) -> dict[str, Any]:
    """List → profile → classify a target's columns into a redaction-policy suggestion,
    under one warehouse login (#1645). ``asset``: see `profile_connection` — every column is
    profiled here, so this is a full profile for the classification source.
    """
    with shared_connection():
        columns = list_columns(
            connection,
            session=session,
            table=table,
            schema=schema,
            catalog=catalog,
            namespace=namespace,
            path=path,
            file_format=file_format,
            secret_store=secret_store,
        )
        result = profile_connection(
            connection,
            session=session,
            columns=columns,
            top_n=top_n,
            table=table,
            schema=schema,
            catalog=catalog,
            namespace=namespace,
            path=path,
            file_format=file_format,
            secret_store=secret_store,
            asset=asset,
            full_profile=True,
        )
    return derive_column_policy(result.columns)
