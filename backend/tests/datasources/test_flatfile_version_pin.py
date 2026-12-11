"""Range reads of one object are pinned to the version the read started on.

The fakes sit at the SDK client boundary (`_s3_client`, `_blob_service`, `_gcs_client`), take the
precondition under the SDK's own parameter name and answer a mismatch with the exception that
SDK raises for a 412, so `read_range`, `RangeReader` and the error mapping run for real.
"""

from __future__ import annotations

import io
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from backend.app.core.errors import SafeMonitorError
from backend.app.datasources import flatfile
from backend.app.datasources.base import MonitorSpec, SampleSpec

_LANDED = datetime(2026, 6, 29, 0, 0, tzinfo=UTC)
_S3_CONFIG = {"bucket": "raw", "region": "us-west-2", "access_key_id": "AKIAX"}
_ADLS_CONFIG = {"account_url": "https://acct.blob.core.windows.net", "container": "raw"}
_GCS_CONFIG = {"bucket": "raw", "auth_type": "service_account_key"}
_CONFIGS = {"s3": _S3_CONFIG, "adls_gen2": _ADLS_CONFIG, "gcs": _GCS_CONFIG}


class _Object:
    """One stored object whose version moves on every overwrite, like a real store's."""

    def __init__(self, content: bytes, *, versioned: bool = True) -> None:
        self.content = content
        self.generation = 1
        self.versioned = versioned
        self.gets: list[dict[str, Any]] = []
        #: Called after each range GET with the number of GETs served so far.
        self.after_get: Callable[[int], None] = lambda _n: None

    def overwrite(self, content: bytes) -> None:
        self.content = content
        self.generation += 1

    @property
    def etag(self) -> str:
        return f'"etag-{self.generation}"'

    def serve(self, start: int, end_inclusive: int, condition: dict[str, Any]) -> bytes:
        self.gets.append({"start": start, "end": end_inclusive, **condition})
        data = self.content[start : end_inclusive + 1]
        self.after_get(len(self.gets))
        return data


# ── SDK-boundary fakes ───────────────────────────────────────────────────────


def _s3_412() -> Exception:
    from botocore.exceptions import ClientError

    error: Exception = ClientError(
        {
            "Error": {
                "Code": "PreconditionFailed",
                "Message": "At least one of the pre-conditions you specified did not hold",
            },
            "ResponseMetadata": {"HTTPStatusCode": 412},
        },
        "GetObject",
    )
    return error


class _S3Client:
    def __init__(self, obj: _Object) -> None:
        self._obj = obj

    def head_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:  # noqa: N803 — boto3
        head = {"ContentLength": len(self._obj.content), "LastModified": _LANDED}
        if self._obj.versioned:
            head["ETag"] = self._obj.etag
        return head

    def get_object(
        self, *, Bucket: str, Key: str, Range: str, IfMatch: str | None = None  # noqa: N803
    ) -> dict[str, Any]:
        if IfMatch is not None and IfMatch != self._obj.etag:
            raise _s3_412()
        first, last = Range.removeprefix("bytes=").split("-")
        condition = {} if IfMatch is None else {"IfMatch": IfMatch}
        return {"Body": io.BytesIO(self._obj.serve(int(first), int(last), condition))}

    def close(self) -> None:
        pass


def _adls_412() -> Exception:
    import requests
    from azure.core.exceptions import ResourceModifiedError
    from azure.core.pipeline.transport import RequestsTransportResponse
    from azure.core.rest import HttpRequest

    raw = requests.Response()
    raw.status_code = 412
    raw.reason = "The condition specified using HTTP conditional header(s) is not met."
    raw.headers["x-ms-error-code"] = "ConditionNotMet"
    error: Exception = ResourceModifiedError(
        response=RequestsTransportResponse(HttpRequest("GET", "https://acct/raw/x"), raw)
    )
    return error


