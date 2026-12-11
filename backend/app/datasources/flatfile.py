"""Flat-file (ADLS Gen2 / S3 / GCS) IO + GX `CheckRunner`."""

from __future__ import annotations

import csv
import io
import re
import time
from collections.abc import Callable, Collection, Generator, Iterable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import islice
from typing import Any, ClassVar

from backend.app.core.config import get_settings
from backend.app.core.errors import SafeMonitorError
from backend.app.core.logging import get_logger
from backend.app.core.s3_endpoint import addressing_config_kwargs
from backend.app.datasources import jsonfile
from backend.app.datasources.adls import AdlsConfig, blob_service_client
from backend.app.datasources.base import (
    SAMPLE_HEAD,
    CheckOutcome,
    CheckSpec,
    MonitorSpec,
    SampleSpec,
    SuiteOutcome,
)
from backend.app.datasources.gcs import GcsConfig, gcs_bucket, gcs_client, is_not_found
from backend.app.datasources.gx_runner import ephemeral_gx_context, run_expectations
from backend.app.datasources.monitors import (
    AGGREGATE,
    FRESHNESS,
    VOLUME,
    MonitorConfigError,
    aggregate_of_series,
    aggregate_params,
    freshness_column,
    run_monitor_specs,
)
from backend.app.datasources.s3 import S3Config
from backend.app.datasources.sampling import (
    SamplingDrawError,
    batches_to_frame,
    enforce_byte_cap,
    enforce_sample_cap,
    merge_by_position,
    reservoir_sample,
    sample_row_indices,
    sampling_record,
    split_row_count_checks,
    stamp_sampling,
    take_head,
    take_indices,
)

# Connector timeouts (s). _READ_TIMEOUT deliberately exceeds the SQL profiler's
# 30s — it covers a full-object download, not one query; not drift (#147).
_CONNECT_TIMEOUT = 10
_READ_TIMEOUT = 60

log = get_logger(__name__)


# Sort floor for files the store reports without a modified time.
_MIN_DT = datetime.min.replace(tzinfo=UTC)

# Sniffer allowlist: an unconstrained csv.Sniffer nominates letters/spaces as
# delimiters. Fallback comma = pre-#476 behaviour, so a failed sniff never regresses.
_CSV_DELIMITERS = ",;\t|"
_DEFAULT_DELIMITER = ","

# Bytes handed to the sniffer — bounds the decode on a large file.
_SNIFF_BYTES = 64 * 1024

#: Window size for sequential walks (CSV count, Parquet profiler sample #1001).
#: Public: `profile_service` reuses it for the same reason `csv_row_count` does.
STREAM_CHUNK = 8 * 1024 * 1024

#: Head bytes to type/name a CSV's columns — keeps schema introspection off the
#: full-object path (#882).
_CSV_HEAD_BYTES = 1024 * 1024


def format_from_path(path: str) -> str | None:
    """Infer the file format from the path extension (`None` if unrecognised)."""
    lower = path.lower()
    if lower.endswith(".csv"):
        return "csv"
    if lower.endswith((".parquet", ".pq")):
        return "parquet"
    if lower.endswith((".jsonl", ".ndjson", ".json")):
        return "json"
    return None


FILE_FORMATS = frozenset({"csv", "parquet", "json"})


def resolve_format(path: str, explicit: str | None = None) -> str | None:
    """The format a read uses: the suite target's explicit ``file_format`` when set (an
    extension-less or ``.dat`` key needs it), else the path's extension (#2243)."""
    if explicit is not None:
        return explicit if explicit in FILE_FORMATS else None
    return format_from_path(path)


def sniff_delimiter(sample: bytes) -> str:
    """Guess a CSV's delimiter from its leading bytes, falling back to a comma."""
    text = sample.decode("utf-8", errors="replace")
    # Sniff whole lines only: a mid-row fragment skews Sniffer's field counts.
    head, newline, _ = text.rpartition("\n")
    if newline:
        text = head
    if not text.strip():
        return _DEFAULT_DELIMITER
    try:
        return csv.Sniffer().sniff(text, delimiters=_CSV_DELIMITERS).delimiter
    except csv.Error:
        return _DEFAULT_DELIMITER


def sniff_from_reader(reader: RangeReader) -> str:
    """Sniff a CSV's delimiter off ``reader``'s first chunk and rewind it (#1329).

    The stream's own first window already covers these bytes, so reading them
    here costs no request where a separate `read_range` cost one per read.
    """
    head = reader.read(_SNIFF_BYTES)
    reader.seek(0)
    return sniff_delimiter(head)


def open_csv_stream(reader: RangeReader) -> Any:
    """The ONE Arrow CSV stream configuration over a `RangeReader` (#1330).

    Counting a CSV and taking rows from it walk separate streams; if their parse
    options ever differed, the positions drawn against one numbering would be read
    out of another — an off-by-N sample with no symptom.
    """
    import pyarrow.csv as pv

    return pv.open_csv(reader, parse_options=pv.ParseOptions(delimiter=sniff_from_reader(reader)))


def row_boundary_end(raw: bytes | bytearray) -> int:
    """Index of the last quote-safe newline in ``raw``, or its length if it has none.

    A newline is NOT a row boundary on its own — a quoted field may contain one,
    and cutting there leaves an unterminated quote pandas rejects outright (#595
    C4). The index, not a slice: slicing a multi-hundred-megabyte head window
    copies it (#2011), and the parse reads the prefix through a view instead.
    """
    end = len(raw)
    while True:
        cut = raw.rfind(b"\n", 0, end)
        if cut == -1:
            return len(raw)
        if raw.count(b'"', 0, cut) % 2 == 0:
            return cut
        end = cut


def read_csv_bytes(raw: io.BytesIO, **kwargs: Any) -> Any:
    """`pd.read_csv` over `raw` with the delimiter sniffed from its header (#476)."""
    import pandas as pd

    # `read`, not `getvalue()[:n]` — getvalue copies the ENTIRE buffer first,
    # transiently doubling peak RSS on a large CSV.
    raw.seek(0)
    sep = sniff_delimiter(raw.read(_SNIFF_BYTES))
    raw.seek(0)
    return pd.read_csv(raw, sep=sep, **kwargs)


def _s3_client(cfg: S3Config, secret: str) -> Any:
    """The one boto3 S3 client every S3 read path uses (S3-compatible endpoint #1063)."""
    import boto3
    from botocore.config import Config

    return boto3.client(
        "s3",
        region_name=cfg.region,
        aws_access_key_id=cfg.access_key_id,
        aws_secret_access_key=secret,
        endpoint_url=cfg.endpoint_url,
        config=Config(
            connect_timeout=_CONNECT_TIMEOUT,
            read_timeout=_READ_TIMEOUT,
            **addressing_config_kwargs(cfg.endpoint_url, cfg.addressing_style),
        ),
    )


def _blob_service(acfg: AdlsConfig, secret: str) -> Any:
    """An ADLS `BlobServiceClient` for `acfg` (caller must `.close()` it)."""
    return blob_service_client(acfg, secret)


def _gcs_client(gcfg: GcsConfig, secret: str | None) -> Any:
    """A GCS `storage.Client` for `gcfg` (caller must `.close()` it)."""
    return gcs_client(gcfg, secret)


#: Per-call timeout for the GCS client — (connect, read), like the S3 client's config.
_GCS_TIMEOUT = (_CONNECT_TIMEOUT, _READ_TIMEOUT)


def _gcs_arrival(blob: Any) -> datetime | None:
    """When this content arrived: the generation's creation time, which a new upload resets and
    a metadata-only edit (which moves ``updated``) does not — S3's ``LastModified`` equivalent."""
    created: datetime | None = blob.time_created
    return created if created is not None else blob.updated


def _require_secret(secret: str | None, conn_type: str) -> str:
    if secret is None:
        raise ValueError(f"{conn_type} connection requires a credential")
    return secret


