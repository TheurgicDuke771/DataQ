"""`DbtProvider.read_test_results` (ADR 0057 §1) against real dbt artefacts on a `file://` store."""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from backend.app.core import artifacts
from backend.app.lineage import dbt_manifest
from backend.app.orchestration import dbt as dbt_mod
from backend.app.orchestration.base import (
    EXTERNAL_TEST_STATUSES,
    ExternalTestBatch,
    ExternalTestsUnavailable,
)
from backend.app.orchestration.dbt import DbtProvider

_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
_INVOCATION = "522104cf-f67a-463f-bc5b-b6057cc93a62"
_JOB = "nightly"
_NOT_NULL = "test.dataq_lineage.not_null_mart_customer_orders_customer_id.65556082dc"


@dataclass(frozen=True)
class _Run:
    provider_run_id: str = _INVOCATION
    pipeline_or_dag_id: str = _JOB


def _fixture(name: str) -> dict[str, Any]:
    loaded: dict[str, Any] = json.loads((_FIXTURES / name).read_text())
    return loaded


_RUN_RESULTS = _fixture("dbt_run_results_v6.json")
_MANIFEST = _fixture("dbt_manifest_v2.json")


def _store(
    tmp_path: Path,
    *,
    run_results: dict[str, Any] | bytes | None = None,
    manifest: dict[str, Any] | bytes | None = None,
) -> dict[str, Any]:
    latest = tmp_path / _JOB / "latest"
    latest.mkdir(parents=True)
    for name, doc in (("run_results.json", run_results), ("manifest.json", manifest)):
        if doc is not None:
            (latest / name).write_bytes(doc if isinstance(doc, bytes) else json.dumps(doc).encode())
    return {"project_name": "shop", "artifacts_uri": f"file://{tmp_path}", "jobs": [_JOB]}


def _read(config: dict[str, Any], run: _Run | None = None) -> Any:
    return DbtProvider().read_test_results(config, None, run or _Run())


def _with_result(unique_id: str, **fields: Any) -> dict[str, Any]:
    doc = copy.deepcopy(_RUN_RESULTS)
    for entry in doc["results"]:
        if entry["unique_id"] == unique_id:
            entry.update(fields)
    return doc


def _result(batch: Any, unique_id: str = _NOT_NULL) -> Any:
    assert isinstance(batch, ExternalTestBatch)
    return next(r for r in batch.results if r.unique_id == unique_id)


def test_a_run_reads_back_its_tests_with_the_models_they_check(tmp_path: Path) -> None:
    batch = _read(_store(tmp_path, run_results=_RUN_RESULTS, manifest=_MANIFEST))

    assert isinstance(batch, ExternalTestBatch)
    assert (batch.provider_run_id, batch.pipeline_or_dag_id) == (_INVOCATION, _JOB)
    assert batch.adapter_type == "snowflake"
    assert batch.generated_at is not None and batch.generated_at.tzinfo is not None
    assert len(batch.results) == 5  # the 12 model and seed results are not tests
    result = _result(batch)
    assert (result.test_type, result.column, result.status, result.failures) == (
        "not_null",
        "customer_id",
        "pass",
        0,
    )
    assert result.attached_to in batch.datasets
    assert result.severity == "error"
    assert result.message is None
    assert isinstance(result.execution_time_s, float)


def test_no_run_results_is_missing(tmp_path: Path) -> None:
    unavailable = _read(_store(tmp_path, manifest=_MANIFEST))
    assert unavailable == ExternalTestsUnavailable("missing", "run_results.json")


def test_no_manifest_is_missing(tmp_path: Path) -> None:
    unavailable = _read(_store(tmp_path, run_results=_RUN_RESULTS))
    assert unavailable == ExternalTestsUnavailable("missing", "manifest.json")


def test_run_results_from_another_invocation_are_stale(tmp_path: Path) -> None:
    config = _store(tmp_path, run_results=_RUN_RESULTS, manifest=_MANIFEST)
    unavailable = _read(config, _Run(provider_run_id="a-later-invocation"))
    assert unavailable == ExternalTestsUnavailable("stale", "run_results.json")


def test_a_manifest_rewritten_by_another_invocation_is_stale(tmp_path: Path) -> None:
    """dbt rewrites manifest.json on any command, `dbt ls` included."""
    manifest = copy.deepcopy(_MANIFEST)
    manifest["metadata"]["invocation_id"] = "a-dbt-ls-afterwards"
    unavailable = _read(_store(tmp_path, run_results=_RUN_RESULTS, manifest=manifest))
    assert unavailable == ExternalTestsUnavailable("stale", "manifest.json")


@pytest.mark.parametrize(
    "run_results",
    [b"{not json", b"[]", json.dumps({"results": []}).encode(), b"\xff\xfe"],
    ids=["not-json", "not-an-object", "no-metadata", "not-utf8"],
)
def test_unreadable_run_results_are_malformed(tmp_path: Path, run_results: bytes) -> None:
    unavailable = _read(_store(tmp_path, run_results=run_results, manifest=_MANIFEST))
    assert unavailable == ExternalTestsUnavailable("malformed", "run_results.json")