class _AdlsService:
    def __init__(self, obj: _Object) -> None:
        self._obj = obj

    def get_blob_client(self, *, container: str, blob: str) -> Any:
        from azure.core import MatchConditions
        from azure.storage.blob import BlobProperties

        obj = self._obj

        class _Blob:
            def get_blob_properties(self) -> Any:
                props = BlobProperties()
                props.size = len(obj.content)
                props.last_modified = _LANDED
                props.etag = obj.etag if obj.versioned else None
                return props

            def download_blob(
                self,
                offset: int | None = None,
                length: int | None = None,
                *,
                etag: str | None = None,
                match_condition: MatchConditions | None = None,
            ) -> Any:
                if match_condition is MatchConditions.IfNotModified and etag != obj.etag:
                    raise _adls_412()
                start = offset or 0
                end = start + (length or len(obj.content)) - 1
                condition = {} if etag is None else {"etag": etag, "match": match_condition}
                data = obj.serve(start, end, condition)
                return type("_Downloader", (), {"readall": lambda _self: data})()

        return _Blob()

    def close(self) -> None:
        pass


class _GcsBlob:
    def __init__(self, obj: _Object) -> None:
        self._obj = obj
        self.size: int | None = None
        self.generation: int | None = None
        self.updated = self.time_created = _LANDED

    def reload(self, **_kwargs: Any) -> None:
        self.size = len(self._obj.content)
        self.generation = self._obj.generation if self._obj.versioned else None

    def download_as_bytes(
        self,
        *,
        start: int,
        end: int,
        timeout: Any = None,
        if_generation_match: int | None = None,
    ) -> bytes:
        from google.api_core.exceptions import PreconditionFailed

        if if_generation_match is not None and if_generation_match != self._obj.generation:
            raise PreconditionFailed("412 GET …/o/x: At least one of the pre-conditions failed.")
        condition = (
            {} if if_generation_match is None else {"if_generation_match": if_generation_match}
        )
        return self._obj.serve(start, end, condition)


class _GcsClient:
    def __init__(self, obj: _Object) -> None:
        self._obj = obj

    def bucket(self, name: str, user_project: str | None = None) -> Any:
        obj = self._obj

        class _Bucket:
            def blob(self, path: str) -> _GcsBlob:
                return _GcsBlob(obj)

        return _Bucket()

    def close(self) -> None:
        pass


def _store(monkeypatch: pytest.MonkeyPatch, conn_type: str, obj: _Object) -> None:
    if conn_type == "s3":
        monkeypatch.setattr(flatfile, "_s3_client", lambda _cfg, _secret: _S3Client(obj))
    elif conn_type == "adls_gen2":
        monkeypatch.setattr(flatfile, "_blob_service", lambda _cfg, _secret: _AdlsService(obj))
    else:
        monkeypatch.setattr(flatfile, "_gcs_client", lambda _cfg, _secret: _GcsClient(obj))


_STORES = pytest.mark.parametrize("conn_type", ["s3", "adls_gen2", "gcs"])


# ── content ──────────────────────────────────────────────────────────────────

_ROWS = 40_000


def _parquet(scale: int) -> bytes:
    """Fixed-width, uncompressed, unencoded columns: two versions differing only in their
    values lay out byte for byte the same, the case where an unpinned read mixes them and
    returns plausible numbers instead of a decode error."""
    table = pa.table(
        {
            "id": pa.array(range(_ROWS), pa.int64()),
            "amount": pa.array([i * scale for i in range(_ROWS)], pa.int64()),
        }
    )
    sink = io.BytesIO()
    pq.write_table(
        table,
        sink,
        compression="none",
        use_dictionary=False,
        write_statistics=False,
        row_group_size=_ROWS // 4,
    )
    return sink.getvalue()


def _read_amounts(conn_type: str) -> Any:
    return flatfile.read_dataframe(
        conn_type=conn_type,
        config=_CONFIGS[conn_type],
        path="raw/orders.parquet",
        secret="s",
        columns=["amount"],
    )


# ── the overwrite-mid-read race ──────────────────────────────────────────────


def test_the_two_parquet_versions_really_share_one_layout() -> None:
    """The race test below is only sharp if the swap is undetectable by the bytes alone."""
    first, second = _parquet(1), _parquet(2)
    assert first != second and len(first) == len(second)
    assert pq.ParquetFile(io.BytesIO(first)).metadata.to_dict() == (
        pq.ParquetFile(io.BytesIO(second)).metadata.to_dict()
    )
    assert len(first) > 2 * flatfile.RangeReader._CHUNK  # footer and chunks are separate GETs


