"""Apache Iceberg connection adapter + native read runner (ADR 0030, #716)."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import Any, ClassVar, Literal

from pydantic import BaseModel, ConfigDict, model_validator

from backend.app.core.config import get_settings
from backend.app.core.credential_expiry import azure_sas_expiry
from backend.app.core.logging import get_logger
from backend.app.core.secrets import ExtraCredentialNotFoundError, SecretNotFoundError, SecretStore
from backend.app.core.uri_credentials import inject_uri_password, uri_password
from backend.app.datasources.base import (
    SAMPLE_HEAD,
    CheckOutcome,
    CheckSpec,
    MonitorSpec,
    SampleSpec,
    SuiteOutcome,
)
from backend.app.datasources.gx_runner import ephemeral_gx_context, run_expectations
from backend.app.datasources.monitors import (
    AGGREGATE,
    FRESHNESS,
    VOLUME,
    MonitorConfigError,
    aggregate_of_series,
    aggregate_params,
    run_monitor_specs,
    validate_monitor_config,
)
from backend.app.datasources.sampling import (
    enforce_frame_cap,
    enforce_row_cap,
    enforce_sample_cap,
    merge_by_position,
    reservoir_sample,
    sampling_record,
    split_row_count_checks,
    stamp_sampling,
    take_head,
)

log = get_logger(__name__)

# Catalog backends pyiceberg's ``load_catalog`` understands.
IcebergCatalogType = Literal["rest", "sql", "glue", "hive"]

# Catalog types whose connection needs a URI (REST endpoint, SQL/metastore URI).
_URI_REQUIRED: frozenset[str] = frozenset({"rest", "sql", "hive"})

# The pyiceberg ADLS FileIO property family whose value is a SAS — and therefore the only
# ``secret_property`` whose credential states its own expiry (#838).
_SAS_PROPERTY_PREFIX = "adls.sas-token"

# `properties` KEYS pyiceberg documents as holding a credential directly (not a reference to one) —
# a literal value here is exactly the #754/#826 leak.
_CREDENTIAL_PROPERTY_KEYS: frozenset[str] = frozenset({"s3.secret-access-key", "adls.account-key"})
# Generic name-based hints — anything that reads as a password/token by NAME, not just the two known
# keys above (a future catalog/storage backend's property family is unknowable in advance).
_CREDENTIAL_NAME_HINTS: tuple[str, ...] = ("password", "token")
_CREDENTIAL_NAME_EXEMPTIONS: frozenset[str] = frozenset({"s3.access-key-id"})


def _looks_like_a_credential_property(key: str) -> bool:
    """True when `key` names something pyiceberg treats as (or that reads like)
    a literal credential, rather than a non-secret identifier or option.
    """
    lowered = key.lower()
    if lowered in _CREDENTIAL_NAME_EXEMPTIONS:
        return False
    if lowered in _CREDENTIAL_PROPERTY_KEYS or lowered.startswith(_SAS_PROPERTY_PREFIX):
        return True
    return any(hint in lowered for hint in _CREDENTIAL_NAME_HINTS)


class IcebergConfig(BaseModel):
    """Non-secret Iceberg catalog + storage config (the credential is the secret)."""

    model_config = ConfigDict(extra="forbid")

    catalog_name: str = "default"
    catalog_type: IcebergCatalogType
    catalog_uri: str | None = None
    warehouse: str | None = None
    properties: dict[str, str] = {}
    secret_property: str | None = None
    # A SecretStore *key name*, not a credential — safe to keep in non-secret config
    # (same idiom as the `*_WEBHOOK_SECRET_NAME` settings).
    catalog_secret_name: str | None = None

    def requires_secret(self) -> bool:
        """The stored secret is sent only as ``secret_property``. A catalog password is a
        separate secret, named by ``catalog_secret_name``."""
        return bool(self.secret_property)

    @model_validator(mode="after")
    def _uri_present(self) -> IcebergConfig:
        if self.catalog_type in _URI_REQUIRED and not self.catalog_uri:
            raise ValueError(f"catalog_uri is required for a {self.catalog_type!r} catalog")
        return self

    @model_validator(mode="after")
    def _uri_carries_no_password(self) -> IcebergConfig:
        """Reject a password smuggled into `catalog_uri` (#754 AC2)."""
        if self.catalog_uri and uri_password(self.catalog_uri):
            raise ValueError(
                "catalog_uri must not embed a password (config is stored and returned "
                "in plaintext, and becomes the asset's lineage identity). Put the "
                "catalog credential in the secret store and name it via "
                "'catalog_secret_name'; keep the username in the URI."
            )
        return self

    @model_validator(mode="after")
    def _properties_carry_no_credential(self) -> IcebergConfig:
        """Reject a credential smuggled into `properties` (#754/#826, extended to
        the properties dict by #1181's editor exposure).
        """
        for key, value in self.properties.items():
            if _looks_like_a_credential_property(key):
                raise ValueError(
                    f"properties[{key!r}] looks like a credential-bearing property and "
                    "must not carry a literal value (config is stored and returned in "
                    "plaintext). Use 'secret_property' for the storage credential or "
                    "'catalog_secret_name' for the catalog password instead."
                )
            if uri_password(value):
                raise ValueError(
                    f"properties[{key!r}] must not embed a password in a URI-shaped "
                    "value (config is stored and returned in plaintext). Put the "
                    "credential in the secret store instead."
                )
        return self

    def catalog_properties(
        self, secret: str | None, catalog_secret: str | None = None
    ) -> dict[str, str]:
        """The keyword properties handed to ``pyiceberg.catalog.load_catalog``."""
        props: dict[str, str] = dict(self.properties)
        props["type"] = self.catalog_type
        if self.catalog_uri:
            # The catalog credential is re-attached HERE and nowhere else — the last possible
            # moment, in memory, for this one load.
            props["uri"] = (
                inject_uri_password(self.catalog_uri, catalog_secret)
                if catalog_secret
                else self.catalog_uri
            )
        if self.warehouse:
            props["warehouse"] = self.warehouse
        if self.secret_property and secret is not None:
            props[self.secret_property] = secret
        return props


#: Catalog handles for the current `iceberg_catalog_scope`, or ``None`` outside one (#2032).
_CATALOG_CACHE: ContextVar[dict[str, Any] | None] = ContextVar("iceberg_catalogs", default=None)


@contextmanager
def iceberg_catalog_scope() -> Iterator[None]:
    """Reuse one catalog handle per connection for the enclosed work, then release them.

    Keyed on the RESOLVED properties, so a rotated credential builds a new handle rather than
    being served the old one.
    """
    cache: dict[str, Any] = {}
    token = _CATALOG_CACHE.set(cache)
    try:
        yield
    finally:
        _CATALOG_CACHE.reset(token)
        for catalog in cache.values():
            engine = getattr(catalog, "engine", None)
            if engine is None:
                continue
            try:
                engine.dispose()
            except Exception as exc:
                log.warning("iceberg_catalog_dispose_failed", error_type=type(exc).__name__)


def _catalog_key(name: str, props: dict[str, str]) -> str:
    raw = json.dumps([name, sorted(props.items())], separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def load_iceberg_catalog(
    config: IcebergConfig, secret: str | None, catalog_secret: str | None = None
) -> Any:
    """The connection's pyiceberg catalog (the live seam)."""
    from pyiceberg.catalog import load_catalog

    props = config.catalog_properties(secret, catalog_secret)
    cache = _CATALOG_CACHE.get()
    if cache is None:
        return load_catalog(config.catalog_name, **props)
    key = _catalog_key(config.catalog_name, props)
    if key not in cache:
        cache[key] = load_catalog(config.catalog_name, **props)
    return cache[key]


def load_iceberg_table(
    config: IcebergConfig,
    secret: str | None,
    identifier: str,
    catalog_secret: str | None = None,
) -> Any:
    """Load an Iceberg table by its ``namespace.table`` identifier (the live seam)."""
    return load_iceberg_catalog(config, secret, catalog_secret).load_table(identifier)


#: The shared remedies name `RUN_MAX_SCAN_ROWS`/`RUN_MAX_FRAME_BYTES` alone; Iceberg's row cap
#: is its own setting.
ICEBERG_ROW_CAP_REMEDY = (
    "set a sampling strategy on the suite's run target, narrow the target to a smaller table, "
    "or raise RUN_MAX_SCAN_ROWS_ICEBERG deliberately"
)
ICEBERG_FRAME_CAP_REMEDY = (
    "set a sampling strategy on the suite's run target, narrow the target to a smaller table, "
    "or raise RUN_MAX_FRAME_BYTES deliberately"
)
#: A monitor's fallback scan reads the whole column whatever the suite's sampling says.
ICEBERG_MONITOR_ROW_CAP_REMEDY = (
    "narrow the target to a smaller table (a monitor's scan is never sampled), or raise "
    "RUN_MAX_SCAN_ROWS_ICEBERG deliberately"
)
ICEBERG_SAMPLE_FRAME_REMEDY = (
    "lower the sample size, narrow the target, or raise RUN_MAX_FRAME_BYTES deliberately"
)


def scan_row_count(table: Any) -> int:
    """LIVE rows in the table's current snapshot — exact, and not always cheap.

    ``DataScan.count()`` sums per-file record counts from metadata only while a
    task's filter is fully satisfied and it carries no delete files; a
    merge-on-read task is instead materialised in full to be counted. Callers
    that are guarding a materialisation want `planned_row_count`, which cannot
    read data.

    ``int()`` because the value crosses a driver boundary.
    """
    return int(table.scan().count())


#: Peak worker bytes per cell of a full snapshot read, GX run included (#2146): 2 GiB / 1 CPU rig,
#: 49 runs over 21 table shapes (docs/site/architecture/perf-baseline.md), 1.07-2.14x the peak.
_BOOL_CELL_BYTES = 8
_NARROW_CELL_BYTES = 14  # integer / float / temporal of 32 bits or fewer
_WIDE_CELL_BYTES = 26  # the same types at 64 bits
_DECIMAL_CELL_BYTES = 34
#: Strings, binary and nested cells scale with their Arrow size, which no metadata carries:
#: a dictionary-encoded column is a few bytes per cell on disk, so it is sampled.
_VARIABLE_CELL_BYTES = 8
_VARIABLE_BYTES_FACTOR = 3.0
_WIDTH_SAMPLE_ROWS = 1000
#: Extra files the manifests' column bounds may add to the sample (#2820).
_MAX_BOUND_PICKS = 3
#: How much more compressed per value a file must be than the picks already at its bound length.
_COMPRESSION_SKEW = 2.0
_WIDTH_SAMPLE_BUFFER_BYTES = 1 << 20
#: The Arrow size a variable-width cell is priced at when the sample cannot see its column:
#: a 100-character string with its 8-byte offset, rounded up.
_UNSAMPLED_CELL_ARROW_BYTES = 128
#: What a full read costs beyond its cells, whatever the table: the intercept of the fit.
ICEBERG_RUN_OVERHEAD_BYTES = 140 * 1024 * 1024


def _fixed_cell_bytes(arrow_type: Any) -> int | None:
    import pyarrow as pa

    if pa.types.is_boolean(arrow_type):
        return _BOOL_CELL_BYTES
    if pa.types.is_decimal(arrow_type):
        return _DECIMAL_CELL_BYTES
    if (
        pa.types.is_integer(arrow_type)
        or pa.types.is_floating(arrow_type)
        or pa.types.is_temporal(arrow_type)
    ):
        return _NARROW_CELL_BYTES if arrow_type.bit_width <= 32 else _WIDE_CELL_BYTES
    return None


def _on_disk_row_bytes(task: Any) -> float:
    return int(task.file.file_size_in_bytes) / max(int(task.file.record_count), 1)


def _bound_length(task: Any, field_id: int) -> int:
    """Bytes in the file's lower/upper bound for the column: its text length up to the
    metrics truncation (16 by default), and 0 when the file records no bound."""
    file = task.file
    return max(
        len((getattr(file, "lower_bounds", None) or {}).get(field_id) or b""),
        len((getattr(file, "upper_bounds", None) or {}).get(field_id) or b""),
    )


def _on_disk_value_bytes(task: Any, field_id: int) -> float:
    """On-disk bytes per value of the column, or infinity when the manifest omits either count."""
    file = task.file
    size = (getattr(file, "column_sizes", None) or {}).get(field_id)
    count = (getattr(file, "value_counts", None) or {}).get(field_id)
    if size is None or not count:
        return math.inf
    return int(size) / int(count)


def _bound_picks(tasks: list[Any], picks: list[Any], field_ids: list[int]) -> list[Any]:
    """Files the size- and head-based picks cannot stand for, chosen from manifest metrics (#2820).

    Per variable-width column, the files with its longest bound hold its longest text as far as
    the manifests can tell, and among them the one with the fewest on-disk bytes per value is
    the most compressed: dictionary-encoded long text, small on disk and full width in memory.
    That file is added unless a pick already reaches the longest bound at a comparable
    compression. At most `_MAX_BOUND_PICKS` files, whatever the column count.
    """
    extra: list[Any] = []
    for field_id in field_ids:
        if len(extra) >= _MAX_BOUND_PICKS:
            break
        longest = max(_bound_length(t, field_id) for t in tasks)
        if longest == 0:
            continue
        best = min(
            (t for t in tasks if _bound_length(t, field_id) == longest),
            key=lambda t: _on_disk_value_bytes(t, field_id),
        )
        covering = [p for p in picks + extra if _bound_length(p, field_id) == longest]
        if covering and min(
            _on_disk_value_bytes(p, field_id) for p in covering
        ) <= _COMPRESSION_SKEW * _on_disk_value_bytes(best, field_id):
            continue
        extra.append(best)
    return extra


def _sample_files(tasks: list[Any], field_ids: list[int]) -> list[Any]:
    """The data files the width sample reads: the first planned (the head, as before #2221), the
    largest, the one with the most on-disk bytes per row (long incompressible text), and up to
    `_MAX_BOUND_PICKS` more that the manifests' column bounds point at (`_bound_picks`).
    """
    if not tasks:
        return []
    picks = list(
        {
            t.file.file_path: t
            for t in (
                tasks[0],
                max(tasks, key=lambda t: int(t.file.file_size_in_bytes)),
                max(tasks, key=_on_disk_row_bytes),
            )
        }.values()
    )
    picks += _bound_picks(tasks, picks, field_ids)
    return list({t.file.file_path: t for t in picks}.values())


def _sampled_cell_sizes(table: Any, variable: list[tuple[int, Any]]) -> dict[int, float]:
    """Mean Arrow bytes per cell of each variable-width field, keyed by field id: the largest
    per-file mean over the first rows of each file `_sample_files` picks (#2221). A field is
    missing when no picked file holds the column.

    A picked file that cannot be sampled — not Parquet, or its read failed — prices every
    field at the conservative fallback, since it may hold the widest cells.

    Read straight from the Parquet file, one column at a time: a pyiceberg scan honours a row
    limit only after reading whole files, which cost 0.9 GiB to sample 1,000 rows of a
    long-text table on the rig. Matched by field id, so a renamed column still resolves (by
    name only for a file written without ids).
    """
    fallback = {field_id: float(_UNSAMPLED_CELL_ARROW_BYTES) for field_id, _ in variable}
    sizes: dict[int, float] = {}
    field_ids = [field_id for field_id, _ in variable]
    for task in _sample_files(list(table.scan().plan_files()), field_ids):
        fmt = task.file.file_format
        if str(getattr(fmt, "value", fmt)).lower() != "parquet":
            file_sizes = fallback
        else:
            try:
                file_sizes = _read_cell_sizes(table, task.file.file_path, variable)
            except Exception:
                # The data file is unreadable while the metadata was not (a 403 on data files,
                # a timeout): price at the fallback rather than leave the run unmetered.
                log.warning(
                    "iceberg_width_sample_failed",
                    table=".".join(str(part) for part in table.name()),
                    exc_info=True,
                )
                file_sizes = fallback
        for field_id, size in file_sizes.items():
            sizes[field_id] = max(size, sizes.get(field_id, 0.0))
    return sizes


def _read_cell_sizes(
    table: Any, file_path: str, variable: list[tuple[int, Any]]
) -> dict[int, float]:
    import pyarrow.parquet as pq

    sizes: dict[int, float] = {}
    with table.io.new_input(file_path).open() as stream:
        parquet = pq.ParquetFile(stream, buffer_size=_WIDTH_SAMPLE_BUFFER_BYTES, pre_buffer=False)
        names = {
            int(f.metadata[b"PARQUET:field_id"]): f.name
            for f in parquet.schema_arrow
            if f.metadata and b"PARQUET:field_id" in f.metadata
        }
        if not names:
            present = set(parquet.schema_arrow.names)
            names = {fid: f.name for fid, f in variable if f.name in present}
        for field_id, arrow_field in variable:
            name = names.get(field_id)
            if name is None:
                continue
            batch = next(
                parquet.iter_batches(
                    batch_size=_WIDTH_SAMPLE_ROWS, columns=[name], use_threads=False
                ),
                None,
            )
            if batch is None or batch.num_rows == 0:
                continue
            # The costs were fitted on the schema's own Arrow types (large offsets).
            column = batch.column(0).cast(arrow_field.type)
            sizes[field_id] = column.nbytes / batch.num_rows
    return sizes


def snapshot_row_bytes(table: Any) -> int:
    """Estimated peak worker bytes per row of a full snapshot read, priced by Arrow type.

    Fixed-width columns are priced from the schema alone. Variable-width ones (strings, binary,
    nested) are priced from the Arrow size of the first rows of a few data files
    (`_sample_files`), the widest file's mean winning, since neither the manifests nor the
    Parquet footers record a decoded size. A column no sampled file holds (or a file that
    cannot be sampled) is priced at a conservative size, not as empty: the other files may
    hold plenty of it.
    """
    schema = table.schema()
    total = 0
    variable: list[tuple[int, Any]] = []
    for field, arrow_field in zip(schema.fields, schema.as_arrow(), strict=True):
        fixed = _fixed_cell_bytes(arrow_field.type)
        if fixed is None:
            variable.append((field.field_id, arrow_field))
        else:
            total += fixed
    if not variable:
        return total
    sizes = _sampled_cell_sizes(table, variable)
    for field_id, _ in variable:
        mean = sizes.get(field_id, _UNSAMPLED_CELL_ARROW_BYTES)
        total += _VARIABLE_CELL_BYTES + int(_VARIABLE_BYTES_FACTOR * mean)
    return total


def planned_row_count(table: Any) -> int:
    """Rows the scan will READ from data files — manifest metadata, never a data read.

    An upper bound on the live count, and the right number for a memory guard:
    row-level deletes are applied *after* the files are read, so a deleted row
    still costs its memory. A snapshot-less table plans no files and answers 0.
    """
    return sum(int(task.file.record_count) for task in table.scan().plan_files())


def enforce_iceberg_row_cap(table: Any, *, target: str) -> None:
    """Probe the snapshot from metadata and refuse an over-cap materialisation (#1328).

    Skipped entirely when the cap is disabled — an operator who turns it off does
    not keep paying for a probe nobody reads.
    """
    cap = get_settings().iceberg_scan_row_cap
    if cap <= 0:
        return
    enforce_row_cap(
        planned_row_count(table),
        cap=cap,
        target=f"the current snapshot of table {target!r}",
        remedy=ICEBERG_MONITOR_ROW_CAP_REMEDY,
    )


def snapshot_frame_bytes(table: Any, rows: int) -> int:
    """Estimated peak worker bytes of reading ``rows`` rows of ``table``: what admission
    reserves and what the frame cap is checked against."""
    return ICEBERG_RUN_OVERHEAD_BYTES + rows * snapshot_row_bytes(table)


def enforce_iceberg_read_caps(table: Any, *, target: str) -> None:
    """Refuse a full snapshot read over the row cap or, by width, over the frame cap (#2949).

    The row cap was set from narrow tables, so a wide-text table under it can still exhaust
    the worker; the frame cap prices the read the way admission does. Both off = no probe.
    """
    settings = get_settings()
    row_cap = settings.iceberg_scan_row_cap
    frame_cap = settings.run_max_frame_bytes
    if row_cap <= 0 and frame_cap <= 0:
        return
    rows = planned_row_count(table)
    described = f"the current snapshot of table {target!r}"
    enforce_row_cap(rows, cap=row_cap, target=described, remedy=ICEBERG_ROW_CAP_REMEDY)
    if frame_cap <= 0 or rows == 0:
        return
    enforce_frame_cap(
        rows,
        row_bytes=snapshot_row_bytes(table),
        cap=frame_cap,
        target=described,
        overhead=ICEBERG_RUN_OVERHEAD_BYTES,
        remedy=ICEBERG_FRAME_CAP_REMEDY,
    )


def sample_peak_rows(tasks: list[Any], sample: SampleSpec) -> int:
    """Rows a sampled read holds at its peak: the sample plus the largest data file, which
    `_file_by_file_batches` decodes whole while streaming through it (#2817)."""
    return sample.rows + max((int(task.file.record_count) for task in tasks), default=0)


def sampled_frame_bytes(table: Any, sample: SampleSpec) -> int:
    """Estimated peak worker bytes of sampling ``table``: what admission reserves for a sampled
    suite and what the frame cap is checked against."""
    tasks = list(table.scan().plan_files())
    if not tasks:
        return 0
    return snapshot_frame_bytes(table, sample_peak_rows(tasks, sample))


def enforce_iceberg_sample_caps(table: Any, sample: SampleSpec, *, target: str) -> None:
    """Refuse a sample over the sample cap, or one whose read would exceed the frame cap.

    The row cap does not apply: a sample is bounded by its size and the largest data file.
    """
    settings = get_settings()
    enforce_sample_cap(sample, cap=settings.run_max_scan_rows)
    frame_cap = settings.run_max_frame_bytes
    if frame_cap <= 0:
        return
    tasks = list(table.scan().plan_files())
    if not tasks:
        return
    largest = max(int(task.file.record_count) for task in tasks)
    enforce_frame_cap(
        sample_peak_rows(tasks, sample),
        row_bytes=snapshot_row_bytes(table),
        cap=frame_cap,
        target=(
            f"a {sample.rows:,}-row sample of table {target!r}, read one data file at a time "
            f"(the largest holds {largest:,} rows),"
        ),
        overhead=ICEBERG_RUN_OVERHEAD_BYTES,
        remedy=ICEBERG_SAMPLE_FRAME_REMEDY,
    )


def _file_by_file_batches(table: Any, scan: Any, tasks: list[Any]) -> Generator[Any]:
    """The scan's record batches, one data file at a time and in plan order, every batch in the
    first batch's schema (#2817).

    Not `DataScan.to_arrow_batch_reader()`: it hands every file to pyiceberg's executor at once,
    so a consumer slower than the reads ends up holding the whole snapshot (measured at the full
    read's peak). One task per `ArrowScan.to_record_batches` call holds one file. Files can decode
    to different string widths (`ArrowScan.to_table` concatenates them permissively), and the
    sampling helpers concatenate strictly, so later batches are cast to the first's schema.
    """
    from pyiceberg.io.pyarrow import ArrowScan

    arrow_scan = ArrowScan(
        table.metadata, table.io, scan.projection(), scan.row_filter, scan.case_sensitive
    )
    schema = None
    for task in tasks:
        for batch in arrow_scan.to_record_batches([task]):
            if schema is None:
                schema = batch.schema
            elif not batch.schema.equals(schema):
                batch = batch.cast(schema)
            yield batch
        batch = None


def read_iceberg_sample(table: Any, sample: SampleSpec) -> tuple[Any, dict[str, Any]]:
    """A ``head`` or seeded-``random`` sample of the current snapshot as Arrow-backed pandas, plus
    the record of what was sampled (#2817).

    ``head`` stops after the first ``rows + 1`` rows in plan order (the extra row tells a
    truncated read from a complete one, which then knows the table's size). ``random`` draws a
    reservoir over every live row in one pass, so ``total_rows`` is the population that pass
    walked, row-level deletes applied.
    """
    import pyarrow as pa
    from pyiceberg.io.pyarrow import schema_to_pyarrow

    scan = table.scan()
    tasks = list(scan.plan_files())
    batches = _file_by_file_batches(table, scan, tasks)
    total: int | None = None
    try:
        if sample.strategy == SAMPLE_HEAD:
            taken = take_head(batches, limit=sample.rows + 1)
        else:
            taken, total = reservoir_sample(batches, rows=sample.rows, seed=sample.seed)
    finally:
        batches.close()
    read_rows = sum(batch.num_rows for batch in taken)
    if sample.strategy == SAMPLE_HEAD:
        sampled = read_rows > sample.rows
        if sampled:
            taken = take_head(taken, limit=sample.rows)
        else:
            total = read_rows
    else:
        sampled = read_rows < (total or 0)
    if taken:
        arrow = pa.Table.from_batches(taken)
    else:
        arrow = schema_to_pyarrow(scan.projection(), include_field_ids=False).empty_table()
    frame = _to_arrow_backed_pandas(arrow)
    return frame, sampling_record(sample, rows=len(frame), total_rows=total, sampled=sampled)


def _to_arrow_backed_pandas(arrow: Any) -> Any:
    """Materialise an Arrow table as Arrow-backed pandas (``pd.ArrowDtype``)."""
    import pandas as pd

    return arrow.to_pandas(types_mapper=pd.ArrowDtype)


def read_iceberg_dataframe(
    config: IcebergConfig,
    secret: str | None,
    identifier: str,
    *,
    columns: list[str] | None = None,
    limit: int | None = None,
    table: Any = None,
    catalog_secret: str | None = None,
) -> Any:
    """Materialise an Iceberg table as an Arrow-backed pandas DataFrame (#721)."""
    if table is None:
        table = load_iceberg_table(config, secret, identifier, catalog_secret)
    if columns:
        available = {field.name for field in table.schema().fields}
        selected = tuple(c for c in columns if c in available) or ("*",)
    else:
        selected = ("*",)
    arrow = table.scan(selected_fields=selected, limit=limit).to_arrow()
    return _to_arrow_backed_pandas(arrow)


def list_iceberg_columns(
    config: IcebergConfig,
    secret: str | None,
    identifier: str,
    catalog_secret: str | None = None,
) -> list[str]:
    """Column (field) names of an Iceberg table from its schema — **no data scan**."""
    table = load_iceberg_table(config, secret, identifier, catalog_secret)
    return [field.name for field in table.schema().fields]


#: How many namespaces Test Connection searches for a table to load (#1274).
_TEST_NAMESPACE_SCAN = 20


class IcebergConnectionAdapter:
    """`ConnectionAdapter` for Iceberg — config validation + a metadata probe."""

    # #1401 — the only type with two credential slots, and they have genuinely different
    # destinations, which is why this attribute is per-slot rather than one flat set: catalog →
    # `catalog_uri`, the URI `inject_uri_password` injects the catalog DB password into. secret →
    # `catalog_uri` **as well** (see below), `warehouse` (the storage root the credential
    # authenticates against), `secret_property` (which property it fills, so repointing it hands
    # the credential to a different subsystem), and `properties` — freeform, non-secret, and behind
    # a UI key-value editor since #1181, where `s3.endpoint` or `adls.account-name` redirect
    # storage just as effectively.
    destination_fields: ClassVar[dict[str, tuple[str, ...]]] = {
        "catalog": ("catalog_uri",),
        "secret": ("catalog_uri", "warehouse", "properties", "secret_property"),
    }

    # A credential-less catalog (local warehouse, vended-credentials REST) is a legitimate config
    # (ADR 0030 §3, the class docstring above).
    secret_optional = True

    def validate_config(self, raw: dict[str, Any]) -> IcebergConfig:
        return IcebergConfig.model_validate(raw)

    def credential_expiry(self, raw: dict[str, Any], secret: str, **_: Any) -> datetime | None:
        """When the storage credential stops working (#838), or ``None``."""
        if not (self.validate_config(raw).secret_property or "").startswith(_SAS_PROPERTY_PREFIX):
            return None
        return azure_sas_expiry(secret)

    def test(
        self,
        raw: dict[str, Any],
        secret: str | None,
        *,
        catalog_secret: str | None = None,
        **_: Any,
    ) -> None:
        """Load the catalog, list namespaces, and load the first table found; raise on failure.

        Listing touches only the catalog, so a wrong or unauthorised STORAGE credential tested
        green and failed every read (#1274). Loading one table reads its metadata file from the
        warehouse with that credential. A catalog with no table can only be checked this far.
        """
        from pyiceberg.catalog import load_catalog

        config = self.validate_config(raw)
        catalog: Any = load_catalog(
            config.catalog_name, **config.catalog_properties(secret, catalog_secret)
        )
        for namespace in catalog.list_namespaces()[:_TEST_NAMESPACE_SCAN]:
            tables = catalog.list_tables(namespace)
            if tables:
                catalog.load_table(tables[0])
                return


class IcebergCheckRunner:
    """GX `CheckRunner` + `MonitorRunner` for a natively-read Iceberg table."""

    # Runner-advertised monitor capability (#429): EXPLICITLY what this runner implements — never
    # frozenset(MONITOR_KINDS).
    supported_monitor_kinds: ClassVar[frozenset[str]] = frozenset({FRESHNESS, VOLUME, AGGREGATE})

    def __init__(
        self,
        *,
        config: IcebergConfig,
        secret: str | None,
        catalog_secret: str | None = None,
        sampling: SampleSpec | None = None,
    ) -> None:
        self._config = config
        self._secret = secret
        self._catalog_secret = catalog_secret
        self._sampling = sampling

    def _load_table(self, identifier: str) -> Any:
        """Load the Iceberg table by ``namespace.table`` identifier (live seam)."""
        return load_iceberg_table(self._config, self._secret, identifier, self._catalog_secret)

    def _load_frame(self, identifier: str) -> tuple[Any, dict[str, Any] | None]:
        """The frame the checks run against, over-cap refused, plus its sampling record."""
        table = self._load_table(identifier)
        if self._sampling is not None:
            enforce_iceberg_sample_caps(table, self._sampling, target=identifier)
            return read_iceberg_sample(table, self._sampling)
        enforce_iceberg_read_caps(table, target=identifier)
        return _to_arrow_backed_pandas(table.scan().to_arrow()), None

    def run_checks(
        self,
        *,
        table: str,
        schema: str | None,
        checks: list[CheckSpec],
        index_columns: list[str] | None = None,
    ) -> SuiteOutcome:
        # A row-count expectation on a sample would report the sample as the table's size.
        refused: dict[int, CheckOutcome] = {}
        runnable = list(range(len(checks)))
        if self._sampling is not None:
            runnable, refused = split_row_count_checks(checks)
        df, sampling = self._load_frame(table)
        with ephemeral_gx_context() as context:
            asset = context.data_sources.add_pandas(name="iceberg").add_dataframe_asset(
                name="table"
            )
            batch_definition = asset.add_batch_definition_whole_dataframe(name="whole_dataframe")
            outcome = run_expectations(
                context,
                batch_definition=batch_definition,
                checks=[checks[i] for i in runnable],
                name="suite-iceberg",
                batch_parameters={"dataframe": df},
                index_columns=index_columns,
            )
        # Refusals stay unstamped: the record describes a read, and a refused check made none.
        stamped = stamp_sampling(outcome, sampling)
        if not refused:
            return stamped
        merged = merge_by_position(
            len(checks), (runnable, stamped.checks), (list(refused), list(refused.values()))
        )
        return SuiteOutcome(success=False, checks=merged)

    def run_monitors(
        self, *, table: str, schema: str | None, monitors: list[MonitorSpec]
    ) -> list[CheckOutcome]:
        """Evaluate freshness/volume monitors natively (no SQL engine)."""
        loaded = self._load_table(table)  # load failure propagates — before the loop
        sources: dict[int, dict[str, Any]] = {}
        index = iter(range(len(monitors)))

        def scalar_for(spec: MonitorSpec) -> Any:
            i = next(index)
            scalar, detail = self._monitor_scalar(loaded, spec, target=table)
            sources[i] = detail
            return scalar

        outcomes = run_monitor_specs(scalar_for, monitors=monitors, now=datetime.now(UTC))
        # Stamp WHICH path answered (#859 / the #828 lesson: a degraded answer must say so) —
        # metadata (`snapshot-summary` / `file-bounds`) or the scan fallback with its reason.
        return [
            (
                replace(oc, observed_value={**oc.observed_value, **detail})
                if not oc.errored and oc.observed_value is not None and (detail := sources.get(i))
                else oc
            )
            for i, oc in enumerate(outcomes)
        ]

    def _monitor_scalar(
        self, table: Any, spec: MonitorSpec, *, target: str
    ) -> tuple[Any, dict[str, Any]]:
        """The scalar a monitor bands plus a source detail dict (#859)."""
        validate_monitor_config(spec.kind, spec.config)  # structural gate (bad column/range)
        if spec.kind == VOLUME:
            try:
                total, delta = _volume_from_snapshot_summary(table)
            except Exception as exc:  # the FAST path must never fail the check
                total, delta = None, {
                    "fallback_reason": f"metadata unavailable ({type(exc).__name__})"
                }
            if total is not None:
                return total, {"source": "snapshot-summary", **delta}
            # `scan_row_count` is exact — which is what a volume monitor needs — and on a
            # merge-on-read table pyiceberg counts by materialising, so it is capped like a read.
            enforce_iceberg_row_cap(table, target=target)
            return scan_row_count(table), {"source": "scan-fallback", **delta}
        if spec.kind == FRESHNESS:
            column = spec.config["column"]
            try:
                bound, reason = _freshness_from_file_bounds(table, column)
            except MonitorConfigError:
                raise  # unknown column = the check's own config error, not a degrade
            except Exception as exc:
                bound, reason = None, f"metadata unavailable ({type(exc).__name__})"
            if reason is None:
                return bound, {"source": "file-bounds"}
            import pyarrow.compute as pc

            # One column of every row is still every row — the same guard as run_checks'.
            enforce_iceberg_row_cap(table, target=target)
            arrow = table.scan(selected_fields=(column,)).to_arrow()
            if arrow.num_rows == 0:
                # empty table → monitor_outcome maps to an operational error
                return None, {"source": "scan-fallback", "fallback_reason": reason}
            return pc.max(arrow.column(column)).as_py(), {
                "source": "scan-fallback",
                "fallback_reason": reason,
            }
        if spec.kind == AGGREGATE:
            params = aggregate_params(spec.config)
            try:
                table.schema().find_field(params.column)
            except Exception as exc:
                raise MonitorConfigError(f"unknown aggregate column {params.column!r}") from exc
            enforce_iceberg_row_cap(table, target=target)
            arrow = table.scan(selected_fields=(params.column,)).to_arrow()
            series = _to_arrow_backed_pandas(arrow)[params.column]
            value = aggregate_of_series(series, params.aggregate, source=params.source)
            return value, {"source": "scan"}
        raise MonitorConfigError(f"unknown monitor kind: {spec.kind!r}")


def _summary_get(summary: Any, key: str) -> Any:
    """A snapshot summary field, tolerating pyiceberg's Summary object OR a plain
    mapping OR None — summary fields are engine-written and optional, so absence
    is an expected answer, never an exception.
    """
    if summary is None:
        return None
    get = getattr(summary, "get", None)
    if callable(get):
        return get(key)
    try:
        return summary[key]
    except (KeyError, TypeError, IndexError):
        return None


def _summary_int(summary: Any, key: str) -> int | None:
    raw = _summary_get(summary, key)
    if raw is None:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


_DELETE_TOTAL_KEYS = ("total-delete-files", "total-position-deletes", "total-equality-deletes")
#: Prefix of the one `_row_delete_guard` reason that PROVES deletes exist (the others only fail to
#: prove there are none).
ROW_DELETES_PRESENT = "row-level deletes present"


def _row_delete_guard(summary: Any) -> str | None:
    """``None`` when the summary PROVES the snapshot has zero row-level deletes; otherwise the
    degrade reason.
    """
    for key in _DELETE_TOTAL_KEYS:
        raw = _summary_get(summary, key)
        if raw is None:
            return f"snapshot summary omits {key} — cannot prove no row-level deletes"
        count = _summary_int(summary, key)
        if count is None:
            return f"unparseable snapshot summary field {key}"
        if count > 0:
            return f"{ROW_DELETES_PRESENT} ({key}={count})"
    return None


def row_delete_reason(table: Any) -> str | None:
    """Why the current snapshot may carry row-level deletes, or ``None`` when its summary proves
    it carries none (or there is no snapshot).
    """
    snapshot = table.current_snapshot()
    if snapshot is None:
        return None
    return _row_delete_guard(getattr(snapshot, "summary", None))


def summary_scan_fallback_reason(table: Any) -> str | None:
    """Why a volume/freshness monitor would have to scan rather than answer from snapshot
    metadata, or ``None`` when the metadata answers (or there is no snapshot to read).

    Freshness can additionally fall back per file (missing bounds, attached delete files); that
    is only visible by planning the scan and reads a single column.
    """
    snapshot = table.current_snapshot()
    if snapshot is None:
        return None
    summary = getattr(snapshot, "summary", None)
    if _summary_int(summary, "total-records") is None:
        return "snapshot summary lacks total-records"
    return _row_delete_guard(summary)


def _volume_from_snapshot_summary(table: Any) -> tuple[int | None, dict[str, Any]]:
    """``(total_records, delta_detail)`` from the current snapshot's summary (#859)."""
    snapshot = table.current_snapshot()
    if snapshot is None:
        return None, {"fallback_reason": "table has no current snapshot"}
    summary = getattr(snapshot, "summary", None)
    total = _summary_int(summary, "total-records")
    if total is None:
        return None, {"fallback_reason": "snapshot summary lacks total-records"}
    guard = _row_delete_guard(summary)
    if guard is not None:
        return None, {"fallback_reason": guard}
    delta: dict[str, Any] = {}
    added = _summary_int(summary, "added-records")
    deleted = _summary_int(summary, "deleted-records")
    if added is not None:
        delta["added_records"] = added
    if deleted is not None:
        delta["deleted_records"] = deleted
    return total, delta


# Iceberg physically stores timestamp bounds as epoch micros and dates as
# epoch days — decode to the datetime/date shapes `monitor_outcome` bands.
_EPOCH_DT = datetime(1970, 1, 1, tzinfo=UTC)
_EPOCH_DATE = date(1970, 1, 1)


def _decode_bound(field_type: Any, raw: bytes) -> Any:
    from pyiceberg.conversions import from_bytes
    from pyiceberg.types import DateType, TimestampType, TimestamptzType

    value = from_bytes(field_type, raw)
    if isinstance(field_type, (TimestampType, TimestamptzType)):
        return _EPOCH_DT + timedelta(microseconds=int(value))
    if isinstance(field_type, DateType):
        return _EPOCH_DATE + timedelta(days=int(value))
    return value  # non-temporal → monitor_outcome raises its established type error


def _freshness_from_file_bounds(table: Any, column: str) -> tuple[Any, str | None]:
    """``(max_bound, None)`` from per-file column upper bounds — or ``(None,
    reason)`` when the metadata can't be trusted and the caller must scan (#859).
    """
    snapshot = table.current_snapshot()
    if snapshot is None:
        return None, "table has no current snapshot"
    guard = _row_delete_guard(getattr(snapshot, "summary", None))
    if guard is not None:
        return None, guard
    schema = table.schema()  # metadata unavailability (non-standard table) → caller degrades
    try:
        field = schema.find_field(column)
    except Exception as exc:
        # A real schema that lacks the column is the CHECK's config error (#122), not a metadata
        # degrade.
        raise MonitorConfigError(f"unknown freshness column {column!r}") from exc
    max_bound: Any = None
    for task in table.scan(selected_fields=(column,)).plan_files():
        # The authoritative per-task delete signal — belt to the summary guard's
        # braces (a writer could omit the summary fields yet attach delete files).
        if getattr(task, "delete_files", None):
            return None, "scan tasks carry row-level delete files"
        bounds = getattr(task.file, "upper_bounds", None) or {}
        raw_bound = bounds.get(field.field_id)
        if raw_bound is None:
            return None, "a data file lacks an upper bound for the column"
        value = _decode_bound(field.field_type, raw_bound)
        if max_bound is None or value > max_bound:
            max_bound = value
    return max_bound, None  # None with no files = empty table, same as no snapshot


def iceberg_credentials(
    config: IcebergConfig, secret_ref: str | None, secret_store: SecretStore
) -> tuple[str | None, str | None]:
    """``(storage_secret, catalog_secret)`` for an Iceberg connection."""
    secret = secret_store.get(secret_ref) if secret_ref else None
    catalog_secret = None
    if config.catalog_secret_name:
        try:
            catalog_secret = secret_store.get(config.catalog_secret_name)
        except SecretNotFoundError as exc:
            raise ExtraCredentialNotFoundError(str(exc)) from exc
    return secret, catalog_secret


def build_iceberg_runner(
    *,
    config: dict[str, Any],
    secret_ref: str | None,
    secret_store: SecretStore,
    sampling: SampleSpec | None = None,
    **_: Any,
) -> IcebergCheckRunner:
    """Build a runner from an ``iceberg`` `Connection`'s primitives."""
    iceberg_config = IcebergConfig.model_validate(config)
    secret, catalog_secret = iceberg_credentials(iceberg_config, secret_ref, secret_store)
    return IcebergCheckRunner(
        config=iceberg_config, secret=secret, catalog_secret=catalog_secret, sampling=sampling
    )