def test_oversized_run_results_are_malformed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    capped = artifacts.load_json_artifact
    monkeypatch.setattr(
        dbt_mod, "load_json_artifact", lambda raw, **kw: capped(raw, **kw, max_bytes=64)
    )
    unavailable = _read(_store(tmp_path, run_results=_RUN_RESULTS, manifest=_MANIFEST))
    assert unavailable == ExternalTestsUnavailable("malformed", "run_results.json")


@pytest.mark.parametrize("manifest", [b"{not json", b"[]"], ids=["not-json", "not-an-object"])
def test_an_unreadable_manifest_is_malformed(tmp_path: Path, manifest: bytes) -> None:
    unavailable = _read(_store(tmp_path, run_results=_RUN_RESULTS, manifest=manifest))
    assert isinstance(unavailable, ExternalTestsUnavailable)
    assert unavailable.reason == "malformed"
    assert unavailable.detail.startswith("manifest.json")


def test_an_oversized_manifest_is_malformed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dbt_manifest, "_MAX_MANIFEST_BYTES", 64)
    unavailable = _read(_store(tmp_path, run_results=_RUN_RESULTS, manifest=_MANIFEST))
    assert isinstance(unavailable, ExternalTestsUnavailable)
    assert unavailable.reason == "malformed"


@pytest.mark.parametrize(
    ("dbt_status", "expected"),
    [
        ("pass", "pass"),
        ("warn", "warn"),
        ("fail", "fail"),
        ("FAIL", "fail"),
        ("skipped", "skipped"),
        ("error", "error"),
        ("runtime error", "error"),
        ("a-status-a-later-dbt-adds", "error"),
        (None, "error"),
    ],
)
def test_statuses_map_to_the_closed_vocabulary(
    tmp_path: Path, dbt_status: Any, expected: str
) -> None:
    run_results = _with_result(_NOT_NULL, status=dbt_status)
    result = _result(_read(_store(tmp_path, run_results=run_results, manifest=_MANIFEST)))
    assert result.status == expected
    assert result.status in EXTERNAL_TEST_STATUSES


@pytest.mark.parametrize("value", [True, "3", 2.5, None])
def test_a_failure_count_that_is_not_an_integer_is_unknown(tmp_path: Path, value: Any) -> None:
    run_results = _with_result(_NOT_NULL, failures=value)
    result = _result(_read(_store(tmp_path, run_results=run_results, manifest=_MANIFEST)))
    assert result.failures is None


def test_a_failure_count_reads_through(tmp_path: Path) -> None:
    run_results = _with_result(_NOT_NULL, status="fail", failures=17)
    result = _result(_read(_store(tmp_path, run_results=run_results, manifest=_MANIFEST)))
    assert (result.status, result.failures) == ("fail", 17)


@pytest.mark.parametrize("value", [True, "0.4", None])
def test_an_elapsed_time_that_is_not_a_number_is_unknown(tmp_path: Path, value: Any) -> None:
    run_results = _with_result(_NOT_NULL, execution_time=value)
    result = _result(_read(_store(tmp_path, run_results=run_results, manifest=_MANIFEST)))
    assert result.execution_time_s is None


def test_a_long_message_is_cut_to_the_bound(tmp_path: Path) -> None:
    run_results = _with_result(_NOT_NULL, status="error", message="x" * 10_000)
    result = _result(_read(_store(tmp_path, run_results=run_results, manifest=_MANIFEST)))
    assert result.message == "x" * dbt_mod._TEST_MESSAGE_MAX


@pytest.mark.parametrize("value", ["", 42, None])
def test_an_empty_or_non_text_message_is_none(tmp_path: Path, value: Any) -> None:
    run_results = _with_result(_NOT_NULL, message=value)
    result = _result(_read(_store(tmp_path, run_results=run_results, manifest=_MANIFEST)))
    assert result.message is None


def test_entries_that_are_not_manifest_tests_are_left_out(tmp_path: Path) -> None:
    run_results = copy.deepcopy(_RUN_RESULTS)
    run_results["results"] += [
        "not-an-object",
        {"unique_id": "test.dataq_lineage.dropped_since_the_manifest", "status": "fail"},
        {"status": "fail"},
    ]
    batch = _read(_store(tmp_path, run_results=run_results, manifest=_MANIFEST))
    assert isinstance(batch, ExternalTestBatch)
    assert len(batch.results) == 5
    assert all(r.unique_id.startswith("test.") for r in batch.results)


@pytest.mark.parametrize("value", [{"oops": 1}, 7, "text"])
def test_results_that_are_not_a_list_give_an_empty_batch(tmp_path: Path, value: Any) -> None:
    run_results = copy.deepcopy(_RUN_RESULTS)
    run_results["results"] = value
    batch = _read(_store(tmp_path, run_results=run_results, manifest=_MANIFEST))
    assert isinstance(batch, ExternalTestBatch)
    assert batch.results == ()