@_STORES
def test_a_parquet_overwritten_between_the_footer_and_a_chunk_read_is_refused(
    monkeypatch: pytest.MonkeyPatch, conn_type: str
) -> None:
    obj = _Object(_parquet(1))
    _store(monkeypatch, conn_type, obj)
    replacement = _parquet(2)

    def _overwrite_after_the_footer(served: int) -> None:
        if served == 1:
            obj.overwrite(replacement)

    obj.after_get = _overwrite_after_the_footer

    with pytest.raises(flatfile.ObjectChangedError, match="changed while it was being read"):
        _read_amounts(conn_type)
    assert len(obj.gets) == 1  # the conditional GET after the swap was refused, not served


@_STORES
def test_every_range_get_carries_the_version_the_size_came_with(
    monkeypatch: pytest.MonkeyPatch, conn_type: str
) -> None:
    obj = _Object(_parquet(3))
    _store(monkeypatch, conn_type, obj)

    frame = _read_amounts(conn_type)

    assert frame["amount"].tolist() == [i * 3 for i in range(_ROWS)]
    assert len(obj.gets) >= 2
    expected: dict[str, dict[str, Any]] = {
        "s3": {"IfMatch": '"etag-1"'},
        "gcs": {"if_generation_match": 1},
    }
    for get in obj.gets:
        if conn_type == "adls_gen2":
            from azure.core import MatchConditions

            assert (get["etag"], get["match"]) == ('"etag-1"', MatchConditions.IfNotModified)
        else:
            assert {k: get[k] for k in expected[conn_type]} == expected[conn_type]


@_STORES
def test_a_streamed_csv_count_overwritten_mid_walk_is_refused(
    monkeypatch: pytest.MonkeyPatch, conn_type: str
) -> None:
    rows = b"".join(b"%d,%d\n" % (i, i) for i in range(400_000))
    obj = _Object(b"id,amount\n" + rows)
    _store(monkeypatch, conn_type, obj)
    assert len(obj.content) > 2 * 1024 * 1024

    def _append_after_first_window(served: int) -> None:
        if served == 1:
            obj.overwrite(obj.content + rows)

    obj.after_get = _append_after_first_window
    reader = flatfile.RangeReader(
        conn_type=conn_type, config=_CONFIGS[conn_type], path="raw/o.csv", secret="s", chunk=1 << 20
    )
    with reader, pytest.raises(flatfile.ObjectChangedError):
        while reader.read(1 << 20):
            pass


@_STORES
def test_a_csv_head_window_grown_across_an_overwrite_is_refused(
    monkeypatch: pytest.MonkeyPatch, conn_type: str
) -> None:
    """The head walk grows its window in several GETs off one size — the sibling of
    `RangeReader` that reads without it."""
    rows = b"".join(b"%d,%d\n" % (i, i) for i in range(300_000))
    obj = _Object(b"id,amount\n" + rows)
    _store(monkeypatch, conn_type, obj)

    def _overwrite_after_first_window(served: int) -> None:
        if served == 1:
            obj.overwrite(b"id,amount\n" + rows.replace(b",", b";"))

    obj.after_get = _overwrite_after_first_window
    with pytest.raises(flatfile.ObjectChangedError):
        flatfile.read_sampled_dataframe(
            conn_type=conn_type,
            config=_CONFIGS[conn_type],
            path="raw/o.csv",
            secret="s",
            sample=SampleSpec(strategy="head", rows=250_000),
        )


# ── short reads ──────────────────────────────────────────────────────────────


@_STORES
def test_a_short_read_on_a_store_with_no_version_is_refused_not_resized(
    monkeypatch: pytest.MonkeyPatch, conn_type: str
) -> None:
    """Without an ETag or generation there is nothing to make the GET conditional on, so the
    only evidence of a swap is a window shorter than the size the read started with."""
    obj = _Object(b"x" * (1 << 20), versioned=False)
    _store(monkeypatch, conn_type, obj)
    reader = flatfile.RangeReader(
        conn_type=conn_type, config=_CONFIGS[conn_type], path="raw/o.bin", secret="s", chunk=1 << 18
    )
    with reader:
        assert len(reader.read(1 << 18)) == 1 << 18
        obj.overwrite(b"y" * (300 * 1024))
        with pytest.raises(flatfile.ObjectChangedError):
            reader.read(1 << 18)
        assert reader.seek(0, io.SEEK_END) == 1 << 20  # never resized to the new object
    assert all(set(get) == {"start", "end"} for get in obj.gets)  # no precondition to send


