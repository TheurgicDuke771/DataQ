"""`DbtProvider.read_test_results` (ADR 0057 §1) against real dbt artefacts on a `file://` store."""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass, fields
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from backend.app.core import artifacts
from backend.app.db.models import DQ_DIMENSIONS
from backend.app.lineage import dbt_manifest
from backend.app.orchestration import dbt as dbt_mod
from backend.app.orchestration.base import (
    EXTERNAL_TEST_STATUSES,
    ExternalTestBatch,
    ExternalTestResult,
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
    written = datetime(2026, 12, 12, 4, 37, 19, 665233, tzinfo=UTC)
    assert unavailable == ExternalTestsUnavailable("stale", "run_results.json", written)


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


def test_the_message_never_leaves_the_artefact(tmp_path: Path) -> None:
    """dbt's message can quote compiled SQL and the values it found (ADR 0057 §7)."""
    run_results = _with_result(_NOT_NULL, status="fail", message="Got 1 result: ssn=078-05-1120")
    batch = _read(_store(tmp_path, run_results=run_results, manifest=_MANIFEST))
    assert "078-05-1120" not in repr(batch)
    assert "message" not in {f.name for f in fields(ExternalTestResult)}


def test_entries_that_are_not_manifest_tests_are_left_out(tmp_path: Path) -> None:
    run_results = copy.deepcopy(_RUN_RESULTS)
    run_results["results"] += [
        "not-an-object",
        {"unique_id": "test.dataq_lineage.dropped_since_the_manifest", "status": "fail"},
        {"status": "fail"},
        {"unique_id": ["test.dataq_lineage.a_list"], "status": "fail"},
        {"unique_id": {"a": 1}, "status": "fail"},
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


def test_the_status_map_speaks_only_the_shared_vocabulary() -> None:
    assert set(dbt_mod._TEST_STATUS_MAP.values()) <= set(EXTERNAL_TEST_STATUSES)


# ── a real dbt 1.12 run on Postgres with every outcome ─────────────────────────
# One `dbt build` of the lineage project with tests added so that one fails, one warns, one
# errors at run time, and one is skipped because the model it tests failed to build.

_OUTCOMES_INVOCATION = "a438bada-a5dd-4a98-ac5c-4c3513e03948"
_OUTCOMES_RESULTS = _fixture("dbt_run_results_v6_outcomes.json")
_OUTCOMES_MANIFEST = _fixture("dbt_manifest_v12_postgres.json")


def _outcomes(tmp_path: Path) -> ExternalTestBatch:
    config = _store(tmp_path, run_results=_OUTCOMES_RESULTS, manifest=_OUTCOMES_MANIFEST)
    batch = _read(config, _Run(provider_run_id=_OUTCOMES_INVOCATION))
    assert isinstance(batch, ExternalTestBatch)
    return batch


def _by_name(batch: ExternalTestBatch) -> dict[str, Any]:
    return {r.name: r for r in batch.results}


def test_a_real_run_reads_every_outcome(tmp_path: Path) -> None:
    batch = _outcomes(tmp_path)
    assert batch.adapter_type == "postgres"
    assert len(batch.results) == 12  # 13 models, seeds and hooks are not tests
    assert sorted({r.status for r in batch.results}) == sorted(EXTERNAL_TEST_STATUSES)


def test_a_real_failing_test_carries_its_count(tmp_path: Path) -> None:
    failed = _by_name(_outcomes(tmp_path))["accepted_values_mart_order_revenue_line_count__1"]
    assert (failed.status, failed.failures, failed.severity) == ("fail", 11, "error")
    assert (failed.test_type, failed.column) == ("accepted_values", "line_count")


def test_a_real_warning_is_a_warn_severity_test(tmp_path: Path) -> None:
    warned = _by_name(_outcomes(tmp_path))["line_count_is_two_or_less"]
    assert (warned.status, warned.failures, warned.severity) == ("warn", 10, "warn")


def test_a_real_error_has_no_count(tmp_path: Path) -> None:
    errored = _by_name(_outcomes(tmp_path))["assert_errors_at_run_time"]
    assert (errored.status, errored.failures, errored.test_type) == ("error", None, "singular")


def test_a_real_skipped_test_has_no_count(tmp_path: Path) -> None:
    skipped = _by_name(_outcomes(tmp_path))["not_null_broken_model_x"]
    assert (skipped.status, skipped.failures) == ("skipped", None)
    assert skipped.execution_time_s == 0.0


def test_real_tests_attach_to_the_node_they_check(tmp_path: Path) -> None:
    """A source test names no ``attached_node``, a singular test has no test metadata, and a
    relationships test depends on both of its models."""
    batch = _outcomes(tmp_path)
    tests = _by_name(batch)
    expected = {
        "source_not_null_retail_orders_header_order_number": (
            "source.dataq_lineage.retail.orders_header"
        ),
        "assert_line_count_not_negative": "model.dataq_lineage.mart_order_revenue",
        "relationships_mart_customer_orders_customer_id__customer_id__ref_stg_customers_": (
            "model.dataq_lineage.mart_customer_orders"
        ),
    }
    assert {name: tests[name].attached_to for name in expected} == expected
    assert all(tests[name].attached_to in batch.datasets for name in expected)


def test_a_real_test_carries_the_span_of_its_execute_step(tmp_path: Path) -> None:
    tests = _by_name(_outcomes(tmp_path))
    failed = tests["accepted_values_mart_order_revenue_line_count__1"]
    assert failed.started_at is not None and failed.completed_at is not None
    assert failed.started_at.tzinfo is not None
    assert failed.started_at <= failed.completed_at
    skipped = tests["not_null_broken_model_x"]
    assert (skipped.started_at, skipped.completed_at) == (None, None)


def test_compiling_is_not_the_tests_span(tmp_path: Path) -> None:
    timing = [
        {
            "name": "compile",
            "started_at": "2026-12-12T07:00:00Z",
            "completed_at": "2026-12-12T07:00:01Z",
        },
        {
            "name": "execute",
            "started_at": "2026-12-12T07:00:02Z",
            "completed_at": "2026-12-12T07:00:05Z",
        },
    ]
    run_results = _with_result(_NOT_NULL, timing=timing)
    result = _result(_read(_store(tmp_path, run_results=run_results, manifest=_MANIFEST)))
    assert (result.started_at.second, result.completed_at.second) == (2, 5)


@pytest.mark.parametrize("timing", [None, "x", [None, {"name": "execute"}], [{"name": "compile"}]])
def test_hostile_timing_is_no_span(tmp_path: Path, timing: Any) -> None:
    run_results = _with_result(_NOT_NULL, timing=timing)
    result = _result(_read(_store(tmp_path, run_results=run_results, manifest=_MANIFEST)))
    assert (result.started_at, result.completed_at) == (None, None)


def test_the_batch_knows_every_test_the_project_defines(tmp_path: Path) -> None:
    """A run that selected only some tests still names the rest, so the import can tell a
    removed test from one that did not run."""
    run_results = copy.deepcopy(_RUN_RESULTS)
    run_results["results"] = [e for e in run_results["results"] if e["unique_id"] == _NOT_NULL]
    batch = _read(_store(tmp_path, run_results=run_results, manifest=_MANIFEST))
    assert isinstance(batch, ExternalTestBatch)
    assert [r.unique_id for r in batch.results] == [_NOT_NULL]
    assert len(batch.known_tests) == 5 and _NOT_NULL in batch.known_tests


def test_every_dbt_dimension_is_one_of_ours() -> None:
    assert set(dbt_mod.TEST_TYPE_DIMENSIONS.values()) <= set(DQ_DIMENSIONS)


def test_a_test_carries_the_dimension_its_type_measures(tmp_path: Path) -> None:
    tests = _by_name(_outcomes(tmp_path))
    assert tests["accepted_values_mart_order_revenue_line_count__1"].dimension == "validity"
    assert tests["assert_line_count_not_negative"].dimension is None  # singular: unclassified