class StoreSession:
    """One store client, reused across the reads of a single logical operation (#1329).

    A range-read walk issues many requests where the pre-#882 code issued one
    download, and a client per request is pure overhead on that pattern. The
    session is request-scoped and NOT thread-safe: it is created inside the read
    that uses it and closed with it, so no client is ever module state a Celery
    prefork child could inherit.
    """

    def __init__(self, *, conn_type: str, config: dict[str, Any], secret: str | None) -> None:
        self.conn_type = conn_type
        self._config = config
        self._secret = secret
        self._client: Any = None
        self._s3_config: S3Config | None = None
        self._adls_config: AdlsConfig | None = None
        self._gcs_config: GcsConfig | None = None
        #: Clients constructed by this session — asserted by the seam tests.
        self.clients_created = 0
        #: Size and version already known per path, for THIS session's lifetime only —
        #: it dedups the count→take pair of one sampled read (#1329), never
        #: seeded from a caller's own, possibly stale, stat (#2004).
        self.pins: dict[str, ObjectPin] = {}

    @property
    def s3_config(self) -> S3Config:
        if self._s3_config is None:
            self._s3_config = S3Config.model_validate(self._config)
        return self._s3_config

    @property
    def adls_config(self) -> AdlsConfig:
        if self._adls_config is None:
            self._adls_config = AdlsConfig.model_validate(self._config)
        return self._adls_config

    @property
    def gcs_config(self) -> GcsConfig:
        if self._gcs_config is None:
            self._gcs_config = GcsConfig.model_validate(self._config)
        return self._gcs_config

    @property
    def s3(self) -> Any:
        if self._client is None:
            self._client = _s3_client(self.s3_config, _require_secret(self._secret, "s3"))
            self.clients_created += 1
        return self._client

    @property
    def blob_service(self) -> Any:
        if self._client is None:
            self._client = _blob_service(
                self.adls_config, _require_secret(self._secret, "adls_gen2")
            )
            self.clients_created += 1
        return self._client

    @property
    def gcs(self) -> Any:
        if self._client is None:
            self._client = _gcs_client(self.gcs_config, self._secret)
            self.clients_created += 1
        return self._client

    def gcs_blob(self, path: str) -> Any:
        """A blob handle for ``path`` in this session's bucket (no request until used)."""
        return gcs_bucket(self.gcs, self.gcs_config).blob(path)

    def blob(self, path: str) -> Any:
        """A blob client for ``path`` on this session's service client."""
        return self.blob_service.get_blob_client(container=self.adls_config.container, blob=path)

    def close(self) -> None:
        client, self._client = self._client, None
        closer = getattr(client, "close", None)
        if closer is not None:
            closer()

    def __enter__(self) -> StoreSession:
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()


@contextmanager
def _session(
    session: StoreSession | None, *, conn_type: str, config: dict[str, Any], secret: str | None
) -> Iterator[StoreSession]:
    """Yield ``session``, or a throwaway one closed on the way out."""
    if session is not None:
        yield session
        return
    with StoreSession(conn_type=conn_type, config=config, secret=secret) as own:
        yield own


def download_bytes(
    *,
    conn_type: str,
    config: dict[str, Any],
    path: str,
    secret: str | None,
    session: StoreSession | None = None,
) -> bytes:
    """Fetch the object/blob bytes from S3, ADLS Gen2 or GCS (live seam)."""
    with _session(session, conn_type=conn_type, config=config, secret=secret) as ses:
        if conn_type == "s3":
            body: bytes = ses.s3.get_object(Bucket=ses.s3_config.bucket, Key=path)["Body"].read()
            return body
        if conn_type == "gcs":
            fetched: bytes = ses.gcs_blob(path).download_as_bytes(timeout=_GCS_TIMEOUT)
            return fetched
        downloaded: bytes = ses.blob(path).download_blob().readall()
        return downloaded


@dataclass(frozen=True)
class ObjectPin:
    """One version of an object: its length and the ETag (S3, ADLS) or generation (GCS) the
    store reported with it. ``version`` is ``None`` when the store reports neither."""

    size: int
    version: str | int | None = None


def object_pin(
    *,
    conn_type: str,
    config: dict[str, Any],
    path: str,
    secret: str | None,
    session: StoreSession | None = None,
) -> ObjectPin:
    """Length and version of exactly ``path`` — one metadata call (live seam, #882).

    Answered from the session's memo when it already holds ``path``.
    """
    with _session(session, conn_type=conn_type, config=config, secret=secret) as ses:
        known = ses.pins.get(path)
        if known is not None:
            return known
        stat = _head_stat(ses, path)
        if stat.size is None:
            raise FlatFileReadError(f"the store reported no byte length for {path!r}")
        pin = ObjectPin(size=stat.size, version=stat.version)
        ses.pins[path] = pin
        return pin


def object_size(
    *,
    conn_type: str,
    config: dict[str, Any],
    path: str,
    secret: str | None,
    session: StoreSession | None = None,
) -> int:
    """Byte length of exactly ``path`` (see `object_pin`)."""
    return object_pin(
        conn_type=conn_type, config=config, path=path, secret=secret, session=session
    ).size


def _is_precondition_failure(exc: Exception) -> bool:
    """A 412 from any of the three SDKs: botocore's ``ClientError`` (``response``),
    google-api-core's ``PreconditionFailed`` (``code``) and azure-core's
    ``ResourceModifiedError`` (``status_code``)."""
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        error = response.get("Error", {})
        status = response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        return bool(error.get("Code") in {"PreconditionFailed", "412"} or status == 412)
    return 412 in (getattr(exc, "code", None), getattr(exc, "status_code", None))


def read_range(
    *,
    conn_type: str,
    config: dict[str, Any],
    path: str,
    secret: str | None,
    start: int,
    length: int,
    session: StoreSession | None = None,
    pin: ObjectPin | None = None,
) -> bytes:
    """``length`` bytes of ``path`` from offset ``start`` (live seam, #882).

    With a ``pin`` that carries a version the GET is conditional on that version, and a
    store answering 412 raises `ObjectChangedError`.
    """
    if length <= 0:
        return b""
    version = pin.version if pin is not None else None
    with _session(session, conn_type=conn_type, config=config, secret=secret) as ses:
        try:
            return _get_range(ses, path, start=start, length=length, version=version)
        except Exception as exc:
            if version is not None and _is_precondition_failure(exc):
                raise ObjectChangedError(path) from exc
            raise


def _get_range(
    ses: StoreSession, path: str, *, start: int, length: int, version: str | int | None
) -> bytes:
    if ses.conn_type == "s3":
        condition = {} if version is None else {"IfMatch": str(version)}
        # Inclusive end, per RFC 7233 — `bytes=0-1023` is the first 1024 bytes.
        body: bytes = ses.s3.get_object(
            Bucket=ses.s3_config.bucket,
            Key=path,
            Range=f"bytes={start}-{start + length - 1}",
            **condition,
        )["Body"].read()
        return body
    if ses.conn_type == "gcs":
        from google.api_core.exceptions import RequestRangeNotSatisfiable

        try:
            # `end` is inclusive, like the HTTP Range header it becomes.
            fetched: bytes = ses.gcs_blob(path).download_as_bytes(
                start=start,
                end=start + length - 1,
                timeout=_GCS_TIMEOUT,
                if_generation_match=version,
            )
        except RequestRangeNotSatisfiable:
            # GCS answers 416 for a start at or past the end (an empty object included).
            return b""
        return fetched
    match: dict[str, Any] = {}
    if version is not None:
        from azure.core import MatchConditions

        match = {"etag": str(version), "match_condition": MatchConditions.IfNotModified}
    downloaded: bytes = ses.blob(path).download_blob(offset=start, length=length, **match).readall()
    return downloaded


class RangeReader(io.RawIOBase):
    """A seekable file over an object store, backed by range GETs (#882/#942)."""

    #: Default bytes per request, sized for SEEKING access (Parquet footer).
    _CHUNK = 256 * 1024

    def __init__(
        self,
        *,
        conn_type: str,
        config: dict[str, Any],
        path: str,
        secret: str | None,
        chunk: int | None = None,
        session: StoreSession | None = None,
    ) -> None:
        self._conn_type = conn_type
        self._config = config
        self._path = path
        self._secret = secret
        self._chunk = chunk or self._CHUNK
        self._owns_session = session is None
        self._session = session or StoreSession(conn_type=conn_type, config=config, secret=secret)
        self._pin = object_pin(
            conn_type=conn_type, config=config, path=path, secret=secret, session=self._session
        )
        self._size = self._pin.size
        self._pos = 0
        self._window = b""
        self._window_start = 0
        #: Range requests issued — asserted by tests to verify the cheap path.
        self.requests = 0

    # ── io.RawIOBase surface pyarrow/pandas need ──────────────────────────
    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def writable(self) -> bool:
        return False

    def close(self) -> None:
        try:
            if self._owns_session:
                self._session.close()
        finally:
            super().close()

    def tell(self) -> int:
        return self._pos

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        if whence == io.SEEK_SET:
            self._pos = offset
        elif whence == io.SEEK_CUR:
            self._pos += offset
        elif whence == io.SEEK_END:
            self._pos = self._size + offset
        else:  # pragma: no cover — io module defines only the three
            raise ValueError(f"invalid whence {whence!r}")
        self._pos = max(0, min(self._pos, self._size))
        return self._pos

    def readinto(self, buffer: Any) -> int:
        data = self.read(len(buffer))
        buffer[: len(data)] = data
        return len(data)

    def read(self, size: int = -1) -> bytes:
        remaining = self._size - self._pos
        want = remaining if size is None or size < 0 else min(size, remaining)
        if want <= 0:
            return b""
        if not self._covers(self._pos, want):
            self._fetch(self._pos, want)
        offset = self._pos - self._window_start
        self._pos += want
        return self._window[offset : offset + want]

    def _covers(self, start: int, length: int) -> bool:
        return (
            bool(self._window)
            and start >= self._window_start
            and start + length <= self._window_start + len(self._window)
        )

    def _fetch(self, start: int, length: int) -> None:
        span = max(length, self._chunk)
        # Clamp so a read near the end never asks past EOF.
        span = min(span, self._size - start)
        self._window = read_range(
            conn_type=self._conn_type,
            config=self._config,
            path=self._path,
            secret=self._secret,
            start=start,
            length=span,
            session=self._session,
            pin=self._pin,
        )
        self._window_start = start
        self.requests += 1
        if len(self._window) != span:
            # `span` never reaches past the pinned size, so a short answer is another version
            # on a store that reported no ETag or generation to make the GET conditional on.
            self._window = b""
            raise ObjectChangedError(self._path)