def test_a_short_read_is_refused_even_when_the_version_matched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A store that honours the precondition but still answers short is not trusted either."""
    obj = _Object(b"z" * 4096)
    _store(monkeypatch, "s3", obj)
    real_serve = obj.serve
    monkeypatch.setattr(
        obj, "serve", lambda start, end, condition: real_serve(start, end, condition)[:-1]
    )

    reader = flatfile.RangeReader(conn_type="s3", config=_S3_CONFIG, path="raw/o.bin", secret="s")
    with reader, pytest.raises(flatfile.ObjectChangedError):
        reader.read()


# ── what is and isn't the race ───────────────────────────────────────────────


@_STORES
def test_an_unchanged_object_read_in_many_windows_is_untouched(
    monkeypatch: pytest.MonkeyPatch, conn_type: str
) -> None:
    content = bytes(range(256)) * 4096
    obj = _Object(content)
    _store(monkeypatch, conn_type, obj)
    reader = flatfile.RangeReader(
        conn_type=conn_type, config=_CONFIGS[conn_type], path="raw/o.bin", secret="s", chunk=1 << 16
    )
    with reader:
        assert reader.read() == content
    assert reader.requests == 1  # one GET for the whole remaining span


def test_a_non_412_error_on_a_pinned_get_is_not_reported_as_a_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from botocore.exceptions import ClientError

    obj = _Object(b"a" * 1024)
    _store(monkeypatch, "s3", obj)
    denied = ClientError(
        {"Error": {"Code": "AccessDenied"}, "ResponseMetadata": {"HTTPStatusCode": 403}},
        "GetObject",
    )

    def _deny(*_a: Any) -> bytes:
        raise denied

    monkeypatch.setattr(obj, "serve", _deny)
    reader = flatfile.RangeReader(conn_type="s3", config=_S3_CONFIG, path="raw/o.bin", secret="s")
    with reader, pytest.raises(ClientError) as raised:
        reader.read()
    assert raised.value is denied


def test_an_unpinned_412_is_not_reported_as_a_change(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only a GET DataQ made conditional can have failed because the object changed."""
    obj = _Object(b"a" * 1024)
    _store(monkeypatch, "s3", obj)

    def _refuse(*_a: Any) -> bytes:
        raise _s3_412()

    monkeypatch.setattr(obj, "serve", _refuse)
    from botocore.exceptions import ClientError

    with pytest.raises(ClientError):
        flatfile.read_range(
            conn_type="s3", config=_S3_CONFIG, path="raw/o.bin", secret="s", start=0, length=10
        )


def test_the_change_error_is_a_safe_classified_read_error() -> None:
    exc = flatfile.ObjectChangedError("raw/orders.parquet")
    assert isinstance(exc, flatfile.FlatFileReadError)
    assert isinstance(exc, SafeMonitorError)
    assert "re-run once the file has settled" in str(exc)


def test_a_monitor_reports_the_change_not_a_generic_read_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    obj = _Object(_parquet(1))
    _store(monkeypatch, "s3", obj)
    replacement = _parquet(2)

    def _overwrite_after_the_footer(served: int) -> None:
        if served == 1:
            obj.overwrite(replacement)

    obj.after_get = _overwrite_after_the_footer
    runner = flatfile.FlatFileCheckRunner(conn_type="s3", config=_S3_CONFIG, secret="s")
    [outcome] = runner.run_monitors(
        table="raw/orders.parquet",
        schema=None,
        monitors=[
            MonitorSpec(
                kind="aggregate", config={"column": "amount", "aggregate": "sum", "min_value": 0}
            )
        ],
    )
    assert outcome.errored
    assert "changed while it was being read" in (outcome.error_message or "")


# ── the real SDKs: parameter names and the 412 they raise ────────────────────


