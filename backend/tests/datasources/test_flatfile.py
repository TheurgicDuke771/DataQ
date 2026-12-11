"""Flat-file IO + GX runner tests."""

import io
import statistics
import time
from collections.abc import Iterable
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pandas as pd
import pytest

from backend.app.core.config import get_settings
from backend.app.datasources import flatfile, registry
from backend.app.datasources.base import SAMPLE_ROW_CAP, CheckSpec, SampleSpec
from backend.app.datasources.sampling import SamplingDrawError, ScanTooLargeError
from backend.tests.support.adversarial import ADVERSARIAL_CSV_BODIES
from backend.tests.support.fake_secret_store import FakeSecretStore

# ── format_from_path ──


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("data/orders.csv", "csv"),
        ("DATA/ORDERS.CSV", "csv"),
        ("x.parquet", "parquet"),
        ("x.pq", "parquet"),
        ("noext", None),
        ("data/orders.txt", None),
    ],
)
def test_format_from_path(path: str, expected: str | None) -> None:
    assert flatfile.format_from_path(path) == expected


# ── sniff_delimiter / read_csv_bytes (#476) ──


@pytest.mark.parametrize(
    ("sample", "expected"),
    [
        (b"a,b,c\n1,2,3\n4,5,6\n", ","),
        (b"a;b;c\n1;2;3\n4;5;6\n", ";"),
        (b"a\tb\tc\n1\t2\t3\n4\t5\t6\n", "\t"),
        (b"a|b|c\n1|2|3\n4|5|6\n", "|"),
    ],
)
def test_sniff_delimiter_detects_each_supported_delimiter(sample: bytes, expected: str) -> None:
    assert flatfile.sniff_delimiter(sample) == expected


@pytest.mark.parametrize(
    "sample",
    [
        b"",  # empty file
        b"\n\n  \n",  # whitespace only
        b"only_one_column\n1\n2\n",  # nothing to infer a delimiter from
        b"\x00\x01\x02\xff\xfe",  # binary junk (undecodable)
        b"a,b\n",  # header with no data rows
    ],
)
def test_sniff_delimiter_falls_back_to_comma_when_undecidable(sample: bytes) -> None:
    """An unsniffable sample must degrade to the pre-#476 behaviour, never raise —
    a wrong-but-unchanged answer beats a 502 on a file that parses today.
    """
    assert flatfile.sniff_delimiter(sample) == ","


def test_sniff_delimiter_ignores_a_truncated_trailing_row() -> None:
    """The sniff sample is a byte prefix, so the last line is usually cut. A
    fragment with mismatched field counts is what Sniffer keys off, so it must be
    dropped — otherwise the delimiter flips depending on where the cut landed.
    """
    assert flatfile.sniff_delimiter(b"a;b;c\n1;2;3\n4;5") == ";"


@pytest.mark.parametrize(
    ("sample", "expected"),
    [
        # A foreign delimiter inside a quoted field, both directions.
        (b'name,note\n"a;b;c",1\n"d;e;f",2\n', ","),
        (b'name;note\n"a,b,c";1\n"d,e,f";2\n', ";"),
        (b"\xef\xbb\xbfa;b\n1;2\n", ";"),  # UTF-8 BOM
        (b"a;b\r\n1;2\r\n3;4\r\n", ";"),  # CRLF
    ],
)
def test_sniff_delimiter_survives_quoting_bom_and_crlf(sample: bytes, expected: str) -> None:
    assert flatfile.sniff_delimiter(sample) == expected