def parquet_row_count(
    *,
    conn_type: str,
    config: dict[str, Any],
    path: str,
    secret: str | None,
    session: StoreSession | None = None,
) -> int:
    """Row count from the Parquet footer — a couple of range GETs, no data read (#942)."""
    import pyarrow.parquet as pq

    reader = RangeReader(
        conn_type=conn_type, config=config, path=path, secret=secret, session=session
    )
    with closing(reader):
        rows: int = pq.ParquetFile(reader).metadata.num_rows
    return rows


def csv_row_count(
    *,
    conn_type: str,
    config: dict[str, Any],
    path: str,
    secret: str | None,
    session: StoreSession | None = None,
) -> int:
    """Row count of a CSV, streamed in batches — never a full DataFrame (#942)."""
    # Big window: this walks end to end; the seeking default would mean
    # thousands of range requests.
    reader = RangeReader(
        conn_type=conn_type,
        config=config,
        path=path,
        secret=secret,
        chunk=STREAM_CHUNK,
        session=session,
    )
    with closing(reader):
        with open_csv_stream(reader) as batches:
            # The header is consumed by the reader, so batch rows are data rows.
            return sum(batch.num_rows for batch in batches)


def _stream_reader(reader: RangeReader) -> jsonfile.RawOpener:
    """An opener that rewinds ONE `RangeReader` — re-reading the first block after the
    schema peek hits the reader's window instead of issuing another range request.
    """

    def rewind() -> Any:
        reader.seek(0)
        return reader

    return rewind


def json_row_count(
    *,
    conn_type: str,
    config: dict[str, Any],
    path: str,
    secret: str | None,
    session: StoreSession | None = None,
) -> int:
    """Objects in a JSON file, streamed — never a full DataFrame (#1677)."""
    reader = RangeReader(
        conn_type=conn_type,
        config=config,
        path=path,
        secret=secret,
        chunk=STREAM_CHUNK,
        session=session,
    )
    with closing(reader):
        return jsonfile.count_rows(_stream_reader(reader))


def read_json_head(
    *,
    conn_type: str,
    config: dict[str, Any],
    path: str,
    secret: str | None,
    rows: int,
    session: StoreSession | None = None,
) -> Any:
    """The first ``rows`` objects of a JSON file as a frame, from a streamed read (#1677)."""
    batches, schema, arrow_backed, close = _open_batch_stream(
        _reader_args(conn_type=conn_type, config=config, path=path, secret=secret, session=session),
        "json",
    )
    try:
        taken = take_head(batches, limit=rows)
    finally:
        close()
    return batches_to_frame(taken, schema=schema, arrow_backed=arrow_backed)


def json_schema(
    *,
    conn_type: str,
    config: dict[str, Any],
    path: str,
    secret: str | None,
    session: StoreSession | None = None,
) -> Any:
    """A JSON file's columns and types as a streamed read types them — from its first
    block, strings kept as text, nested columns refused (#1677). Reads about one parse
    block, not a streaming window: the schema is all it wants.
    """
    reader = RangeReader(
        conn_type=conn_type,
        config=config,
        path=path,
        secret=secret,
        chunk=jsonfile.BLOCK_BYTES,
        session=session,
    )
    with closing(reader):
        return jsonfile.stream_schema(_stream_reader(reader))


def _extend_window(
    reader_args: dict[str, Any],
    buffered: bytearray,
    *,
    span: int,
    pin: ObjectPin | None = None,
) -> bool:
    """Grow ``buffered`` to ``span`` bytes, fetching only the delta (#1329), and
    report whether the store returned less than asked — i.e. EOF.
    """
    if span <= len(buffered):
        return False
    asked = span - len(buffered)
    got = read_range(**reader_args, start=len(buffered), length=asked, pin=pin)
    buffered += got
    return len(got) < asked


class _BufferView(io.RawIOBase):
    """A read-only stream over a prefix of a head window, copying none of it (#2011).

    `pandas.read_csv` needs a file-like; handing it one built over a memoryview is
    what keeps a 128 MiB window from being copied once into `bytes` and again by the
    row-boundary trim. The view is borrowed: the bytearray behind it CANNOT be
    resized while this stream is alive, so `_window_frame` releases it before the
    next fetch extends the window.
    """

    def __init__(self, view: memoryview) -> None:
        self._view = view
        self._pos = 0

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._pos

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        bases = {io.SEEK_SET: 0, io.SEEK_CUR: self._pos, io.SEEK_END: len(self._view)}
        if whence not in bases:
            raise ValueError(f"invalid whence ({whence}, should be 0, 1 or 2)")
        target = bases[whence] + offset
        # Clamping a negative seek would silently re-read from byte 0 (#2011 review);
        # past the end is legal on a real stream and just reads empty.
        if target < 0:
            raise OSError("negative seek position")
        self._pos = min(len(self._view), target)
        return self._pos

    def readinto(self, buffer: Any) -> int:
        taken = min(len(buffer), len(self._view) - self._pos)
        buffer[:taken] = self._view[self._pos : self._pos + taken]
        self._pos += taken
        return taken


def _window_frame(
    buffered: bytearray,
    *,
    limit: int,
    reached_eof: bool,
    usecols: CsvUseCols = None,
    delimiter: str,
) -> Any:
    """Parse at most ``limit`` rows out of a head window, dropping the trailing
    partial row unless the window reached EOF (#595 C4). ``usecols`` — anything
    `pandas.read_csv` accepts, e.g. a membership callable — projects at parse
    time (#2000), same as the profiler's old full-download read did.

    Reads the window through a `_BufferView` rather than a `bytes` copy of it, and
    takes ``delimiter`` from the caller's ONE sniff rather than re-sniffing (#2011).
    """
    import pandas as pd

    kwargs: dict[str, Any] = {"nrows": limit}
    if usecols is not None:
        kwargs["usecols"] = usecols
    end = len(buffered) if reached_eof else row_boundary_end(buffered)
    view = memoryview(buffered)[:end]
    try:
        with io.BufferedReader(_BufferView(view)) as stream:
            return pd.read_csv(stream, sep=delimiter, **kwargs)
    finally:
        view.release()


#: What `pandas.read_csv`'s own ``usecols`` accepts — a membership test or an
#: explicit name list, never an arbitrary value the type checker can't narrow.
CsvUseCols = Callable[[str], bool] | Iterable[str] | None


def _reader_args(
    *,
    conn_type: str,
    config: dict[str, Any],
    path: str,
    secret: str | None,
    session: StoreSession | None = None,
) -> dict[str, Any]:
    """The kwargs every store-read helper (`object_size`/`read_range`/`RangeReader`)
    takes, built once so the shape can't drift between call sites (#2000 review).
    """
    return {
        "conn_type": conn_type,
        "config": config,
        "path": path,
        "secret": secret,
        "session": session,
    }


def read_csv_head(
    *,
    conn_type: str,
    config: dict[str, Any],
    path: str,
    secret: str | None,
    rows: int,
    session: StoreSession | None = None,
) -> Any:
    """Parse the first ``rows`` data rows of a CSV from a bounded head read (#882).

    One fixed window of `_csv_head_frame`'s growing walk (#1330): same delta fetch,
    same short-read-is-EOF rule, same quote-aware trim — they were two copies of
    one read and #1325 had to fix the same defect in both.
    """
    reader_args = _reader_args(
        conn_type=conn_type, config=config, path=path, secret=secret, session=session
    )
    buffered = bytearray()
    # One byte MORE than the window, so a short read unambiguously means EOF —
    # a file of exactly window size must not be mistaken for a cut one.
    reached_eof = _extend_window(reader_args, buffered, span=_CSV_HEAD_BYTES + 1)
    return _window_frame(
        buffered,
        limit=rows,
        reached_eof=reached_eof,
        delimiter=sniff_delimiter(bytes(buffered[:_SNIFF_BYTES])),
    )