def test_s3_precondition_is_the_real_boto3_parameter_and_its_412_maps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """botocore's Stubber validates every request against the S3 service model, so a wrong
    parameter name fails here rather than in production."""
    import boto3
    from botocore.stub import Stubber

    client = boto3.client(
        "s3", region_name="us-west-2", aws_access_key_id="a", aws_secret_access_key="b"
    )
    stubber = Stubber(client)
    key = {"Bucket": "raw", "Key": "raw/o.bin"}
    stubber.add_response(
        "head_object", {"ContentLength": 8, "ETag": '"v1"', "LastModified": _LANDED}, key
    )
    stubber.add_response(
        "get_object",
        {"Body": io.BytesIO(b"abcd")},
        {**key, "Range": "bytes=0-3", "IfMatch": '"v1"'},
    )
    stubber.add_client_error(
        "get_object",
        service_error_code="PreconditionFailed",
        http_status_code=412,
        expected_params={**key, "Range": "bytes=4-7", "IfMatch": '"v1"'},
    )
    monkeypatch.setattr(flatfile, "_s3_client", lambda _cfg, _secret: client)

    with stubber:
        reader = flatfile.RangeReader(
            conn_type="s3", config=_S3_CONFIG, path="raw/o.bin", secret="s", chunk=4
        )
        with reader:
            assert reader.read(4) == b"abcd"
            with pytest.raises(flatfile.ObjectChangedError):
                reader.read(4)
        stubber.assert_no_pending_responses()


class _GcsHttp:
    """The HTTP session under a real `storage.Client`: the object's metadata, then ranged
    media GETs answered 412 when ``ifGenerationMatch`` names a superseded generation."""

    def __init__(self, content: bytes) -> None:
        self.content = content
        self.generation = 5
        self.urls: list[str] = []
        self.is_mtls = False

    def request(self, method: str, url: str, headers: Any = None, **_kw: Any) -> Any:
        import json

        import requests
        import urllib3

        self.urls.append(url)
        response = requests.Response()
        response.url = url
        response.request = requests.Request(method, url).prepare()
        if "alt=media" not in url:
            response.status_code = 200
            response.headers["content-type"] = "application/json"
            response._content = json.dumps(
                {
                    "name": "raw/o.bin",
                    "bucket": "raw",
                    "generation": str(self.generation),
                    "size": str(len(self.content)),
                    "updated": "2026-06-29T00:00:00Z",
                    "timeCreated": "2026-06-29T00:00:00Z",
                }
            ).encode()
            return response
        if "ifGenerationMatch=" in url and f"ifGenerationMatch={self.generation}" not in url:
            response.status_code = 412
            body = b'{"error": {"code": 412, "message": "Precondition Failed"}}'
        else:
            first, last = headers["range"].removeprefix("bytes=").split("-")
            response.status_code = 206
            body = self.content[int(first) : int(last) + 1]
            response.headers["content-range"] = f"bytes {first}-{last}/{len(self.content)}"
        response.raw = urllib3.HTTPResponse(
            body=io.BytesIO(body), status=response.status_code, preload_content=False
        )
        return response


def test_gcs_precondition_reaches_the_url_and_its_412_maps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A real `storage.Client` builds the request: the media GET must carry
    ``ifGenerationMatch`` and NOT ``generation`` — a generation-addressed read of an object
    overwritten without versioning would answer 404, not the change it is."""
    from google.api_core.exceptions import PreconditionFailed
    from google.auth.credentials import AnonymousCredentials
    from google.cloud import storage

    http = _GcsHttp(b"abcdefgh")
    client = storage.Client(project="p", credentials=AnonymousCredentials(), _http=http)
    monkeypatch.setattr(flatfile, "_gcs_client", lambda _cfg, _secret: client)

    reader = flatfile.RangeReader(
        conn_type="gcs", config=_GCS_CONFIG, path="raw/o.bin", secret=None, chunk=4
    )
    with reader:
        assert reader.read(4) == b"abcd"
        http.generation = 6
        with pytest.raises(flatfile.ObjectChangedError) as raised:
            reader.read(4)
    assert isinstance(raised.value.__cause__, PreconditionFailed)
    media = [url for url in http.urls if "alt=media" in url]
    assert len(media) == 2
    assert all("ifGenerationMatch=5" in url and "&generation=" not in url for url in media)