def test_read_csv_bytes_bounds_the_sniff_sample_on_a_large_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`_SNIFF_BYTES` bounds the UTF-8 decode, so the runner — which reads whole
    objects by design — doesn't materialise a multi-GB file as a str just to pick
    a delimiter.
    """
    seen: list[bytes] = []

    def _spy(sample: bytes) -> str:
        seen.append(sample)
        return ";"

    monkeypatch.setattr(flatfile, "sniff_delimiter", _spy)
    raw = io.BytesIO(b"alpha;beta\n" + b"1;2\n" * 20_000)
    df = flatfile.read_csv_bytes(raw)

    assert len(raw.getvalue()) > flatfile._SNIFF_BYTES  # the fixture must exceed it
    assert seen and len(seen[0]) == flatfile._SNIFF_BYTES
    assert list(df.columns) == ["alpha", "beta"] and len(df) == 20_000


def test_sniff_delimiter_never_picks_a_delimiter_outside_the_allowlist() -> None:
    """Left free, csv.Sniffer nominates letters/spaces on prose-ish headers. The
    allowlist keeps a bad guess bounded to a comma.
    """
    assert flatfile.sniff_delimiter(b"name title\nalice engineer\nbob analyst\n") == ","


def test_read_csv_bytes_parses_a_semicolon_file_correctly() -> None:
    df = flatfile.read_csv_bytes(io.BytesIO(b"a;b;c\n1;2;3\n4;5;6\n"))
    assert list(df.columns) == ["a", "b", "c"] and len(df) == 2


def test_read_csv_bytes_rewinds_a_consumed_buffer() -> None:
    """Callers may hand over a buffer already read (the sniff itself consumes it),
    so the parse must not silently see zero bytes.
    """
    raw = io.BytesIO(b"a;b\n1;2\n")
    raw.read()
    df = flatfile.read_csv_bytes(raw)
    assert list(df.columns) == ["a", "b"] and len(df) == 1


def test_read_csv_bytes_passes_through_reader_kwargs() -> None:
    df = flatfile.read_csv_bytes(io.BytesIO(b"a;b;c\n1;2;3\n4;5;6\n"), nrows=1, usecols=["a", "c"])
    assert list(df.columns) == ["a", "c"] and len(df) == 1


def test_read_dataframe_parses_a_semicolon_csv(monkeypatch: pytest.MonkeyPatch) -> None:
    """#476: a `;`-delimited file used to yield ONE bogus column (the whole header
    line) with no error — a silent wrong answer for every check on that file.
    """
    monkeypatch.setattr(flatfile, "download_bytes", lambda **k: b"a;b\n1;2\n3;4\n")
    df = flatfile.read_dataframe(conn_type="s3", config={}, path="x.csv", secret="s")
    assert list(df.columns) == ["a", "b"] and len(df) == 2


# ── read_dataframe (real parse, mocked download) ──


def test_read_dataframe_reads_full_csv(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(flatfile, "download_bytes", lambda **k: b"a,b\n1,2\n3,4\n")
    df = flatfile.read_dataframe(conn_type="s3", config={}, path="x.csv", secret="s")
    assert list(df.columns) == ["a", "b"] and len(df) == 2


def test_read_dataframe_reads_full_parquet(monkeypatch: pytest.MonkeyPatch) -> None:
    import io

    buf = io.BytesIO()
    pd.DataFrame({"a": [1, 2], "b": [3, 4]}).to_parquet(buf)
    monkeypatch.setattr(flatfile, "download_bytes", lambda **k: buf.getvalue())
    df = flatfile.read_dataframe(conn_type="s3", config={}, path="x.parquet", secret="s")
    assert set(df.columns) == {"a", "b"} and len(df) == 2


def test_read_dataframe_unknown_format_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(flatfile, "download_bytes", lambda **k: b"")
    with pytest.raises(ValueError, match="unsupported flat-file format"):
        flatfile.read_dataframe(conn_type="s3", config={}, path="x.txt", secret="s")


# ── run_monitors (#520) ──


def _monitor_runner() -> Any:
    return flatfile.FlatFileCheckRunner(conn_type="s3", config={}, secret="s")


def _spec(kind: str, **config: Any) -> Any:
    from backend.app.datasources.base import MonitorSpec

    return MonitorSpec(kind=kind, config=config)


_LANDED = datetime(2026, 6, 29, 0, 0, tzinfo=UTC)


def _patch_store(
    monkeypatch: pytest.MonkeyPatch,
    *,
    mtime: datetime | None = _LANDED,
    content: bytes = b"id,load_ts\n1,2026-06-29T00:00:00\n2,2026-06-28T00:00:00\n",
    reads: list[int] | None = None,
    ranges: list[tuple[int, int]] | None = None,
    size: int | None = None,
) -> None:
    """Stub every live seam over ONE canned object: the metadata call (arrival time
    + byte size), the whole-object download, and the range reads (#882/#942/#595).
    """
    monkeypatch.setattr(
        flatfile,
        "file_stat",
        lambda **k: flatfile.FileStat(
            last_modified=mtime, size=len(content) if size is None else size
        ),
    )

    def _download(**_k: Any) -> bytes:
        if reads is not None:
            reads.append(1)
        return content

    def _read_range(*, start: int, length: int, **_k: Any) -> bytes:
        if ranges is not None:
            ranges.append((start, length))
        return content[start : start + length]

    monkeypatch.setattr(flatfile, "download_bytes", _download)
    monkeypatch.setattr(flatfile, "object_pin", lambda **k: flatfile.ObjectPin(len(content)))
    monkeypatch.setattr(flatfile, "read_range", _read_range)


def test_volume_monitor_counts_rows_of_the_resolved_batch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_store(monkeypatch)
    out = _monitor_runner().run_monitors(
        table="raw/orders.csv", schema=None, monitors=[_spec("volume", min_rows=5, max_rows=10)]
    )
    assert out[0].errored is False
    # 2 rows against a floor of 5 → 60% short.
    assert out[0].metric_value == pytest.approx(60.0)


def test_freshness_with_a_column_uses_the_in_file_max(monkeypatch: pytest.MonkeyPatch) -> None:
    """Same semantics as the SQL runners: the newest timestamp INSIDE the data."""
    _patch_store(monkeypatch)
    out = _monitor_runner().run_monitors(
        table="raw/orders.csv", schema=None, monitors=[_spec("freshness", column="load_ts")]
    )
    assert out[0].errored is False
    assert out[0].observed_value is not None
    assert out[0].observed_value["max_timestamp"].startswith("2026-06-29T00:00:00")


def test_freshness_without_a_column_uses_file_arrival_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#520's headline case — and the one no SQL datasource can express."""
    _patch_store(monkeypatch, mtime=datetime(2026, 6, 20, tzinfo=UTC))
    out = _monitor_runner().run_monitors(
        table="raw/orders.csv", schema=None, monitors=[_spec("freshness")]
    )
    assert out[0].errored is False
    assert out[0].observed_value is not None
    assert out[0].observed_value["max_timestamp"].startswith("2026-06-20")
    assert out[0].expected_value == {"monitor": "freshness", "source": "file_modified_time"}


def test_arrival_time_freshness_never_downloads_the_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The whole point of arrival-time freshness is that it costs a LISTING, not a
    data read — otherwise it is strictly worse than the in-file MAX it replaces.
    """
    reads: list[int] = []
    _patch_store(monkeypatch, reads=reads)
    _monitor_runner().run_monitors(
        table="raw/orders.csv", schema=None, monitors=[_spec("freshness")]
    )
    assert reads == []


def test_the_file_is_downloaded_at_most_once_across_monitors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Three content-needing monitors on one file must not pull the object three
    times — the memo is the flat-file analogue of the SQL runners' one connection.
    """
    reads: list[int] = []
    _patch_store(monkeypatch, reads=reads)
    out = _monitor_runner().run_monitors(
        table="raw/orders.csv",
        schema=None,
        monitors=[
            _spec("volume", min_rows=1, max_rows=10),
            _spec("freshness", column="load_ts"),
            _spec("volume", min_rows=1, max_rows=10),
        ],
    )
    assert [o.errored for o in out] == [False, False, False]
    assert len(reads) == 1


def test_a_failed_download_is_attempted_once_not_once_per_monitor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The memo caches the ATTEMPT, not the frame. Memoizing only successes leaves
    a failure unmemoised, so every later monitor retries the whole download — five
    monitors against a failing 2 GB object would be five full downloads, and a
    transient failure would produce inconsistent outcomes inside one run.
    """
    reads: list[int] = []

    def _boom(**_k: Any) -> bytes:
        reads.append(1)
        raise RuntimeError("connection reset")

    monkeypatch.setattr(flatfile, "file_stat", lambda **k: flatfile.FileStat(_LANDED, 128))
    monkeypatch.setattr(flatfile, "download_bytes", _boom)

    out = _monitor_runner().run_monitors(
        table="raw/orders.csv",
        schema=None,
        monitors=[
            _spec("volume", min_rows=1, max_rows=10),
            _spec("freshness", column="load_ts"),
            _spec("volume", min_rows=1, max_rows=10),
        ],
    )
    assert [o.errored for o in out] == [True, True, True]
    assert len(reads) == 1


def test_a_read_failure_message_is_classified_never_the_raw_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A monitor's error message is persisted to `results` and rendered in the UI,
    alerts and MCP output. Azure auth failures on this project have carried the SAS
    query string in their text (#828/#839), so the reason must be CLASSIFIED — the
    raw exception is logged (where the redactor sits), never echoed outward.
    """
    # A distinctive sentinel, NOT a credential-shaped string: CLAUDE.md forbids a credential in any
    # tracked file even as a mock.
    detail = "UPSTREAM-DETAIL-THAT-MUST-NOT-BE-ECHOED"

    def _boom(**_k: Any) -> bytes:
        raise RuntimeError(f"auth failed: {detail}")

    monkeypatch.setattr(flatfile, "file_stat", lambda **k: flatfile.FileStat(_LANDED, 128))
    monkeypatch.setattr(flatfile, "download_bytes", _boom)

    out = _monitor_runner().run_monitors(
        table="raw/orders.csv", schema=None, monitors=[_spec("volume", min_rows=1, max_rows=2)]
    )
    message = out[0].error_message or ""
    assert out[0].errored is True
    assert detail not in message
    assert "auth failed" not in message
    assert "could not read" in message


def test_a_missing_file_errors_rather_than_reporting_fresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A missing object is exactly the incident arrival-time freshness exists to
    catch, so a None arrival time must NOT read as age zero.
    """
    _patch_store(monkeypatch, mtime=None)
    out = _monitor_runner().run_monitors(
        table="raw/orders.csv", schema=None, monitors=[_spec("freshness")]
    )
    assert out[0].errored is True
    assert out[0].metric_value is None


def test_an_unreachable_store_fails_the_whole_run_not_one_monitor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The open-connection-first contract the SQL and Iceberg runners keep: a bad
    credential is a run failure, not N identical per-check errors.
    """

    def _boom(**_k: Any) -> Any:
        raise RuntimeError("credential expired")

    monkeypatch.setattr(flatfile, "file_stat", _boom)
    with pytest.raises(RuntimeError, match="credential expired"):
        _monitor_runner().run_monitors(
            table="raw/orders.csv",
            schema=None,
            monitors=[_spec("volume", min_rows=1, max_rows=2)],
        )


def test_an_unknown_freshness_column_errors_only_that_monitor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_store(monkeypatch)
    out = _monitor_runner().run_monitors(
        table="raw/orders.csv",
        schema=None,
        monitors=[_spec("freshness", column="nope"), _spec("volume", min_rows=1, max_rows=10)],
    )
    assert out[0].errored is True and "not in" in (out[0].error_message or "")
    assert out[1].errored is False


def test_an_all_null_freshness_column_cannot_be_assessed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An empty MAX must route through "can't be assessed", never age zero — a
    silent green on a column that carries no timestamps at all.
    """
    _patch_store(monkeypatch, content=b"id,load_ts\n1,\n2,\n")
    out = _monitor_runner().run_monitors(
        table="raw/orders.csv", schema=None, monitors=[_spec("freshness", column="load_ts")]
    )
    assert out[0].errored is True
    assert out[0].metric_value is None


def test_freshness_column_works_on_a_real_parquet_round_trip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rides REAL Parquet bytes through the real `read_dataframe`, not a hand-built
    frame — because that difference was the whole bug.
    """
    buf = io.BytesIO()
    pd.DataFrame(
        {"id": [1, 2], "load_ts": pd.to_datetime(["2026-06-28", "2026-06-29"])}
    ).to_parquet(buf)
    _patch_store(monkeypatch, content=buf.getvalue())

    out = _monitor_runner().run_monitors(
        table="raw/orders.parquet",
        schema=None,
        monitors=[_spec("freshness", column="load_ts")],
    )
    assert out[0].errored is False, out[0].error_message
    assert out[0].observed_value is not None
    assert out[0].observed_value["max_timestamp"].startswith("2026-06-29")


def test_volume_works_on_a_real_parquet_round_trip(monkeypatch: pytest.MonkeyPatch) -> None:
    buf = io.BytesIO()
    pd.DataFrame({"id": [1, 2, 3]}).to_parquet(buf)
    _patch_store(monkeypatch, content=buf.getvalue())
    out = _monitor_runner().run_monitors(
        table="raw/orders.parquet", schema=None, monitors=[_spec("volume", min_rows=3, max_rows=5)]
    )
    assert out[0].errored is False and out[0].metric_value == 0.0


def test_arrow_backed_numeric_is_still_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """The epoch-trap guard must survive the Arrow-dtype fix: widening the temporal
    check must not accidentally let `int64[pyarrow]` through.
    """
    buf = io.BytesIO()
    pd.DataFrame({"id": [1, 2], "order_no": [1001, 1002]}).to_parquet(buf)
    _patch_store(monkeypatch, content=buf.getvalue())
    out = _monitor_runner().run_monitors(
        table="raw/orders.parquet", schema=None, monitors=[_spec("freshness", column="order_no")]
    )
    assert out[0].errored is True
    assert "not a date/timestamp" in (out[0].error_message or "")


def test_a_numeric_freshness_column_is_refused_not_read_as_epoch_offsets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The nastiest failure mode this path can have. `pd.to_datetime` reads integers
    as epoch offsets, so a freshness monitor pointed at an id column would date the
    data to 1970 and fire CRITICAL staleness forever — a confident wrong answer,
    and one that looks exactly like a real incident. It must refuse instead.
    """
    _patch_store(monkeypatch, content=b"id,order_no\n1,1001\n2,1002\n")
    out = _monitor_runner().run_monitors(
        table="raw/orders.csv", schema=None, monitors=[_spec("freshness", column="order_no")]
    )
    assert out[0].errored is True
    assert out[0].metric_value is None
    assert "not a date/timestamp" in (out[0].error_message or "")


def test_csv_string_timestamps_are_parsed_not_string_compared(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A CSV's timestamp column is object-dtype STRINGS (Parquet's is a real datetime). Lexical max
    agrees with chronological max for ISO-8601, so the bug hides behind the common format — this
    fixture picks one where they DISAGREE: lexically "2026-Nov-30" > "2026-Dec-01" (N > D),
    chronologically it's the reverse.
    """
    _patch_store(
        monkeypatch,
        content=b"id,load_ts\n1,2026-Nov-30 00:00\n2,2026-Dec-01 00:00\n",
    )
    out = _monitor_runner().run_monitors(
        table="raw/orders.csv", schema=None, monitors=[_spec("freshness", column="load_ts")]
    )
    assert out[0].errored is False
    assert out[0].observed_value is not None
    assert out[0].observed_value["max_timestamp"].startswith("2026-12-01")


def test_a_mostly_unparseable_freshness_column_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`errors="coerce"` drops what it can't parse, so 9 junk values and 1 real date
    would yield a confident metric derived from that ONE row — which then bands as
    critically stale forever. Same silent-wrong-answer class as the epoch trap:
    "you pointed at the wrong column" must surface as an error, not a number.
    """
    rows = b"".join(b"%d,pending\n" % i for i in range(9))
    _patch_store(monkeypatch, content=b"id,load_ts\n" + rows + b"9,2020-01-01\n")
    out = _monitor_runner().run_monitors(
        table="raw/orders.csv", schema=None, monitors=[_spec("freshness", column="load_ts")]
    )
    assert out[0].errored is True
    assert out[0].metric_value is None
    assert "mostly not timestamps" in (out[0].error_message or "")


def test_a_minority_of_junk_still_parses_like_nulls(monkeypatch: pytest.MonkeyPatch) -> None:
    """The inverse guard: a few bad values behave like NULLs (matching `MAX` in
    SQL), so the threshold must not turn ordinary dirty data into an outage.
    """
    rows = b"".join(b"%d,2020-01-0%d\n" % (i, (i % 9) + 1) for i in range(9))
    _patch_store(monkeypatch, content=b"id,load_ts\n" + rows + b"9,n/a\n")
    out = _monitor_runner().run_monitors(
        table="raw/orders.csv", schema=None, monitors=[_spec("freshness", column="load_ts")]
    )
    assert out[0].errored is False, out[0].error_message


def test_an_unparseable_text_freshness_column_cannot_be_assessed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_store(monkeypatch, content=b"id,load_ts\n1,not-a-date\n2,also-not\n")
    out = _monitor_runner().run_monitors(
        table="raw/orders.csv", schema=None, monitors=[_spec("freshness", column="load_ts")]
    )
    assert out[0].errored is True
    assert out[0].metric_value is None


def test_runner_advertises_the_kinds_it_implements() -> None:
    """#429: the run-path gate reads this, so it must match reality."""
    assert flatfile.FlatFileCheckRunner.supported_monitor_kinds == frozenset(
        {"freshness", "volume", "aggregate"}
    )


# ── build_flatfile_runner ──


def test_build_flatfile_runner_resolves_secret() -> None:
    runner = registry.build_flatfile_runner(
        conn_type="s3",
        config={"bucket": "b"},
        secret_ref="ref",
        secret_store=FakeSecretStore(default="tok", raise_on_write=True),
    )
    assert isinstance(runner, flatfile.FlatFileCheckRunner)


def test_build_flatfile_runner_rejects_non_flatfile_type() -> None:
    with pytest.raises(ValueError, match="not a flat-file datasource"):
        registry.build_flatfile_runner(
            conn_type="snowflake",
            config={},
            secret_ref="ref",
            secret_store=FakeSecretStore(default="tok", raise_on_write=True),
        )


def test_build_flatfile_runner_requires_secret_ref() -> None:
    with pytest.raises(ValueError, match="requires secret_ref"):
        registry.build_flatfile_runner(
            conn_type="s3",
            config={},
            secret_ref=None,
            secret_store=FakeSecretStore(default="tok", raise_on_write=True),
        )


# ── FlatFileCheckRunner.run_checks (real GX on an in-memory DataFrame) ──


def _runner_over(df: pd.DataFrame, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(flatfile, "read_dataframe", lambda **k: df)
    # `run_checks` probes the object's size before materialising it (#595), so the
    # metadata seam is stubbed here too — a small object, well under any cap.
    monkeypatch.setattr(flatfile, "file_stat", lambda **k: flatfile.FileStat(_LANDED, 4096))
    return flatfile.FlatFileCheckRunner(conn_type="s3", config={}, secret="x")


def test_run_checks_runs_gx_expectations(monkeypatch: pytest.MonkeyPatch) -> None:
    df = pd.DataFrame({"id": [1, 2, None], "amt": [10, 20, 30]})
    runner = _runner_over(df, monkeypatch)
    outcome = runner.run_checks(
        table="data/orders.csv",
        schema=None,
        checks=[
            CheckSpec("expect_column_values_to_not_be_null", {"column": "id"}),
            CheckSpec("expect_table_row_count_to_be_between", {"min_value": 1, "max_value": 10}),
        ],
    )
    # suite fails because id has a null; per-check successes map through
    assert outcome.success is False
    by_type = {c.expectation_type: c for c in outcome.checks}
    assert by_type["expect_column_values_to_not_be_null"].success is False
    assert by_type["expect_table_row_count_to_be_between"].success is True
    # observed_value flows through the shared mapping
    assert by_type["expect_table_row_count_to_be_between"].observed_value == {"observed_value": 3}


def test_run_checks_all_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    df = pd.DataFrame({"id": [1, 2, 3]})
    runner = _runner_over(df, monkeypatch)
    outcome = runner.run_checks(
        table="data/orders.parquet",
        schema=None,
        checks=[CheckSpec("expect_column_values_to_not_be_null", {"column": "id"})],
    )
    assert outcome.success is True
    assert outcome.checks[0].success is True


def test_run_checks_index_columns_capture_identifier(monkeypatch: pytest.MonkeyPatch) -> None:
    # #415: requesting index_columns makes GX return a per-row unexpected_index_list
    # carrying the identifier column + the failing value — the row locator.
    df = pd.DataFrame(
        {
            "order_number": ["ORD-1", None, "ORD-3", None],
            "customer_id": [4471, 8823, 91, 20455],
        }
    )
    runner = _runner_over(df, monkeypatch)
    outcome = runner.run_checks(
        table="data/orders.parquet",
        schema=None,
        checks=[CheckSpec("expect_column_values_to_not_be_null", {"column": "order_number"})],
        index_columns=["customer_id"],
    )
    sample = outcome.checks[0].sample_failures
    assert sample is not None
    rows = sample["unexpected_index_list"]
    # the two null rows, each dict carrying the identifier + the (null) tested value
    assert {r["customer_id"] for r in rows} == {8823, 20455}
    assert all("order_number" in r for r in rows)


def test_run_checks_index_list_is_capped_at_capture(monkeypatch: pytest.MonkeyPatch) -> None:
    """#1196: the pandas engine returns locator rows up to the lane's
    `partial_unexpected_count` (#1995), far above the sample cap. Real GX end to end over a
    frame with hundreds of failing rows: the captured sample must be bounded, while the
    aggregate counts still report the true totals.
    """
    failing = 500
    df = pd.DataFrame(
        {
            "order_number": [None] * failing,
            "customer_id": list(range(failing)),
        }
    )
    runner = _runner_over(df, monkeypatch)
    outcome = runner.run_checks(
        table="data/orders.parquet",
        schema=None,
        checks=[CheckSpec("expect_column_values_to_not_be_null", {"column": "order_number"})],
        index_columns=["customer_id"],
    )
    sample = outcome.checks[0].sample_failures
    assert sample is not None
    assert len(sample["unexpected_index_list"]) == SAMPLE_ROW_CAP
    assert len(sample["partial_unexpected_list"]) <= SAMPLE_ROW_CAP
    # the cap trims the sample, never the reported totals
    assert sample["unexpected_count"] == failing
    assert sample["unexpected_percent"] == 100.0


def test_run_checks_bad_index_column_falls_back(monkeypatch: pytest.MonkeyPatch) -> None:
    # An absent identifier column errors GX's index metric on every check; the runner
    # falls back to a plain run so the checks still evaluate (no index, not all-errored).
    df = pd.DataFrame({"order_number": ["ORD-1", None, "ORD-3"]})
    runner = _runner_over(df, monkeypatch)
    outcome = runner.run_checks(
        table="data/orders.parquet",
        schema=None,
        checks=[CheckSpec("expect_column_values_to_not_be_null", {"column": "order_number"})],
        index_columns=["does_not_exist"],
    )
    assert outcome.checks[0].errored is False
    assert outcome.checks[0].success is False  # the real null failure still surfaces
    assert "unexpected_index_list" not in (outcome.checks[0].sample_failures or {})


def test_run_checks_errored_check_flagged_without_failing_siblings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A check that raises while evaluating (here: referencing a missing column) is flagged
    `errored` via GX's per-expectation `exception_info` (#122) — real GX end to end — while a
    sibling on a real column still evaluates cleanly. This is the producer the run-service maps
    to `error`.
    """
    df = pd.DataFrame({"id": [1, 2, 3]})
    runner = _runner_over(df, monkeypatch)
    outcome = runner.run_checks(
        table="data/orders.csv",
        schema=None,
        checks=[
            CheckSpec("expect_column_values_to_not_be_null", {"column": "does_not_exist"}),
            CheckSpec("expect_column_values_to_not_be_null", {"column": "id"}),
        ],
    )
    by_type_first = outcome.checks[0]
    assert by_type_first.errored is True
    assert by_type_first.error_message and "does_not_exist" in by_type_first.error_message
    # the sibling on a real column evaluated cleanly — not errored
    assert outcome.checks[1].errored is False
    assert outcome.checks[1].success is True


def test_run_checks_errored_check_maps_to_its_own_spec_despite_gx_reorder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#767: GX 1.17 `graph_validate` returns errored expectations FIRST, so the outcome list order
    ≠ submission order once anything errors.
    """
    df = pd.DataFrame({"id": [1, 2, 3], "amt": [10, 20, 30]})
    runner = _runner_over(df, monkeypatch)
    submitted = [
        CheckSpec("expect_table_row_count_to_be_between", {"min_value": 1, "max_value": 10}),
        CheckSpec("expect_column_values_to_not_be_null", {"column": "id"}),
        CheckSpec(
            "expect_column_values_to_be_between", {"column": "does_not_exist", "min_value": 0}
        ),
    ]
    outcome = runner.run_checks(table="data/orders.csv", schema=None, checks=submitted)
    # Positional 1:1 with what was submitted — this is the contract run_service zips on.
    assert [c.expectation_type for c in outcome.checks] == [s.expectation_type for s in submitted]
    row_count, not_null_id, bad_col = outcome.checks
    assert row_count.errored is False and row_count.success is True
    assert not_null_id.errored is False and not_null_id.success is True
    assert not_null_id.expected_value == {"column": "id"}
    # the errored check keeps ITS identity: the missing-column error, not a sibling's
    assert bad_col.errored is True
    assert bad_col.error_message and "does_not_exist" in bad_col.error_message
    assert bad_col.expected_value == {"column": "does_not_exist", "min_value": 0}


def test_run_checks_duplicate_identical_expectations_stay_distinct(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#767 duplicate-safety: two checks with the *same* type+kwargs are ambiguous to
    match by (type, kwargs), but the positional `dataq_index` marker keeps them 1:1
    with submission order even when one errors and GX reorders.
    """
    df = pd.DataFrame({"id": [1, 2, 3]})
    runner = _runner_over(df, monkeypatch)
    outcome = runner.run_checks(
        table="data/orders.csv",
        schema=None,
        checks=[
            CheckSpec("expect_column_values_to_not_be_null", {"column": "id"}),
            CheckSpec("expect_column_values_to_not_be_null", {"column": "nope"}),  # errors
            CheckSpec("expect_column_values_to_not_be_null", {"column": "id"}),
        ],
    )
    assert len(outcome.checks) == 3
    assert outcome.checks[0].errored is False and outcome.checks[0].success is True
    assert outcome.checks[1].errored is True  # the middle (errored) one stays in the middle
    assert outcome.checks[2].errored is False and outcome.checks[2].success is True


# ── batch resolution (pure resolve_batch + mocked list orchestrator) ──


def _dt(day: int) -> datetime:
    return datetime(2026, 6, day, tzinfo=UTC)


_BATCH_FILES = [
    flatfile.FileRef("data/orders_2026-06-01.csv", _dt(1)),
    flatfile.FileRef("data/orders_2026-06-03.csv", _dt(3)),
    flatfile.FileRef("data/orders_2026-06-02.csv", _dt(2)),
    flatfile.FileRef("data/other.csv", _dt(9)),  # doesn't match the pattern
]

_PATTERN = r"orders_(\d{4}-\d{2}-\d{2})\.csv"


def test_resolve_batch_latest_by_capture_group() -> None:
    # greatest batch key wins (ISO dates sort lexicographically = chronologically)
    assert flatfile.resolve_batch(_BATCH_FILES, pattern=_PATTERN) == "data/orders_2026-06-03.csv"


def test_resolve_batch_specific_by_key() -> None:
    got = flatfile.resolve_batch(
        _BATCH_FILES, pattern=_PATTERN, strategy="specific", batch="2026-06-02"
    )
    assert got == "data/orders_2026-06-02.csv"


def test_resolve_batch_latest_falls_back_to_mtime_without_group() -> None:
    # no capture group → pick most recently modified among matches
    files = [
        flatfile.FileRef("a/load.csv", _dt(1)),
        flatfile.FileRef("b/load.csv", _dt(5)),
    ]
    assert flatfile.resolve_batch(files, pattern=r"load\.csv") == "b/load.csv"


def test_resolve_batch_no_match_raises() -> None:
    with pytest.raises(flatfile.BatchNotFoundError):
        flatfile.resolve_batch(_BATCH_FILES, pattern=r"invoices_(\d+)\.csv")


def test_resolve_batch_specific_unknown_key_raises() -> None:
    with pytest.raises(flatfile.BatchNotFoundError):
        flatfile.resolve_batch(
            _BATCH_FILES, pattern=_PATTERN, strategy="specific", batch="2099-01-01"
        )


def test_resolve_batch_specific_requires_batch() -> None:
    with pytest.raises(ValueError, match="requires a batch key"):
        flatfile.resolve_batch(_BATCH_FILES, pattern=_PATTERN, strategy="specific")


def test_resolve_batch_unknown_strategy_raises() -> None:
    with pytest.raises(ValueError, match="unknown batch strategy"):
        flatfile.resolve_batch(_BATCH_FILES, pattern=_PATTERN, strategy="earliest")


def _fake_listing(files: list[Any]) -> Any:
    """A stub for `iter_files` that is a real GENERATOR, like the seam it replaces."""

    def _gen(**_kwargs: Any) -> Any:
        yield from files

    return _gen


def test_resolve_batch_file_lists_then_resolves(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(flatfile, "iter_files", _fake_listing(_BATCH_FILES))
    got = flatfile.resolve_batch_file(
        conn_type="s3", config={}, secret="s", prefix="data/", pattern=_PATTERN
    )
    assert got == "data/orders_2026-06-03.csv"


def test_resolve_batch_optional_group_no_crash() -> None:
    # an optional first group that doesn't participate (key=None) must not crash
    # the latest selection; keyed files win, unkeyed fall back to mtime.
    files = [
        flatfile.FileRef("orders_.csv", _dt(9)),  # group didn't match → key None
        flatfile.FileRef("orders_2026-06-01.csv", _dt(1)),
    ]
    assert flatfile.resolve_batch(files, pattern=r"orders_(\d{4}-\d{2}-\d{2})?\.csv") == (
        "orders_2026-06-01.csv"
    )


def test_resolve_batch_optional_group_all_none_falls_back_to_mtime() -> None:
    files = [flatfile.FileRef("orders_.csv", _dt(1)), flatfile.FileRef("orders_x.csv", _dt(5))]
    # neither has a numeric key → fall back to most recent; no None-vs-str compare
    assert flatfile.resolve_batch(files, pattern=r"orders_(\d+)?[\w]*\.csv") == "orders_x.csv"


def test_resolve_batch_invalid_pattern_raises_valueerror() -> None:
    with pytest.raises(ValueError, match="invalid batch pattern"):
        flatfile.resolve_batch(_BATCH_FILES, pattern=r"orders_([0-9]+")  # unbalanced (


# ── adversarial-input contract for the GX runner ──

import pytest as _pytest  # noqa: E402

from backend.tests.support.adversarial import ADVERSARIAL_FRAMES  # noqa: E402


@_pytest.mark.parametrize(
    ("name", "frame"), ADVERSARIAL_FRAMES, ids=[n for n, _ in ADVERSARIAL_FRAMES]
)
def test_flatfile_runner_survives_adversarial_frame(
    name: str, frame: Any, monkeypatch: _pytest.MonkeyPatch
) -> None:
    # the runner must map a real GX run over hostile data to a SuiteOutcome, not crash.
    monkeypatch.setattr(flatfile, "read_dataframe", lambda **k: frame)
    monkeypatch.setattr(flatfile, "file_stat", lambda **k: flatfile.FileStat(_LANDED, 4096))
    runner = flatfile.FlatFileCheckRunner(conn_type="s3", config={}, secret="x")
    outcome = runner.run_checks(
        table="f.parquet",
        schema=None,
        checks=[
            CheckSpec("expect_table_row_count_to_be_between", {"min_value": 0, "max_value": 10**9})
        ],
    )
    assert isinstance(outcome.success, bool)
    assert outcome.checks[0].expectation_type == "expect_table_row_count_to_be_between"


# ── live-seam wrappers: download_bytes / list_files (W8 coverage audit) ────── The boto3/azure SDK
# clients are the transport boundary; stubs stand in for them so the dispatch (s3 vs adls).

_S3_CONFIG = {"bucket": "raw", "region": "us-west-2", "access_key_id": "AKIAX"}
_ADLS_CONFIG = {"account_url": "https://acct.blob.core.windows.net", "container": "raw"}


def _last_modified(**kwargs: Any) -> datetime | None:
    """`file_stat`'s arrival time — what the removed `file_last_modified` returned."""
    return flatfile.file_stat(**kwargs).last_modified


# ── file_stat arrival time (live seam) ──


class _HeadS3Stub:
    """Minimal S3 client stub: head_object only."""

    def __init__(self, *, modified: datetime | None = _LANDED, error_code: str | None = None):
        self._modified = modified
        self._error_code = error_code
        self.calls: list[tuple[str, str]] = []

    def head_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:  # noqa: N803 (boto3 kwargs)
        self.calls.append((Bucket, Key))
        if self._error_code is not None:
            from botocore.exceptions import ClientError

            raise ClientError({"Error": {"Code": self._error_code}}, "HeadObject")
        return {"LastModified": self._modified}


def test_file_stat_last_modified_s3_heads_the_exact_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """A single metadata call, not a prefix listing: this runs on every scheduled
    monitor run, and `data/orders.csv` among dated siblings would otherwise drain
    every page each time — the unbounded-read-on-a-scheduled-path defect (#854).
    Heading the exact key is also exact by construction rather than by filtering.
    """
    stub = _HeadS3Stub()
    monkeypatch.setattr(flatfile, "_s3_client", lambda cfg, secret: stub)
    got = _last_modified(conn_type="s3", config=_S3_CONFIG, path="orders/a.csv", secret="s")
    assert got == _LANDED
    assert stub.calls == [(_S3_CONFIG["bucket"], "orders/a.csv")]


@pytest.mark.parametrize("code", ["404", "NoSuchKey", "NotFound"])
def test_file_stat_last_modified_s3_missing_object_is_none(
    monkeypatch: pytest.MonkeyPatch, code: str
) -> None:
    """Absent → None, which the caller turns into a per-check error. A missing file
    is the incident this monitor exists to catch, so it must not read as fresh.
    """
    monkeypatch.setattr(flatfile, "_s3_client", lambda cfg, secret: _HeadS3Stub(error_code=code))
    assert (
        _last_modified(conn_type="s3", config=_S3_CONFIG, path="orders/gone.csv", secret="s")
        is None
    )


def test_file_stat_last_modified_s3_other_errors_propagate(monkeypatch: pytest.MonkeyPatch) -> None:
    """This call is also the store-reachability probe, so an auth/permission failure
    must fail the whole run rather than be mistaken for a missing file.
    """
    monkeypatch.setattr(
        flatfile, "_s3_client", lambda cfg, secret: _HeadS3Stub(error_code="AccessDenied")
    )
    from botocore.exceptions import ClientError

    with pytest.raises(ClientError):
        _last_modified(conn_type="s3", config=_S3_CONFIG, path="orders/a.csv", secret="s")


class _HeadBlobStub:
    """Minimal ADLS BlobServiceClient stub for get_blob_properties."""

    def __init__(
        self, *, modified: datetime | None = _LANDED, missing: bool = False, size: int = 4096
    ):
        self._modified = modified
        self._missing = missing
        self._size = size
        self.closed = False

    def get_blob_client(self, *, container: str, blob: str) -> Any:
        outer = self

        class _Blob:
            def get_blob_properties(self) -> Any:
                if outer._missing:
                    from azure.core.exceptions import ResourceNotFoundError

                    raise ResourceNotFoundError("nope")
                return SimpleNamespace(
                    last_modified=outer._modified, size=outer._size, etag='"0x8DD1"'
                )

        return _Blob()

    def close(self) -> None:
        self.closed = True


def test_file_stat_last_modified_adls_reads_blob_properties_and_closes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stub = _HeadBlobStub()
    monkeypatch.setattr(flatfile, "_blob_service", lambda acfg, secret: stub)
    got = _last_modified(
        conn_type="adls_gen2", config=_ADLS_CONFIG, path="orders/a.csv", secret="sas"
    )
    assert got == _LANDED
    assert stub.closed


def test_file_stat_last_modified_adls_missing_blob_is_none_and_still_closes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stub = _HeadBlobStub(missing=True)
    monkeypatch.setattr(flatfile, "_blob_service", lambda acfg, secret: stub)
    got = _last_modified(
        conn_type="adls_gen2", config=_ADLS_CONFIG, path="orders/gone.csv", secret="sas"
    )
    assert got is None
    assert stub.closed  # the finally must run on the not-found path too


class _S3Stub:
    def __init__(self) -> None:
        self.pages = [
            {
                "Contents": [
                    {"Key": "orders/a.csv", "LastModified": datetime(2026, 7, 1, tzinfo=UTC)}
                ]
            },
            {"Contents": [{"Key": "orders/b.csv"}]},  # store reports no mtime
            {},  # page with no Contents at all
        ]

    def get_object(self, Bucket: str, Key: str) -> dict[str, Any]:  # noqa: N803 — boto3 kwargs
        assert (Bucket, Key) == ("raw", "orders/a.csv")
        return {"Body": io.BytesIO(b"col\n1\n")}

    def get_paginator(self, name: str) -> Any:
        assert name == "list_objects_v2"
        pages = self.pages
        return SimpleNamespace(paginate=lambda Bucket, Prefix: iter(pages))  # noqa: N803


class _BlobStub:
    """BlobServiceClient stand-in tracking the close() the finally owes."""

    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True

    def get_blob_client(self, container: str, blob: str) -> Any:
        assert container == "raw"
        return SimpleNamespace(download_blob=lambda: SimpleNamespace(readall=lambda: b"bytes!"))

    def get_container_client(self, container: str) -> Any:
        assert container == "raw"
        blobs = [
            SimpleNamespace(name="orders/a.csv", last_modified=datetime(2026, 7, 1, tzinfo=UTC)),
            SimpleNamespace(name="orders/b.csv", last_modified=None),
        ]
        return SimpleNamespace(list_blobs=lambda name_starts_with: iter(blobs))


def test_download_bytes_s3(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(flatfile, "_s3_client", lambda cfg, secret: _S3Stub())
    data = flatfile.download_bytes(
        conn_type="s3", config=_S3_CONFIG, path="orders/a.csv", secret="s"
    )
    assert data == b"col\n1\n"


def test_download_bytes_adls_closes_client(monkeypatch: pytest.MonkeyPatch) -> None:
    stub = _BlobStub()
    monkeypatch.setattr(flatfile, "_blob_service", lambda acfg, secret: stub)
    data = flatfile.download_bytes(
        conn_type="adls_gen2", config=_ADLS_CONFIG, path="orders/a.csv", secret="sas"
    )
    assert data == b"bytes!"
    assert stub.closed  # the finally must release the connection pool


def test_list_files_s3_maps_pages_and_missing_mtime(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(flatfile, "_s3_client", lambda cfg, secret: _S3Stub())
    refs = flatfile.list_files(conn_type="s3", config=_S3_CONFIG, prefix="orders/", secret="s")
    assert [r.path for r in refs] == ["orders/a.csv", "orders/b.csv"]
    assert refs[0].last_modified is not None and refs[1].last_modified is None


def test_list_files_adls_maps_blobs_and_closes(monkeypatch: pytest.MonkeyPatch) -> None:
    stub = _BlobStub()
    monkeypatch.setattr(flatfile, "_blob_service", lambda acfg, secret: stub)
    refs = flatfile.list_files(
        conn_type="adls_gen2", config=_ADLS_CONFIG, prefix="orders/", secret="sas"
    )
    assert [r.path for r in refs] == ["orders/a.csv", "orders/b.csv"]
    assert stub.closed


def test_s3_client_builds_with_failfast_timeouts() -> None:
    """Construction only — no network. Asserts the fail-fast timeout config."""
    from backend.app.datasources.s3 import S3Config

    client = flatfile._s3_client(S3Config.model_validate(_S3_CONFIG), "secret")
    assert client.meta.config.connect_timeout == flatfile._CONNECT_TIMEOUT
    assert client.meta.config.read_timeout == flatfile._READ_TIMEOUT
    assert client.meta.region_name == "us-west-2"


def test_s3_client_resolves_a_compatible_endpoint() -> None:
    """A real boto3 client, so this proves boto3 *honoured* the kwargs (#1063)."""
    from backend.app.datasources.s3 import S3Config

    client = flatfile._s3_client(
        S3Config.model_validate({**_S3_CONFIG, "endpoint_url": "http://minio:9000"}), "secret"
    )
    assert client.meta.endpoint_url == "http://minio:9000"
    assert client.meta.config.s3 == {"addressing_style": "path"}


def test_s3_client_without_an_endpoint_still_resolves_aws(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The regression guard for every existing AWS connection (#1063)."""
    from backend.app.datasources.s3 import S3Config

    monkeypatch.delenv("AWS_ENDPOINT_URL", raising=False)
    monkeypatch.delenv("AWS_ENDPOINT_URL_S3", raising=False)

    client = flatfile._s3_client(S3Config.model_validate(_S3_CONFIG), "secret")
    assert client.meta.endpoint_url == "https://s3.us-west-2.amazonaws.com"
    assert client.meta.config.s3 is None


def test_blob_service_builds_against_account_url() -> None:
    from backend.app.datasources.adls import AdlsConfig

    client = flatfile._blob_service(AdlsConfig.model_validate(_ADLS_CONFIG), "sas-token")
    try:
        assert client.account_name == "acct"
    finally:
        client.close()


# ── bounded reads (#882 / #942) ──


def _parquet(rows: int = 3) -> bytes:
    buf = io.BytesIO()
    pd.DataFrame(
        {"id": range(rows), "load_ts": pd.date_range("2026-06-01", periods=rows)}
    ).to_parquet(buf, index=False)
    return buf.getvalue()


def test_a_volume_monitor_never_materialises_the_file_as_a_dataframe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#942's headline: a nightly row count on a multi-GB Parquet used to pull the
    whole object into worker memory and fully materialise it as a pandas frame.
    """
    reads: list[int] = []
    _patch_store(monkeypatch, content=_parquet(), reads=reads)

    out = _monitor_runner().run_monitors(
        table="raw/orders.parquet", schema=None, monitors=[_spec("volume", min_rows=3, max_rows=5)]
    )

    assert out[0].errored is False and out[0].metric_value == 0.0
    assert reads == [], "the whole object was downloaded to produce a row count"


def test_a_parquet_row_count_reads_only_a_fraction_of_the_object(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Parquet states its own row count in the footer, so the count should cost a
    couple of small range GETs rather than the object — whatever its size.
    """
    content = _parquet(rows=20_000)
    ranges: list[tuple[int, int]] = []
    _patch_store(monkeypatch, content=content, ranges=ranges)

    assert (
        flatfile.row_count(conn_type="s3", config={}, path="raw/orders.parquet", secret="s")
        == 20_000
    )
    assert ranges, "no range read was issued at all"
    assert sum(length for _, length in ranges) < len(content)


def test_a_csv_row_count_is_not_a_newline_count(monkeypatch: pytest.MonkeyPatch) -> None:
    """A CSV has no footer, so rows must be scanned — but counting newlines would
    be a *plausible wrong answer*: a quoted field may legally contain one. Trading
    an exact count for a believable one is the trade this codebase keeps paying for.
    """
    content = b'a,b\n1,"line one\nline two"\n2,"x"\n'
    _patch_store(monkeypatch, content=content)

    assert flatfile.row_count(conn_type="s3", config={}, path="raw/x.csv", secret="s") == 2


def test_the_csv_count_and_the_csv_sample_walk_one_parse_configuration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1330 item 3. Counting a CSV and taking rows from it open separate Arrow
    streams; if their parse options ever differed, one would number the rows the
    other walks. A quoted newline inside a `;`-delimited file is the detector: it
    is ONE row under the sniffed delimiter and TWO under a comma, so a divergence
    shows up as a count that disagrees with the walked population.
    """
    content = b"id;note;amount\n" b'1;"line one\nline two";10\n' b"2;plain;20\n" b"3;other;30\n"
    _patch_store(monkeypatch, content=content)

    counted = flatfile.row_count(conn_type="s3", config={}, path="raw/x.csv", secret="s")
    frame, record = flatfile.read_sampled_dataframe(
        conn_type="s3",
        config={},
        path="raw/x.csv",
        secret="s",
        sample=SampleSpec(strategy="random", rows=2, seed=7),
    )

    assert counted == 3
    # The population the sampling pass itself walked — same rows, same numbering.
    assert record["total_rows"] == counted
    assert list(frame.columns) == ["id", "note", "amount"]


def test_volume_and_column_freshness_together_read_the_object_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#942 AC 2. Column freshness genuinely needs the frame; volume must then come
    off that frame rather than issuing a second, independent read of the same file.
    """
    reads: list[int] = []
    _patch_store(monkeypatch, content=_parquet(), reads=reads)

    def _second_read(**_k: Any) -> int:
        raise AssertionError("a second read was issued alongside the frame the run already had")

    monkeypatch.setattr(flatfile, "row_count", _second_read)
    out = _monitor_runner().run_monitors(
        table="raw/orders.parquet",
        schema=None,
        monitors=[_spec("volume", min_rows=1, max_rows=10), _spec("freshness", column="load_ts")],
    )

    assert [o.errored for o in out] == [False, False]
    assert reads == [], "a projected Parquet read fetches column chunks, not the whole object"


def test_a_failing_row_count_is_attempted_once_not_once_per_monitor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The count gets the same attempt-memo the frame has. Without it, three volume
    monitors on one target re-scan a failing object three times, and a transient
    failure yields inconsistent outcomes inside a single run.
    """
    attempts: list[int] = []
    _patch_store(monkeypatch, content=_parquet())

    def _boom(**_k: Any) -> int:
        attempts.append(1)
        raise RuntimeError("store unreachable")

    monkeypatch.setattr(flatfile, "row_count", _boom)
    out = _monitor_runner().run_monitors(
        table="raw/orders.parquet",
        schema=None,
        monitors=[_spec("volume", min_rows=1, max_rows=2) for _ in range(3)],
    )

    assert [o.errored for o in out] == [True, True, True]
    assert len(attempts) == 1


def test_a_csv_head_read_drops_a_row_the_range_cut_in_half(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A byte range almost always ends mid-row, and a half-row parses as a COMPLETE
    row with empty trailing fields — silently changing an inferred dtype. So the
    trailing partial line is discarded before parsing.
    """
    content = b"id,name\n" + b"".join(b"%d,abcdefghij\n" % i for i in range(200_000))
    _patch_store(monkeypatch, content=content)
    monkeypatch.setattr(flatfile, "_CSV_HEAD_BYTES", 5_000)

    df = flatfile.read_csv_head(conn_type="s3", config={}, path="x.csv", secret="s", rows=100_000)

    assert list(df.columns) == ["id", "name"]
    # Every row that survived is whole — a truncated tail would show as a NaN name.
    assert df["name"].notna().all()
    assert len(df) < 200_000  # it really was a bounded read


def test_a_range_reader_coalesces_small_sequential_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    """Reading a footer apart in small steps must not become one request per step —
    swapping one download for thousands of round trips is not an improvement.
    """
    _patch_store(monkeypatch, content=b"x" * 100_000)
    reader = flatfile.RangeReader(conn_type="s3", config={}, path="x.parquet", secret="s")

    for _ in range(50):
        reader.read(8)

    assert reader.requests == 1


# ── the range seam AT the driver boundary (#882) ── Every other IO primitive in this module has a
# test that stubs one level BELOW it (`_s3_client` / `_blob_service`) and asserts the real call
# shape.


class _RangeS3Stub:
    """boto3 stand-in recording the exact Range header and serving it honestly."""

    def __init__(self, content: bytes = b"0123456789") -> None:
        self.content = content
        self.ranges: list[str] = []

    def head_object(self, Bucket: str, Key: str) -> dict[str, Any]:  # noqa: N803 — boto3 kwargs
        assert (Bucket, Key) == ("raw", "orders/a.csv")
        return {"ContentLength": len(self.content), "LastModified": _LANDED}

    def get_object(self, Bucket: str, Key: str, Range: str) -> dict[str, Any]:  # noqa: N803
        self.ranges.append(Range)
        first, _, last = Range.removeprefix("bytes=").partition("-")
        # Inclusive end, exactly as RFC 7233 (and S3) read it.
        return {"Body": io.BytesIO(self.content[int(first) : int(last) + 1])}


def test_read_range_s3_asks_for_an_inclusive_byte_range(monkeypatch: pytest.MonkeyPatch) -> None:
    """`bytes=0-3` is FOUR bytes, not three. An off-by-one here silently drops a
    byte off every window — which, on a Parquet footer, is a corrupt read.
    """
    stub = _RangeS3Stub()
    monkeypatch.setattr(flatfile, "_s3_client", lambda cfg, secret: stub)

    got = flatfile.read_range(
        conn_type="s3", config=_S3_CONFIG, path="orders/a.csv", secret="s", start=2, length=4
    )

    assert got == b"2345"
    assert stub.ranges == ["bytes=2-5"]


def test_object_size_s3_reads_content_length(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(flatfile, "_s3_client", lambda cfg, secret: _RangeS3Stub(b"abcdefg"))
    assert (
        flatfile.object_size(conn_type="s3", config=_S3_CONFIG, path="orders/a.csv", secret="s")
        == 7
    )


class _RangeBlobStub:
    """ADLS stand-in recording (offset, length) and tracking the owed close()."""

    def __init__(self, content: bytes = b"0123456789") -> None:
        self.content = content
        self.calls: list[tuple[int | None, int | None]] = []
        self.closed = False

    def close(self) -> None:
        self.closed = True

    def get_blob_client(self, *, container: str, blob: str) -> Any:
        assert container == "raw"
        outer = self

        def _download(*, offset: int | None = None, length: int | None = None) -> Any:
            outer.calls.append((offset, length))
            start = offset or 0
            end = start + length if length is not None else len(outer.content)
            return SimpleNamespace(readall=lambda: outer.content[start:end])

        return SimpleNamespace(
            download_blob=_download,
            get_blob_properties=lambda: SimpleNamespace(
                size=len(outer.content), last_modified=_LANDED, etag='"0x8DD1"'
            ),
        )


def test_read_range_adls_uses_offset_length_and_closes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Azure takes offset+length, not an inclusive end — the one place the two
    stores' range dialects differ, and the client still owes a close().
    """
    stub = _RangeBlobStub()
    monkeypatch.setattr(flatfile, "_blob_service", lambda acfg, secret: stub)

    got = flatfile.read_range(
        conn_type="adls_gen2",
        config=_ADLS_CONFIG,
        path="orders/a.csv",
        secret="sas",
        start=2,
        length=4,
    )

    assert got == b"2345"
    assert stub.calls == [(2, 4)]
    assert stub.closed


def test_object_size_adls_reads_size_and_closes(monkeypatch: pytest.MonkeyPatch) -> None:
    stub = _RangeBlobStub(b"abcdefg")
    monkeypatch.setattr(flatfile, "_blob_service", lambda acfg, secret: stub)
    assert (
        flatfile.object_size(
            conn_type="adls_gen2", config=_ADLS_CONFIG, path="orders/a.csv", secret="sas"
        )
        == 7
    )
    assert stub.closed  # the finally must release the connection pool


def test_object_size_refuses_a_stat_that_carries_no_length(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`file_stat` models a length-less stat (`size=None`); sharing its one HEAD
    means `object_size` can now be handed one. It must refuse, not hand a `None`
    back to a `RangeReader` that would arithmetic on it.
    """
    stub = _RangeBlobStub()
    monkeypatch.setattr(flatfile, "_blob_service", lambda acfg, secret: stub)
    monkeypatch.setattr(flatfile, "_head_stat", lambda ses, path: flatfile.FileStat(_LANDED, None))

    with pytest.raises(flatfile.FlatFileReadError):
        flatfile.object_size(
            conn_type="adls_gen2", config=_ADLS_CONFIG, path="orders/a.csv", secret="sas"
        )


def test_read_range_of_nothing_asks_the_store_for_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A zero-length range is a no-op, not `bytes=5-4` — which S3 rejects outright."""
    stub = _RangeS3Stub()
    monkeypatch.setattr(flatfile, "_s3_client", lambda cfg, secret: stub)
    assert (
        flatfile.read_range(
            conn_type="s3", config=_S3_CONFIG, path="orders/a.csv", secret="s", start=5, length=0
        )
        == b""
    )
    assert stub.ranges == []


# ── degenerate objects through the new seam ──


def test_a_csv_with_only_a_header_counts_zero_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    """Zero rows is a real answer — and the one a volume monitor most needs to get
    right, since "the producer wrote a header and no data" is an incident.
    """
    _patch_store(monkeypatch, content=b"id,name\n")
    assert flatfile.row_count(conn_type="s3", config={}, path="x.csv", secret="s") == 0


def test_a_head_read_of_a_file_smaller_than_the_window_keeps_every_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The trailing-partial-line trim must not fire when the range covered the whole
    object — that would silently discard a genuinely-complete last row.
    """
    _patch_store(monkeypatch, content=b"id,name\n1,a\n2,b\n3,c")  # no trailing newline
    df = flatfile.read_csv_head(conn_type="s3", config={}, path="x.csv", secret="s", rows=100)
    assert len(df) == 3


def test_a_head_read_of_a_file_exactly_the_window_size_keeps_its_last_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The boundary the first cut of this got wrong: an object whose size EQUALS the
    window was read completely, but "I got a full window" was taken as evidence of
    truncation, so its real last row was dropped.
    """
    content = b"id,name\n1,a\n2,bcd"
    monkeypatch.setattr(flatfile, "_CSV_HEAD_BYTES", len(content))
    _patch_store(monkeypatch, content=content)

    df = flatfile.read_csv_head(conn_type="s3", config={}, path="x.csv", secret="s", rows=100)

    assert len(df) == 2 and df["name"].tolist() == ["a", "bcd"]


def test_a_malformed_freshness_column_errors_only_its_own_monitor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The isolation contract `run_monitor_specs` exists to keep. Deciding up front whether the
    frame is needed must not evaluate a bad column config OUTSIDE the per-monitor guard: that
    raises out of `run_monitors`, fails the whole run, and persists nothing — so one hand-edited
    config would take down every sibling check on the target.
    """
    _patch_store(monkeypatch)

    out = _monitor_runner().run_monitors(
        table="raw/orders.csv",
        schema=None,
        monitors=[
            _spec("volume", min_rows=1, max_rows=10),
            _spec("freshness", column="not a column!"),
        ],
    )

    assert [o.errored for o in out] == [False, True]
    assert out[0].metric_value == 0.0  # the valid sibling still produced a result


# ── bounded batch listing (#943) ──


def test_resolve_batch_consumes_a_one_shot_iterator(monkeypatch: pytest.MonkeyPatch) -> None:
    """The listing is streamed, so resolution gets ONE pass over it. A second pass
    would silently see an exhausted iterator and pick from nothing.
    """
    files = iter(_BATCH_FILES)
    assert flatfile.resolve_batch(files, pattern=_PATTERN) == "data/orders_2026-06-03.csv"


def test_resolve_batch_holds_only_the_running_best_not_the_listing() -> None:
    """#943's actual defect: every matching object was retained in a list, on a path
    that runs per scheduled run, for a prefix whose history only grows.
    """
    import gc
    import weakref

    seen: list[Any] = []
    peak: list[int] = []

    def _huge() -> Any:
        for index, year in enumerate(range(2000, 4000)):
            # Measure BEFORE creating this entry, so our own loop variable isn't counted.
            if index and index % 500 == 0:
                gc.collect()
                peak.append(sum(1 for ref in seen if ref() is not None))
            entry = flatfile.FileRef(f"data/orders_{year}-01-01.csv", _dt(1))
            seen.append(weakref.ref(entry))
            yield entry

    got = flatfile.resolve_batch(_huge(), pattern=_PATTERN)

    assert got == "data/orders_3999-01-01.csv"
    # The running bests, plus the entry the consumer is holding at the checkpoint.
    assert peak and max(peak) <= 4, f"peak retention {max(peak)} of {len(seen)} listed entries"


@pytest.mark.parametrize(
    ("files", "kwargs"),
    [
        (_BATCH_FILES, {"pattern": _PATTERN}),
        (_BATCH_FILES, {"pattern": _PATTERN, "strategy": "specific", "batch": "2026-06-02"}),
        # No capture group → the mtime fallback, including its path tie-break.
        (
            [flatfile.FileRef("a/load.csv", _dt(5)), flatfile.FileRef("b/load.csv", _dt(5))],
            {"pattern": r"load\.csv"},
        ),
        # An optional group that didn't participate on some files.
        (
            [
                flatfile.FileRef("orders_.csv", _dt(9)),
                flatfile.FileRef("orders_2026-06-01.csv", _dt(1)),
            ],
            {"pattern": r"orders_(\d{4}-\d{2}-\d{2})?\.csv"},
        ),
        # Two files sharing the greatest batch key — first-seen must win, as `max` did.
        (
            [
                flatfile.FileRef("data/orders_2026-06-03.csv", _dt(1)),
                flatfile.FileRef("x/data/orders_2026-06-03.csv", _dt(9)),
            ],
            {"pattern": _PATTERN},
        ),
    ],
)
def test_the_streaming_fold_picks_what_the_old_max_did(files: Any, kwargs: Any) -> None:
    """Equivalence guard for the rewrite. `max()` returns the FIRST maximal element;
    a fold using `>` keeps the first too — but only if written that way, and a
    `>=` would silently flip every tie. Pinned against the original formulation.
    """
    import re as _re

    compiled = _re.compile(kwargs["pattern"])
    matches = [(f, m) for f in files if (m := compiled.search(f.path))]
    if kwargs.get("strategy") == "specific":
        hits = [f for f, m in matches if m.groups() and m.group(1) == kwargs["batch"]]
        expected = flatfile._most_recent(hits)
    else:
        keyed = [(f, m.group(1)) for f, m in matches if m.groups() and m.group(1) is not None]
        expected = (
            max(keyed, key=lambda fk: fk[1])[0].path
            if keyed
            else flatfile._most_recent([f for f, _ in matches])
        )

    assert flatfile.resolve_batch(iter(files), **kwargs) == expected


def test_a_runaway_prefix_is_refused_rather_than_answered_from_a_partial_scan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both stores list ASCENDING, so the newest key — the one `latest` wants — is
    exactly what a truncated scan misses. Answering from a partial listing would
    return a confidently wrong, older batch; refusing is the honest outcome.
    """
    monkeypatch.setattr(flatfile, "_BATCH_LISTING_MAX", 3)
    monkeypatch.setattr(
        flatfile,
        "iter_files",
        _fake_listing([flatfile.FileRef(f"data/orders_2026-06-{i:02d}.csv") for i in range(1, 10)]),
    )

    with pytest.raises(flatfile.BatchListingTooLargeError, match="narrow the prefix"):
        flatfile.resolve_batch_file(
            conn_type="s3", config={}, secret="s", prefix="data/", pattern=_PATTERN
        )


def test_a_runaway_prefix_does_not_read_as_a_missing_batch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`BatchNotFoundError` means "the data hasn't landed" and SKIPS the run (#122).
    A refused listing is a failure, not an absence — conflating them would turn a
    broken target into a run that quietly reports success every night.
    """
    assert not issubclass(flatfile.BatchListingTooLargeError, flatfile.BatchNotFoundError)


def test_iter_files_releases_the_adls_client_when_abandoned_early(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The generator holds the client open across yields, so a caller that stops
    early must still return it to the pool — otherwise a refused listing leaks a
    connection on every scheduled run.
    """
    stub = _BlobStub()
    monkeypatch.setattr(flatfile, "_blob_service", lambda acfg, secret: stub)

    stream = flatfile.iter_files(
        conn_type="adls_gen2", config=_ADLS_CONFIG, prefix="orders/", secret="sas"
    )
    next(stream)  # start it, then walk away
    assert stub.closed is False
    stream.close()

    assert stub.closed is True


def test_resolve_batch_file_closes_the_listing_when_resolution_refuses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The same release, through the real call path: raising mid-listing must not
    skip the client's close().
    """
    stub = _BlobStub()
    monkeypatch.setattr(flatfile, "_blob_service", lambda acfg, secret: stub)
    monkeypatch.setattr(flatfile, "_BATCH_LISTING_MAX", 1)

    with pytest.raises(flatfile.BatchListingTooLargeError):
        flatfile.resolve_batch_file(
            conn_type="adls_gen2",
            config=_ADLS_CONFIG,
            secret="sas",
            prefix="orders/",
            pattern=r"orders/(\w)\.csv",
        )

    assert stub.closed is True


# ── preview-time listing budget (#1243) ───────────────────────────────────────


def test_preview_resolves_a_match_within_budget_untruncated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(flatfile, "iter_files", _fake_listing(_BATCH_FILES))
    result = flatfile.resolve_batch_file_preview(
        conn_type="s3",
        config={},
        secret="s",
        prefix="data/",
        pattern=_PATTERN,
        max_objects=100,
        max_seconds=5.0,
    )
    assert result.path == "data/orders_2026-06-03.csv"
    assert result.scanned == len(_BATCH_FILES)
    assert result.truncated is False


def test_preview_object_budget_stops_the_scan_and_reports_truncated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Ascending listings put the newest key last — a budget-truncated scan over
    # these 9 objects can only ever see the first 3, never the true "latest".
    files = [flatfile.FileRef(f"data/orders_2026-06-{i:02d}.csv") for i in range(1, 10)]
    monkeypatch.setattr(flatfile, "iter_files", _fake_listing(files))
    result = flatfile.resolve_batch_file_preview(
        conn_type="s3",
        config={},
        secret="s",
        prefix="data/",
        pattern=_PATTERN,
        max_objects=3,
        max_seconds=5.0,
    )
    assert result.scanned == 3
    assert result.truncated is True
    # Best-among-scanned, not the true latest — honest, not silently wrong.
    assert result.path == "data/orders_2026-06-03.csv"


def test_preview_object_budget_with_no_match_reports_truncated_not_no_data(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The scan never found a match AND never finished — this must read as "didn't
    scan enough to say" (`truncated=True`, `path=None`), never as the stronger
    "no file matches this pattern anywhere" a completed, empty scan would mean.
    """
    files = [flatfile.FileRef(f"data/other_{i}.csv") for i in range(10)]
    monkeypatch.setattr(flatfile, "iter_files", _fake_listing(files))
    result = flatfile.resolve_batch_file_preview(
        conn_type="s3",
        config={},
        secret="s",
        prefix="data/",
        pattern=_PATTERN,
        max_objects=3,
        max_seconds=5.0,
    )
    assert result.path is None
    assert result.scanned == 3
    assert result.truncated is True


def test_preview_wall_clock_budget_cuts_a_slow_listing_short(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The object budget alone can't protect an API thread against a store that is
    merely SLOW to enumerate (network latency, a huge prefix) — the wall-clock leg
    is what actually bounds how long the thread is held, independent of how many
    objects that time bought.
    """

    def _slow(**_kwargs: Any) -> Any:
        for i in range(1_000_000):
            time.sleep(0.01)
            yield flatfile.FileRef(f"data/orders_{i:07d}.csv")

    monkeypatch.setattr(flatfile, "iter_files", _slow)
    start = time.monotonic()
    result = flatfile.resolve_batch_file_preview(
        conn_type="s3",
        config={},
        secret="s",
        prefix="data/",
        pattern=_PATTERN,
        max_objects=1_000_000,  # effectively unbounded — the clock must stop it
        max_seconds=0.2,
    )
    elapsed = time.monotonic() - start
    assert result.truncated is True
    assert result.scanned < 1_000_000
    assert elapsed < 2.0, f"wall-clock budget did not bound the scan: took {elapsed}s"


def test_preview_closes_the_listing_stream_on_normal_completion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stub = _BlobStub()
    monkeypatch.setattr(flatfile, "_blob_service", lambda acfg, secret: stub)

    result = flatfile.resolve_batch_file_preview(
        conn_type="adls_gen2",
        config=_ADLS_CONFIG,
        secret="sas",
        prefix="orders/",
        pattern=r"orders/(\w)\.csv",
        max_objects=100,
        max_seconds=5.0,
    )

    assert result.path == "orders/b.csv"  # 'b' > 'a' — the stub's two blobs
    assert result.scanned == 2
    assert result.truncated is False
    assert stub.closed is True


def test_preview_never_raises_batch_listing_too_large(monkeypatch: pytest.MonkeyPatch) -> None:
    """The run path's hard cap (`_BATCH_LISTING_MAX`) is irrelevant to preview —
    even a listing far past it must come back as a bounded, honest partial, never
    the run path's `BatchListingTooLargeError`.
    """
    files = [flatfile.FileRef(f"data/orders_{i:07d}.csv") for i in range(10_000)]
    monkeypatch.setattr(flatfile, "iter_files", _fake_listing(files))
    monkeypatch.setattr(flatfile, "_BATCH_LISTING_MAX", 100)  # far below the file count above

    result = flatfile.resolve_batch_file_preview(
        conn_type="s3",
        config={},
        secret="s",
        prefix="data/",
        pattern=_PATTERN,
        max_objects=2000,
        max_seconds=5.0,
    )
    assert result.scanned == 2000
    assert result.truncated is True


# ── sampling + the scan guardrail (#595) ─────────────────────────────────────


def _set_cap(monkeypatch: pytest.MonkeyPatch, name: str, value: int) -> None:
    """Point a scan cap at ``value`` for this test (cached Settings rebuild)."""
    monkeypatch.setenv(name, str(value))
    get_settings.cache_clear()


def _csv_bytes(rows: int) -> bytes:
    header = b"id,name\n"
    body = b"".join(f"{i},n{i}\n".encode() for i in range(rows))
    return header + body


def _sampled(
    monkeypatch: pytest.MonkeyPatch,
    *,
    content: bytes,
    path: str,
    strategy: str,
    rows: int,
    seed: int | None = None,
) -> tuple[Any, dict[str, Any]]:
    _patch_store(monkeypatch, content=content)
    return flatfile.read_sampled_dataframe(
        conn_type="s3",
        config={},
        path=path,
        secret="s",
        sample=SampleSpec(strategy=strategy, rows=rows, seed=seed),
    )


@pytest.mark.parametrize("path", ["raw/big.csv", "raw/big.parquet"])
def test_a_head_sample_returns_exactly_the_first_n_rows(
    path: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    content = _csv_bytes(500) if path.endswith(".csv") else _parquet(rows=500)
    frame, record = _sampled(monkeypatch, content=content, path=path, strategy="head", rows=50)
    assert len(frame) == 50
    assert record["sampled"] is True
    assert record["rows"] == 50
    # A head sample deliberately does NOT pay for a count, so the population size
    # is honestly unknown rather than guessed.
    assert record["total_rows"] is None


def test_a_head_sample_keeps_the_first_rows_in_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    frame, _ = _sampled(
        monkeypatch,
        content=_csv_bytes(100),
        path="raw/big.csv",
        strategy="head",
        rows=5,
    )
    assert list(frame["id"]) == [0, 1, 2, 3, 4]


def test_a_head_sample_larger_than_the_file_reports_a_complete_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The off-by-one that matters: reading `rows + 1` is what distinguishes "the
    file has exactly N rows" from "the file has more". Getting this wrong puts a
    "sampled" caveat on every small target, which trains users to ignore it.
    """
    frame, record = _sampled(
        monkeypatch,
        content=_csv_bytes(12),
        path="raw/small.csv",
        strategy="head",
        rows=1000,
    )
    assert len(frame) == 12
    assert record["sampled"] is False
    assert record["total_rows"] == 12


def test_a_head_sample_of_exactly_the_file_length_is_not_a_sample(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The boundary the probe row exists for: 12 rows requested, 12 rows in the
    file. Nothing was left behind, so the verdict is complete.
    """
    frame, record = _sampled(
        monkeypatch,
        content=_csv_bytes(12),
        path="raw/small.csv",
        strategy="head",
        rows=12,
    )
    assert len(frame) == 12
    assert record["sampled"] is False and record["total_rows"] == 12


def test_a_head_sample_one_row_short_of_the_file_is_a_sample(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    frame, record = _sampled(
        monkeypatch,
        content=_csv_bytes(12),
        path="raw/small.csv",
        strategy="head",
        rows=11,
    )
    assert len(frame) == 11
    assert record["sampled"] is True and record["total_rows"] is None


@pytest.mark.parametrize("path", ["raw/big.csv", "raw/big.parquet"])
def test_a_random_sample_draws_n_distinct_rows_from_across_the_file(
    path: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    content = _csv_bytes(500) if path.endswith(".csv") else _parquet(rows=500)
    frame, record = _sampled(
        monkeypatch, content=content, path=path, strategy="random", rows=40, seed=11
    )
    ids = list(frame["id"])
    assert len(ids) == 40
    assert len(set(ids)) == 40
    assert record == {
        "strategy": "random",
        "requested_rows": 40,
        "rows": 40,
        "total_rows": 500,
        "sampled": True,
        "seed": 11,
    }
    # Not merely "40 rows": a head sample would give 40 too. What makes it random
    # is that the draw reaches past the head of the file.
    assert max(ids) > 100


def test_a_random_sample_is_reproducible_under_a_seed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first, _ = _sampled(
        monkeypatch,
        content=_csv_bytes(300),
        path="raw/big.csv",
        strategy="random",
        rows=20,
        seed=5,
    )
    second, _ = _sampled(
        monkeypatch,
        content=_csv_bytes(300),
        path="raw/big.csv",
        strategy="random",
        rows=20,
        seed=5,
    )
    assert list(first["id"]) == list(second["id"])


def test_a_random_sample_bigger_than_the_file_reads_it_all_and_says_so(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    frame, record = _sampled(
        monkeypatch,
        content=_csv_bytes(9),
        path="raw/small.csv",
        strategy="random",
        rows=500,
        seed=1,
    )
    assert len(frame) == 9
    assert record["sampled"] is False and record["total_rows"] == 9


def test_sampling_an_empty_file_yields_a_typed_empty_frame_not_a_crash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A header-only CSV is a real landing-zone state. The frame must keep its
    COLUMNS, or every check errors with "column not found" instead of failing
    honestly against zero rows.
    """
    frame, record = _sampled(
        monkeypatch,
        content=b"id,name\n",
        path="raw/empty.csv",
        strategy="head",
        rows=10,
    )
    assert list(frame.columns) == ["id", "name"]
    assert len(frame) == 0
    assert record["sampled"] is False


def test_sampling_an_unknown_file_format_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_store(monkeypatch)
    with pytest.raises(ValueError, match="unsupported flat-file format"):
        flatfile.read_sampled_dataframe(
            conn_type="s3",
            config={},
            path="raw/orders.txt",
            secret="s",
            sample=SampleSpec(strategy="head", rows=10),
        )


def test_a_sampled_head_read_never_pulls_the_whole_object(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The property the whole feature rests on. A sampled read that still
    downloads the object would be the same OOM wearing a caveat — so this asserts
    the SEAM (no whole-object download, bounded range bytes), not the row count,
    which is right either way.
    """
    content = _csv_bytes(900_000)
    assert len(content) > 4 * flatfile._CSV_HEAD_BYTES, "fixture must dwarf the head window"
    reads: list[int] = []
    ranges: list[tuple[int, int]] = []
    _patch_store(monkeypatch, content=content, reads=reads, ranges=ranges)

    frame, _ = flatfile.read_sampled_dataframe(
        conn_type="s3",
        config={},
        path="raw/big.csv",
        secret="s",
        sample=SampleSpec(strategy="head", rows=100),
    )

    assert len(frame) == 100
    assert reads == [], "the whole object was downloaded for a 100-row sample"
    # 100 rows live in the first kilobytes, so ONE head window covers them. The
    # bound is the window, not the object — which is what makes this survive 2 GB.
    assert sum(length for _, length in ranges) <= flatfile._CSV_HEAD_BYTES


def test_a_sampled_run_stamps_every_result_with_what_it_saw(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The acceptance criterion in one test: a check that passed on a sample must
    say so, on the result row rather than only in the run log.
    """
    _patch_store(monkeypatch, content=_csv_bytes(500))
    runner = flatfile.FlatFileCheckRunner(
        conn_type="s3",
        config={},
        secret="x",
        sampling=SampleSpec(strategy="head", rows=10),
    )
    outcome = runner.run_checks(
        table="raw/big.csv",
        schema=None,
        checks=[
            CheckSpec("expect_column_values_to_not_be_null", {"column": "id"}),
            CheckSpec("expect_column_values_to_not_be_null", {"column": "name"}),
        ],
    )
    assert [c.success for c in outcome.checks] == [True, True]
    assert all(c.sampling is not None and c.sampling["sampled"] is True for c in outcome.checks)


def test_an_unsampled_run_records_no_sampling_claim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`None` — not a `sampled: false` record — so the read API's "complete read"
    case is the same shape for a suite that never opted in and for every result
    written before the feature existed.
    """
    _patch_store(monkeypatch, content=_csv_bytes(20))
    runner = flatfile.FlatFileCheckRunner(conn_type="s3", config={}, secret="x")
    outcome = runner.run_checks(
        table="raw/small.csv",
        schema=None,
        checks=[CheckSpec("expect_column_values_to_not_be_null", {"column": "id"})],
    )
    assert outcome.checks[0].sampling is None


def test_an_oversized_file_is_refused_before_it_is_downloaded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#755's failure mode, inverted: instead of SIGKILLing the child and leaving
    the run `running` for an hour with no memory-attributed reason, the run ends
    with a sentence naming the knob.
    """
    reads: list[int] = []
    _patch_store(monkeypatch, content=_csv_bytes(10), reads=reads, size=999_000_000)
    runner = flatfile.FlatFileCheckRunner(conn_type="s3", config={}, secret="x")

    with pytest.raises(ScanTooLargeError, match="RUN_MAX_SCAN_BYTES"):
        runner.run_checks(
            table="raw/huge.csv",
            schema=None,
            checks=[CheckSpec("expect_column_values_to_not_be_null", {"column": "id"})],
        )
    assert reads == [], "the guardrail must refuse BEFORE the download, not after"


def test_a_sampled_run_is_allowed_past_the_byte_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sampling is the sanctioned way past the size probe: the read is bounded by
    the sample, so the object's own size stops being a memory fact. If the cap
    still applied, the feature would be unreachable exactly where it is needed.
    """
    _patch_store(monkeypatch, content=_csv_bytes(500), size=999_000_000)
    runner = flatfile.FlatFileCheckRunner(
        conn_type="s3",
        config={},
        secret="x",
        sampling=SampleSpec(strategy="head", rows=25),
    )
    outcome = runner.run_checks(
        table="raw/huge.csv",
        schema=None,
        checks=[CheckSpec("expect_column_values_to_not_be_null", {"column": "id"})],
    )
    assert outcome.checks[0].sampling is not None
    assert outcome.checks[0].sampling["rows"] == 25


def test_a_sample_over_the_row_cap_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_store(monkeypatch, content=_csv_bytes(10))
    runner = flatfile.FlatFileCheckRunner(
        conn_type="s3",
        config={},
        secret="x",
        sampling=SampleSpec(strategy="head", rows=9_000_000),
    )
    with pytest.raises(ScanTooLargeError, match="sample of 9,000,000"):
        runner.run_checks(
            table="raw/x.csv",
            schema=None,
            checks=[CheckSpec("expect_column_values_to_not_be_null", {"column": "id"})],
        )


def test_a_disabled_byte_cap_lets_a_huge_file_through(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The off-switch has to actually be off — a cap of 0 read as "zero bytes
    allowed" would refuse every run on the operator's own instruction to stop
    checking.
    """
    _set_cap(monkeypatch, "RUN_MAX_SCAN_BYTES", 0)
    _patch_store(monkeypatch, content=_csv_bytes(10), size=999_000_000)
    stats: list[int] = []

    def _stat(**_k: Any) -> Any:
        stats.append(1)
        return flatfile.FileStat(_LANDED, 999_000_000)

    monkeypatch.setattr(flatfile, "file_stat", _stat)
    runner = flatfile.FlatFileCheckRunner(conn_type="s3", config={}, secret="x")
    outcome = runner.run_checks(
        table="raw/huge.csv",
        schema=None,
        checks=[CheckSpec("expect_column_values_to_not_be_null", {"column": "id"})],
    )
    assert outcome.checks[0].success is True
    assert stats == [], "a disabled cap must skip the probe, not just ignore its answer"


def test_a_store_that_reports_no_size_is_not_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A missing content-length is not evidence of a large file. Refusing on an
    unknown size would break every run against a store that omits the header — a
    guardrail failing closed on ignorance, which is worse than the risk it guards.
    """
    monkeypatch.setattr(flatfile, "file_stat", lambda **k: flatfile.FileStat(_LANDED, None))
    monkeypatch.setattr(flatfile, "download_bytes", lambda **k: _csv_bytes(5))
    runner = flatfile.FlatFileCheckRunner(conn_type="s3", config={}, secret="x")
    outcome = runner.run_checks(
        table="raw/x.csv",
        schema=None,
        checks=[CheckSpec("expect_column_values_to_not_be_null", {"column": "id"})],
    )
    assert outcome.checks[0].success is True


def test_a_column_freshness_monitor_on_an_oversized_file_errors_only_itself(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The guardrail covers the monitor path too — a column-freshness monitor pulls the same whole
    object a check run does. It must NOT sample instead: a MAX over a sample is a *smaller*
    maximum, so a sampled freshness monitor reports healthy data as critically stale.
    """
    content = b"id,load_ts\n1,2026-06-29T00:00:00\n"
    _patch_store(monkeypatch, content=content, size=999_000_000)
    runner = flatfile.FlatFileCheckRunner(
        conn_type="s3",
        config={},
        secret="x",
        sampling=SampleSpec(strategy="head", rows=10),
    )
    out = runner.run_monitors(
        table="raw/huge.csv",
        schema=None,
        monitors=[_spec("freshness", column="load_ts"), _spec("freshness")],
    )
    assert out[0].errored is True
    assert "RUN_MAX_SCAN_BYTES" in (out[0].error_message or "")
    assert out[1].errored is False, "arrival-time freshness needs no data read"


def test_the_refusal_message_survives_the_monitor_loops_classifier(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`run_monitor_specs` classifies unmarked exceptions into a generic sentence, because a driver
    message can carry a credential (#828/#900). This one is DataQ-authored, so it is
    `SafeMonitorError`-marked and persists verbatim — otherwise the most actionable error in the
    feature would read "the run failed to execute".
    """
    _patch_store(monkeypatch, content=b"id,load_ts\n1,2026-06-29T00:00:00\n", size=999_000_000)
    out = _monitor_runner().run_monitors(
        table="raw/huge.csv",
        schema=None,
        monitors=[_spec("freshness", column="load_ts")],
    )
    assert "over the scan cap" in (out[0].error_message or "")


def test_the_monitor_guardrail_costs_no_extra_metadata_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The establishment probe already asks the store for this object's metadata,
    and it now returns the size alongside the arrival time. A second HEAD per run
    on a per-schedule path is exactly the overhead #854 exists to remove.
    """
    stats: list[int] = []

    def _stat(**_k: Any) -> Any:
        stats.append(1)
        return flatfile.FileStat(_LANDED, 4096)

    monkeypatch.setattr(flatfile, "file_stat", _stat)
    monkeypatch.setattr(
        flatfile, "download_bytes", lambda **k: b"id,load_ts\n1,2026-06-29T00:00:00\n"
    )
    _monitor_runner().run_monitors(
        table="raw/orders.csv",
        schema=None,
        monitors=[_spec("freshness", column="load_ts"), _spec("freshness")],
    )
    assert stats == [1]


def test_a_csv_head_window_grows_until_it_holds_the_requested_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A head sample bigger than the starting window must not come back short.
    The failure this guards is silent: a truncated read yields FEWER rows, every
    check still evaluates, and the run reports a clean verdict on a fraction of
    the data it claimed.
    """
    content = _csv_bytes(400_000)
    ranges: list[tuple[int, int]] = []
    _patch_store(monkeypatch, content=content, ranges=ranges)

    frame, record = flatfile.read_sampled_dataframe(
        conn_type="s3",
        config={},
        path="raw/big.csv",
        secret="s",
        # Comfortably more rows than one `_CSV_HEAD_BYTES` window holds.
        sample=SampleSpec(strategy="head", rows=200_000),
    )

    assert len(frame) == 200_000
    assert record["sampled"] is True
    assert len(ranges) > 1, "the window never grew — this test would pass trivially"


def test_a_csv_head_sample_keeps_the_unsampled_readers_dtypes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Turning sampling on must not change a check's verdict through a DTYPE
    change. The head read parses its own bounded window (`_window_frame`, not the
    full read's `read_csv_bytes`, since #2011), so this equivalence is asserted
    rather than inherited from a shared call.
    """
    content = _csv_bytes(50)
    _patch_store(monkeypatch, content=content)
    sampled, _ = flatfile.read_sampled_dataframe(
        conn_type="s3",
        config={},
        path="raw/x.csv",
        secret="s",
        sample=SampleSpec(strategy="head", rows=10),
    )
    full = flatfile.read_dataframe(conn_type="s3", config={}, path="raw/x.csv", secret="s")
    assert list(sampled.dtypes) == list(full.dtypes)


def test_a_csv_head_sample_respects_a_non_comma_delimiter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#476's defect, in the new reader: a `;`-delimited file parsed with the
    pandas default comma yields ONE column named after the whole header — and
    every column check then errors, or worse, a row-count check passes on garbage.
    The sampled path shares the sniffing seam precisely so it cannot regress.
    """
    content = b"id;name\n" + b"".join(f"{i};n{i}\n".encode() for i in range(50))
    _patch_store(monkeypatch, content=content)
    frame, _ = flatfile.read_sampled_dataframe(
        conn_type="s3",
        config={},
        path="raw/semi.csv",
        secret="s",
        sample=SampleSpec(strategy="head", rows=10),
    )
    assert list(frame.columns) == ["id", "name"]


def test_a_csv_head_sample_never_splits_a_row_across_the_window_boundary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A byte range almost always ends mid-row, and a half-row parses as a
    COMPLETE row with empty trailing fields — silently changing an inferred dtype
    (a truncated `12345` becomes `123`). The last partial line is dropped for the
    same reason `read_csv_head` drops it.
    """
    # Rows are wide enough that the first window is guaranteed to cut one.
    wide = b"id,payload\n" + b"".join(f"{i},{'x' * 500}\n".encode() for i in range(10_000))
    _patch_store(monkeypatch, content=wide)
    frame, _ = flatfile.read_sampled_dataframe(
        conn_type="s3",
        config={},
        path="raw/wide.csv",
        secret="s",
        sample=SampleSpec(strategy="head", rows=100),
    )
    assert len(frame) == 100
    # Every retained row must be whole: same id sequence, same payload length.
    assert list(frame["id"]) == list(range(100))
    assert set(frame["payload"].str.len()) == {500}


# ── /code-review follow-ups: C4, C6, J1 (#595) ───────────────────────────────


def _quoted_csv(rows: int) -> bytes:
    """A CSV whose every row carries an embedded newline inside a quoted field."""
    body = b"".join(f'{i},"line one\nline two {i}"\n'.encode() for i in range(rows))
    return b"id,note\n" + body


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (b"a,b\n1,2\n3,4\n", b"a,b\n1,2\n3,4"),  # trailing newline is a boundary
        (b"a,b\n1,2\n3,", b"a,b\n1,2"),  # partial final row dropped
        (b'a,b\n1,"x\ny"\n2,', b'a,b\n1,"x\ny"'),  # newline INSIDE quotes is not a cut
        (b'a,b\n1,"x\ny', b"a,b"),  # cut lands mid-quote: fall back further
        (b"one enormous line with no newline", b"one enormous line with no newline"),
        (
            b'a,b\n1,"he said ""hi""\nnext"\n2,',
            b'a,b\n1,"he said ""hi""\nnext"',
        ),  # "" escape
    ],
)
def test_the_row_boundary_is_quote_aware(raw: bytes, expected: bytes) -> None:
    """C4. A newline is NOT a row boundary — a quoted field may contain one, and cutting there
    leaves an unterminated quote that pandas rejects outright with "EOF inside string".

    Asserted on `row_boundary_end` itself, the function the read actually calls: it
    used to be reached through a slicing `trim_to_row_boundary` wrapper, and once
    #2011 stopped slicing, testing through that wrapper would have left the live
    index convention covered only indirectly.
    """
    assert raw[: flatfile.row_boundary_end(raw)] == expected
    assert raw[: flatfile.row_boundary_end(bytearray(raw))] == expected


def test_a_head_sample_of_a_quoted_csv_parses_instead_of_raising(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """C4 end to end. Before the quote-aware cut this raised
    `pandas.errors.ParserError: EOF inside string` — on a file the unsampled read
    handles perfectly, intermittently, decided by nothing but where the growing
    window happened to land.
    """
    content = _quoted_csv(60_000)
    _patch_store(monkeypatch, content=content)

    frame, record = flatfile.read_sampled_dataframe(
        conn_type="s3",
        config={},
        path="raw/quoted.csv",
        secret="s",
        sample=SampleSpec(strategy="head", rows=50),
    )

    assert len(frame) == 50
    assert record["sampled"] is True
    # Every retained row must be WHOLE — the embedded newline is data, not a
    # row break, so the note column keeps both of its lines.
    assert list(frame["id"]) == list(range(50))
    assert all("line one\nline two" in note for note in frame["note"])


def test_the_bounded_schema_head_read_is_quote_aware_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The same defect lived in `read_csv_head` (#882) before #595 touched it —
    the schema/profile read every schema-drift run and dry-run preview takes. Age
    is not a disposition (CONTRIBUTING 3a), and both paths now share one cut.
    """
    _patch_store(monkeypatch, content=_quoted_csv(200_000))
    frame = flatfile.read_csv_head(conn_type="s3", config={}, path="raw/q.csv", secret="s", rows=5)
    assert list(frame.columns) == ["id", "note"]
    assert len(frame) == 5


# ── read_csv_projected_sample (#2000 — the profiler's bounded CSV read) ─────


def _wide_csv_bytes(rows: int, cols: int) -> bytes:
    """A CSV wide enough that reaching ``rows`` needs more than one head window."""
    header = ",".join(f"c{i}" for i in range(cols)) + "\n"
    body = b"".join(
        (",".join(str(r * cols + i) for i in range(cols)) + "\n").encode() for r in range(rows)
    )
    return header.encode() + body


def test_read_csv_projected_sample_never_downloads_the_whole_object(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#2000: the profiler used to `download_bytes` the entire object before
    applying `nrows`/`usecols` — proven here on the SEAM (bytes actually
    fetched via `read_range`), not on the returned frame, which would pass
    just as well against the unfixed whole-object read.
    """
    ranges: list[tuple[int, int]] = []
    content = _wide_csv_bytes(rows=300_000, cols=20)
    _patch_store(monkeypatch, content=content, ranges=ranges)

    frame = flatfile.read_csv_projected_sample(
        conn_type="s3",
        config={},
        path="raw/wide.csv",
        secret="s",
        rows=100_000,
        usecols=lambda name: name in {"c0", "c1"},
    )

    assert list(frame.columns) == ["c0", "c1"]
    assert len(frame) == 100_000
    total_read = sum(length for _, length in ranges)
    assert total_read < len(content) * 0.7, "bounded read must not approach the full object"
    assert len(ranges) > 1, "the window never grew — this test would pass trivially"


def test_read_csv_projected_sample_respects_a_non_comma_delimiter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#934: the bounded read shares the sniffing seam, so a `;`-delimited file
    doesn't parse as one column named after the whole header.
    """
    content = b"id;name\n" + b"".join(f"{i};n{i}\n".encode() for i in range(50))
    _patch_store(monkeypatch, content=content)

    frame = flatfile.read_csv_projected_sample(
        conn_type="s3", config={}, path="raw/semi.csv", secret="s", rows=10
    )

    assert list(frame.columns) == ["id", "name"]
    assert len(frame) == 10


def test_read_csv_projected_sample_never_splits_a_row_across_the_window_boundary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Quote-aware trimming at the window boundary applies to the profiler's
    bounded read too, not only the run path's `_sampled_frame`.
    """
    wide = b"id,payload\n" + b"".join(f"{i},{'x' * 500}\n".encode() for i in range(10_000))
    _patch_store(monkeypatch, content=wide)

    frame = flatfile.read_csv_projected_sample(
        conn_type="s3", config={}, path="raw/wide2.csv", secret="s", rows=100
    )

    assert len(frame) == 100
    assert list(frame["id"]) == list(range(100))
    assert set(frame["payload"].str.len()) == {500}


def test_read_csv_projected_sample_raises_a_classified_error_on_an_oversized_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A malformed/pathological row that never terminates within the configured
    scan-byte cap must fail loudly and classified — not silently keep doubling
    the window out toward the object's own size (defeating the bound), and not
    silently return a truncated, incomplete profile.
    """
    _set_cap(monkeypatch, "RUN_MAX_SCAN_BYTES", 4 * 1024 * 1024)
    # One giant unterminated "row" with no further newline, well past the cap.
    content = b"id,payload\n" + (b"x" * (8 * 1024 * 1024))
    _patch_store(monkeypatch, content=content)

    with pytest.raises(flatfile.FlatFileReadError, match="scan cap"):
        flatfile.read_csv_projected_sample(
            conn_type="s3", config={}, path="raw/huge_row.csv", secret="s", rows=100
        )


def _wide_ok_csv(rows: int) -> bytes:
    """Well-formed (never malformed) but wide enough that reaching a large
    ``rows`` target costs more bytes than a small scan cap allows.
    """
    return b"id,payload\n" + b"".join(f"{i},{'x' * 50}\n".encode() for i in range(rows))


def test_read_csv_projected_sample_raises_when_the_target_needs_more_than_the_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rows here are entirely well-formed — the failure is that REACHING the
    requested sample size costs more bytes than the configured cap, not that
    any single row is broken. Before the cap became unconditional, a frame
    that already held some rows was treated as "making progress" and the
    window kept doubling past the cap toward the object's own size — silently
    reintroducing the exact unbounded read #2000 exists to fix.
    """
    _set_cap(monkeypatch, "RUN_MAX_SCAN_BYTES", 2 * 1024 * 1024)
    content = _wide_ok_csv(200_000)
    _patch_store(monkeypatch, content=content)

    with pytest.raises(flatfile.FlatFileReadError, match="scan cap"):
        flatfile.read_csv_projected_sample(
            conn_type="s3", config={}, path="raw/wide_ok.csv", secret="s", rows=50_000
        )


def test_read_csv_projected_sample_scan_cap_disabled_allows_growth_past_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``RUN_MAX_SCAN_BYTES=0`` disables the scan cap entirely, matching the
    existing `enforce_byte_cap`/`enforce_sample_cap` convention elsewhere in
    this module — the SAME wide file the capped test above refuses is read to
    completion here.
    """
    _set_cap(monkeypatch, "RUN_MAX_SCAN_BYTES", 0)
    content = _wide_ok_csv(200_000)
    _patch_store(monkeypatch, content=content)

    frame = flatfile.read_csv_projected_sample(
        conn_type="s3", config={}, path="raw/wide_ok.csv", secret="s", rows=50_000
    )
    assert len(frame) == 50_000


def test_a_sampled_run_is_bounded_by_the_scan_cap_too(monkeypatch: pytest.MonkeyPatch) -> None:
    """The scan-byte cap defaults onto every `_csv_head_frame` caller, not just
    the profiler's — a suite-run sample of a legitimately wide CSV must not
    silently walk the window out toward the whole object either.
    """
    _set_cap(monkeypatch, "RUN_MAX_SCAN_BYTES", 2 * 1024 * 1024)
    content = _wide_ok_csv(200_000)
    _patch_store(monkeypatch, content=content)

    with pytest.raises(flatfile.FlatFileReadError, match="scan cap"):
        flatfile.read_sampled_dataframe(
            conn_type="s3",
            config={},
            path="raw/wide_ok.csv",
            secret="s",
            sample=SampleSpec(strategy="head", rows=50_000),
        )


def test_read_csv_projected_sample_builds_one_store_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#2000 review: threading ``session=None`` through every doubling read let
    each `_extend_window` call open and tear down its own throwaway client —
    N+1 client constructions per profile where the old whole-object read made
    exactly one. Patches the CLIENT FACTORY (`_fake_s3`), not `read_range`,
    which is blind to client construction by definition.
    """
    log = _fake_s3(monkeypatch, _csv_bytes(400_000))

    frame = flatfile.read_csv_projected_sample(
        conn_type="s3", config=_S3_CONFIG, path="raw/big.csv", secret="s", rows=200_000
    )

    assert len(frame) == 200_000
    assert len(log["ranges"]) > 1, "one request only — this test would pass trivially"
    assert len(log["clients"]) == 1


# ── the head window's growth (#2011) ────────────────────────────────────────
# The window used to double and re-parse its WHOLE buffered prefix at every step,
# so reaching 100k rows on a wide CSV cost O(n log n) parse work plus a peak of
# buffer + two full copies of it. These assert the new growth and the absence of
# those copies ON THE SEAM, since the returned frame is identical either way —
# which is exactly why the cost survived #2000's review of the behaviour.


def _count_parses(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Count `_window_frame` calls — one parse of the buffered prefix each."""
    parses: list[int] = []
    real = flatfile._window_frame

    def _counted(*args: Any, **kwargs: Any) -> Any:
        parses.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(flatfile, "_window_frame", _counted)
    return parses


def test_the_head_window_projects_its_target_instead_of_only_doubling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The headline. Doubling from 1 MiB to the ~24 MiB a 200k-row sample of this
    file needs takes five steps, each re-parsing everything buffered so far; the
    bytes-per-row the first window already revealed gets there in two.
    """
    content = _wide_csv_bytes(400_000, 10)
    assert len(content) > 16 * 1024 * 1024, "the target must need several doublings"
    _patch_store(monkeypatch, content=content)
    parses = _count_parses(monkeypatch)

    frame = flatfile.read_csv_projected_sample(
        conn_type="s3", config={}, path="raw/wide.csv", secret="s", rows=200_000
    )

    assert len(frame) == 200_000
    assert len(parses) <= 3


def test_a_front_loaded_file_fetches_no_more_than_a_doubling_walk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#2022: a few very wide OPENING rows used to make the whole-buffer average
    project a window many times what the file needed — this 22.9 MB object was
    read in full, where doubling 1 → 2 → 4 MiB reaches the 100k rows in 4 MiB.
    The rate now comes from the buffer's most recent rows, which are already the
    narrow remainder. The walk must still take the two parses the projection
    exists for, not fall back to the doubling it is being compared with.
    """
    content = (
        b"id,payload\n"
        + b"".join(f"{i},{'w' * 5_000}\n".encode() for i in range(200))
        + b"".join(f"{i},{'n' * 10}\n".encode() for i in range(1_000_000))
    )
    ranges: list[tuple[int, int]] = []
    _patch_store(monkeypatch, content=content, ranges=ranges)
    parses = _count_parses(monkeypatch)

    frame = flatfile.read_csv_projected_sample(
        conn_type="s3", config={}, path="raw/front_loaded.csv", secret="s", rows=100_000
    )

    assert len(frame) == 100_000
    assert list(frame["id"][:3]) == [0, 1, 2]
    fetched = sum(length for _, length in ranges)
    assert fetched <= 4 * 1024 * 1024, f"fetched {fetched:,} bytes; doubling needs 4 MiB"
    assert len(parses) == 2


def test_the_projection_prices_only_the_rows_not_yet_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#2079 review: the window is an offset from the start of the file, so the
    projection must be the bytes already buffered plus the REMAINING rows at the
    tail rate. Multiplying the tail rate by the whole target re-priced the 60k
    narrow rows already read at the rate of the wide band behind the tail —
    26.4 MB fetched for a target that sits at ~9.2 MB. Bound: never more than
    twice what the target row actually needs.
    """
    content = (
        b"id,payload\n"
        + b"".join(f"{i},{'n' * 10}\n".encode() for i in range(60_000))
        + b"".join(f"{i},{'w' * 5_000}\n".encode() for i in range(1_500))
        + b"".join(f"{i},{'n' * 10}\n".encode() for i in range(1_000_000))
    )
    limit = 100_000
    needed = 0
    for _ in range(limit + 1):  # the header line, then `limit` data rows
        needed = content.index(b"\n", needed) + 1
    ranges: list[tuple[int, int]] = []
    _patch_store(monkeypatch, content=content, ranges=ranges)

    frame = flatfile.read_csv_projected_sample(
        conn_type="s3", config={}, path="raw/mid_band.csv", secret="s", rows=limit
    )

    assert len(frame) == limit
    fetched = sum(length for _, length in ranges)
    assert fetched <= 2 * needed, f"fetched {fetched:,} bytes for a target at {needed:,}"


def test_a_first_window_wide_throughout_stays_correct_and_bounded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The limit #2022 leaves, pinned rather than left to be rediscovered: when
    the very wide opening rows fill the ENTIRE first window, no row in it is
    evidence of the narrow remainder, so the projection is high. What must hold is
    that the read stays correct and inside the budget — the right rows, and never
    past the object or `RUN_MAX_SCAN_BYTES`.
    """
    cap = 8 * 1024 * 1024
    _set_cap(monkeypatch, "RUN_MAX_SCAN_BYTES", cap)
    content = (
        b"id,payload\n"
        + b"".join(f"{i},{'w' * 20_000}\n".encode() for i in range(60))
        + b"".join(f"{i},{'n' * 10}\n".encode() for i in range(1_000_000))
    )
    ranges: list[tuple[int, int]] = []
    _patch_store(monkeypatch, content=content, ranges=ranges)

    frame = flatfile.read_csv_projected_sample(
        conn_type="s3", config={}, path="raw/thin_prefix.csv", secret="s", rows=100_000
    )

    assert len(frame) == 100_000
    assert list(frame["id"][:3]) == [0, 1, 2]
    fetched = sum(length for _, length in ranges)
    assert fetched <= cap, "an over-projection must still be clamped to the scan cap"
    assert fetched <= len(content)


def test_the_growth_rate_is_measured_over_the_last_rows_not_the_last_bytes() -> None:
    """Two hundred 5 KB rows then two hundred 10-byte ones: the last half of the
    BYTES is all wide rows, the last half of the ROWS all narrow. The narrow width
    is the one that predicts the rest of the file (#2022).
    """
    buffered = bytearray(b"id,payload\n")
    buffered += b"".join(f"{i},{'w' * 5_000}\n".encode() for i in range(200))
    buffered += b"".join(f"{i},nnnnnnn\n".encode() for i in range(100, 300))

    rate = flatfile._tail_bytes_per_row(buffered, rows=400)

    assert rate == pytest.approx(len(b"299,nnnnnnn\n"), abs=1)


def test_the_growth_rate_ignores_the_trailing_partial_row() -> None:
    """A window cut mid-row ends in a fragment that is not a row's width."""
    buffered = bytearray(b"a,b\n1,2\n3,4\n5,6\n" + b"7," + b"x" * 10_000)

    assert flatfile._tail_bytes_per_row(buffered, rows=3) == pytest.approx(4)


def test_the_growth_rate_is_unknown_without_a_complete_row() -> None:
    """No newline at all — nothing to measure, so the walk just doubles."""
    buffered = bytearray(b"x" * 1024)

    assert flatfile._tail_bytes_per_row(buffered, rows=1) is None
    assert flatfile._next_window(1024, buffered=buffered, rows=1, limit=10) == 2048


def test_a_quoted_newline_can_only_make_the_growth_rate_smaller() -> None:
    """Embedded newlines split one row into several lines, so the tail measures
    more lines than rows and UNDERestimates — the direction `_next_window`'s
    never-less-than-doubling floor absorbs, never an over-fetch.
    """
    plain = bytearray(b"id,note\n" + b"".join(b'%d,"abcdefgh"\n' % i for i in range(100)))
    quoted = bytearray(b"id,note\n" + b"".join(b'%d,"abcd\nefgh"\n' % i for i in range(100)))

    plain_rate = flatfile._tail_bytes_per_row(plain, rows=100)
    quoted_rate = flatfile._tail_bytes_per_row(quoted, rows=100)

    assert plain_rate is not None and quoted_rate is not None
    assert quoted_rate < plain_rate


def test_the_head_window_sniffs_the_delimiter_once_per_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The sniff decoded 64 KiB of the buffer again on every growth step, because
    it sat inside the per-iteration parse. It is a property of the file, not of
    the window, so it is taken once and passed down.
    """
    _patch_store(monkeypatch, content=_wide_csv_bytes(400_000, 10))
    sniffs: list[int] = []
    real = flatfile.sniff_delimiter

    def _counted(sample: bytes) -> str:
        sniffs.append(1)
        return real(sample)

    monkeypatch.setattr(flatfile, "sniff_delimiter", _counted)

    flatfile.read_csv_projected_sample(
        conn_type="s3", config={}, path="raw/wide.csv", secret="s", rows=200_000
    )

    assert sniffs == [1]


def test_the_window_is_parsed_through_a_view_never_a_copy_of_it() -> None:
    """`_BufferView` borrows the window's bytes rather than copying them — the
    copy is what a `bytes(buffered)` plus a slicing trim cost twice over on a
    128 MiB window. Proved by mutating the source AFTER the stream exists.
    """
    buffered = bytearray(b"a,b\n1,x\n")
    stream = flatfile._BufferView(memoryview(buffered))
    buffered[4:8] = b"9,z\n"

    assert stream.read() == b"a,b\n9,z\n"


def test_the_buffer_view_keeps_the_io_seek_contract() -> None:
    """A stream handed to a third-party parser must fail the way `io` says it does:
    an unknown ``whence`` is a `ValueError` (not the raw `KeyError` a dict lookup
    gives), and a negative position is an error rather than a silent clamp to 0 —
    which would re-read the window from the top and look like valid data.
    """
    view = flatfile._BufferView(memoryview(bytearray(b"abcdef")))

    with pytest.raises(ValueError, match="whence"):
        view.seek(0, 99)
    with pytest.raises(OSError, match="negative seek"):
        view.seek(-5)
    assert view.seek(100) == 6 and view.read() == b""


def test_the_window_can_still_grow_after_a_parse_released_its_view() -> None:
    """A bytearray cannot be resized while a memoryview of it is alive, so a view
    left unreleased turns the next fetch into `BufferError` — the growth path's
    one hard constraint, asserted rather than trusted.
    """
    buffered = bytearray(b"a,b\n1,x\n")
    flatfile._window_frame(buffered, limit=10, reached_eof=True, delimiter=",")

    buffered += b"2,y\n"  # BufferError if the parse's view outlived it

    assert len(buffered) == 12


@pytest.mark.parametrize(("name", "content"), ADVERSARIAL_CSV_BODIES, ids=lambda v: v)
def test_a_bounded_head_read_equals_the_whole_buffer_parse(
    monkeypatch: pytest.MonkeyPatch, name: str, content: bytes
) -> None:
    """Equivalence is the acceptance bar: whatever the bounded read does to reach
    its target, the frame must be what ONE `read_csv` of the whole body yields.
    These bodies carry the hazards a DataFrame fixture cannot — quoted newlines
    and delimiters, doubled quotes, CRLF, a BOM, blank lines, a missing trailing
    newline, and columns whose type changes partway down.
    """
    _patch_store(monkeypatch, content=content)

    frame = flatfile.read_csv_projected_sample(
        conn_type="s3", config={}, path="raw/adversarial.csv", secret="s", rows=1_000
    )

    expected = flatfile.read_csv_bytes(io.BytesIO(content), nrows=1_000)
    pd.testing.assert_frame_equal(frame, expected)


#: Row templates whose framing is hostile to a window boundary, scaled up so the
#: read must actually grow. The `ADVERSARIAL_CSV_BODIES` battery above is bytes,
#: not megabytes, so every one of those reaches EOF inside the FIRST window — it
#: covers the single-window path only, which is not the path #2011 changed.
_HOSTILE_ROW_SHAPES = {
    # A newline inside quotes is a row boundary to a naive scan and not to the parser.
    "quoted_newline": (b"id,note\n", '{i},"line one\nline two {i}"\n'),
    # A cut at "\n" leaves the preceding "\r" in the kept prefix.
    "crlf": (b"id,note\r\n", "{i},note {i}\r\n"),
    # The delimiter inside quotes must not be counted as one.
    "quoted_delimiter": (b"id,amount\n", '{i},"1,000,{i}"\n'),
    # "" escapes interact with the quote-parity count the boundary scan uses.
    "doubled_quotes": (b"id,note\n", '{i},"he said ""hi"" {i}"\n'),
}


@pytest.mark.parametrize("shape", sorted(_HOSTILE_ROW_SHAPES), ids=lambda v: v)
def test_a_grown_head_read_equals_the_whole_buffer_parse(
    monkeypatch: pytest.MonkeyPatch, shape: str
) -> None:
    """The same equivalence over a read that actually GROWS, on the framings the
    growth is most likely to split wrongly. Parametrized over four of them rather
    than the quoted-newline case alone: three of these were only ever exercised at
    single-window size, where the growth path this covers never runs at all.
    """
    header, row = _HOSTILE_ROW_SHAPES[shape]
    content = header + b"".join(row.format(i=i).encode() for i in range(120_000))
    assert len(content) > 2 * 1024 * 1024, "the read must need more than one window"
    _patch_store(monkeypatch, content=content)
    parses = _count_parses(monkeypatch)

    frame = flatfile.read_csv_projected_sample(
        conn_type="s3", config={}, path="raw/hostile.csv", secret="s", rows=100_000
    )

    assert len(parses) > 1, "one window only — this test would prove nothing"
    expected = flatfile.read_csv_bytes(io.BytesIO(content), nrows=100_000)
    pd.testing.assert_frame_equal(frame, expected)


def test_an_empty_object_fails_the_same_way_a_whole_buffer_parse_does(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A zero-byte object has no header to parse, so pandas refuses it. The bounded
    read must refuse it the SAME way — not as a scan-cap error (nothing was
    over-read) and not as an empty frame, which would profile as a real, columnless
    file.
    """
    _patch_store(monkeypatch, content=b"")

    with pytest.raises(pd.errors.EmptyDataError):
        flatfile.read_csv_projected_sample(
            conn_type="s3", config={}, path="raw/empty.csv", secret="s", rows=100
        )


def test_a_grown_head_reads_dtypes_match_the_whole_buffer_parse(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A column that is all-integer for the first window and gains a float and a
    blank later must end up with the dtype a single whole-buffer parse gives it —
    otherwise the profiler's type inference silently changes with the file's size.
    """
    rows = b"".join(f"{i},{i}\n".encode() for i in range(200_000))
    content = b"id,amount\n" + rows + b"200000,3.5\n200001,\n"
    assert len(rows) > 2 * 1024 * 1024, "the type change must fall past the first window"
    _patch_store(monkeypatch, content=content)

    frame = flatfile.read_csv_projected_sample(
        conn_type="s3", config={}, path="raw/types.csv", secret="s", rows=200_002
    )

    expected = flatfile.read_csv_bytes(io.BytesIO(content), nrows=200_002)
    assert frame["amount"].dtype == expected["amount"].dtype
    pd.testing.assert_frame_equal(frame, expected)


def test_the_head_window_never_fetches_past_the_scan_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A projected jump must be clamped to the cap BEFORE the fetch. Doubling could
    only overshoot a cap that is not a power-of-two multiple of the window; a
    projection can overshoot any cap, and fetching 24 MiB to then refuse the read
    is the unbounded read the cap exists to prevent.
    """
    cap = 3 * 1024 * 1024
    _set_cap(monkeypatch, "RUN_MAX_SCAN_BYTES", cap)
    ranges: list[tuple[int, int]] = []
    _patch_store(monkeypatch, content=_wide_csv_bytes(400_000, 10), ranges=ranges)

    with pytest.raises(flatfile.FlatFileReadError, match="scan cap"):
        flatfile.read_csv_projected_sample(
            conn_type="s3", config={}, path="raw/wide.csv", secret="s", rows=200_000
        )

    assert sum(length for _, length in ranges) <= cap


def test_a_row_count_expectation_is_refused_on_a_sampled_flat_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """C6. The expectation would observe the SAMPLE and report it as the file's
    size — a healthy 5M-row file with `min_value=4M` failing critically forever.
    Per-check `error` (#122), so its siblings on the same frame still evaluate.
    """
    _patch_store(monkeypatch, content=_csv_bytes(500))
    runner = flatfile.FlatFileCheckRunner(
        conn_type="s3",
        config={},
        secret="x",
        sampling=SampleSpec(strategy="head", rows=10),
    )
    outcome = runner.run_checks(
        table="raw/big.csv",
        schema=None,
        checks=[
            CheckSpec("expect_column_values_to_not_be_null", {"column": "id"}),
            CheckSpec("expect_table_row_count_to_be_between", {"min_value": 400}),
            CheckSpec("expect_column_values_to_not_be_null", {"column": "name"}),
        ],
    )

    assert [c.errored for c in outcome.checks] == [False, True, False]
    assert "row-count expectation cannot run against a sampled dataset" in (
        outcome.checks[1].error_message or ""
    )
    # Submission order preserved — `run_service` zips these onto its own list, so
    # a shuffle would attribute results to the wrong checks.
    assert [c.expectation_type for c in outcome.checks] == [
        "expect_column_values_to_not_be_null",
        "expect_table_row_count_to_be_between",
        "expect_column_values_to_not_be_null",
    ]
    assert outcome.success is False


def test_a_refused_row_count_check_carries_no_sampling_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The record describes a READ, and a refused check performed none — claiming
    it saw 10 rows would be the overclaim the field exists to prevent. Its message
    already names sampling as the cause.
    """
    _patch_store(monkeypatch, content=_csv_bytes(500))
    runner = flatfile.FlatFileCheckRunner(
        conn_type="s3",
        config={},
        secret="x",
        sampling=SampleSpec(strategy="head", rows=10),
    )
    outcome = runner.run_checks(
        table="raw/big.csv",
        schema=None,
        checks=[
            CheckSpec("expect_table_row_count_to_be_between", {"min_value": 400}),
            CheckSpec("expect_column_values_to_not_be_null", {"column": "id"}),
        ],
    )
    assert outcome.checks[0].sampling is None
    assert outcome.checks[1].sampling is not None


def test_a_row_count_expectation_runs_normally_on_an_unsampled_flat_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Scoped to sampling: unsampled, the count IS the file's and the expectation
    is valid. A blanket ban would delete a working check from every suite.
    """
    _patch_store(monkeypatch, content=_csv_bytes(5))
    runner = flatfile.FlatFileCheckRunner(conn_type="s3", config={}, secret="x")
    outcome = runner.run_checks(
        table="raw/small.csv",
        schema=None,
        checks=[
            CheckSpec(
                "expect_table_row_count_to_be_between",
                {"min_value": 1, "max_value": 10},
            )
        ],
    )
    assert outcome.checks[0].success is True


def test_a_file_that_shrank_between_the_count_and_the_take_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """J1. Parquet's random sample is still two passes — a footer count, then a
    take — and a landing zone is exactly where an object is re-uploaded between
    them. (CSV no longer has this failure mode at all: its draw and its count are
    the same pass since #1329, which is why this test moved off CSV.)
    """
    big = _parquet(rows=1_000)
    small = _parquet(rows=20)
    live = {"content": big}
    counted = flatfile.row_count

    def _shrink_after_the_count(**kwargs: Any) -> int:
        # The re-upload lands between the count and the take, reproduced by
        # INTENT rather than by a call tally.
        total = counted(**kwargs)
        live["content"] = small
        return total

    def _read_range(*, start: int, length: int, **_k: Any) -> bytes:
        return live["content"][start : start + length]

    monkeypatch.setattr(flatfile, "file_stat", lambda **k: flatfile.FileStat(_LANDED, len(big)))
    monkeypatch.setattr(flatfile, "read_range", _read_range)
    monkeypatch.setattr(
        flatfile, "object_pin", lambda **k: flatfile.ObjectPin(len(live["content"]))
    )
    monkeypatch.setattr(flatfile, "row_count", _shrink_after_the_count)

    with pytest.raises(SamplingDrawError, match="changed while it was being sampled"):
        flatfile.read_sampled_dataframe(
            conn_type="s3",
            config={},
            path="raw/moving.parquet",
            secret="s",
            sample=SampleSpec(strategy="random", rows=100, seed=1),
        )


def test_a_random_sample_covering_the_whole_file_never_builds_an_index_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """J4. `list(range(total))` is ~40 MB of Python ints at 1.4M rows, and
    `take_indices` would gather-copy every batch through it purely to reproduce
    the batches it was handed — all for a "sample" that changes nothing. Asserted
    on the SEAM, because the returned frame is identical either way.
    """
    _patch_store(monkeypatch, content=_csv_bytes(30))
    monkeypatch.setattr(
        flatfile,
        "take_indices",
        lambda *a, **k: pytest.fail("a full-coverage sample must not gather through indices"),
    )

    frame, record = flatfile.read_sampled_dataframe(
        conn_type="s3",
        config={},
        path="raw/small.csv",
        secret="s",
        sample=SampleSpec(strategy="random", rows=500, seed=1),
    )
    assert len(frame) == 30
    assert record["sampled"] is False and record["total_rows"] == 30


# ── efficiency seams (#1329) ─────────────────────────────────────────────────
# Every assertion here is on the SEAM — clients constructed, requests issued,
# bytes fetched — because none of it is visible in the returned frame.


class _FakeS3Client:
    """A boto3 S3 client over one canned object, counting what it is asked for."""

    def __init__(self, content: bytes, log: dict[str, Any]) -> None:
        self._content = content
        self._log = log
        self.closed = False

    def head_object(self, **_kwargs: Any) -> dict[str, Any]:
        self._log["heads"] += 1
        return {"ContentLength": len(self._content), "LastModified": self._log["last_modified"]}

    def get_object(
        self, *, Range: str | None = None, **_kwargs: Any  # noqa: N803 — boto3 kwargs
    ) -> dict[str, Any]:
        if Range is None:
            self._log["downloads"] += 1
            return {"Body": io.BytesIO(self._content)}
        first, last = Range.removeprefix("bytes=").split("-")
        start, end = int(first), int(last)
        self._log["ranges"].append((start, end - start + 1))
        if start >= len(self._content):
            raise RuntimeError("InvalidRange 416")
        return {"Body": io.BytesIO(self._content[start : end + 1])}

    def replace(self, content: bytes, *, last_modified: datetime | None = None) -> None:
        """The object is re-uploaded (shrunk or grown) mid-run — for every client.

        ``last_modified`` re-stamps the arrival time the store reports, which a real
        re-upload always does; it lands on the log so every client sees it (#2007).
        """
        self._content = content
        self._log["content"] = content
        if last_modified is not None:
            self._log["last_modified"] = last_modified

    def close(self) -> None:
        self.closed = True


def _fake_s3(monkeypatch: pytest.MonkeyPatch, content: bytes) -> dict[str, Any]:
    """Patch the CLIENT FACTORY, leaving the real `read_range`/`object_size` in play.

    Patching `read_range` — what every other test here does — is blind to client
    construction by definition, which is how a client per range request survived
    every review of the behaviour.
    """
    log: dict[str, Any] = {
        "clients": [],
        "heads": 0,
        "downloads": 0,
        "ranges": [],
        "content": content,
        "last_modified": _LANDED,
    }

    def _factory(_cfg: Any, _secret: str) -> _FakeS3Client:
        client = _FakeS3Client(log["content"], log)
        log["clients"].append(client)
        return client

    monkeypatch.setattr(flatfile, "_s3_client", _factory)
    return log


def test_one_sampled_read_builds_one_store_client(monkeypatch: pytest.MonkeyPatch) -> None:
    """A range walk issues many requests where the pre-#882 code issued one
    download, so a client per request is pure overhead on exactly the access
    pattern sampling introduced.
    """
    log = _fake_s3(monkeypatch, _csv_bytes(400_000))

    frame, _ = flatfile.read_sampled_dataframe(
        conn_type="s3",
        config=_S3_CONFIG,
        path="raw/big.csv",
        secret="s",
        sample=SampleSpec(strategy="head", rows=200_000),
    )

    assert len(frame) == 200_000
    assert len(log["ranges"]) > 1, "one request only — this test would pass trivially"
    assert len(log["clients"]) == 1


def test_a_random_sampled_read_builds_one_store_client(monkeypatch: pytest.MonkeyPatch) -> None:
    """The random path opens more seams than head (count/stream/metadata), so it
    is the one most likely to leak a client per stage.
    """
    log = _fake_s3(monkeypatch, _csv_bytes(50_000))

    frame, _ = flatfile.read_sampled_dataframe(
        conn_type="s3",
        config=_S3_CONFIG,
        path="raw/big.csv",
        secret="s",
        sample=SampleSpec(strategy="random", rows=100, seed=3),
    )

    assert len(frame) == 100
    assert len(log["clients"]) == 1


def test_a_sampled_read_closes_the_client_it_opened(monkeypatch: pytest.MonkeyPatch) -> None:
    """A session that outlives its read is a leaked connection pool in a worker
    that runs thousands of them.
    """
    log = _fake_s3(monkeypatch, _csv_bytes(5_000))

    flatfile.read_sampled_dataframe(
        conn_type="s3",
        config=_S3_CONFIG,
        path="raw/big.csv",
        secret="s",
        sample=SampleSpec(strategy="head", rows=10),
    )

    assert [client.closed for client in log["clients"]] == [True]


def test_separate_reads_never_share_a_client(monkeypatch: pytest.MonkeyPatch) -> None:
    """Amortising WITHIN one read, never across reads: a module-level cache would
    hand a Celery prefork child a client its parent opened, and boto3 clients are
    not fork-safe.
    """
    log = _fake_s3(monkeypatch, _csv_bytes(1_000))
    for _ in range(2):
        flatfile.read_sampled_dataframe(
            conn_type="s3",
            config=_S3_CONFIG,
            path="raw/big.csv",
            secret="s",
            sample=SampleSpec(strategy="head", rows=10),
        )

    assert len(log["clients"]) == 2
    assert log["clients"][0] is not log["clients"][1]


def _semicolon_csv(rows: int) -> bytes:
    return b"id;name\n" + b"".join(f"{i};n{i}\n".encode() for i in range(rows))


def test_the_delimiter_sniff_costs_no_request_of_its_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The sniff used to issue its own `_SNIFF_BYTES` range GET immediately before
    opening a stream whose first window covers those same bytes — one wasted round
    trip per sampled CSV read, invisible in the frame.
    """
    ranges: list[tuple[int, int]] = []
    _patch_store(monkeypatch, content=_semicolon_csv(5_000), ranges=ranges)

    frame, _ = flatfile.read_sampled_dataframe(
        conn_type="s3",
        config={},
        path="raw/semi.csv",
        secret="s",
        sample=SampleSpec(strategy="random", rows=20, seed=2),
    )

    # The sniff still WORKS — a `;` file parsed with the pandas default comma is
    # one column named after the whole header (#476).
    assert list(frame.columns) == ["id", "name"]
    assert [r for r in ranges if r[1] == flatfile._SNIFF_BYTES] == []


def test_counting_a_csv_sniffs_without_a_second_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`row_count` backs the volume monitor, which runs on every scheduled suite —
    the same wasted round trip, on the hottest flat-file path there is.
    """
    ranges: list[tuple[int, int]] = []
    _patch_store(monkeypatch, content=_semicolon_csv(300), ranges=ranges)

    assert flatfile.row_count(conn_type="s3", config={}, path="raw/semi.csv", secret="s") == 300
    assert [r for r in ranges if r[1] == flatfile._SNIFF_BYTES] == []
    assert len(ranges) == 1, "the whole small file is one window — anything more is the sniff"


def test_a_growing_head_window_fetches_only_the_delta(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Re-reading `[0, window)` on every doubling made reaching 4 MB cost
    1 + 2 + 4 = 7 MB. Bounded, and pure waste — asserted on the ranges, since the
    frame is byte-identical either way.
    """
    ranges: list[tuple[int, int]] = []
    _patch_store(monkeypatch, content=_csv_bytes(400_000), ranges=ranges)

    frame, _ = flatfile.read_sampled_dataframe(
        conn_type="s3",
        config={},
        path="raw/big.csv",
        secret="s",
        sample=SampleSpec(strategy="head", rows=200_000),
    )

    assert len(frame) == 200_000
    assert len(ranges) > 1, "the window never grew — this test would pass trivially"
    # Contiguous and disjoint: every request starts where the last one ended.
    cursor = 0
    for start, length in ranges:
        assert start == cursor
        cursor += length
    assert sum(length for _, length in ranges) == cursor


def test_a_sampled_run_probes_the_objects_metadata_per_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`run_service` drives ONE runner through checks then monitors, and
    `FlatFileCheckRunner._stat` memoises the object's metadata for the rest of
    THAT PHASE (#2007) — and the sampled read does not trust even that memo
    (#2004): a stat taken before the read can predate a file that grew, so the
    checks read HEADs fresh just like the volume count always has.

    Three HEADs, not two: one when `run_monitors` establishes `arrived_at` via
    `_stat`, one for the checks phase's own sampled read, and one for the volume
    count — the reads are deliberately never unified, since each one's job is to
    describe the object as it stands AT THAT READ, not at some earlier probe.
    """
    log = _fake_s3(monkeypatch, _csv_bytes(500))

    runner = flatfile.FlatFileCheckRunner(
        conn_type="s3",
        config=_S3_CONFIG,
        secret="x",
        sampling=SampleSpec(strategy="head", rows=10),
    )
    outcome = runner.run_checks(
        table="raw/big.csv",
        schema=None,
        checks=[CheckSpec("expect_column_values_to_not_be_null", {"column": "id"})],
    )
    monitors = runner.run_monitors(
        table="raw/big.csv", schema=None, monitors=[_spec("volume", min_rows=1, max_rows=10_000)]
    )

    assert outcome.checks[0].success is True
    assert monitors[0].errored is False
    assert (monitors[0].observed_value or {})["row_count"] == 500
    assert log["heads"] == 3, "a sampled read must probe fresh, not reuse the runner's own memo"


def test_a_stale_oversized_stat_ends_the_head_window_at_the_real_eof(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A concurrent external shrink between a read's OWN HEAD and its first
    range GET must not turn into a request past the new EOF (S3/ADLS answer
    416, not empty) — the short-read-is-EOF rule in `_extend_window` protects
    against this regardless of where the (now stale) size came from. #2004
    removed the caller-supplied `stat` this test used to poison directly, so
    the race is reproduced against the read's own internal probe instead.
    """
    content = _csv_bytes(30)
    log = _fake_s3(monkeypatch, content)
    real_object_pin = flatfile.object_pin

    def _stat_then_shrink(**kwargs: Any) -> flatfile.ObjectPin:
        pin = real_object_pin(**kwargs)
        for client in log["clients"]:
            client.replace(content)  # already shrunk to `content`'s real length
        # The pre-shrink (oversized) length, from a store that reports no version to pin.
        return flatfile.ObjectPin(pin.size + 5_000_000)

    monkeypatch.setattr(flatfile, "object_pin", _stat_then_shrink)

    frame, record = flatfile.read_sampled_dataframe(
        conn_type="s3",
        config=_S3_CONFIG,
        path="raw/big.csv",
        secret="s",
        sample=SampleSpec(strategy="head", rows=1_000),
    )

    assert len(frame) == 30
    assert record["sampled"] is False
    assert all(start < len(content) for start, _ in log["ranges"])


def test_a_grown_head_sample_is_walked_past_the_runners_old_stat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`FlatFileCheckRunner._stat` is memoised per phase and can predate a
    later read within it. Before #2004 the checks read
    seeded its session from that memo, so rows appended after it were invisible
    to a `head` sample and `total_rows` under-reported the population.
    """
    log = _fake_s3(monkeypatch, _csv_bytes(100))
    runner = flatfile.FlatFileCheckRunner(
        conn_type="s3",
        config=_S3_CONFIG,
        secret="x",
        sampling=SampleSpec(strategy="head", rows=1_000),
    )
    runner._stat("raw/big.csv")  # establishes an old, small memo
    for client in log["clients"]:
        client.replace(_csv_bytes(400))

    outcome = runner.run_checks(
        table="raw/big.csv",
        schema=None,
        checks=[CheckSpec("expect_column_values_to_not_be_null", {"column": "id"})],
    )

    assert outcome.checks[0].success is True
    sampling = outcome.checks[0].sampling
    assert sampling is not None
    assert sampling["rows"] == 400
    assert sampling["total_rows"] == 400
    assert sampling["sampled"] is False


def test_a_grown_random_csv_sample_is_walked_past_the_runners_old_stat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Same growth scenario as the `head` test, over the single-pass reservoir
    path (#1329): the reservoir's own walked count is `total`, so a stale-small
    runner memo must not cap it below the grown object's real population.
    """
    log = _fake_s3(monkeypatch, _csv_bytes(100))
    runner = flatfile.FlatFileCheckRunner(
        conn_type="s3",
        config=_S3_CONFIG,
        secret="x",
        sampling=SampleSpec(strategy="random", rows=50, seed=3),
    )
    runner._stat("raw/big.csv")  # establishes an old, small memo
    for client in log["clients"]:
        client.replace(_csv_bytes(400))

    outcome = runner.run_checks(
        table="raw/big.csv",
        schema=None,
        checks=[CheckSpec("expect_column_values_to_not_be_null", {"column": "id"})],
    )

    assert outcome.checks[0].success is True
    sampling = outcome.checks[0].sampling
    assert sampling is not None
    assert sampling["rows"] == 50
    assert sampling["total_rows"] == 400
    assert sampling["sampled"] is True


def test_a_grown_random_parquet_sample_is_walked_past_the_runners_old_stat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Parquet keeps the count-then-take shape, so this exercises the OTHER
    reader `_open_batch_stream` opens: the take's footer must reflect the grown
    object, not the runner's earlier, now-stale, HEAD.
    """
    log = _fake_s3(monkeypatch, _parquet(100))
    runner = flatfile.FlatFileCheckRunner(
        conn_type="s3",
        config=_S3_CONFIG,
        secret="x",
        sampling=SampleSpec(strategy="random", rows=50, seed=3),
    )
    runner._stat("raw/big.parquet")  # establishes an old, small memo
    for client in log["clients"]:
        client.replace(_parquet(400))

    outcome = runner.run_checks(
        table="raw/big.parquet",
        schema=None,
        checks=[CheckSpec("expect_column_values_to_not_be_null", {"column": "id"})],
    )

    assert outcome.checks[0].success is True
    sampling = outcome.checks[0].sampling
    assert sampling is not None
    assert sampling["rows"] == 50
    assert sampling["total_rows"] == 400
    assert sampling["sampled"] is True


def test_a_parquet_object_that_shrinks_between_count_and_take_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The take must size the object afresh — served from the count's memo it
    would read against a length the object no longer has and hand pyarrow a
    truncated tail instead of the actionable refusal.
    """
    big = _parquet(2_000)
    log = _fake_s3(monkeypatch, big)
    real_count = flatfile.parquet_row_count

    def _count_then_shrink(**kwargs: Any) -> int:
        total = real_count(**kwargs)
        for client in log["clients"]:
            client.replace(_parquet(50))
        return total

    monkeypatch.setattr(flatfile, "parquet_row_count", _count_then_shrink)

    with pytest.raises(SamplingDrawError):
        flatfile.read_sampled_dataframe(
            conn_type="s3",
            config=_S3_CONFIG,
            path="raw/big.parquet",
            secret="s",
            sample=SampleSpec(strategy="random", rows=100, seed=1),
        )


def _ts_csv_bytes(rows: int) -> bytes:
    header = b"id,load_ts\n"
    body = b"".join(f"{i},2026-06-29T00:00:00\n".encode() for i in range(rows))
    return header + body


def test_freshness_reports_a_file_re_uploaded_after_the_checks_phase(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Arrival-time freshness answers "when did the producer last deliver?", and
    `run_service` drives ONE runner through checks and then monitors. A memo taken
    by the checks phase predates anything that landed during it, so a producer that
    JUST delivered read as hours late — the exact incident this monitor exists to
    catch, inverted (#2007).
    """
    log = _fake_s3(monkeypatch, _csv_bytes(100))
    runner = flatfile.FlatFileCheckRunner(conn_type="s3", config=_S3_CONFIG, secret="x")
    runner.run_checks(
        table="raw/big.csv",
        schema=None,
        checks=[CheckSpec("expect_column_values_to_not_be_null", {"column": "id"})],
    )
    delivered = datetime(2026, 7, 2, 12, 0, tzinfo=UTC)
    for client in log["clients"]:
        client.replace(_csv_bytes(400), last_modified=delivered)

    out = runner.run_monitors(table="raw/big.csv", schema=None, monitors=[_spec("freshness")])

    assert out[0].errored is False
    assert (out[0].observed_value or {})["max_timestamp"].startswith("2026-07-02T12:00")


def test_freshness_reports_a_stale_copy_restored_after_the_checks_phase(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The other direction, and the worse one: the checks phase memoised a RECENT
    arrival time, then the object was overwritten by an older copy. Reading the memo
    reports the stale file as fresh — a freshness monitor that misses a violation is
    worse than one that manufactures it (#2007).
    """
    log = _fake_s3(monkeypatch, _csv_bytes(100))
    runner = flatfile.FlatFileCheckRunner(conn_type="s3", config=_S3_CONFIG, secret="x")
    runner.run_checks(
        table="raw/big.csv",
        schema=None,
        checks=[CheckSpec("expect_column_values_to_not_be_null", {"column": "id"})],
    )
    restored = datetime(2026, 1, 3, 0, 0, tzinfo=UTC)
    for client in log["clients"]:
        client.replace(_csv_bytes(100), last_modified=restored)

    out = runner.run_monitors(table="raw/big.csv", schema=None, monitors=[_spec("freshness")])

    assert out[0].errored is False
    assert (out[0].observed_value or {})["max_timestamp"].startswith("2026-01-03")


def test_the_monitor_byte_cap_sees_a_file_grown_past_it_after_the_checks_phase(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The guardrail exists to refuse a whole-object load that would OOM the worker,
    so it has to weigh the object as it stands at the read it is guarding. Off the
    checks phase's memo, a file that has since grown past the cap is waved straight
    through into `read_dataframe` (#2007).
    """
    _set_cap(monkeypatch, "RUN_MAX_SCAN_BYTES", 4096)
    log = _fake_s3(monkeypatch, _ts_csv_bytes(50))
    runner = flatfile.FlatFileCheckRunner(conn_type="s3", config=_S3_CONFIG, secret="x")
    runner.run_checks(
        table="raw/big.csv",
        schema=None,
        checks=[CheckSpec("expect_column_values_to_not_be_null", {"column": "id"})],
    )
    grown = _ts_csv_bytes(5_000)
    assert len(grown) > 4096, "the replacement must actually cross the cap"
    for client in log["clients"]:
        client.replace(grown)

    out = runner.run_monitors(
        table="raw/big.csv", schema=None, monitors=[_spec("freshness", column="load_ts")]
    )

    assert out[0].errored is True
    assert "over the scan cap" in (out[0].error_message or "")
    assert log["downloads"] == 1, "the grown object must be refused, not downloaded"


def test_the_checks_phase_still_probes_the_objects_metadata_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The per-phase rule must not cost the checks phase a second HEAD: a full-object
    run still guards off ONE probe, as it did when the memo was runner-lifetime.
    """
    log = _fake_s3(monkeypatch, _csv_bytes(100))
    runner = flatfile.FlatFileCheckRunner(conn_type="s3", config=_S3_CONFIG, secret="x")

    runner.run_checks(
        table="raw/big.csv",
        schema=None,
        checks=[CheckSpec("expect_column_values_to_not_be_null", {"column": "id"})],
    )

    assert log["heads"] == 1


def test_the_volume_count_sees_rows_appended_after_the_checks_phase(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The count is never memoised at all — not even within the monitors phase."""
    log = _fake_s3(monkeypatch, _csv_bytes(100))

    runner = flatfile.FlatFileCheckRunner(
        conn_type="s3",
        config=_S3_CONFIG,
        secret="x",
        sampling=SampleSpec(strategy="head", rows=10),
    )
    runner.run_checks(
        table="raw/big.csv",
        schema=None,
        checks=[CheckSpec("expect_column_values_to_not_be_null", {"column": "id"})],
    )
    for client in log["clients"]:
        client.replace(_csv_bytes(400))

    monitors = runner.run_monitors(
        table="raw/big.csv", schema=None, monitors=[_spec("volume", min_rows=1, max_rows=10_000)]
    )

    assert monitors[0].errored is False
    assert (monitors[0].observed_value or {})["row_count"] == 400


def test_one_sampled_read_heads_the_object_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without a caller-supplied stat the read must still HEAD once, not once per
    reader it opens — the random path opens a counting stream and a taking one.
    """
    log = _fake_s3(monkeypatch, _csv_bytes(20_000))

    flatfile.read_sampled_dataframe(
        conn_type="s3",
        config=_S3_CONFIG,
        path="raw/big.csv",
        secret="s",
        sample=SampleSpec(strategy="random", rows=50, seed=7),
    )

    assert log["heads"] == 1


def test_a_random_csv_sample_walks_the_object_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """The headline: a CSV has no cheap count, so counting it and then taking the
    drawn positions streamed the whole object TWICE for one sample. Asserted in
    BYTES, because the returned frame is a valid sample either way.
    """
    content = _csv_bytes(200_000)
    ranges: list[tuple[int, int]] = []
    _patch_store(monkeypatch, content=content, ranges=ranges)

    frame, record = flatfile.read_sampled_dataframe(
        conn_type="s3",
        config={},
        path="raw/big.csv",
        secret="s",
        sample=SampleSpec(strategy="random", rows=100, seed=5),
    )

    fetched = sum(length for _, length in ranges)
    assert len(frame) == 100
    assert record["total_rows"] == 200_000
    # It really did walk the file (a short read would be a broken sample), and
    # walked it once — two passes is >= 2x, one is ~1x.
    assert len(content) <= fetched < len(content) * 1.5


def test_a_random_csv_sample_reads_the_rows_in_file_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reservoir is unordered; the frame handed to GX and to the row locator is
    read positionally, so the ordering contract the two-pass take had must hold.
    """
    _patch_store(monkeypatch, content=_csv_bytes(5_000))
    frame, _ = flatfile.read_sampled_dataframe(
        conn_type="s3",
        config={},
        path="raw/big.csv",
        secret="s",
        sample=SampleSpec(strategy="random", rows=40, seed=8),
    )
    ids = list(frame["id"])
    assert ids == sorted(ids)
    assert len(set(ids)) == 40


def test_a_random_csv_sample_of_a_quoted_file_keeps_whole_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An embedded newline inside a quoted field is data, not a row break — and
    the single-pass draw counts rows as the PARSER sees them, so a sampler that
    counted newlines would draw positions that do not exist.
    """
    _patch_store(monkeypatch, content=_quoted_csv(3_000))
    frame, record = flatfile.read_sampled_dataframe(
        conn_type="s3",
        config={},
        path="raw/quoted.csv",
        secret="s",
        sample=SampleSpec(strategy="random", rows=25, seed=6),
    )
    assert record["total_rows"] == 3_000
    assert len(frame) == 25
    assert all("line one\nline two" in note for note in frame["note"])
    assert list(frame["id"]) == sorted(frame["id"])


@pytest.mark.parametrize(
    ("name", "content", "rows"),
    [
        ("header_only", b"id,name\n", 0),
        ("crlf", b"id,name\r\n" + b"".join(f"{i},n{i}\r\n".encode() for i in range(40)), 40),
        ("semicolons", b"id;name\n" + b"".join(f"{i};n{i}\n".encode() for i in range(40)), 40),
        ("tabs", b"id\tname\n" + b"".join(f"{i}\tn{i}\n".encode() for i in range(40)), 40),
        ("pipes", b"id|name\n" + b"".join(f"{i}|n{i}\n".encode() for i in range(40)), 40),
        ("no_trailing_newline", b"id,name\n0,a\n1,b", 2),
        ("under_the_sniff_window", b"id,name\n0,a\n", 1),
    ],
)
def test_a_random_csv_sample_survives_awkward_csv_shapes(
    name: str, content: bytes, rows: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every one of these is a real landing-zone file, and each one either changes
    where a row boundary is or how wide a row is.
    """
    _patch_store(monkeypatch, content=content)
    frame, record = flatfile.read_sampled_dataframe(
        conn_type="s3",
        config={},
        path=f"raw/{name}.csv",
        secret="s",
        sample=SampleSpec(strategy="random", rows=10, seed=1),
    )
    assert list(frame.columns) == ["id", "name"], name
    assert record["total_rows"] == rows, name
    assert len(frame) == min(rows, 10), name
    assert record["sampled"] is (rows > 10), name


def test_a_random_csv_sample_of_an_empty_object_is_refused_like_any_other_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A zero-byte object has no header, so it has no columns to check — the read
    must fail loudly rather than hand GX a frame with no schema.
    """
    import pyarrow.lib

    _patch_store(monkeypatch, content=b"")
    with pytest.raises(pyarrow.lib.ArrowInvalid, match="Empty CSV file"):
        flatfile.read_sampled_dataframe(
            conn_type="s3",
            config={},
            path="raw/empty.csv",
            secret="s",
            sample=SampleSpec(strategy="random", rows=10, seed=1),
        )


@pytest.mark.parametrize(("name", "frame"), ADVERSARIAL_FRAMES)
def test_a_random_csv_sample_survives_adversarial_values(
    name: str, frame: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The values a real landing zone carries — mixed types, NaN/Inf, unicode,
    unhashables — through the CSV writer and back out of a single-pass draw.
    """
    content = frame.to_csv(index=False).encode()
    _patch_store(monkeypatch, content=content)
    sampled, record = flatfile.read_sampled_dataframe(
        conn_type="s3",
        config={},
        path=f"raw/{name}.csv",
        secret="s",
        sample=SampleSpec(strategy="random", rows=2, seed=1),
    )
    assert record["total_rows"] == len(frame), name
    assert len(sampled) == min(len(frame), 2), name


def test_the_profiler_and_drift_readers_release_their_store_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A ``RangeReader`` built without a session owns a live client; a reader that
    is never closed leaves the pool to ``__del__`` — a slow leak in a long-lived
    worker once ``pq.ParquetFile`` lands in a reference cycle.
    """
    from types import SimpleNamespace

    from backend.app.services import profile_service, schema_drift

    # Refcounting would close an abandoned reader on function exit and mask the
    # leak; only an explicit close may count.
    monkeypatch.setattr(flatfile.RangeReader, "__del__", lambda self: None)
    log = _fake_s3(monkeypatch, _parquet(20))
    connection = SimpleNamespace(type="s3", config=_S3_CONFIG, secret_ref="ref")
    secrets = SimpleNamespace(get=lambda _ref: "s")

    frame = profile_service._read_parquet_sample(
        conn_type="s3", config=_S3_CONFIG, path="raw/x.parquet", secret="s", columns=["id"]
    )
    names = profile_service.list_file_columns(
        connection, path="raw/x.parquet", file_format=None, secret_store=secrets  # type: ignore[arg-type]
    )
    schema = schema_drift._file_columns(
        connection, path="raw/x.parquet", file_format=None, secret_store=secrets  # type: ignore[arg-type]
    )

    assert len(frame) == 20 and names == ["id", "load_ts"] and len(schema) == 2
    assert log["clients"] and all(client.closed for client in log["clients"])


# ───────────── service-principal auth reaches every ADLS door (#1680) ─────────────


def test_every_adls_read_path_authenticates_with_the_service_principal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One credential factory for the adapter test AND the flat-file reads — an auth mode wired
    at one door and not its sibling is a known defect class here.
    """
    import azure.identity as azid
    import azure.storage.blob as azblob

    from backend.app.datasources import adls

    monkeypatch.setattr(adls, "_token_cache", {})
    credentials: list[tuple[Any, ...]] = []
    clients: list[Any] = []

    class _Cred:
        def __init__(self, *args: Any, **_: Any) -> None:
            credentials.append(args)

        def get_token_info(self, *_scopes: str, options: Any = None) -> Any:
            from azure.core.credentials import AccessTokenInfo

            return AccessTokenInfo("t", 2**31 - 1)

        def close(self) -> None:
            pass

    class _Container:
        def list_blobs(self, **_: Any) -> Any:
            return iter([SimpleNamespace(name="p/a.csv", last_modified=None)])

    class _Client:
        def __init__(self, **kwargs: Any) -> None:
            self.credential = kwargs["credential"]
            clients.append(self)

        def get_container_client(self, _name: str) -> _Container:
            return _Container()

        def close(self) -> None:
            pass

    monkeypatch.setattr(azid, "ClientSecretCredential", _Cred)
    monkeypatch.setattr(azblob, "BlobServiceClient", _Client)
    config = {
        "account_url": "https://onelake.blob.fabric.microsoft.com",
        "container": "ws",
        "auth_type": "service_principal",
        "tenant_id": "t-1",
        "client_id": "c-1",
    }

    files = flatfile.list_files(conn_type="adls_gen2", config=config, prefix="p/", secret="cs")
    with flatfile.StoreSession(conn_type="adls_gen2", config=config, secret="cs") as session:
        session.blob_service  # noqa: B018 — materialises the session's client

    assert [f.path for f in files] == ["p/a.csv"]
    assert all(isinstance(c.credential, adls._CachedClientSecretCredential) for c in clients)
    for client in clients:
        client.credential.get_token_info("https://storage.azure.com/.default")
    # Both doors authenticate as the same principal, so one token served both (#2127).
    assert credentials == [("t-1", "c-1", "cs")]


def test_preview_budget_clock_starts_at_the_first_object_not_at_client_setup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A service principal's token fetch alone took 4-5 s live against a 3 s budget, which
    truncated every OneLake preview before its first object (#1680).
    """

    def _slow_first(**_kwargs: Any) -> Any:
        time.sleep(0.3)  # client + token setup, longer than the whole budget
        for day in ("2026-09-26", "2026-09-27"):
            yield flatfile.FileRef(f"data/orders_{day}.csv")

    monkeypatch.setattr(flatfile, "iter_files", _slow_first)
    result = flatfile.resolve_batch_file_preview(
        conn_type="adls_gen2",
        config={},
        secret="s",
        prefix="data/",
        pattern=_PATTERN,
        max_objects=100,
        max_seconds=0.1,
    )

    assert result.truncated is False
    assert result.scanned == 2
    assert result.path == "data/orders_2026-09-27.csv"


# ── aggregate monitor (#1602), parsed from real CSV / Parquet bytes ──

_AMOUNT_CSV = b"id;amount;label\n1;10.5;a\n2;;b\n3;20.5;c\n4;30;d\n"


def _amount_parquet() -> bytes:
    import pyarrow as pa
    import pyarrow.parquet as pq

    table = pa.table(
        {
            "amount": pa.array(
                [Decimal("10.50"), None, Decimal("20.50"), Decimal("30.00")],
                pa.decimal128(9, 2),
            ),
            "empty": pa.array([None, None, None, None], pa.float64()),
        }
    )
    buf = io.BytesIO()
    pq.write_table(table, buf)
    return buf.getvalue()


@pytest.mark.parametrize(
    ("aggregate", "expected"),
    [
        ("mean", 61 / 3),
        ("median", 20.5),
        ("sum", 61.0),
        ("stdev", statistics.stdev([10.5, 20.5, 30.0])),
        ("min", 10.5),
        ("max", 30.0),
    ],
)
@pytest.mark.parametrize("path", ["raw/orders.csv", "raw/orders.parquet"])
def test_an_aggregate_monitor_reads_the_file_like_sql_would(
    monkeypatch: pytest.MonkeyPatch, aggregate: str, expected: float, path: str
) -> None:
    """The NULL is skipped, not counted as zero — on a `;` CSV (the delimiter sniffer's input)
    and on a Parquet decimal column, which pandas reads Arrow-backed."""
    content = _AMOUNT_CSV if path.endswith(".csv") else _amount_parquet()
    _patch_store(monkeypatch, content=content)
    out = _monitor_runner().run_monitors(
        table=path,
        schema=None,
        monitors=[_spec("aggregate", aggregate=aggregate, column="amount", min_value=0)],
    )
    assert out[0].errored is False, out[0].error_message
    assert out[0].metric_value == pytest.approx(expected, rel=1e-4)
    assert out[0].severity == "pass"


def test_an_aggregate_over_an_all_null_column_errors_rather_than_reading_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_store(monkeypatch, content=_amount_parquet())
    out = _monitor_runner().run_monitors(
        table="raw/orders.parquet",
        schema=None,
        monitors=[_spec("aggregate", aggregate="sum", column="empty", min_value=1)],
    )
    assert out[0].errored is True
    assert out[0].metric_value is None
    assert "SUM(empty) is NULL" in str(out[0].error_message)


def test_an_aggregate_over_a_missing_or_text_column_errors_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One bad aggregate errors only itself; the file is read once for all of them."""
    reads: list[int] = []
    _patch_store(monkeypatch, content=_AMOUNT_CSV, reads=reads)
    out = _monitor_runner().run_monitors(
        table="raw/orders.csv",
        schema=None,
        monitors=[
            _spec("aggregate", aggregate="max", column="nope", min_value=0),
            _spec("aggregate", aggregate="max", column="label", min_value=0),
            _spec("aggregate", aggregate="max", column="amount", max_value=10),
        ],
    )
    assert [o.errored for o in out] == [True, True, False]
    assert "not in" in str(out[0].error_message)
    assert "non-numeric" in str(out[1].error_message)
    assert out[2].severity == "fail"
    assert len(reads) == 1


def test_a_volume_beside_an_aggregate_counts_off_the_frame_the_aggregate_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The aggregate needs the whole frame anyway, so the volume count must reuse it rather
    than scan the object a second time with range reads."""
    reads: list[int] = []
    ranges: list[tuple[int, int]] = []
    _patch_store(monkeypatch, content=_AMOUNT_CSV, reads=reads, ranges=ranges)
    volume, mean = _monitor_runner().run_monitors(
        table="raw/orders.csv",
        schema=None,
        monitors=[
            _spec("volume", min_rows=1, max_rows=10),
            _spec("aggregate", aggregate="mean", column="amount", min_value=0),
        ],
    )
    assert volume.observed_value == {"row_count": 4, "deviation_pct": 0.0}
    assert mean.metric_value == pytest.approx(61 / 3)
    assert (len(reads), ranges) == (1, [])


def _spy_frames(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    frames: list[Any] = []
    real = flatfile.read_dataframe

    def spy(**kwargs: Any) -> Any:
        frames.append(real(**kwargs))
        return frames[-1]

    monkeypatch.setattr(flatfile, "read_dataframe", spy)
    return frames


def test_a_parquet_monitor_frame_holds_only_the_columns_its_monitors_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_store(monkeypatch, content=_amount_parquet())
    frames = _spy_frames(monkeypatch)
    out = _monitor_runner().run_monitors(
        table="raw/orders.parquet",
        schema=None,
        monitors=[
            _spec("aggregate", aggregate="max", column="amount", min_value=0),
            _spec("aggregate", aggregate="max", column="nope", min_value=0),
        ],
    )
    assert [o.errored for o in out] == [False, True]
    assert "not in" in str(out[1].error_message)
    assert [list(f.columns) for f in frames] == [["amount"]]


def test_a_parquet_monitor_fetches_its_column_not_the_object(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import pyarrow as pa
    import pyarrow.parquet as pq

    rows = 20_000
    buf = io.BytesIO()
    pq.write_table(
        pa.table({"amount": pa.array(range(rows), pa.int64()), "payload": ["x" * 200] * rows}),
        buf,
        compression="none",
        use_dictionary=False,
    )
    content = buf.getvalue()
    reads: list[int] = []
    ranges: list[tuple[int, int]] = []
    _patch_store(monkeypatch, content=content, reads=reads, ranges=ranges)
    out = _monitor_runner().run_monitors(
        table="raw/wide.parquet",
        schema=None,
        monitors=[
            _spec("aggregate", aggregate="max", column="amount", min_value=0),
            _spec("volume", min_rows=1, max_rows=rows),
        ],
    )
    assert [o.metric_value for o in out] == [rows - 1, 0.0]
    assert reads == []
    assert sum(length for _start, length in ranges) < len(content) / 10


@pytest.mark.parametrize("path", ["raw/orders.csv", "raw/orders.parquet"])
def test_a_projection_that_matches_no_column_still_counts_every_row(
    monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    content = _AMOUNT_CSV if path.endswith(".csv") else _amount_parquet()
    _patch_store(monkeypatch, content=content)
    volume, freshness = _monitor_runner().run_monitors(
        table=path,
        schema=None,
        monitors=[_spec("volume", min_rows=1, max_rows=10), _spec("freshness", column="nope")],
    )
    assert volume.observed_value == {"row_count": 4, "deviation_pct": 0.0}
    assert "not in" in str(freshness.error_message)


def test_a_csv_monitor_still_refuses_a_row_with_too_many_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The checks on the same file refuse it; a monitor reading it must not pass it."""
    _patch_store(monkeypatch, content=b"a,b\n1,2\n3,4,5\n")
    out = _monitor_runner().run_monitors(
        table="raw/ragged.csv",
        schema=None,
        monitors=[_spec("aggregate", aggregate="max", column="a", min_value=0)],
    )
    assert out[0].errored is True
    assert out[0].metric_value is None


def test_a_projected_parquet_read_keeps_the_full_reads_dtypes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    frame = pd.DataFrame(
        {
            "ts": pd.to_datetime(["2026-01-01", "2026-01-02"]),
            "tz": pd.to_datetime(["2026-01-01", "2026-01-02"]).tz_localize("UTC"),
            "s": ["a", "b"],
            "d": [Decimal("1.5"), None],
            "f": [1.0, None],
        },
        index=pd.Index([10, 11], name="k"),
    )
    buf = io.BytesIO()
    frame.to_parquet(buf)
    _patch_store(monkeypatch, content=buf.getvalue())
    kwargs: dict[str, Any] = {"conn_type": "s3", "config": {}, "path": "x.parquet", "secret": "s"}
    full = flatfile.read_dataframe(**kwargs)
    projected = flatfile.read_dataframe(**kwargs, columns=list(frame.columns))
    pd.testing.assert_frame_equal(projected, full)


# ───────────────────────── GCS seams (#1683) ─────────────────────────
#
# The stubs carry the value shapes `google-cloud-storage` 3.17 returned against a real
# fake-gcs-server (see tests/integration/test_gcs_datasource.py, which runs the same seams
# live): `blob.size` is an int, `blob.updated` a tz-aware datetime, a missing object raises
# `google.api_core.exceptions.NotFound`, and a delimited listing's folders arrive on the
# iterator's `.prefixes` only once its items have been read.

_GCS_CONFIG = {"bucket": "raw", "auth_type": "service_account_key"}


class _GcsBlobStub:
    def __init__(
        self,
        name: str,
        *,
        data: bytes = b"col\n1\n",
        size: int | None = 4096,
        updated: datetime | None = _LANDED,
        time_created: datetime | None = None,
        missing: bool = False,
    ) -> None:
        self.name = name
        self._data = data
        self.size = size
        self.updated = updated
        # The real client always reports both; a stub that sets only `updated` stands for an
        # object never edited since upload, whose two times are the same instant.
        self.time_created = time_created if time_created is not None else updated
        self.generation = 1733900000000001
        self._missing = missing
        self.calls: list[Any] = []

    def _not_found(self) -> Exception:
        from google.api_core.exceptions import NotFound

        error: Exception = NotFound(f"404 GET …/o/{self.name}: Not Found")
        return error

    def reload(self, **kwargs: Any) -> None:
        self.calls.append(("reload", kwargs))
        if self._missing:
            raise self._not_found()

    def download_as_bytes(
        self, *, start: int | None = None, end: int | None = None, **kw: Any
    ) -> bytes:
        self.calls.append(("download", start, end))
        if self._missing:
            raise self._not_found()
        if start is None:
            return self._data
        return self._data[start : (end + 1) if end is not None else None]


class _GcsListing:
    """`list_blobs`'s page iterator: items, then `.prefixes` populated by the read; ``.pages``
    yields one page per request of ``page_size`` entries, with ``next_page_token`` set while
    more remain (the real client counts prefixes toward a page, the emulator does not)."""

    def __init__(
        self, blobs: list[_GcsBlobStub], prefixes: set[str], page_size: int | None = None
    ) -> None:
        self._blobs = blobs
        self._prefixes = prefixes
        self._page_size = page_size
        self.prefixes: set[str] = set()
        self.next_page_token: str | None = None
        self.pages_read = 0

    def __iter__(self) -> Any:
        yield from self._blobs
        self.prefixes = set(self._prefixes)

    @property
    def pages(self) -> Any:
        entries: list[Any] = [*self._blobs, *sorted(self._prefixes)]
        size = self._page_size or len(entries) or 1
        for start in range(0, max(len(entries), 1), size):
            chunk = entries[start : start + size]
            self.pages_read += 1
            self.prefixes |= {e for e in chunk if isinstance(e, str)}
            self.next_page_token = "tok" if start + size < len(entries) else None
            yield [e for e in chunk if not isinstance(e, str)]


class _GcsClientStub:
    def __init__(self, blobs: list[_GcsBlobStub], *, prefixes: Iterable[str] = ()) -> None:
        self._blobs = {b.name: b for b in blobs}
        self._prefixes = set(prefixes)
        self.list_calls: list[dict[str, Any]] = []
        self.listings: list[_GcsListing] = []
        self.user_projects: list[str | None] = []
        self.missing_bucket = False
        self.closed = False

    def bucket(self, name: str, user_project: str | None = None) -> Any:
        assert name == "raw"
        blobs = self._blobs
        self.user_projects.append(user_project)

        class _Bucket:
            def __init__(self) -> None:
                self.name = name
                self.user_project = user_project

            def blob(self, path: str) -> _GcsBlobStub:
                return blobs.get(path) or _GcsBlobStub(path, missing=True)

        return _Bucket()

    def list_blobs(self, bucket: str, **kwargs: Any) -> _GcsListing:
        assert getattr(bucket, "name", bucket) == "raw"
        self.list_calls.append(kwargs)
        if self.missing_bucket:
            from google.api_core.exceptions import NotFound

            raise NotFound("404 GET …/b/raw/o: Not Found")
        prefix = kwargs.get("prefix") or ""
        matched = [b for b in self._blobs.values() if b.name.startswith(prefix)]
        listing = _GcsListing(
            matched,
            self._prefixes if kwargs.get("delimiter") else set(),
            kwargs.get("page_size"),
        )
        self.listings.append(listing)
        return listing

    def close(self) -> None:
        self.closed = True


def _gcs(monkeypatch: pytest.MonkeyPatch, stub: _GcsClientStub) -> _GcsClientStub:
    monkeypatch.setattr(flatfile, "_gcs_client", lambda gcfg, secret: stub)
    return stub


def test_file_stat_gcs_reloads_the_exact_blob(monkeypatch: pytest.MonkeyPatch) -> None:
    blob = _GcsBlobStub("orders/a.csv", size=128)
    _gcs(monkeypatch, _GcsClientStub([blob]))
    stat = flatfile.file_stat(conn_type="gcs", config=_GCS_CONFIG, path="orders/a.csv", secret="k")
    assert stat == flatfile.FileStat(last_modified=_LANDED, size=128, version=blob.generation)
    assert blob.calls == [("reload", {"timeout": flatfile._GCS_TIMEOUT})]


def test_file_stat_gcs_arrival_is_the_upload_not_a_metadata_edit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A metadata-only edit moves `updated`, not the content; arrival-time freshness reading it
    would call a stale file fresh."""
    blob = _GcsBlobStub(
        "orders/a.csv", updated=datetime(2026, 7, 9, tzinfo=UTC), time_created=_LANDED
    )
    _gcs(monkeypatch, _GcsClientStub([blob]))
    assert (
        _last_modified(conn_type="gcs", config=_GCS_CONFIG, path="orders/a.csv", secret="k")
        == _LANDED
    )
    refs = flatfile.list_files(conn_type="gcs", config=_GCS_CONFIG, prefix="orders/", secret="k")
    assert refs[0].last_modified == _LANDED


def test_a_gcs_billing_project_reaches_every_request(monkeypatch: pytest.MonkeyPatch) -> None:
    """`project_id` is the Requester Pays billing project — sent on reads, listings and browse."""
    stub = _gcs(monkeypatch, _GcsClientStub([_GcsBlobStub("orders/a.csv")]))
    config = {**_GCS_CONFIG, "project_id": "billing-proj"}
    flatfile.download_bytes(conn_type="gcs", config=config, path="orders/a.csv", secret="k")
    flatfile.list_files(conn_type="gcs", config=config, prefix="orders/", secret="k")
    flatfile.list_directory(conn_type="gcs", config=config, prefix="orders/", secret="k", limit=5)
    assert stub.user_projects and set(stub.user_projects) == {"billing-proj"}


def test_file_stat_gcs_missing_object_is_an_empty_stat(monkeypatch: pytest.MonkeyPatch) -> None:
    _gcs(monkeypatch, _GcsClientStub([]))
    assert (
        _last_modified(conn_type="gcs", config=_GCS_CONFIG, path="orders/gone.csv", secret="k")
        is None
    )


def test_file_stat_gcs_other_errors_propagate(monkeypatch: pytest.MonkeyPatch) -> None:
    from google.api_core.exceptions import Forbidden

    class _Denied(_GcsBlobStub):
        def reload(self, **kwargs: Any) -> None:
            raise Forbidden("403")

    _gcs(monkeypatch, _GcsClientStub([_Denied("orders/a.csv")]))
    with pytest.raises(Forbidden):
        _last_modified(conn_type="gcs", config=_GCS_CONFIG, path="orders/a.csv", secret="k")


def test_file_stat_gcs_missing_bucket_is_an_error_not_a_missing_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """GCS answers a missing bucket with the object's own 404; read as "no file", freshness
    would report a missing reading instead of the broken connection it is."""
    from google.api_core.exceptions import NotFound

    stub = _gcs(monkeypatch, _GcsClientStub([]))
    stub.missing_bucket = True
    with pytest.raises(NotFound):
        flatfile.file_stat(conn_type="gcs", config=_GCS_CONFIG, path="orders/a.csv", secret="k")


def test_read_range_gcs_past_the_end_is_empty_not_an_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from google.api_core.exceptions import RequestRangeNotSatisfiable

    class _Empty(_GcsBlobStub):
        def download_as_bytes(self, **kwargs: Any) -> bytes:
            raise RequestRangeNotSatisfiable("416 GET …/o/empty.csv")

    _gcs(monkeypatch, _GcsClientStub([_Empty("empty.csv", data=b"")]))
    got = flatfile.read_range(
        conn_type="gcs", config=_GCS_CONFIG, path="empty.csv", secret="k", start=0, length=10
    )
    assert got == b""


def test_list_directory_gcs_reads_exactly_one_page(monkeypatch: pytest.MonkeyPatch) -> None:
    """A level with more entries than the limit must cost one request, not a walk of every
    page the iterator would follow — and say it is truncated."""
    stub = _gcs(
        monkeypatch,
        _GcsClientStub(
            [_GcsBlobStub(f"orders/{i}.csv") for i in range(2)],
            prefixes={f"orders/sub{i}/" for i in range(20)},
        ),
    )
    listing = flatfile.list_directory(
        conn_type="gcs", config=_GCS_CONFIG, prefix="orders/", secret="k", limit=3
    )
    assert stub.listings[0].pages_read == 1
    assert listing.truncated
    assert len(listing.folders) + len(listing.files) == 3


def test_download_bytes_gcs(monkeypatch: pytest.MonkeyPatch) -> None:
    stub = _gcs(monkeypatch, _GcsClientStub([_GcsBlobStub("orders/a.csv")]))
    data = flatfile.download_bytes(
        conn_type="gcs", config=_GCS_CONFIG, path="orders/a.csv", secret="k"
    )
    assert data == b"col\n1\n"
    assert stub.closed


def test_read_range_gcs_uses_an_inclusive_end(monkeypatch: pytest.MonkeyPatch) -> None:
    blob = _GcsBlobStub("orders/a.csv", data=b"0123456789")
    _gcs(monkeypatch, _GcsClientStub([blob]))
    got = flatfile.read_range(
        conn_type="gcs", config=_GCS_CONFIG, path="orders/a.csv", secret="k", start=2, length=3
    )
    assert got == b"234"
    assert blob.calls == [("download", 2, 4)]


def test_an_anonymous_gcs_session_opens_without_a_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[Any] = []

    def _client(gcfg: Any, secret: Any) -> _GcsClientStub:
        seen.append((gcfg.auth_type, secret))
        return _GcsClientStub([_GcsBlobStub("orders/a.csv")])

    monkeypatch.setattr(flatfile, "_gcs_client", _client)
    config = {"bucket": "raw", "auth_type": "anonymous"}
    assert (
        flatfile.download_bytes(conn_type="gcs", config=config, path="orders/a.csv", secret=None)
        == b"col\n1\n"
    )
    assert seen == [("anonymous", None)]


@pytest.mark.parametrize("conn_type", ["s3", "adls_gen2"])
def test_the_other_stores_still_refuse_a_missing_secret(conn_type: str) -> None:
    config = _S3_CONFIG if conn_type == "s3" else _ADLS_CONFIG
    with pytest.raises(ValueError, match="requires a credential"):
        flatfile.download_bytes(conn_type=conn_type, config=config, path="a.csv", secret=None)


def test_list_files_gcs_streams_the_prefix_and_closes(monkeypatch: pytest.MonkeyPatch) -> None:
    stub = _gcs(
        monkeypatch,
        _GcsClientStub(
            [
                _GcsBlobStub("orders/a.csv", updated=datetime(2026, 7, 1, tzinfo=UTC)),
                _GcsBlobStub("orders/b.csv", updated=None),
                _GcsBlobStub("other/c.csv"),
            ]
        ),
    )
    refs = flatfile.list_files(conn_type="gcs", config=_GCS_CONFIG, prefix="orders/", secret="k")
    assert [r.path for r in refs] == ["orders/a.csv", "orders/b.csv"]
    assert refs[0].last_modified is not None and refs[1].last_modified is None
    assert stub.list_calls == [{"prefix": "orders/", "timeout": flatfile._GCS_TIMEOUT}]
    assert stub.closed


def test_list_directory_gcs_reads_folders_off_the_consumed_iterator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stub = _gcs(
        monkeypatch,
        _GcsClientStub(
            [_GcsBlobStub("orders/", size=0), _GcsBlobStub("orders/a.csv", size=7)],
            prefixes={"orders/2026/", "orders/archive/"},
        ),
    )
    listing = flatfile.list_directory(
        conn_type="gcs", config=_GCS_CONFIG, prefix="orders/", secret="k", limit=10
    )
    assert listing.folders == ["orders/2026/", "orders/archive/"]
    assert [(f.path, f.size, f.last_modified) for f in listing.files] == [
        ("orders/a.csv", 7, _LANDED)
    ]
    assert not listing.truncated
    assert stub.list_calls[0]["delimiter"] == "/" and stub.list_calls[0]["page_size"] == 11
    assert stub.closed


def test_list_directory_gcs_reports_truncation_past_the_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _gcs(
        monkeypatch,
        _GcsClientStub([_GcsBlobStub(f"orders/{i}.csv") for i in range(3)], prefixes={"orders/x/"}),
    )
    listing = flatfile.list_directory(
        conn_type="gcs", config=_GCS_CONFIG, prefix="orders/", secret="k", limit=3
    )
    assert listing.truncated
    assert len(listing.folders) + len(listing.files) == 3


def test_build_flatfile_runner_gcs_anonymous_needs_no_secret_ref() -> None:
    from backend.tests.support.fake_secret_store import FakeSecretStore

    runner = registry.build_flatfile_runner(
        conn_type="gcs",
        config={"bucket": "raw", "auth_type": "anonymous"},
        secret_ref=None,
        secret_store=FakeSecretStore(),
    )
    assert isinstance(runner, flatfile.FlatFileCheckRunner)
    with pytest.raises(ValueError, match="requires secret_ref"):
        registry.build_flatfile_runner(
            conn_type="gcs", config=_GCS_CONFIG, secret_ref=None, secret_store=FakeSecretStore()
        )