def row_count(
    *,
    conn_type: str,
    config: dict[str, Any],
    path: str,
    secret: str | None,
    session: StoreSession | None = None,
    file_format: str | None = None,
) -> int:
    """Rows in a flat file by the cheapest route: Parquet footer, CSV or JSON stream (#942)."""
    fmt = resolve_format(path, file_format)
    if fmt is None:
        raise ValueError(f"unsupported flat-file format for path {path!r}")
    counter = {"csv": csv_row_count, "json": json_row_count}.get(fmt, parquet_row_count)
    return counter(conn_type=conn_type, config=config, path=path, secret=secret, session=session)


def read_dataframe(
    *,
    conn_type: str,
    config: dict[str, Any],
    path: str,
    secret: str | None,
    file_format: str | None = None,
    columns: Collection[str] | None = None,
) -> Any:
    """Parse the file into pandas (live seam); `ValueError` on an unknown format.

    Every row is read. ``columns`` projects a Parquet read to the names the file has (the rest
    are skipped, not an error), fetching only the footer and those column chunks. CSV and JSON
    are read whole: pandas' ``usecols`` stops rejecting rows with too many fields.
    """
    import pandas as pd

    fmt = resolve_format(path, file_format)
    if fmt is None:
        raise ValueError(f"unsupported flat-file format for path {path!r}")
    if columns is not None and fmt == "parquet":
        return _read_parquet_columns(
            conn_type=conn_type, config=config, path=path, secret=secret, columns=columns
        )
    raw = io.BytesIO(download_bytes(conn_type=conn_type, config=config, path=path, secret=secret))
    if fmt == "csv":
        return read_csv_bytes(raw)
    if fmt == "json":
        return jsonfile.to_frame(jsonfile.read_table(_rewinder(raw)))
    return pd.read_parquet(raw, dtype_backend="pyarrow")


def _read_parquet_columns(
    *,
    conn_type: str,
    config: dict[str, Any],
    path: str,
    secret: str | None,
    columns: Collection[str],
) -> Any:
    import pandas as pd
    import pyarrow.parquet as pq

    reader = RangeReader(conn_type=conn_type, config=config, path=path, secret=secret)
    with closing(reader):
        parquet = pq.ParquetFile(reader)
        wanted = frozenset(columns)
        present = [name for name in parquet.schema_arrow.names if name in wanted]
        # What pd.read_parquet(dtype_backend="pyarrow") does, without parsing the footer twice.
        table = parquet.read(columns=present, use_pandas_metadata=True)
        return table.to_pandas(types_mapper=pd.ArrowDtype)


def _rewinder(raw: io.BytesIO) -> jsonfile.RawOpener:
    """An opener over one in-memory download — every open rewinds it, none copies it."""

    def rewind() -> Any:
        raw.seek(0)
        return raw

    return rewind


#: Rows per Arrow batch while streaming a sampled read — keeps peak memory small.
_SAMPLE_BATCH_ROWS = 65_536


def _open_batch_stream(
    reader_args: dict[str, Any], fmt: str
) -> tuple[Any, Any, bool, Callable[[], None]]:
    """A forward stream of Arrow record batches over a flat file (live seam, #595)."""
    reader = RangeReader(**reader_args, chunk=STREAM_CHUNK)

    def _closer(inner: Callable[[], None]) -> Callable[[], None]:
        def close() -> None:
            try:
                inner()
            finally:
                reader.close()

        return close

    if fmt == "csv":
        stream = open_csv_stream(reader)
        return stream, stream.schema, False, _closer(stream.close)

    if fmt == "json":
        try:
            batches, schema, close = jsonfile.open_batches(_stream_reader(reader))
        except BaseException:
            reader.close()
            raise
        return batches, schema, True, _closer(close)

    import pyarrow.parquet as pq

    parquet = pq.ParquetFile(reader)
    return (
        parquet.iter_batches(batch_size=_SAMPLE_BATCH_ROWS),
        parquet.schema_arrow,
        True,
        _closer(parquet.close),
    )


#: Slack on the projected window, for rows past the sample wider than those in it.
_WINDOW_ESTIMATE_SLACK = 1.15

#: Most trailing lines the growth estimate measures (#2022). Enough to average
#: out row-to-row noise; small enough that the backwards scan stays ~1 ms even on
#: a 90 MB buffer.
_WINDOW_ESTIMATE_TAIL_LINES = 10_000


def _tail_bytes_per_row(buffered: bytearray, *, rows: int) -> float | None:
    """Mean width of the last ``min(rows // 2, _WINDOW_ESTIMATE_TAIL_LINES)``
    complete lines of the buffer, or ``None`` when it holds no complete line.

    Measured by ROW COUNT from the end, not by bytes (#2022): on a file whose
    opening rows are far wider than its rest, the last half of the buffer's BYTES
    is still mostly wide rows, while its last half of ROWS is already the narrow
    remainder the walk is about to read. A quoted field with an embedded newline
    splits one row into several lines, which can only make the estimate SMALLER —
    and `_next_window` never grows by less than a doubling, so an underestimate
    costs one more step, never a wrong frame.
    """
    end = buffered.rfind(b"\n")  # the trailing partial row is not evidence
    if end < 0:
        return None
    wanted = min(max(rows // 2, 1), _WINDOW_ESTIMATE_TAIL_LINES)
    start, seen = end, 0
    while seen < wanted:
        prev = buffered.rfind(b"\n", 0, start)
        if prev < 0:
            break
        start, seen = prev, seen + 1
    return (end - start) / seen if seen else None


def _next_window(window: int, *, buffered: bytearray, rows: int, limit: int) -> int:
    """Where to grow the head window to, from the bytes-per-row the walk has
    already observed — never less than a doubling (#2011).

    Doubling alone re-parses the whole prefix once per step, so reaching 128 MiB
    cost eight parses of a growing buffer; one projection off the first window
    normally ends the walk in two. A file whose rows past the first window are
    wider simply takes another iteration, with a better estimate each time.

    The rate is taken from the most recent rows (`_tail_bytes_per_row`, #2022),
    not averaged over everything read: an average let a few very wide OPENING
    rows project a window many times larger than the file needed — the whole
    18.9 MB object where a doubling walk read ~4 MB. On a file of uniform width
    the two agree, so the ordinary wide-CSV case keeps its two-parse walk.

    The window is an offset from the start of the file, so the projection is
    what is already buffered plus the REMAINING rows at that rate — not the
    whole target at it. Applying a tail rate to every row would re-price the
    rows already read: a wide band just behind the tail inflated the projection
    for the narrow prefix before it, and one just behind a narrow tail left the
    rows inside it unpriced, falling back to a doubling step.

    What no estimate from the buffer can fix is a first window that is wide ALL
    the way through (a few very wide rows filling it entirely): nothing in it
    distinguishes that file from one that is wide throughout. That read stays
    correct and bounded by the object's size and `RUN_MAX_SCAN_BYTES`, but may
    fetch more than a doubling walk would; the guards that would cap it (a step
    ceiling, a minimum-rows floor) were measured to cost the uniform wide-CSV
    case far more than they save.
    """
    doubled = window * 2
    if rows <= 0:
        return doubled
    rate = _tail_bytes_per_row(buffered, rows=rows)
    if rate is None:
        return doubled
    remaining = max(limit - rows, 0)
    projected = len(buffered) + int(rate * remaining * _WINDOW_ESTIMATE_SLACK) + _CSV_HEAD_BYTES
    return max(doubled, projected)


#: Sentinel distinguishing "use the configured scan-byte cap" (the default, every
#: caller today) from an explicit ``None`` opt-out for a caller that has already
#: bounded the read some other way.
_CONFIGURED_CAP = object()


def _csv_head_frame(
    reader_args: dict[str, Any],
    *,
    limit: int,
    usecols: CsvUseCols = None,
    max_window_bytes: int | None = _CONFIGURED_CAP,  # type: ignore[assignment]
) -> Any:
    """The first ``limit`` rows of a CSV via a growing byte range (#595).

    Each growth fetches only the bytes past what is already buffered (#1329):
    re-reading the prefix made reaching 4 MB cost 1 + 2 + 4 = 7 MB. It also
    grows to where the observed bytes-per-row says the target is rather than
    merely doubling (`_next_window`, #2011), and parses the buffer through a
    view of it with one sniff for the whole walk — doubling re-parsed and
    re-sniffed everything buffered so far at every step. A frame
    SHORTER than ``limit`` therefore means the walk reached EOF — the only
    other way out of the loop is ``max_window_bytes`` (#2000): the window is
    NOT allowed to grow past it while there is still more file to read and the
    target row count isn't met yet, whether that is because a single row is
    malformed/unterminated or simply because the rows are legitimately wide —
    either way, silently reading further would be the unbounded whole-object
    walk this function exists to avoid, so it raises a classified
    `FlatFileReadError` instead of a) growing without limit or b) returning a
    partial frame that a caller (e.g. the suite-run sample's ``truncated``
    flag) would then have no way to distinguish from a legitimate EOF.

    The cap bounds the FETCH, not just the decision to grow (#2011): no window is
    requested larger than it. That tightened one case — a cap that is not a whole
    number of doublings of `_CSV_HEAD_BYTES` (128 MiB is; 100,000,000 is not) used
    to let a window overshoot it and then reach EOF, so an object sitting between
    the cap and the next doubling was read in full despite the cap. Such a read is
    now refused, because a bound that only sometimes binds is not a bound.

    ``max_window_bytes <= 0`` (default `RUN_MAX_SCAN_BYTES`, so 0 only via an
    explicit override) disables the check entirely — the walk is then bounded
    only by the object's own size, matching this function's pre-#2000
    behaviour.

    Defaults to ``RUN_MAX_SCAN_BYTES`` (every caller today: the suite-run
    sampled path in `_sampled_frame` and the profiler's `read_csv_projected_sample`
    both need the same guard, not just the one that asked first) — pass
    ``max_window_bytes=None`` explicitly to opt out for a caller that has
    already bounded the read some other way. This reuses the existing
    whole-object scan cap rather than adding a second setting; it now also
    means "the head-window ceiling before a bounded CSV read gives up", which
    is documented here and in the env var reference rather than left implicit.
    """
    if max_window_bytes is _CONFIGURED_CAP:
        max_window_bytes = get_settings().run_max_scan_bytes
    cap = max_window_bytes if max_window_bytes is not None and max_window_bytes > 0 else None
    pin = object_pin(**reader_args)
    size = pin.size
    buffered = bytearray()
    window = _CSV_HEAD_BYTES
    delimiter: str | None = None
    while True:
        span = min(window if cap is None else min(window, cap), size)
        reached_eof = _extend_window(reader_args, buffered, span=span, pin=pin) or span >= size
        if delimiter is None:
            delimiter = sniff_delimiter(bytes(buffered[:_SNIFF_BYTES]))
        frame = _window_frame(
            buffered, limit=limit, reached_eof=reached_eof, usecols=usecols, delimiter=delimiter
        )
        if len(frame) >= limit or reached_eof:
            return frame
        if cap is not None and span >= cap:
            raise FlatFileReadError(
                f"could not reach the requested sample within the {cap:,}-byte "
                "scan cap — the file may have a malformed/unterminated row, or its rows are "
                "wide enough that RUN_MAX_SCAN_BYTES needs raising for this target row count"
            )
        window = _next_window(window, buffered=buffered, rows=len(frame), limit=limit)


def read_csv_projected_sample(
    *,
    conn_type: str,
    config: dict[str, Any],
    path: str,
    secret: str | None,
    rows: int,
    usecols: CsvUseCols = None,
    session: StoreSession | None = None,
) -> Any:
    """The column profiler's bounded CSV read (#2000): the first ``rows`` data
    rows, projected to ``usecols`` at parse time, via the same growing head
    window `read_sampled_dataframe` uses for a suite run — never the whole
    object, which the profiler used to download just to keep a handful of
    columns from its first 100k rows.

    ``RUN_MAX_SCAN_BYTES`` caps the window growth: a target that can't be
    reached within that budget raises a classified `FlatFileReadError`
    (surfaced as `ProfileFailedError` by `profile_file`) instead of silently
    walking the window out to the object's own size — a failure mode the
    profiler could not previously produce for a CSV, since the old
    whole-object read either succeeded or failed on the download itself.
    """
    with _session(session, conn_type=conn_type, config=config, secret=secret) as ses:
        reader_args = _reader_args(
            conn_type=conn_type, config=config, path=path, secret=secret, session=ses
        )
        return _csv_head_frame(reader_args, limit=rows, usecols=usecols)


def read_sampled_dataframe(
    *,
    conn_type: str,
    config: dict[str, Any],
    path: str,
    secret: str | None,
    sample: SampleSpec,
    file_format: str | None = None,
) -> tuple[Any, dict[str, Any]]:
    """A bounded sample of a flat file, plus the record of what was sampled (#595).

    Always probes the object's OWN metadata fresh rather than accepting a
    caller's already-fetched stat — a runner's stat memo can predate this read
    by a whole checks phase, and seeding from it silently bounded a sample (and
    its `total_rows`) to a size the object may have long since grown past
    (#2004). Uniform with `_counted_rows`: the read's whole job is to describe
    the object as it stands now.
    """
    fmt = resolve_format(path, file_format)
    if fmt is None:
        raise ValueError(f"unsupported flat-file format for path {path!r}")
    with StoreSession(conn_type=conn_type, config=config, secret=secret) as session:
        return _sampled_frame(
            _reader_args(
                conn_type=conn_type, config=config, path=path, secret=secret, session=session
            ),
            fmt=fmt,
            path=path,
            sample=sample,
        )


def _sampled_frame(
    reader_args: dict[str, Any], *, fmt: str, path: str, sample: SampleSpec
) -> tuple[Any, dict[str, Any]]:
    """`read_sampled_dataframe`'s body, over an already-open store session."""
    if sample.strategy == SAMPLE_HEAD and fmt == "csv":
        frame = _csv_head_frame(reader_args, limit=sample.rows + 1)
        truncated = len(frame) > sample.rows
        if truncated:
            frame = frame.head(sample.rows)
        # Not truncated implies the walk reached EOF, so the size is known free.
        csv_total = None if truncated else len(frame)
        return frame, sampling_record(
            sample, rows=len(frame), total_rows=csv_total, sampled=truncated
        )

    want_head = sample.strategy == SAMPLE_HEAD
    # A CSV or JSON file has no cheap count, so counting it first meant walking the
    # object twice for one sample; the reservoir draws and counts in the same pass
    # (#1329). Parquet keeps the count — its footer read is not a pass.
    single_pass = not want_head and fmt in ("csv", "json")
    total: int | None = None
    indices: list[int] | None = None
    if not want_head and not single_pass:
        total = row_count(**reader_args, file_format=fmt)
        # `None` = sample covers the whole dataset — read straight through rather
        # than materialise an identity index list (~40 MB at 1.4M rows).
        indices = sample_row_indices(total=total, rows=sample.rows, seed=sample.seed)

    if indices is not None:
        reader_args["session"].pins.pop(path, None)
    batches, schema, arrow_backed, close = _open_batch_stream(reader_args, fmt)
    try:
        if single_pass:
            taken, total = reservoir_sample(batches, rows=sample.rows, seed=sample.seed)
        elif indices is not None:
            taken = take_indices(batches, indices)
        else:
            # `rows + 1` for head (probe row); the counted total for an
            # everything-covering random sample.
            taken = take_head(batches, limit=sample.rows + 1 if want_head else (total or 0))
    finally:
        close()

    read_rows = sum(batch.num_rows for batch in taken)
    if single_pass:
        # `total` is the rows walked in this pass — the population as of the read
        # that produced the sample, not of an earlier counting pass.
        truncated = read_rows < (total or 0)
    elif indices is not None:
        # `total` is set on every path that produces indices.
        assert total is not None
        _require_complete_draw(read_rows, len(indices), path=path, total=total)
        truncated = sample.rows < (total or 0)
    elif want_head:
        truncated = read_rows > sample.rows
        if truncated:
            taken = take_head(taken, limit=sample.rows)
        else:
            # Stream ended inside the probe row: whole file fits, size known free.
            total = read_rows
    else:
        # A random sample that covered the whole dataset: complete, not a sample.
        truncated = False

    frame = batches_to_frame(taken, schema=schema, arrow_backed=arrow_backed)
    return frame, sampling_record(sample, rows=len(frame), total_rows=total, sampled=truncated)


def _require_complete_draw(taken: int, wanted: int, *, path: str, total: int) -> None:
    """Refuse a random sample whose object shrank between count and take (#595 J1)."""
    if taken < wanted:
        raise SamplingDrawError(
            f"{path!r} changed while it was being sampled — only {taken:,} of {wanted:,} "
            f"drawn rows were still present (it held {total:,} when counted). The sample "
            "would be short and skewed while the record still reported the old "
            "population, so DataQ refuses the run rather than report it as "
            "representative; re-run once the file has settled."
        )


class FlatFileReadError(SafeMonitorError, RuntimeError):
    """The object couldn't be downloaded/parsed — reason CLASSIFIED, never echoed."""


class ObjectChangedError(FlatFileReadError):
    """The object was replaced between two range reads of one logical read."""

    def __init__(self, path: str) -> None:
        super().__init__(
            f"{path!r} changed while it was being read: a later range read found a different "
            "version than the one the read started on. DataQ refuses the read rather than "
            "combine bytes from two versions of the file; re-run once the file has settled."
        )


def _is_temporal(series: Any) -> bool:
    """Whether ``series`` holds date/time values, numpy- **or** Arrow-backed."""
    import pandas as pd

    if pd.api.types.is_datetime64_any_dtype(series):
        return True
    arrow_type = getattr(series.dtype, "pyarrow_dtype", None)
    if arrow_type is None:
        return False
    import pyarrow as pa

    return bool(pa.types.is_timestamp(arrow_type) or pa.types.is_date(arrow_type))


def max_timestamp(series: Any, *, column: str) -> Any:
    """The newest timestamp in ``series``, or ``None`` if it holds none (#520)."""
    import pandas as pd

    cleaned = series.dropna()
    if cleaned.empty:
        return None
    if _is_temporal(cleaned):  # numpy- or Arrow-backed; already an instant
        return cleaned.max()
    # Refuse on NUMERIC rather than accept-only-object — the inverted form
    # excluded Arrow-backed timestamps along with the numerics.
    if pd.api.types.is_numeric_dtype(cleaned) or pd.api.types.is_bool_dtype(cleaned):
        raise MonitorConfigError(
            f"freshness column {column!r} is {cleaned.dtype}, not a date/timestamp"
        )
    parsed = pd.to_datetime(cleaned, errors="coerce", utc=True).dropna()
    if len(parsed) * 2 < len(cleaned):
        raise MonitorConfigError(
            f"freshness column {column!r} is mostly not timestamps "
            f"({len(parsed)} of {len(cleaned)} values parsed) — check the column name"
        )
    return parsed.max()


@dataclass(frozen=True)
class FileStat:
    """One metadata call's answer: arrival time, size and version (each ``None`` if absent)."""

    last_modified: datetime | None = None
    size: int | None = None
    version: str | int | None = None


def _head_stat(ses: StoreSession, path: str) -> FileStat:
    """The ONE metadata call behind both `file_stat` and `object_size` (#1330) —
    they asked the same store API for overlapping halves of one answer. A missing
    object raises here; `file_stat` is the caller that maps that to an empty stat.
    """
    if ses.conn_type == "s3":
        head = ses.s3.head_object(Bucket=ses.s3_config.bucket, Key=path)
        return FileStat(
            last_modified=head.get("LastModified"),
            size=head.get("ContentLength"),
            version=head.get("ETag"),
        )
    if ses.conn_type == "gcs":
        blob = ses.gcs_blob(path)
        blob.reload(timeout=_GCS_TIMEOUT)
        return FileStat(last_modified=_gcs_arrival(blob), size=blob.size, version=blob.generation)
    properties = ses.blob(path).get_blob_properties()
    return FileStat(
        last_modified=properties.last_modified,
        size=properties.size,
        version=properties.etag,
    )


def file_stat(
    *,
    conn_type: str,
    config: dict[str, Any],
    path: str,
    secret: str | None,
    session: StoreSession | None = None,
) -> FileStat:
    """The store's metadata for exactly ``path`` (live seam, #520/#595)."""
    with _session(session, conn_type=conn_type, config=config, secret=secret) as ses:
        # `ses.conn_type`, not the parameter: `_session` yields a caller-supplied
        # session as-is, and the store API and its not-found mapping must be
        # chosen off the same source or a missing blob escapes the wrong `except`.
        if ses.conn_type == "s3":
            from botocore.exceptions import ClientError

            try:
                return _head_stat(ses, path)
            except ClientError as exc:
                if exc.response.get("Error", {}).get("Code") in {"404", "NoSuchKey", "NotFound"}:
                    return FileStat()
                raise
        if ses.conn_type == "gcs":
            try:
                return _head_stat(ses, path)
            except Exception as exc:
                if not is_not_found(exc):
                    raise
            # GCS answers a missing bucket with the same 404 as a missing object; a one-object
            # listing (the permission a reader already holds) raises for the bucket, not the file.
            listing = ses.gcs.list_blobs(
                gcs_bucket(ses.gcs, ses.gcs_config), max_results=1, timeout=_GCS_TIMEOUT
            )
            next(iter(listing), None)
            return FileStat()

        from azure.core.exceptions import ResourceNotFoundError

        try:
            return _head_stat(ses, path)
        except ResourceNotFoundError:
            return FileStat()


class FlatFileCheckRunner:
    """`CheckRunner` for flat files — loads the file into pandas, runs GX on it."""

    supported_monitor_kinds: ClassVar[frozenset[str]] = frozenset({FRESHNESS, VOLUME, AGGREGATE})

    def __init__(
        self,
        *,
        conn_type: str,
        config: dict[str, Any],
        secret: str | None,
        sampling: SampleSpec | None = None,
        file_format: str | None = None,
    ) -> None:
        self._conn_type = conn_type
        self._config = config
        self._secret = secret
        self._sampling = sampling
        #: The suite target's explicit format; None = from each path's extension (#2243).
        self._file_format = file_format
        #: Per-path metadata memo (#595) — the guard can be reached twice per phase.
        self._stats: dict[str, FileStat] = {}

    def _begin_phase(self) -> None:
        """Drop the stat memo, so this phase probes the object as it stands now (#2007)."""
        self._stats.clear()

    def _stat(self, path: str) -> FileStat:
        """`file_stat` for ``path``, once per RUN PHASE — never across two (#2007).

        The rule: no decision about *now* — arrival-time freshness, a byte-cap
        verdict — may read a probe taken in an earlier phase, so every phase
        that can follow another opens with `_begin_phase`. Within one phase the
        establishment probe's answer IS shared, which is what keeps the scan
        guardrail free of a second call.

        `run_service` drives ONE runner through `run_checks` and then, when the
        suite holds monitor-kind checks, `run_monitors`. Before #2007 a
        runner-lifetime memo answered that second phase with the object as it
        stood before the first: an `arrived_at` from before the write that
        actually landed, and a byte-cap verdict on a size the object had already
        grown past. `run_checks` never runs second — asserted in
        `test_run_outcomes_drives_checks_before_monitors_on_one_runner`, since
        reordering the phases would silently reinstate the bug — so its own guard
        establishes the memo and has nothing stale to inherit.
        """
        stat = self._stats.get(path)
        if stat is None:
            stat = file_stat(
                conn_type=self._conn_type, config=self._config, path=path, secret=self._secret
            )
            self._stats[path] = stat
        return stat

    def _guard_object_size(self, path: str) -> None:
        """Refuse a full-object read exceeding ``RUN_MAX_SCAN_BYTES`` (#595).

        Re-probing within the phase is prevented by `_stat`'s memo alone (#1330)
        — a second don't-re-probe mechanism beside it was one too many. The memo
        never crosses a phase boundary, so the size weighed here is the object's
        as of this phase, not an earlier one's (#2007).
        """
        cap = get_settings().run_max_scan_bytes
        if cap <= 0:
            return
        size = self._stat(path).size
        if size is not None:
            enforce_byte_cap(size, cap=cap, target=f"file {path!r}")

    def _counted_rows(self, path: str) -> int:
        """`row_count` over one store session (#1329) — the CSV walk behind a volume
        monitor is many range reads, not one download. Deliberately NOT seeded with
        the runner's stat: the count is the one number whose job is to be current.
        """
        with StoreSession(
            conn_type=self._conn_type, config=self._config, secret=self._secret
        ) as session:
            return row_count(
                conn_type=self._conn_type,
                config=self._config,
                path=path,
                secret=self._secret,
                session=session,
                file_format=self._file_format,
            )

    def _load_frame(self, path: str) -> tuple[Any, dict[str, Any] | None]:
        """The frame the checks run against, plus its sampling record (or ``None``)."""
        if self._sampling is not None:
            enforce_sample_cap(self._sampling, cap=get_settings().run_max_scan_rows)
            return read_sampled_dataframe(
                conn_type=self._conn_type,
                config=self._config,
                path=path,
                secret=self._secret,
                sample=self._sampling,
                file_format=self._file_format,
            )
        self._guard_object_size(path)
        frame = read_dataframe(
            conn_type=self._conn_type,
            config=self._config,
            path=path,
            secret=self._secret,
            file_format=self._file_format,
        )
        return frame, None

    def run_monitors(
        self, *, table: str, schema: str | None, monitors: list[MonitorSpec]
    ) -> list[CheckOutcome]:
        """Evaluate freshness/volume monitors on a flat file — no SQL (#520)."""
        # Establishment probe — fails loudly before the per-monitor loop; also
        # carries the size, so the scan guardrail costs no second call (#595).
        # Fresh for this phase (#2007): both decisions it feeds are about now.
        self._begin_phase()
        stat = self._stat(table)
        arrived_at = stat.last_modified
        # One-slot memo of the READ ATTEMPT, failures included — otherwise each monitor retries the
        # download and outcomes diverge within one run.
        attempt: list[Any] = []
        counted: list[Any] = []

        def _memoized(memo: list[Any], read: Any) -> Any:
            if not memo:
                try:
                    memo.append(read())
                except Exception as exc:
                    # Classified, never echoed — the message persists to results/
                    # UI/alerts/MCP and SDK errors have carried credentials (#828).
                    log.warning(
                        "flatfile_monitor_read_failed",
                        connection_type=self._conn_type,
                        error_type=type(exc).__name__,
                    )
                    memo.append(
                        exc
                        if isinstance(exc, ObjectChangedError)
                        else FlatFileReadError(f"could not read {table!r} from the store")
                    )
            if isinstance(memo[0], FlatFileReadError):
                raise memo[0]
            return memo[0]

        def dataframe() -> Any:
            # Guardrail raised OUTSIDE `_memoized` — its except would fold the actionable over-cap
            # message into the vague FlatFileReadError.
            self._guard_object_size(table)
            return _memoized(
                attempt,
                lambda: read_dataframe(
                    conn_type=self._conn_type,
                    config=self._config,
                    path=table,
                    secret=self._secret,
                    file_format=self._file_format,
                    columns=wanted_columns,
                ),
            )

        def _frame_column(spec: MonitorSpec) -> str | None:
            try:
                if spec.kind == AGGREGATE:
                    return aggregate_params(spec.config).column
                if spec.kind == FRESHNESS:
                    return freshness_column(spec.config)
            except MonitorConfigError:
                # A malformed config must error inside run_monitor_specs' per-monitor
                # guard — escaping here would fail the whole run.
                pass
            return None

        wanted_columns = {column for column in map(_frame_column, monitors) if column is not None}

        def rows() -> int:
            # Volume reads off a frame something else pulls anyway; a Parquet projection
            # keeps every row even when it matched no column.
            if wanted_columns:
                return len(dataframe())
            # Memoized like the frame: no per-monitor re-scans or read retries.
            return int(_memoized(counted, lambda: self._counted_rows(table)))

        def scalar_for(spec: MonitorSpec) -> Any:
            if spec.kind == VOLUME:
                return rows()
            if spec.kind == AGGREGATE:
                params = aggregate_params(spec.config)
                df = dataframe()
                if params.column not in df.columns:
                    raise MonitorConfigError(
                        f"aggregate column {params.column!r} is not in {table!r}"
                    )
                return aggregate_of_series(
                    df[params.column], params.aggregate, source=params.source
                )
            column = freshness_column(spec.config)
            if column is None:
                return arrived_at
            df = dataframe()
            if column not in df.columns:
                raise MonitorConfigError(f"freshness column {column!r} is not in {table!r}")
            # None (all-null column) routes to "can't be assessed", not age zero.
            return max_timestamp(df[column], column=column)

        return run_monitor_specs(scalar_for, monitors=monitors, now=datetime.now(UTC))

    def run_checks(
        self,
        *,
        table: str,
        schema: str | None,
        checks: list[CheckSpec],
        index_columns: list[str] | None = None,
    ) -> SuiteOutcome:
        # Row-count expectations against a sampled frame measure the SAMPLE
        # (#595 C6) — refused per check, only when sampling is on.
        refused: dict[int, CheckOutcome] = {}
        runnable = list(range(len(checks)))
        if self._sampling is not None:
            runnable, refused = split_row_count_checks(checks)

        df, sampling = self._load_frame(table)
        with ephemeral_gx_context() as context:
            asset = context.data_sources.add_pandas(name="flatfile").add_dataframe_asset(
                name="file"
            )
            # Batch arrives via batch_parameters; ephemeral context makes fixed names safe.
            batch_definition = asset.add_batch_definition_whole_dataframe(name="whole_dataframe")
            outcome = run_expectations(
                context,
                batch_definition=batch_definition,
                checks=[checks[i] for i in runnable],
                name="suite-flatfile",
                batch_parameters={"dataframe": df},
                index_columns=index_columns,
            )
        # Stamped on every outcome (#595). REFUSALS deliberately unstamped — the
        # record describes a read and a refused check performed none.
        stamped = stamp_sampling(outcome, sampling)
        if not refused:
            return stamped
        merged = merge_by_position(
            len(checks), (runnable, stamped.checks), (list(refused), list(refused.values()))
        )
        return SuiteOutcome(success=False, checks=merged)


# ───────────────────────── batch resolution ────────────────────────
# Batch pattern = regex whose FIRST capture group is the batch key; `latest`
# takes the greatest key, `specific` a named one. Resolution is pure; only the
# object listing is a live seam.


class BatchNotFoundError(ValueError):
    """No file matched the batch pattern (or the requested specific batch)."""


@dataclass(frozen=True)
class FileRef:
    """A listed object: its full key/blob path and last-modified time (if any)."""

    path: str
    last_modified: datetime | None = None


class BatchListingTooLargeError(ValueError):
    """The batch prefix lists more objects than resolution will scan (#943)."""


def _most_recent(files: list[FileRef]) -> str:
    """Path of the most recently modified file (ties broken by path; `files` non-empty)."""
    return max(files, key=lambda f: (f.last_modified or _MIN_DT, f.path)).path


def _rank(file: FileRef) -> tuple[datetime, str]:
    """Recency ordering key — the streaming equivalent of `_most_recent`'s."""
    return (file.last_modified or _MIN_DT, file.path)


def resolve_batch(
    files: Iterable[FileRef], *, pattern: str, strategy: str = "latest", batch: str | None = None
) -> str:
    """Pick one file's path from `files` per the batch `pattern` + `strategy`."""
    try:
        compiled = re.compile(pattern)
    except re.error as exc:
        raise ValueError(f"invalid batch pattern {pattern!r}: {exc}") from exc

    saw_match = False
    best_keyed: tuple[str, str] | None = None  # (batch key, path)
    best_recent: tuple[datetime, str] | None = None  # over ALL matches
    best_of_batch: tuple[datetime, str] | None = None  # over `specific` hits

    for file in files:
        match = compiled.search(file.path)
        if match is None:
            continue
        saw_match = True
        # An optional group that didn't participate (`None`) has no key — falls
        # to modified-time ordering rather than comparing None vs str.
        key = match.group(1) if match.groups() else None
        rank = _rank(file)
        if key is not None and (best_keyed is None or key > best_keyed[0]):
            best_keyed = (key, file.path)
        if best_recent is None or rank > best_recent:
            best_recent = rank
        if key is not None and key == batch and (best_of_batch is None or rank > best_of_batch):
            best_of_batch = rank

    # Order preserved: "nothing matched" reports before an invalid strategy.
    if not saw_match:
        raise BatchNotFoundError(f"no files matched batch pattern {pattern!r}")

    if strategy == "specific":
        if batch is None:
            raise ValueError("strategy 'specific' requires a batch key")
        if best_of_batch is None:
            raise BatchNotFoundError(f"no file for batch {batch!r} under pattern {pattern!r}")
        return best_of_batch[1]

    if strategy != "latest":
        raise ValueError(f"unknown batch strategy {strategy!r}")

    if best_keyed is not None:
        return best_keyed[1]
    # `saw_match` guarantees at least one match, so this is never None here.
    return best_recent[1] if best_recent else ""


def iter_files(
    *, conn_type: str, config: dict[str, Any], prefix: str, secret: str | None
) -> Generator[FileRef]:
    """Stream objects/blobs under `prefix` (live seam, generator — #943)."""
    if conn_type == "s3":
        cfg = S3Config.model_validate(config)
        paginator = _s3_client(cfg, _require_secret(secret, conn_type)).get_paginator(
            "list_objects_v2"
        )
        for page in paginator.paginate(Bucket=cfg.bucket, Prefix=prefix):
            for obj in page.get("Contents", []):
                yield FileRef(path=obj["Key"], last_modified=obj.get("LastModified"))
        return
    if conn_type == "gcs":
        gcfg = GcsConfig.model_validate(config)
        client_gs = _gcs_client(gcfg, secret)
        try:
            # A lazy page iterator: the listing streams, it is never held whole (#943).
            bucket = gcs_bucket(client_gs, gcfg)
            for blob in client_gs.list_blobs(bucket, prefix=prefix, timeout=_GCS_TIMEOUT):
                yield FileRef(path=blob.name, last_modified=_gcs_arrival(blob))
        finally:
            client_gs.close()
        return

    acfg = AdlsConfig.model_validate(config)
    client_az = _blob_service(acfg, _require_secret(secret, conn_type))
    try:
        container = client_az.get_container_client(acfg.container)
        for blob in container.list_blobs(name_starts_with=prefix):
            yield FileRef(path=blob.name, last_modified=getattr(blob, "last_modified", None))
    finally:
        client_az.close()


def list_files(
    *, conn_type: str, config: dict[str, Any], prefix: str, secret: str | None
) -> list[FileRef]:
    """The whole listing under `prefix` as a list (live seam); batch resolution
    uses `iter_files` instead (#943).
    """
    return list(iter_files(conn_type=conn_type, config=config, prefix=prefix, secret=secret))


# ── interactive browse (#466) ───────────────────────────────────────
# One delimited listing page: the immediate "folders" and objects under a prefix, capped at
# `limit` entries. A single bounded request, never a walk — the API threadpool calls it.


@dataclass(frozen=True)
class BrowseFile:
    """An object directly under the browsed prefix."""

    path: str
    size: int | None
    last_modified: datetime | None


@dataclass(frozen=True)
class DirectoryListing:
    """One level of a flat-file store. ``truncated`` means more entries exist under the prefix
    than were returned, so the level is incomplete — never "this is everything".
    """

    folders: list[str]
    files: list[BrowseFile]
    truncated: bool


def _cap(
    folders: list[str], files: list[BrowseFile], *, limit: int, more: bool
) -> DirectoryListing:
    """Merge-order the two lists the way the store listed them and keep the first ``limit``."""
    # A folder marker / HNS directory blob shares its name with a folder prefix; show it once.
    folder_names = {f.rstrip("/") for f in folders}
    files = [f for f in files if f.path.rstrip("/") not in folder_names]
    merged: list[tuple[str, str | BrowseFile]] = [(f, f) for f in folders]
    merged += [(f.path, f) for f in files]
    merged.sort(key=lambda item: item[0])
    kept = merged[:limit]
    return DirectoryListing(
        folders=[entry for _, entry in kept if isinstance(entry, str)],
        files=[entry for _, entry in kept if isinstance(entry, BrowseFile)],
        truncated=more or len(merged) > limit,
    )


def list_directory(
    *, conn_type: str, config: dict[str, Any], prefix: str, secret: str | None, limit: int
) -> DirectoryListing:
    """The folders and files immediately under ``prefix`` (live seam, one bounded page)."""
    if conn_type == "s3":
        cfg = S3Config.model_validate(config)
        page = _s3_client(cfg, _require_secret(secret, conn_type)).list_objects_v2(
            Bucket=cfg.bucket, Prefix=prefix, Delimiter="/", MaxKeys=limit + 1
        )
        folders = [p["Prefix"] for p in page.get("CommonPrefixes", []) if p.get("Prefix")]
        files = [
            BrowseFile(path=o["Key"], size=o.get("Size"), last_modified=o.get("LastModified"))
            for o in page.get("Contents", [])
            if o.get("Key") and o["Key"] != prefix  # the prefix's own folder marker
        ]
        return _cap(folders, files, limit=limit, more=bool(page.get("IsTruncated")))
    if conn_type == "gcs":
        gcfg = GcsConfig.model_validate(config)
        client_gs = _gcs_client(gcfg, secret)
        try:
            listing = client_gs.list_blobs(
                gcs_bucket(client_gs, gcfg),
                prefix=prefix,
                delimiter="/",
                page_size=limit + 1,
                timeout=_GCS_TIMEOUT,
            )
            # Exactly one page: iterating the listing would follow page tokens through the whole
            # level. Its prefixes are populated as the page is read.
            page = next(iter(listing.pages), None)
            files = [
                BrowseFile(path=blob.name, size=blob.size, last_modified=_gcs_arrival(blob))
                for blob in (page or ())
                if blob.name != prefix  # the prefix's own folder marker
            ]
            folders = sorted(listing.prefixes)
            more = listing.next_page_token is not None or len(files) + len(folders) > limit
            return _cap(folders, files, limit=limit, more=more)
        finally:
            client_gs.close()

    from azure.storage.blob import BlobPrefix

    acfg = AdlsConfig.model_validate(config)
    client_az = _blob_service(acfg, _require_secret(secret, conn_type))
    try:
        container = client_az.get_container_client(acfg.container)
        walk = container.walk_blobs(
            name_starts_with=prefix or None, delimiter="/", results_per_page=limit + 1
        )
        folders = []
        files = []
        kept = 0
        # Truncation counts KEPT entries: the prefix's own placeholder blob and an HNS
        # directory blob (listed as `a/b` just before its `a/b/` prefix) are dropped, so a raw
        # item count would report a complete level as truncated. The raw bound stays finite —
        # at most one placeholder plus one duplicate per folder.
        for item in islice(walk, 2 * limit + 3):
            if isinstance(item, BlobPrefix):
                if files and files[-1].path == item.name.rstrip("/"):
                    files.pop()
                    kept -= 1
                folders.append(item.name)
            elif item.name != prefix:
                files.append(
                    BrowseFile(
                        path=item.name,
                        size=getattr(item, "size", None),
                        last_modified=getattr(item, "last_modified", None),
                    )
                )
            else:
                continue
            kept += 1
            if kept > limit:
                break
        return _cap(folders, files, limit=limit, more=kept > limit)
    finally:
        client_az.close()


#: Soft limit makes the listing cost visible (#839); hard limit refuses — a
#: partial scan can't answer, since ascending listings put the newest key last.
_BATCH_LISTING_WARN_AT = 50_000
_BATCH_LISTING_MAX = 500_000


def _counted(files: Iterable[FileRef], *, prefix: str, limit: int) -> Iterator[FileRef]:
    """Pass `files` through, refusing past `limit` objects."""
    for index, file in enumerate(files, start=1):
        if index > limit:
            log.error("flatfile_batch_listing_too_large", scanned=index - 1, limit=limit)
            raise BatchListingTooLargeError(
                f"batch prefix {prefix!r} lists more than {limit} objects; narrow the "
                "prefix (e.g. add a year/month segment) so resolution stays bounded"
            )
        yield file


def resolve_batch_file(
    *,
    conn_type: str,
    config: dict[str, Any],
    secret: str | None,
    prefix: str,
    pattern: str,
    strategy: str = "latest",
    batch: str | None = None,
) -> str:
    """Stream the listing under `prefix` and resolve the batch file path (#943)."""
    scanned = 0

    def _tally(files: Iterable[FileRef]) -> Iterator[FileRef]:
        nonlocal scanned
        for file in files:
            scanned += 1
            yield file

    stream = iter_files(conn_type=conn_type, config=config, prefix=prefix, secret=secret)
    try:
        with closing(stream):
            return resolve_batch(
                _tally(_counted(stream, prefix=prefix, limit=_BATCH_LISTING_MAX)),
                pattern=pattern,
                strategy=strategy,
                batch=batch,
            )
    finally:
        # Only when large but answered — a refused listing already logged its error.
        if _BATCH_LISTING_WARN_AT <= scanned < _BATCH_LISTING_MAX:
            log.warning("flatfile_batch_listing_large", scanned=scanned, conn_type=conn_type)


# ── preview-time listing budget (#1243) ─────────────────────────────
# `resolve_batch_file` above backs the RUN path (Celery worker) and keeps
# `_BATCH_LISTING_MAX` untouched. The preview endpoint runs synchronously in the
# API process's threadpool, so it needs its own, much smaller budget on both
# object count AND wall clock — an author typing into a broad prefix must not be
# able to pin an API thread. When the budget runs out first, the scan stops
# without raising: a preview is a hint, so "here's what the first N objects
# said" is an honest, useful answer (mirrors the #1105 asset-truncation shape),
# not an error.


@dataclass
class BatchPreviewResult:
    """Outcome of a budget-bounded preview scan. ``truncated`` means the object
    or wall-clock budget was hit before the listing was exhausted — ``path`` is
    then the best match seen so far (or ``None``), never a guarantee that a
    later, unscanned object wouldn't have won instead.
    """

    path: str | None
    scanned: int
    truncated: bool


@dataclass
class _Budget:
    """Mutable counters the bounded generator updates as it runs, read back by
    the caller once iteration stops (a generator can't return extra values).
    """

    max_objects: int
    max_seconds: float
    scanned: int = 0
    truncated: bool = False


def _budget_bounded(files: Iterable[FileRef], budget: _Budget) -> Iterator[FileRef]:
    """Yield from `files`, stopping (without raising) once either budget is hit.

    The clock starts at the first listed object, so it bounds the SCAN, not client setup: an
    Entra token fetch (service-principal auth, #1680) alone can outlast the budget, which
    would otherwise truncate every preview before its first object.
    """
    deadline: float | None = None
    for file in files:
        now = time.monotonic()
        if deadline is None:
            deadline = now + budget.max_seconds
        if budget.scanned >= budget.max_objects or now >= deadline:
            budget.truncated = True
            return
        budget.scanned += 1
        yield file


def resolve_batch_file_preview(
    *,
    conn_type: str,
    config: dict[str, Any],
    secret: str | None,
    prefix: str,
    pattern: str,
    strategy: str = "latest",
    batch: str | None = None,
    max_objects: int,
    max_seconds: float,
) -> BatchPreviewResult:
    """Preview-only counterpart to `resolve_batch_file`: bounded scan, honest
    partial answer instead of `BatchListingTooLargeError` (#1243).
    """
    budget = _Budget(max_objects=max_objects, max_seconds=max_seconds)
    stream = iter_files(conn_type=conn_type, config=config, prefix=prefix, secret=secret)
    with closing(stream):
        try:
            path = resolve_batch(
                _budget_bounded(stream, budget), pattern=pattern, strategy=strategy, batch=batch
            )
        except BatchNotFoundError:
            path = None
    return BatchPreviewResult(path=path, scanned=budget.scanned, truncated=budget.truncated)
