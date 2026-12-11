"""Iceberg connection adapter + native read runner tests (ADR 0030, #716)."""

from __future__ import annotations

import statistics
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, ClassVar

import pandas as pd
import pyarrow as pa
import pytest
from pydantic import ValidationError

from backend.app.core.config import get_settings
from backend.app.datasources import iceberg as iceberg_mod
from backend.app.datasources.base import CheckSpec, MonitorSpec
from backend.app.datasources.iceberg import (
    IcebergCheckRunner,
    IcebergConfig,
    IcebergConnectionAdapter,
    build_iceberg_runner,
    iceberg_credentials,
    list_iceberg_columns,
    read_iceberg_dataframe,
)
from backend.app.datasources.sampling import ScanTooLargeError
from backend.tests.support.fake_secret_store import FakeSecretStore

_REST_CONFIG = {
    "catalog_name": "prod",
    "catalog_type": "rest",
    "catalog_uri": "https://catalog.example.com",
    "warehouse": "s3://bucket/warehouse",
    "secret_property": "token",
}


# ───────────────────────── validate_config ─────────────────────────


def test_validate_config_accepts_rest_config() -> None:
    cfg = IcebergConnectionAdapter().validate_config(dict(_REST_CONFIG))
    assert isinstance(cfg, IcebergConfig)
    assert cfg.catalog_type == "rest"
    assert cfg.catalog_name == "prod"


def test_catalog_properties_injects_secret_last() -> None:
    cfg = IcebergConfig.model_validate(_REST_CONFIG)
    props = cfg.catalog_properties("SECRET-VALUE")
    assert props == {
        "type": "rest",
        "uri": "https://catalog.example.com",
        "warehouse": "s3://bucket/warehouse",
        "token": "SECRET-VALUE",
    }


def test_catalog_properties_omits_secret_when_absent() -> None:
    cfg = IcebergConfig.model_validate({"catalog_type": "sql", "catalog_uri": "sqlite:///w"})
    props = cfg.catalog_properties(None)
    assert props == {"type": "sql", "uri": "sqlite:///w"}
    assert "token" not in props


def test_catalog_properties_merges_extra_properties() -> None:
    cfg = IcebergConfig.model_validate(
        {"catalog_type": "glue", "properties": {"glue.region": "us-east-1"}}
    )
    props = cfg.catalog_properties(None)
    assert props["glue.region"] == "us-east-1"
    assert "uri" not in props  # glue needs no uri


def test_validate_config_requires_uri_for_rest() -> None:
    with pytest.raises(ValidationError, match="catalog_uri is required"):
        IcebergConfig.model_validate({"catalog_type": "rest"})


def test_validate_config_glue_needs_no_uri() -> None:
    cfg = IcebergConfig.model_validate({"catalog_type": "glue"})
    assert cfg.catalog_uri is None


def test_validate_config_rejects_unknown_field() -> None:
    with pytest.raises(ValidationError):
        IcebergConfig.model_validate({**_REST_CONFIG, "bogus": "x"})


def test_validate_config_rejects_unknown_catalog_type() -> None:
    with pytest.raises(ValidationError):
        IcebergConfig.model_validate({"catalog_type": "postgres", "catalog_uri": "u"})


# ───────────────────────── test() connectivity ─────────────────────


def test_test_loads_catalog_and_lists_namespaces(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: dict[str, Any] = {}

    class _FakeCatalog:
        def list_namespaces(self) -> list[tuple[str]]:
            calls["listed"] = True
            return [("sales",)]

        def list_tables(self, namespace: tuple[str]) -> list[tuple[str, str]]:
            return []

    def fake_load_catalog(name: str, **props: Any) -> _FakeCatalog:
        calls["name"] = name
        calls["props"] = props
        return _FakeCatalog()

    monkeypatch.setattr("pyiceberg.catalog.load_catalog", fake_load_catalog)
    IcebergConnectionAdapter().test(dict(_REST_CONFIG), "tok")  # no raise

    assert calls["name"] == "prod"
    assert calls["props"]["token"] == "tok"
    assert calls["props"]["type"] == "rest"
    assert calls["listed"] is True


def test_test_propagates_catalog_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(name: str, **props: Any) -> Any:
        raise RuntimeError("catalog unreachable")

    monkeypatch.setattr("pyiceberg.catalog.load_catalog", boom)
    with pytest.raises(RuntimeError, match="catalog unreachable"):
        IcebergConnectionAdapter().test(dict(_REST_CONFIG), "tok")


def _sql_catalog_with_table(tmp_path: Any) -> tuple[dict[str, Any], Any]:
    """A real pyiceberg SQL catalog (sqlite + local warehouse) with one table."""
    import pyarrow as pa
    from pyiceberg.catalog.sql import SqlCatalog

    uri = f"sqlite:///{tmp_path}/c.db"
    warehouse = f"file://{tmp_path}/wh"
    catalog = SqlCatalog("t", uri=uri, warehouse=warehouse)
    catalog.create_namespace("sales")
    data = pa.table({"id": pa.array([1], pa.int64())})
    table = catalog.create_table("sales.orders", schema=data.schema)
    table.append(data)
    config = {
        "catalog_name": "t",
        "catalog_type": "sql",
        "catalog_uri": uri,
        "warehouse": warehouse,
    }
    return config, catalog.load_table("sales.orders")


def test_test_reads_a_tables_metadata_from_the_warehouse(tmp_path: Any) -> None:
    config, _ = _sql_catalog_with_table(tmp_path)
    IcebergConnectionAdapter().test(config, None)  # no raise


def test_test_fails_when_the_warehouse_cannot_be_read(tmp_path: Any) -> None:
    # The catalog answers, but the metadata file it points at can't be read: what a wrong or
    # unauthorised storage credential looks like. Listing alone passed this (#1274).
    import os

    config, table = _sql_catalog_with_table(tmp_path)
    os.remove(table.metadata_location.removeprefix("file://"))

    with pytest.raises(Exception):  # noqa: B017 - pyiceberg surfaces the store's own error type
        IcebergConnectionAdapter().test(config, None)


def test_test_passes_on_a_catalog_with_no_table(tmp_path: Any) -> None:
    from pyiceberg.catalog.sql import SqlCatalog

    uri = f"sqlite:///{tmp_path}/c.db"
    SqlCatalog("t", uri=uri, warehouse=f"file://{tmp_path}/wh").create_namespace("empty")
    IcebergConnectionAdapter().test(
        {"catalog_name": "t", "catalog_type": "sql", "catalog_uri": uri}, None
    )


# ───────────────────────── read runner (fakes over a real Arrow scan) ─


class _FakeScan:
    def __init__(self, table: pa.Table, files: list[Any] | None = None, owner: Any = None) -> None:
        self._table = table
        self._files = files or []
        self._owner = owner

    def _count_data_call(self) -> None:
        if self._owner is not None:
            self._owner.scan_calls += 1

    def to_arrow(self) -> pa.Table:
        self._count_data_call()
        return self._table

    def count(self) -> int:
        self._count_data_call()
        return int(self._table.num_rows)

    def plan_files(self) -> list[Any]:
        return self._files  # metadata-only — deliberately NOT a data call


class _FakeTable:
    """Stands in for a ``pyiceberg`` Table — ``scan()`` returns a real Arrow table (optionally
    projected to ``selected_fields``) so the runner's materialisation + GX + monitor math run
    for real.
    """

    def __init__(
        self,
        df: pd.DataFrame,
        *,
        snapshot: Any | None = None,
        schema: Any | None = None,
        files: list[Any] | None = None,
    ) -> None:
        self._arrow = pa.Table.from_pandas(df, preserve_index=False)
        self._snapshot = snapshot
        self._schema = schema
        self._files = files or []
        self.scan_calls = 0  # data-path invocations — the fast-path tests pin 0

    def current_snapshot(self) -> Any | None:
        return self._snapshot

    def schema(self) -> Any:
        if self._schema is None:
            raise NotImplementedError("fake has no schema")
        return self._schema

    def scan(self, *, selected_fields: tuple[str, ...] | None = None) -> _FakeScan:
        scan = _FakeScan(
            self._arrow.select(list(selected_fields)) if selected_fields else self._arrow,
            files=self._files,
            owner=self,
        )
        return scan


def _runner_over(df: pd.DataFrame, monkeypatch: pytest.MonkeyPatch) -> IcebergCheckRunner:
    runner = IcebergCheckRunner(config=IcebergConfig.model_validate(_REST_CONFIG), secret="tok")
    monkeypatch.setattr(runner, "_load_table", lambda identifier: _FakeTable(df))
    return runner


def test_run_checks_runs_gx_on_arrow_backed_frame(monkeypatch: pytest.MonkeyPatch) -> None:
    df = pd.DataFrame({"id": [1, 2, None], "amt": [10, 20, 30]})
    runner = _runner_over(df, monkeypatch)
    outcome = runner.run_checks(
        table="sales.orders",
        schema=None,
        checks=[
            CheckSpec("expect_column_values_to_not_be_null", {"column": "id"}),
            CheckSpec("expect_table_row_count_to_be_between", {"min_value": 1, "max_value": 10}),
        ],
    )
    assert outcome.success is False
    by_type = {c.expectation_type: c for c in outcome.checks}
    assert by_type["expect_column_values_to_not_be_null"].success is False
    assert by_type["expect_table_row_count_to_be_between"].success is True
    assert by_type["expect_table_row_count_to_be_between"].observed_value == {"observed_value": 3}


def test_run_checks_all_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    runner = _runner_over(pd.DataFrame({"id": [1, 2, 3]}), monkeypatch)
    outcome = runner.run_checks(
        table="sales.orders",
        schema=None,
        checks=[CheckSpec("expect_column_values_to_not_be_null", {"column": "id"})],
    )
    assert outcome.success is True


def test_read_dataframe_uses_arrow_backed_dtypes(monkeypatch: pytest.MonkeyPatch) -> None:
    # The materialisation must go through Arrow-backed pandas (parity with the
    # flat-file/UC paths), not the numpy-dtype shortcut.
    runner = _runner_over(pd.DataFrame({"id": [1, 2, 3]}), monkeypatch)
    df, sampling = runner._load_frame("sales.orders")
    assert sampling is None
    assert isinstance(df.dtypes["id"], pd.ArrowDtype)


# ───────────────────────── monitors (volume + freshness) ─────────────


def test_run_monitors_volume_in_range(monkeypatch: pytest.MonkeyPatch) -> None:
    runner = _runner_over(pd.DataFrame({"id": list(range(50))}), monkeypatch)
    [outcome] = runner.run_monitors(
        table="sales.orders",
        schema=None,
        monitors=[MonitorSpec("volume", {"min_rows": 10, "max_rows": 100})],
    )
    assert outcome.success is True
    assert outcome.metric_value == 0.0
    assert outcome.observed_value == {
        "row_count": 50,
        "deviation_pct": 0.0,
        # the default fake has no snapshot → the run says WHICH path answered (#859)
        "source": "scan-fallback",
        "fallback_reason": "table has no current snapshot",
    }


def test_run_monitors_volume_below_floor(monkeypatch: pytest.MonkeyPatch) -> None:
    runner = _runner_over(pd.DataFrame({"id": [1, 2, 3]}), monkeypatch)
    [outcome] = runner.run_monitors(
        table="sales.orders",
        schema=None,
        monitors=[MonitorSpec("volume", {"min_rows": 10, "max_rows": 100})],
    )
    assert outcome.success is False
    assert outcome.metric_value == pytest.approx(70.0)  # (10-3)/10 * 100


def test_run_monitors_freshness_age(monkeypatch: pytest.MonkeyPatch) -> None:
    recent = datetime.now(UTC) - timedelta(hours=5)
    df = pd.DataFrame({"loaded_at": [recent - timedelta(hours=1), recent]})
    runner = _runner_over(df, monkeypatch)
    [outcome] = runner.run_monitors(
        table="sales.orders",
        schema=None,
        monitors=[MonitorSpec("freshness", {"column": "loaded_at"})],
    )
    assert outcome.metric_value == pytest.approx(5.0, abs=0.1)  # ~5h stale


def test_run_monitors_freshness_empty_table_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    df = pd.DataFrame({"loaded_at": pd.Series([], dtype="datetime64[ns, UTC]")})
    runner = _runner_over(df, monkeypatch)
    [outcome] = runner.run_monitors(
        table="sales.orders",
        schema=None,
        monitors=[MonitorSpec("freshness", {"column": "loaded_at"})],
    )
    assert outcome.errored is True  # MAX over no rows → can't assess (#122)


def test_run_monitors_load_failure_propagates(monkeypatch: pytest.MonkeyPatch) -> None:
    # A catalog/load failure is a run-level failure (not N per-monitor errors): the
    # table loads once, before the banding loop, so the exception propagates.
    runner = IcebergCheckRunner(config=IcebergConfig.model_validate(_REST_CONFIG), secret="tok")
    monkeypatch.setattr(
        runner,
        "_load_table",
        lambda identifier: (_ for _ in ()).throw(RuntimeError("catalog down")),
    )
    with pytest.raises(RuntimeError, match="catalog down"):
        runner.run_monitors(
            table="sales.orders",
            schema=None,
            monitors=[MonitorSpec("volume", {"min_rows": 1, "max_rows": 100})],
        )


def test_run_monitors_bad_monitor_errors_only_itself(monkeypatch: pytest.MonkeyPatch) -> None:
    runner = _runner_over(pd.DataFrame({"id": [1, 2, 3]}), monkeypatch)
    outcomes = runner.run_monitors(
        table="sales.orders",
        schema=None,
        monitors=[
            MonitorSpec("freshness", {"column": "does_not_exist"}),  # scan raises
            MonitorSpec("volume", {"min_rows": 1, "max_rows": 100}),  # still runs
        ],
    )
    assert outcomes[0].errored is True
    assert outcomes[1].errored is False
    assert outcomes[1].success is True


# ───────────────────────── build_iceberg_runner ─────────────────────


def test_build_iceberg_runner_resolves_secret() -> None:
    runner = build_iceberg_runner(
        config=dict(_REST_CONFIG),
        secret_ref="kv-ref",
        secret_store=FakeSecretStore(default="resolved-secret", raise_on_write=True),
    )
    assert isinstance(runner, IcebergCheckRunner)
    assert runner._secret == "resolved-secret"


def test_build_iceberg_runner_allows_credential_less_catalog() -> None:
    # A credential-less catalog (local warehouse, vended-credentials REST) has no
    # secret_ref — like the ADLS/S3 adapters. Must not raise.
    runner = build_iceberg_runner(
        config={"catalog_type": "sql", "catalog_uri": "sqlite:///w"},
        secret_ref=None,
        secret_store=FakeSecretStore(default="resolved-secret", raise_on_write=True),
    )
    assert runner._secret is None


# ─── shared read/list helpers used by the column profiler (#721) ─────


class _SchemaField:
    def __init__(self, name: str) -> None:
        self.name = name


class _FakeSchema:
    def __init__(self, names: list[str]) -> None:
        self.fields = [_SchemaField(n) for n in names]


class _ProjectingScan:
    """Applies ``selected_fields`` projection + ``limit`` sampling to a real Arrow
    table, so the helper's projection/limit levers are exercised for real.
    """

    def __init__(self, arrow: pa.Table, selected: tuple[str, ...], limit: int | None) -> None:
        self._arrow = arrow
        self._selected = selected
        self._limit = limit

    def to_arrow(self) -> pa.Table:
        arrow = self._arrow
        if self._selected != ("*",):
            arrow = arrow.select(list(self._selected))
        if self._limit is not None:
            arrow = arrow.slice(0, self._limit)
        return arrow


class _SchemaTable:
    """A fake ``pyiceberg`` Table exposing ``schema()`` (for the no-scan lister)
    and a projecting/limiting ``scan()`` (for the sampled read).
    """

    def __init__(self, df: pd.DataFrame) -> None:
        self._arrow = pa.Table.from_pandas(df, preserve_index=False)

    def schema(self) -> _FakeSchema:
        return _FakeSchema(list(self._arrow.column_names))

    def scan(
        self, *, selected_fields: tuple[str, ...] = ("*",), limit: int | None = None
    ) -> _ProjectingScan:
        return _ProjectingScan(self._arrow, selected_fields, limit)


def _cfg() -> IcebergConfig:
    return IcebergConfig.model_validate(_REST_CONFIG)


def _patch_load(monkeypatch: pytest.MonkeyPatch, table: Any) -> None:
    monkeypatch.setattr(
        iceberg_mod,
        "load_iceberg_table",
        lambda config, secret, identifier, catalog_secret=None: table,
    )


def test_read_iceberg_dataframe_projects_and_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    df = pd.DataFrame({"a": [1, 2, 3], "b": [4, 5, 6], "c": [7, 8, 9]})
    _patch_load(monkeypatch, _SchemaTable(df))
    out = read_iceberg_dataframe(_cfg(), "tok", "sales.orders", columns=["a", "c"], limit=2)
    assert list(out.columns) == ["a", "c"]  # 'b' never materialised
    assert len(out) == 2  # limit applied
    assert isinstance(out.dtypes["a"], pd.ArrowDtype)  # Arrow-backed parity


def test_read_iceberg_dataframe_full_read_when_no_projection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    df = pd.DataFrame({"a": [1, 2], "b": [3, 4]})
    _patch_load(monkeypatch, _SchemaTable(df))
    out = read_iceberg_dataframe(_cfg(), None, "ns.t")  # credential-less
    assert set(out.columns) == {"a", "b"} and len(out) == 2


def test_read_iceberg_dataframe_unknown_column_not_projected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A requested column absent from the schema is simply not selected (the caller
    # reports genuinely-missing columns as a clean 422 — never a scan crash).
    df = pd.DataFrame({"a": [1, 2]})
    _patch_load(monkeypatch, _SchemaTable(df))
    out = read_iceberg_dataframe(_cfg(), None, "ns.t", columns=["a", "ghost"])
    assert list(out.columns) == ["a"]


def test_read_iceberg_dataframe_all_unknown_columns_reads_all(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # No requested column exists → fall back to a full scan so the frame still
    # carries the real columns for the profiler to report the requested ones missing.
    df = pd.DataFrame({"a": [1, 2]})
    _patch_load(monkeypatch, _SchemaTable(df))
    out = read_iceberg_dataframe(_cfg(), None, "ns.t", columns=["ghost"])
    assert list(out.columns) == ["a"]


def test_list_iceberg_columns_returns_schema_names_without_scanning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    table = _SchemaTable(pd.DataFrame({"id": [1], "amount": [2], "city": ["x"]}))

    def _no_scan(**_: Any) -> Any:
        raise AssertionError("column listing must not scan table data")

    monkeypatch.setattr(table, "scan", _no_scan)  # guard: names come from schema()
    _patch_load(monkeypatch, table)
    cols = list_iceberg_columns(_cfg(), "tok", "sales.orders")
    assert cols == ["id", "amount", "city"]


def test_run_checks_null_sample_payload_json_serializes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Live-crash regression (#751): a null cell in an Arrow-backed frame reaches the
    failing-check sample payload as ``pd.NA``, and result persistence JSON-serializes
    that payload — the full outcome must round-trip through ``sanitize_json``.
    """
    import json

    from backend.app.core.jsonsafe import sanitize_json

    df = pd.DataFrame({"supplier_id": ["SUP-0001", None, "SUP-0002"], "qty": [1, 2, 3]})
    runner = _runner_over(df, monkeypatch)
    outcome = runner.run_checks(
        table="retail.purchase_orders",
        schema=None,
        checks=[CheckSpec("expect_column_values_to_not_be_null", {"column": "supplier_id"})],
    )
    assert outcome.success is False
    for check in outcome.checks:
        json.dumps(sanitize_json(check.observed_value), allow_nan=False)
        json.dumps(sanitize_json(check.sample_failures), allow_nan=False)


def test_run_checks_timestamp_sample_payload_json_serializes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#751-review sibling gap: a failing NON-null value on an Arrow-backed timestamp
    column reaches the sample payload as ``pd.Timestamp`` — that must also survive
    ``sanitize_json`` → ``json.dumps``, not just the null-sentinel case.
    """
    import json

    from backend.app.core.jsonsafe import sanitize_json

    df = pd.DataFrame({"ordered_at": pd.to_datetime(["2026-07-01", "2099-01-01"])})
    runner = _runner_over(df, monkeypatch)
    outcome = runner.run_checks(
        table="retail.purchase_orders",
        schema=None,
        checks=[
            CheckSpec(
                "expect_column_values_to_be_between",
                {"column": "ordered_at", "max_value": "2027-01-01"},
            )
        ],
    )
    assert outcome.success is False
    for check in outcome.checks:
        json.dumps(sanitize_json(check.observed_value), allow_nan=False)
        json.dumps(sanitize_json(check.sample_failures), allow_nan=False)
        json.dumps(sanitize_json(check.expected_value), allow_nan=False)


# ── the catalog credential must live in the SecretStore, not in config (#754/#826) ──


class TestCatalogCredential:
    def test_a_password_in_catalog_uri_is_rejected_outright(self) -> None:
        """`config` is stored and returned in plaintext AND becomes the asset's lineage
        identity — so refuse the credential at the door rather than redacting forever.
        """
        with pytest.raises(ValidationError) as exc:
            IcebergConfig(
                catalog_type="sql",
                catalog_uri="postgresql+psycopg2://u:s3cr3t@h:5432/cat",
            )
        assert "catalog_secret_name" in str(exc.value)

    def test_a_credential_less_uri_with_a_username_is_fine(self) -> None:
        cfg = IcebergConfig(
            catalog_type="sql",
            catalog_uri="postgresql+psycopg2://u@h:5432/cat?sslmode=require",
            catalog_secret_name="kv-iceberg-catalog",
        )
        assert cfg.catalog_secret_name == "kv-iceberg-catalog"

    def test_the_password_is_attached_only_at_catalog_load(self) -> None:
        cfg = IcebergConfig(
            catalog_type="sql",
            catalog_uri="postgresql+psycopg2://u@h:5432/cat",
            catalog_secret_name="kv-cat",
        )
        # At rest: no credential anywhere in the config.
        assert "s3cr3t" not in cfg.model_dump_json()
        # At load: the resolved secret is injected into the URI pyiceberg needs.
        props = cfg.catalog_properties(None, "s3cr3t")
        assert props["uri"] == "postgresql+psycopg2://u:s3cr3t@h:5432/cat"
        # …and without the secret it stays credential-less rather than half-built.
        assert cfg.catalog_properties(None)["uri"] == "postgresql+psycopg2://u@h:5432/cat"

    def test_a_hostile_password_cannot_repoint_the_uri(self) -> None:
        cfg = IcebergConfig(catalog_type="sql", catalog_uri="postgresql://u@real-host:5432/cat")
        uri = cfg.catalog_properties(None, "pw@evil-host/")
        assert "@real-host:5432/cat" in uri["uri"]
        assert "evil-host" not in uri["uri"].split("@")[-1]


# ── `properties` must stay non-secret too, same #754/#826 rule (#1181) ──────


class TestPropertiesCredential:
    """The connection editor now exposes `properties` as a plain key-value table
    (#1181) — a credential typed into a value there leaks exactly like one in
    `catalog_uri` (stored/returned in plaintext), so the model rejects it at
    validation time rather than relying on a UI hint.
    """

    _REST_BASE: ClassVar[dict[str, str]] = {
        "catalog_type": "rest",
        "catalog_uri": "https://catalog.example.com",
    }

    @pytest.mark.parametrize(
        ("key", "value"),
        [
            ("s3.secret-access-key", "AKIAEXAMPLESECRET"),
            ("adls.account-key", "base64keymaterial=="),
            ("adls.sas-token.myaccount", "sv=2020-08-04&se=..."),
            ("catalog.password", "hunter2"),
            ("oauth2-server-token", "abc.def.ghi"),
            ("S3.SECRET-ACCESS-KEY", "case-insensitive-match"),  # matched case-insensitively
        ],
    )
    def test_a_known_credential_shaped_key_is_rejected(self, key: str, value: str) -> None:
        with pytest.raises(ValidationError) as exc:
            IcebergConfig(**self._REST_BASE, properties={key: value})
        assert key.lower() in str(exc.value).lower() or "secret_property" in str(exc.value)

    def test_a_uri_shaped_value_with_an_embedded_password_is_rejected(self) -> None:
        """Even under an innocuous-looking key, a URI-shaped VALUE that carries
        its own password is the same #754/#826 leak by a different route.
        """
        with pytest.raises(ValidationError) as exc:
            IcebergConfig(**self._REST_BASE, properties={"jdbc.url": "postgresql://u:pw@h/db"})
        assert "jdbc.url" in str(exc.value)

    def test_identifier_class_keys_that_merely_contain_a_hint_word_are_allowed(self) -> None:
        """`s3.access-key-id` reads like it might match a name-hint but is an
        IDENTIFIER, not a secret — explicitly exempt.
        """
        cfg = IcebergConfig(**self._REST_BASE, properties={"s3.access-key-id": "AKIAEXAMPLE"})
        assert cfg.properties["s3.access-key-id"] == "AKIAEXAMPLE"

    def test_the_real_minio_properties_from_1181_validate_cleanly(self) -> None:
        """The concrete blocked case from #1181: non-secret catalog/storage
        properties for a self-hosted MinIO warehouse must all pass.
        """
        cfg = IcebergConfig(
            catalog_type="sql",
            catalog_uri="postgresql://catalog_user@host:5432/catalog",
            catalog_name="harness",
            properties={
                "py-io-impl": "pyiceberg.io.pyarrow.PyArrowFileIO",
                "s3.endpoint": "http://minio:9000",
                "s3.access-key-id": "minioadmin",
                "s3.path-style-access": "true",
            },
        )
        assert cfg.properties["s3.endpoint"] == "http://minio:9000"

    def test_non_credential_properties_are_unaffected(self) -> None:
        cfg = IcebergConfig(
            **self._REST_BASE, properties={"s3.region": "us-east-1", "glue.region": "us-east-1"}
        )
        assert cfg.properties == {"s3.region": "us-east-1", "glue.region": "us-east-1"}


class TestEveryReadPathGetsTheCatalogCredential:
    """Regression: `catalog_uri` is credential-less now, so ANY read path that resolves
    only the storage secret would connect to the catalog with no password (#754/#826).
    The runner path was wired first and the profiler/comparison paths were NOT — this
    pins that every one of them goes through `iceberg_credentials`.
    """

    def _cfg(self) -> IcebergConfig:
        return IcebergConfig(
            catalog_type="sql",
            catalog_uri="postgresql+psycopg2://u@h:5432/cat",
            catalog_secret_name="kv-catalog",
            secret_property="adls.account-key",
        )

    def _store(self) -> FakeSecretStore:
        return FakeSecretStore(initial={"kv-storage": "STORAGE_KEY", "kv-catalog": "CATALOG_PW"})

    def test_resolves_both_credentials(self) -> None:
        secret, catalog_secret = iceberg_credentials(self._cfg(), "kv-storage", self._store())
        assert secret == "STORAGE_KEY"
        assert catalog_secret == "CATALOG_PW"

    def test_both_are_optional(self) -> None:
        cfg = IcebergConfig(catalog_type="rest", catalog_uri="https://cat.example")
        assert iceberg_credentials(cfg, None, self._store()) == (None, None)

    def test_the_runner_actually_reaches_the_catalog_with_the_password(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: dict[str, Any] = {}

        def _fake_load_catalog(name: str, **props: Any) -> Any:
            seen.update(props)
            raise RuntimeError("stop here — we only care about the props")

        monkeypatch.setattr("pyiceberg.catalog.load_catalog", _fake_load_catalog)
        runner = build_iceberg_runner(
            config=self._cfg().model_dump(),
            secret_ref="kv-storage",
            secret_store=self._store(),
        )
        with pytest.raises(RuntimeError):
            runner._load_table("retail.orders")

        # The DSN handed to pyiceberg carries the catalog password…
        assert seen["uri"] == "postgresql+psycopg2://u:CATALOG_PW@h:5432/cat"
        # …and the storage key still lands on its own property.
        assert seen["adls.account-key"] == "STORAGE_KEY"


# ───────────────────── metadata fast-paths (#859) ─────────────────────


class _FakeSnapshot:
    def __init__(self, summary: dict[str, str] | None) -> None:
        self.summary = summary


# Proof-of-no-deletes: the metadata paths require all three optional totals
# PRESENT and zero — absence means "cannot prove", which must degrade (#879 review).
_NO_DELETES = {
    "total-delete-files": "0",
    "total-position-deletes": "0",
    "total-equality-deletes": "0",
}


def _bounds_file(field_id: int, raw: bytes | None, *, record_count: int = 1) -> Any:
    from types import SimpleNamespace

    return SimpleNamespace(
        file=SimpleNamespace(upper_bounds={field_id: raw} if raw else {}, record_count=record_count)
    )


def test_volume_answers_from_snapshot_summary_without_scanning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The DataFrame deliberately DISAGREES with the summary (1 row vs 50) — the
    # metadata must win, proving no scan happened; scan_calls pins it to zero.
    snapshot = _FakeSnapshot(
        {"total-records": "50", "added-records": "7", "deleted-records": "2", **_NO_DELETES}
    )
    fake = _FakeTable(pd.DataFrame({"id": [1]}), snapshot=snapshot)
    runner = IcebergCheckRunner(config=IcebergConfig.model_validate(_REST_CONFIG), secret="tok")
    monkeypatch.setattr(runner, "_load_table", lambda identifier: fake)
    [outcome] = runner.run_monitors(
        table="sales.orders",
        schema=None,
        monitors=[MonitorSpec("volume", {"min_rows": 10, "max_rows": 100})],
    )
    assert outcome.success is True
    assert outcome.observed_value == {
        "row_count": 50,
        "deviation_pct": 0.0,
        "source": "snapshot-summary",
        "added_records": 7,  # the per-commit delta a row-count scan can never give
        "deleted_records": 2,
    }
    assert fake.scan_calls == 0  # metadata-only — no data path touched


def test_volume_falls_back_to_scan_when_summary_lacks_total(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Summary fields are engine-written and OPTIONAL — degrade honestly (#828).
    fake = _FakeTable(pd.DataFrame({"id": [1, 2, 3]}), snapshot=_FakeSnapshot({"op": "append"}))
    runner = IcebergCheckRunner(config=IcebergConfig.model_validate(_REST_CONFIG), secret="tok")
    monkeypatch.setattr(runner, "_load_table", lambda identifier: fake)
    [outcome] = runner.run_monitors(
        table="sales.orders",
        schema=None,
        monitors=[MonitorSpec("volume", {"min_rows": 1, "max_rows": 100})],
    )
    assert outcome.observed_value is not None
    assert outcome.observed_value["row_count"] == 3
    assert outcome.observed_value["source"] == "scan-fallback"
    assert outcome.observed_value["fallback_reason"] == "snapshot summary lacks total-records"
    assert fake.scan_calls == 1


def _tz_field_schema() -> tuple[Any, int]:
    from pyiceberg.schema import Schema
    from pyiceberg.types import NestedField, TimestamptzType

    return Schema(NestedField(1, "loaded_at", TimestamptzType())), 1


def test_freshness_answers_from_file_bounds_without_scanning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyiceberg.conversions import to_bytes
    from pyiceberg.types import TimestamptzType

    schema, field_id = _tz_field_schema()
    five_hours_ago = datetime.now(UTC) - timedelta(hours=5)
    stale = five_hours_ago - timedelta(hours=20)
    files = [
        _bounds_file(field_id, to_bytes(TimestamptzType(), int(stale.timestamp() * 1_000_000))),
        _bounds_file(
            field_id, to_bytes(TimestamptzType(), int(five_hours_ago.timestamp() * 1_000_000))
        ),
    ]
    # The DataFrame holds a FRESHER row than any bound — metadata must win.
    fake = _FakeTable(
        pd.DataFrame({"loaded_at": [datetime.now(UTC)]}),
        snapshot=_FakeSnapshot(dict(_NO_DELETES)),
        schema=schema,
        files=files,
    )
    runner = IcebergCheckRunner(config=IcebergConfig.model_validate(_REST_CONFIG), secret="tok")
    monkeypatch.setattr(runner, "_load_table", lambda identifier: fake)
    [outcome] = runner.run_monitors(
        table="sales.orders",
        schema=None,
        monitors=[MonitorSpec("freshness", {"column": "loaded_at"})],
    )
    assert outcome.metric_value == pytest.approx(5.0, abs=0.1)  # max bound across files
    assert outcome.observed_value is not None
    assert outcome.observed_value["source"] == "file-bounds"
    assert fake.scan_calls == 0


def test_freshness_falls_back_when_row_level_deletes_present(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A deleted row may hold the max → the bound would over-report freshness
    # (false-green). Must scan instead, and say why.
    schema, field_id = _tz_field_schema()
    recent = datetime.now(UTC) - timedelta(hours=2)
    fake = _FakeTable(
        pd.DataFrame({"loaded_at": [recent]}),
        snapshot=_FakeSnapshot({"total-delete-files": "3"}),
        schema=schema,
        files=[_bounds_file(field_id, None)],
    )
    runner = IcebergCheckRunner(config=IcebergConfig.model_validate(_REST_CONFIG), secret="tok")
    monkeypatch.setattr(runner, "_load_table", lambda identifier: fake)
    [outcome] = runner.run_monitors(
        table="sales.orders",
        schema=None,
        monitors=[MonitorSpec("freshness", {"column": "loaded_at"})],
    )
    assert outcome.metric_value == pytest.approx(2.0, abs=0.1)  # from the scan, not bounds
    assert outcome.observed_value is not None
    assert outcome.observed_value["source"] == "scan-fallback"
    assert "total-delete-files=3" in outcome.observed_value["fallback_reason"]
    # Still one: the #1328 cap probe plans files, it does not scan (see the test below).
    assert fake.scan_calls == 1


def test_freshness_falls_back_when_a_file_lacks_bounds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    schema, field_id = _tz_field_schema()
    recent = datetime.now(UTC) - timedelta(hours=1)
    fake = _FakeTable(
        pd.DataFrame({"loaded_at": [recent]}),
        snapshot=_FakeSnapshot(dict(_NO_DELETES)),
        schema=schema,
        files=[_bounds_file(field_id, None)],  # stats disabled on this file
    )
    runner = IcebergCheckRunner(config=IcebergConfig.model_validate(_REST_CONFIG), secret="tok")
    monkeypatch.setattr(runner, "_load_table", lambda identifier: fake)
    [outcome] = runner.run_monitors(
        table="sales.orders",
        schema=None,
        monitors=[MonitorSpec("freshness", {"column": "loaded_at"})],
    )
    assert outcome.observed_value is not None
    assert outcome.observed_value["source"] == "scan-fallback"
    assert outcome.observed_value["fallback_reason"] == (
        "a data file lacks an upper bound for the column"
    )


def test_freshness_empty_snapshot_is_operational_error_without_scan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A snapshot with zero live data files is AUTHORITATIVELY empty — same "no
    # rows" operational error as the scan path, but metadata-only.
    schema, _ = _tz_field_schema()
    fake = _FakeTable(
        pd.DataFrame({"loaded_at": pd.Series([], dtype="datetime64[ns, UTC]")}),
        snapshot=_FakeSnapshot(dict(_NO_DELETES)),
        schema=schema,
        files=[],
    )
    runner = IcebergCheckRunner(config=IcebergConfig.model_validate(_REST_CONFIG), secret="tok")
    monkeypatch.setattr(runner, "_load_table", lambda identifier: fake)
    [outcome] = runner.run_monitors(
        table="sales.orders",
        schema=None,
        monitors=[MonitorSpec("freshness", {"column": "loaded_at"})],
    )
    assert outcome.errored is True  # can't assess freshness with no rows (#122)
    assert fake.scan_calls == 0


def test_volume_falls_back_when_row_level_deletes_present(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Summary total-records nets only DATA-file records — with live position
    # deletes it over-counts, and trusting it would false-PASS a volume floor.
    fake = _FakeTable(
        pd.DataFrame({"id": [1, 2, 3]}),  # the delete-aware truth: 3 rows
        snapshot=_FakeSnapshot(
            {"total-records": "1000000", **_NO_DELETES, "total-position-deletes": "400000"}
        ),
    )
    runner = IcebergCheckRunner(config=IcebergConfig.model_validate(_REST_CONFIG), secret="tok")
    monkeypatch.setattr(runner, "_load_table", lambda identifier: fake)
    [outcome] = runner.run_monitors(
        table="sales.orders",
        schema=None,
        monitors=[MonitorSpec("volume", {"min_rows": 1, "max_rows": 100})],
    )
    assert outcome.observed_value is not None
    assert outcome.observed_value["row_count"] == 3  # the scan answered, not the summary
    assert outcome.observed_value["source"] == "scan-fallback"
    assert "total-position-deletes=400000" in outcome.observed_value["fallback_reason"]


def test_volume_falls_back_when_delete_totals_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    # The total-*-deletes fields are OPTIONAL: absent means "cannot prove no
    # deletes", never "no deletes" — the metadata answer must be refused.
    fake = _FakeTable(
        pd.DataFrame({"id": [1, 2, 3]}),
        snapshot=_FakeSnapshot({"total-records": "50"}),  # no delete fields at all
    )
    runner = IcebergCheckRunner(config=IcebergConfig.model_validate(_REST_CONFIG), secret="tok")
    monkeypatch.setattr(runner, "_load_table", lambda identifier: fake)
    [outcome] = runner.run_monitors(
        table="sales.orders",
        schema=None,
        monitors=[MonitorSpec("volume", {"min_rows": 1, "max_rows": 100})],
    )
    assert outcome.observed_value is not None
    assert outcome.observed_value["row_count"] == 3
    assert outcome.observed_value["source"] == "scan-fallback"
    assert "cannot prove no row-level deletes" in outcome.observed_value["fallback_reason"]


def test_freshness_falls_back_when_scan_tasks_carry_delete_files(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Belt to the summary guard's braces: covers a summary that CLAIMS clean
    # while scan tasks still carry delete files.
    from types import SimpleNamespace

    from pyiceberg.conversions import to_bytes
    from pyiceberg.types import TimestamptzType

    schema, field_id = _tz_field_schema()
    stale = datetime.now(UTC) - timedelta(hours=30)
    recent = datetime.now(UTC) - timedelta(hours=2)
    task = SimpleNamespace(
        file=SimpleNamespace(
            upper_bounds={
                field_id: to_bytes(TimestamptzType(), int(stale.timestamp() * 1_000_000))
            },
            record_count=1,
        ),
        delete_files=[object()],  # live row-level deletes on this task
    )
    fake = _FakeTable(
        pd.DataFrame({"loaded_at": [recent]}),
        snapshot=_FakeSnapshot(dict(_NO_DELETES)),
        schema=schema,
        files=[task],
    )
    runner = IcebergCheckRunner(config=IcebergConfig.model_validate(_REST_CONFIG), secret="tok")
    monkeypatch.setattr(runner, "_load_table", lambda identifier: fake)
    [outcome] = runner.run_monitors(
        table="sales.orders",
        schema=None,
        monitors=[MonitorSpec("freshness", {"column": "loaded_at"})],
    )
    assert outcome.metric_value == pytest.approx(2.0, abs=0.1)  # scan truth, not the bound
    assert outcome.observed_value is not None
    assert outcome.observed_value["fallback_reason"] == "scan tasks carry row-level delete files"


def test_freshness_unknown_column_on_real_schema_is_config_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A schema that provably lacks the column is the CHECK's error (#122) — never
    # relabeled "metadata unavailable" and left for the fallback scan to trip on.
    schema, _ = _tz_field_schema()
    fake = _FakeTable(
        pd.DataFrame({"loaded_at": [datetime.now(UTC)]}),
        snapshot=_FakeSnapshot(dict(_NO_DELETES)),
        schema=schema,
        files=[],
    )
    runner = IcebergCheckRunner(config=IcebergConfig.model_validate(_REST_CONFIG), secret="tok")
    monkeypatch.setattr(runner, "_load_table", lambda identifier: fake)
    [outcome] = runner.run_monitors(
        table="sales.orders",
        schema=None,
        monitors=[MonitorSpec("freshness", {"column": "no_such_col"})],
    )
    assert outcome.errored is True
    assert outcome.error_message is not None
    assert "unknown freshness column" in outcome.error_message
    assert fake.scan_calls == 0  # the config error never reached the data path


def test_supported_monitor_kinds_is_explicit() -> None:
    # #880 review: NEVER frozenset(MONITOR_KINDS) — that would auto-advertise every future registry
    # kind and self-defeat the per-kind gate.
    assert IcebergCheckRunner.supported_monitor_kinds == frozenset(
        {"freshness", "volume", "aggregate"}
    )


# ───────────────────────── scan cap (#1328), over a REAL local catalog ─


def _local_catalog(tmp_path: Any) -> tuple[Any, dict[str, Any]]:
    """A real `pyiceberg` SQL catalog over sqlite + a `file://` warehouse.

    What this guard branches on — `scan().count()`'s type, what a snapshot-less
    table answers — comes from the driver, so a mocked table would only confirm
    the fixture (#953).
    """
    from pyiceberg.catalog.sql import SqlCatalog

    warehouse = tmp_path / "warehouse"
    warehouse.mkdir()
    properties = {
        "catalog_name": "local",
        "catalog_type": "sql",
        "catalog_uri": f"sqlite:///{tmp_path}/catalog.db",
        "warehouse": f"file://{warehouse}",
    }
    catalog = SqlCatalog("local", uri=properties["catalog_uri"], warehouse=properties["warehouse"])
    catalog.create_namespace("sales")
    return catalog, properties


def _local_runner(properties: dict[str, Any]) -> IcebergCheckRunner:
    return IcebergCheckRunner(config=IcebergConfig.model_validate(properties), secret=None)


def _order_table(catalog: Any, name: str, rows: int) -> Any:
    table = catalog.create_table(name, schema=pa.schema([("id", pa.int64())]))
    if rows:
        table.append(pa.table({"id": pa.array(range(rows), pa.int64())}))
    return table


_NOT_NULL_ID = CheckSpec("expect_column_values_to_not_be_null", {"column": "id"})


def test_an_oversized_iceberg_table_is_refused_before_the_read(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#755 on the third materialising runner: a sentence naming the knob rather
    than a SIGKILLed child and a run stuck `running`."""
    monkeypatch.setenv("RUN_MAX_SCAN_ROWS_ICEBERG", "2")
    get_settings.cache_clear()
    catalog, properties = _local_catalog(tmp_path)
    _order_table(catalog, "sales.orders", 3)
    monkeypatch.setattr(
        iceberg_mod,
        "_to_arrow_backed_pandas",
        lambda _arrow: pytest.fail("the snapshot must not be materialised"),
    )
    with pytest.raises(ScanTooLargeError) as raised:
        _local_runner(properties).run_checks(
            table="sales.orders", schema=None, checks=[_NOT_NULL_ID]
        )
    message = str(raised.value)
    assert "3 rows, over the scan cap of 2" in message
    assert "RUN_MAX_SCAN_ROWS_ICEBERG" in message
    # An Iceberg target can be sampled, so the way out names it.
    assert "set a sampling strategy" in message


def test_an_under_cap_iceberg_table_runs(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RUN_MAX_SCAN_ROWS_ICEBERG", "10")
    get_settings.cache_clear()
    catalog, properties = _local_catalog(tmp_path)
    _order_table(catalog, "sales.orders", 3)
    outcome = _local_runner(properties).run_checks(
        table="sales.orders", schema=None, checks=[_NOT_NULL_ID]
    )
    assert outcome.success is True


def test_a_disabled_cap_skips_the_iceberg_count_probe_entirely(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The off-switch has to be genuinely off: no probe when nobody reads it."""
    monkeypatch.setenv("RUN_MAX_SCAN_ROWS_ICEBERG", "0")
    get_settings.cache_clear()
    catalog, properties = _local_catalog(tmp_path)
    _order_table(catalog, "sales.orders", 3)
    monkeypatch.setattr(
        iceberg_mod,
        "scan_row_count",
        lambda _table: pytest.fail("no count probe when the cap is off"),
    )
    outcome = _local_runner(properties).run_checks(
        table="sales.orders", schema=None, checks=[_NOT_NULL_ID]
    )
    assert outcome.success is True


def test_a_snapshot_less_iceberg_table_counts_zero_and_runs(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A table created but never written has no current snapshot — the probe must
    answer 0 rather than raise, or an empty table would be unrunnable."""
    monkeypatch.setenv("RUN_MAX_SCAN_ROWS_ICEBERG", "2")
    get_settings.cache_clear()
    catalog, properties = _local_catalog(tmp_path)
    table = _order_table(catalog, "sales.empty", 0)
    assert table.current_snapshot() is None
    count = iceberg_mod.scan_row_count(table)
    assert count == 0 and isinstance(count, int)
    outcome = _local_runner(properties).run_checks(
        table="sales.empty", schema=None, checks=[_NOT_NULL_ID]
    )
    assert outcome.success is True


def test_the_probe_never_counts_through_the_driver(monkeypatch: pytest.MonkeyPatch) -> None:
    """`DataScan.count()` sums record counts from metadata ONLY while a task carries
    no delete files; a merge-on-read task is materialised in full to be counted. So
    counting to decide whether to materialise would, on exactly the tables this
    guard exists for, perform the read it is refusing. The probe plans files and
    sums `record_count` instead — manifests, never data.

    pyiceberg cannot WRITE a delete file (0.12.0 still falls back to copy-on-write —
    `Table.delete` warns and rewrites whole data files), so no local catalog can
    produce the adversarial table; what is pinned here is that the guard never
    reaches `count()` at all.
    """
    monkeypatch.setenv("RUN_MAX_SCAN_ROWS_ICEBERG", "2")
    get_settings.cache_clear()
    monkeypatch.setattr(
        _FakeScan, "count", lambda _self: pytest.fail("the cap probe must not call count()")
    )
    schema, field_id = _tz_field_schema()
    fake = _FakeTable(
        pd.DataFrame({"loaded_at": [datetime.now(UTC)]}),
        snapshot=_FakeSnapshot({"total-delete-files": "3"}),
        schema=schema,
        files=[_bounds_file(field_id, None, record_count=3)],
    )
    with pytest.raises(ScanTooLargeError, match="3 rows, over the scan cap of 2"):
        iceberg_mod.enforce_iceberg_row_cap(fake, target="sales.orders")
    assert fake.scan_calls == 0  # planning is metadata — no data path touched


def test_planned_row_count_sums_the_manifests_of_a_real_table(tmp_path: Any) -> None:
    catalog, _properties = _local_catalog(tmp_path)
    table = _order_table(catalog, "sales.orders", 3)
    table.append(pa.table({"id": pa.array([9, 10], pa.int64())}))  # a second data file
    planned = iceberg_mod.planned_row_count(table)
    assert planned == 5 and isinstance(planned, int)
    assert iceberg_mod.planned_row_count(_order_table(catalog, "sales.empty", 0)) == 0


def test_the_volume_scan_fallback_is_capped_too(monkeypatch: pytest.MonkeyPatch) -> None:
    """The exact count a volume monitor needs is the materialising one on a
    merge-on-read table, so it is guarded like a read (#1328)."""
    monkeypatch.setenv("RUN_MAX_SCAN_ROWS_ICEBERG", "2")
    get_settings.cache_clear()
    fake = _FakeTable(
        pd.DataFrame({"id": [1, 2, 3]}),
        snapshot=_FakeSnapshot({"op": "append"}),  # no total-records → scan fallback
        files=[_bounds_file(1, None, record_count=3)],
    )
    runner = IcebergCheckRunner(config=IcebergConfig.model_validate(_REST_CONFIG), secret="tok")
    monkeypatch.setattr(runner, "_load_table", lambda identifier: fake)
    [outcome] = runner.run_monitors(
        table="sales.orders",
        schema=None,
        monitors=[MonitorSpec("volume", {"min_rows": 1, "max_rows": 100})],
    )
    assert outcome.errored is True
    assert outcome.error_message is not None
    assert "over the scan cap of 2" in outcome.error_message
    assert fake.scan_calls == 0


def test_the_iceberg_cap_tracks_the_shared_one_at_the_measured_ratio(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("RUN_MAX_SCAN_ROWS", raising=False)
    monkeypatch.delenv("RUN_MAX_SCAN_ROWS_ICEBERG", raising=False)
    get_settings.cache_clear()
    # The defaults must admit the 2M rung Iceberg is measured to survive.
    assert get_settings().iceberg_scan_row_cap == 3_000_000
    # Unset TRACKS the shared cap: an operator sizing down a smaller worker, or turning
    # the guardrail off, must move Iceberg with it rather than leave 3M in force.
    monkeypatch.setenv("RUN_MAX_SCAN_ROWS", "700")
    get_settings.cache_clear()
    assert get_settings().iceberg_scan_row_cap == 1_400
    monkeypatch.setenv("RUN_MAX_SCAN_ROWS", "0")
    get_settings.cache_clear()
    assert get_settings().iceberg_scan_row_cap == 0
    monkeypatch.setenv("RUN_MAX_SCAN_ROWS_ICEBERG", "900")
    get_settings.cache_clear()
    assert get_settings().iceberg_scan_row_cap == 900
    # 0 is a VALUE (the cap is off), never "unset" — the two must not collapse.
    monkeypatch.setenv("RUN_MAX_SCAN_ROWS_ICEBERG", "0")
    get_settings.cache_clear()
    assert get_settings().iceberg_scan_row_cap == 0


def test_the_freshness_scan_fallback_is_capped_too(monkeypatch: pytest.MonkeyPatch) -> None:
    """One column of every row is still every row — the sibling door (#1328)."""
    monkeypatch.setenv("RUN_MAX_SCAN_ROWS_ICEBERG", "2")
    get_settings.cache_clear()
    schema, field_id = _tz_field_schema()
    fake = _FakeTable(
        pd.DataFrame({"loaded_at": [datetime.now(UTC) - timedelta(hours=2)] * 3}),
        snapshot=_FakeSnapshot({"total-delete-files": "3"}),
        schema=schema,
        files=[_bounds_file(field_id, None, record_count=3)],
    )
    runner = IcebergCheckRunner(config=IcebergConfig.model_validate(_REST_CONFIG), secret="tok")
    monkeypatch.setattr(runner, "_load_table", lambda identifier: fake)
    [outcome] = runner.run_monitors(
        table="sales.orders",
        schema=None,
        monitors=[MonitorSpec("freshness", {"column": "loaded_at"})],
    )
    assert outcome.errored is True
    assert outcome.error_message is not None
    assert "over the scan cap of 2" in outcome.error_message
    assert fake.scan_calls == 0  # refused before the column scan


def test_the_comparison_dataset_reader_is_unaffected_by_the_run_cap(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The comparison side has its own bound (`COMPARISON_MAX_ROWS`); the run cap
    must not silently become a second, tighter one."""
    from backend.app.db.models import Connection
    from backend.app.services.dataset_reader import DatasetSpec, read_dataset

    monkeypatch.setenv("RUN_MAX_SCAN_ROWS_ICEBERG", "1")
    get_settings.cache_clear()
    catalog, properties = _local_catalog(tmp_path)
    _order_table(catalog, "sales.orders", 3)
    connection = Connection(name="ice", type="iceberg", env="dev", config=properties)
    frame = read_dataset(
        connection,
        DatasetSpec(table="sales.orders"),
        max_rows=100,
        secret_store=FakeSecretStore(),
    )
    assert len(frame) == 3


# ───────────────── width-aware frame cap (#2949), over a REAL local catalog ─


def _labels_table(catalog: Any, name: str, rows: int) -> Any:
    """Eight dictionary-encoded 100-character label columns: tiny on disk, wide once read."""
    labels = [f"{k:03d}" + "x" * 97 for k in range(20)]
    data = pa.table(
        {
            "id": pa.array(range(rows), pa.int64()),
            **{
                f"label_{i}": pa.array([labels[(r + i) % 20] for r in range(rows)])
                for i in range(8)
            },
        }
    )
    table = catalog.create_table(name, schema=data.schema)
    table.append(data)
    return table


def _frame_cap_between(narrow: Any, wide: Any, rows: int, monkeypatch: pytest.MonkeyPatch) -> None:
    """A frame cap the narrow table's estimate fits under and the wide one's does not."""
    narrow_need = iceberg_mod.snapshot_frame_bytes(narrow, rows)
    wide_need = iceberg_mod.snapshot_frame_bytes(wide, rows)
    assert narrow_need < wide_need
    monkeypatch.setenv("RUN_MAX_SCAN_ROWS_ICEBERG", str(rows * 10))
    monkeypatch.setenv("RUN_MAX_FRAME_BYTES", str(wide_need - 1))
    get_settings.cache_clear()


def test_a_wide_table_under_the_row_cap_is_refused_by_width_before_the_read(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The row cap admits both tables; only the width tells them apart (#2949)."""
    catalog, properties = _local_catalog(tmp_path)
    rows = 2000
    narrow = _order_table(catalog, "sales.orders", rows)
    wide = _labels_table(catalog, "sales.labels", rows)
    _frame_cap_between(narrow, wide, rows, monkeypatch)
    runner = _local_runner(properties)
    assert runner.run_checks(table="sales.orders", schema=None, checks=[_NOT_NULL_ID]).success

    monkeypatch.setattr(
        iceberg_mod,
        "_to_arrow_backed_pandas",
        lambda _arrow: pytest.fail("the snapshot must not be materialised"),
    )
    with pytest.raises(ScanTooLargeError) as raised:
        runner.run_checks(table="sales.labels", schema=None, checks=[_NOT_NULL_ID])
    message = str(raised.value)
    need = iceberg_mod.snapshot_frame_bytes(wide, rows)
    assert f"would need about {need:,} bytes" in message
    assert f"{rows:,} rows x ~{iceberg_mod.snapshot_row_bytes(wide):,} bytes/row" in message
    assert f"plus ~{iceberg_mod.ICEBERG_RUN_OVERHEAD_BYTES:,} bytes for the read itself" in message
    assert f"over the frame cap of {need - 1:,}" in message
    assert "RUN_MAX_FRAME_BYTES" in message
    assert "set a sampling strategy" in message


def test_a_disabled_frame_cap_reads_no_width_sample(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RUN_MAX_FRAME_BYTES", "0")
    get_settings.cache_clear()
    catalog, properties = _local_catalog(tmp_path)
    _labels_table(catalog, "sales.labels", 50)
    monkeypatch.setattr(
        iceberg_mod, "snapshot_row_bytes", lambda _t: pytest.fail("no width probe when off")
    )
    outcome = _local_runner(properties).run_checks(
        table="sales.labels", schema=None, checks=[_NOT_NULL_ID]
    )
    assert outcome.success is True


def test_with_both_caps_off_the_read_plans_no_probe(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RUN_MAX_FRAME_BYTES", "0")
    monkeypatch.setenv("RUN_MAX_SCAN_ROWS_ICEBERG", "0")
    get_settings.cache_clear()
    catalog, properties = _local_catalog(tmp_path)
    _labels_table(catalog, "sales.labels", 50)
    monkeypatch.setattr(
        iceberg_mod, "planned_row_count", lambda _t: pytest.fail("no probe when both are off")
    )
    outcome = _local_runner(properties).run_checks(
        table="sales.labels", schema=None, checks=[_NOT_NULL_ID]
    )
    assert outcome.success is True


def test_the_row_cap_answers_first_on_a_table_over_both(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Over both caps, the cheaper verdict wins: no width sample is read."""
    monkeypatch.setenv("RUN_MAX_SCAN_ROWS_ICEBERG", "2")
    monkeypatch.setenv("RUN_MAX_FRAME_BYTES", "1")
    get_settings.cache_clear()
    catalog, properties = _local_catalog(tmp_path)
    _labels_table(catalog, "sales.labels", 3)
    monkeypatch.setattr(
        iceberg_mod, "snapshot_row_bytes", lambda _t: pytest.fail("the row cap already refused")
    )
    with pytest.raises(ScanTooLargeError, match="over the scan cap of 2"):
        _local_runner(properties).run_checks(
            table="sales.labels", schema=None, checks=[_NOT_NULL_ID]
        )


def test_a_one_column_monitor_scan_is_not_refused_by_the_tables_width(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The frame cap prices a full-width read; an aggregate reads one column, so pricing it at
    the table's width would refuse a scan that fits (the row cap still guards it)."""
    monkeypatch.setenv("RUN_MAX_FRAME_BYTES", "1")
    get_settings.cache_clear()
    catalog, properties = _local_catalog(tmp_path)
    _labels_table(catalog, "sales.labels", 30)
    [outcome] = _local_runner(properties).run_monitors(
        table="sales.labels",
        schema=None,
        monitors=[_aggregate("max", column="id")],
    )
    assert outcome.errored is False, outcome.error_message


# ───────────────── sampling (#2817), over a REAL local catalog ─


def _files_table(catalog: Any, name: str, sizes: list[int]) -> Any:
    """One data file per entry of ``sizes``, ids running on across files."""
    table = catalog.create_table(
        name, schema=pa.schema([("id", pa.int64()), ("note", pa.string())])
    )
    start = 0
    for size in sizes:
        ids = list(range(start, start + size))
        table.append(
            pa.table(
                {"id": pa.array(ids, pa.int64()), "note": pa.array([f"n{i}" for i in ids])},
                schema=table.schema().as_arrow(),
            )
        )
        start += size
    return table


def _sampled_runner(properties: dict[str, Any], **spec: Any) -> IcebergCheckRunner:
    from backend.app.datasources.base import SampleSpec

    return IcebergCheckRunner(
        config=IcebergConfig.model_validate(properties), secret=None, sampling=SampleSpec(**spec)
    )


def _plan_order_ids(table: Any) -> list[int]:
    return [int(v) for v in table.scan().to_arrow().column("id").to_pylist()]


def test_a_head_sample_is_the_first_rows_in_plan_order_and_says_so(tmp_path: Any) -> None:
    catalog, properties = _local_catalog(tmp_path)
    table = _files_table(catalog, "sales.orders", [40, 30, 20])
    runner = _sampled_runner(properties, strategy="head", rows=50)

    df, record = runner._load_frame("sales.orders")

    assert [int(v) for v in df["id"]] == _plan_order_ids(table)[:50]
    assert isinstance(df.dtypes["id"], pd.ArrowDtype)
    assert record == {
        "strategy": "head",
        "requested_rows": 50,
        "rows": 50,
        "total_rows": None,
        "sampled": True,
    }


def test_a_head_sample_larger_than_the_table_is_a_complete_read(tmp_path: Any) -> None:
    catalog, properties = _local_catalog(tmp_path)
    _files_table(catalog, "sales.orders", [40, 30])
    df, record = _sampled_runner(properties, strategy="head", rows=500)._load_frame("sales.orders")
    assert len(df) == 70
    assert record is not None
    assert record["sampled"] is False and record["total_rows"] == 70


def test_a_head_sample_stops_reading_files_once_it_has_its_rows(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One file per `to_record_batches` call, and none past the probe row."""
    from pyiceberg.io.pyarrow import ArrowScan
    from pyiceberg.table import DataScan

    catalog, properties = _local_catalog(tmp_path)
    _files_table(catalog, "sales.orders", [10, 20, 30, 40])
    calls: list[int] = []
    real = ArrowScan.to_record_batches

    def _spy(self: Any, tasks: Any) -> Any:
        tasks = list(tasks)
        calls.append(len(tasks))
        return real(self, tasks)

    monkeypatch.setattr(ArrowScan, "to_record_batches", _spy)
    monkeypatch.setattr(DataScan, "to_arrow", lambda *_a, **_k: pytest.fail("no full read"))
    monkeypatch.setattr(
        DataScan,
        "to_arrow_batch_reader",
        lambda *_a, **_k: pytest.fail("the batch reader submits every file at once"),
    )

    _sampled_runner(properties, strategy="head", rows=10)._load_frame("sales.orders")

    assert calls == [1]


def test_a_random_sample_holds_one_data_file_at_a_time(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every batch of a file is released before the next file decodes (it decodes whole)."""
    import weakref

    from pyiceberg.io.pyarrow import ArrowScan

    catalog, properties = _local_catalog(tmp_path)
    _files_table(catalog, "sales.orders", [40, 30, 20])
    held: list[Any] = []
    live_at_next_file: list[int] = []
    real = ArrowScan.to_record_batches

    def _spy(self: Any, tasks: Any) -> Any:
        live_at_next_file.append(sum(ref() is not None for ref in held))
        for batch in real(self, tasks):
            held.append(weakref.ref(batch))
            yield batch

    monkeypatch.setattr(ArrowScan, "to_record_batches", _spy)

    _sampled_runner(properties, strategy="random", rows=5, seed=3)._load_frame("sales.orders")

    assert live_at_next_file == [0, 0, 0]


def test_a_seeded_random_sample_is_reproducible_and_counts_the_population(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyiceberg.table import DataScan

    catalog, properties = _local_catalog(tmp_path)
    _files_table(catalog, "sales.orders", [400, 300, 300])
    monkeypatch.setattr(DataScan, "to_arrow", lambda *_a, **_k: pytest.fail("no full read"))
    runner = _sampled_runner(properties, strategy="random", rows=100, seed=7)

    first, record = runner._load_frame("sales.orders")
    again, _ = runner._load_frame("sales.orders")

    assert len(first) == 100 and first["id"].is_unique
    assert list(first["id"]) == list(again["id"])
    other, _ = _sampled_runner(properties, strategy="random", rows=100, seed=8)._load_frame(
        "sales.orders"
    )
    assert list(other["id"]) != list(first["id"])
    assert record == {
        "strategy": "random",
        "requested_rows": 100,
        "rows": 100,
        "total_rows": 1000,
        "sampled": True,
        "seed": 7,
    }


def test_a_random_sample_counts_live_rows_after_a_delete(tmp_path: Any) -> None:
    catalog, properties = _local_catalog(tmp_path)
    table = _files_table(catalog, "sales.orders", [50, 50])
    table.delete("id < 30")
    _, record = _sampled_runner(properties, strategy="random", rows=10, seed=1)._load_frame(
        "sales.orders"
    )
    assert record is not None
    assert record["total_rows"] == 70


def test_a_random_sample_covering_the_table_is_a_complete_read(tmp_path: Any) -> None:
    catalog, properties = _local_catalog(tmp_path)
    _files_table(catalog, "sales.orders", [20, 15])
    df, record = _sampled_runner(properties, strategy="random", rows=100)._load_frame(
        "sales.orders"
    )
    assert sorted(int(v) for v in df["id"]) == list(range(35))
    assert record is not None
    assert record["sampled"] is False and record["total_rows"] == 35


def test_files_decoded_to_different_string_widths_still_sample(tmp_path: Any) -> None:
    """A file registered with `large_string` decodes wider than pyiceberg's own `string` files;
    the reservoir concatenates strictly, so the stream must agree on one schema."""
    import pyarrow.parquet as pq

    catalog, properties = _local_catalog(tmp_path)
    table = _files_table(catalog, "sales.orders", [30])
    foreign = tmp_path / "wide.parquet"
    pq.write_table(
        pa.table(
            {
                "id": pa.array(range(100, 130), pa.int64()),
                "note": pa.array([f"w{i}" for i in range(30)], pa.large_string()),
            }
        ),
        foreign,
    )
    table.add_files([f"file://{foreign}"])

    df, record = _sampled_runner(properties, strategy="random", rows=40, seed=3)._load_frame(
        "sales.orders"
    )

    assert record is not None
    assert len(df) == 40 and record["total_rows"] == 60


def test_an_empty_table_samples_to_an_empty_frame(tmp_path: Any) -> None:
    catalog, properties = _local_catalog(tmp_path)
    _files_table(catalog, "sales.empty", [])
    for strategy in ("head", "random"):
        df, record = _sampled_runner(properties, strategy=strategy, rows=10)._load_frame(
            "sales.empty"
        )
        assert len(df) == 0 and list(df.columns) == ["id", "note"]
        assert record is not None
        assert record["sampled"] is False and record["total_rows"] == 0


def test_a_sampled_suite_refuses_row_count_expectations_and_stamps_the_rest(
    tmp_path: Any,
) -> None:
    from backend.app.datasources.sampling import SAMPLING_ROW_COUNT_CONFLICT

    catalog, properties = _local_catalog(tmp_path)
    _files_table(catalog, "sales.orders", [40, 30])
    outcome = _sampled_runner(properties, strategy="head", rows=20).run_checks(
        table="sales.orders",
        schema=None,
        checks=[
            _NOT_NULL_ID,
            CheckSpec("expect_table_row_count_to_be_between", {"min_value": 1, "max_value": 100}),
        ],
    )
    kept, refused = outcome.checks
    assert outcome.success is False
    assert kept.success is True and kept.sampling is not None and kept.sampling["rows"] == 20
    assert refused.errored is True and refused.error_message == SAMPLING_ROW_COUNT_CONFLICT
    assert refused.sampling is None


def test_a_sample_is_not_refused_by_the_row_cap(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sample is the bound; the row cap would refuse exactly the tables sampling is for."""
    monkeypatch.setenv("RUN_MAX_SCAN_ROWS_ICEBERG", "10")
    get_settings.cache_clear()
    catalog, properties = _local_catalog(tmp_path)
    _files_table(catalog, "sales.orders", [40, 30])
    outcome = _sampled_runner(properties, strategy="random", rows=5, seed=1).run_checks(
        table="sales.orders", schema=None, checks=[_NOT_NULL_ID]
    )
    assert outcome.success is True


def test_a_sample_over_the_sample_cap_is_refused_before_the_read(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RUN_MAX_SCAN_ROWS", "10")
    get_settings.cache_clear()
    catalog, properties = _local_catalog(tmp_path)
    _files_table(catalog, "sales.orders", [40])
    monkeypatch.setattr(
        iceberg_mod, "read_iceberg_sample", lambda *_a: pytest.fail("refused before the read")
    )
    with pytest.raises(ScanTooLargeError, match="sample of 11 rows is itself over the scan cap"):
        _sampled_runner(properties, strategy="head", rows=11).run_checks(
            table="sales.orders", schema=None, checks=[_NOT_NULL_ID]
        )


def test_a_sample_whose_read_exceeds_the_frame_cap_is_refused_before_the_read(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Priced as the sample plus the largest file it streams through, not the sample alone."""
    from backend.app.datasources.base import SampleSpec

    catalog, properties = _local_catalog(tmp_path)
    table = _labels_table(catalog, "sales.labels", 200)
    spec = SampleSpec(strategy="head", rows=10)
    need = iceberg_mod.sampled_frame_bytes(table, spec)
    assert need == iceberg_mod.snapshot_frame_bytes(table, 10 + 200)
    monkeypatch.setenv("RUN_MAX_FRAME_BYTES", str(need - 1))
    get_settings.cache_clear()
    monkeypatch.setattr(
        iceberg_mod, "read_iceberg_sample", lambda *_a: pytest.fail("refused before the read")
    )
    with pytest.raises(ScanTooLargeError) as raised:
        _sampled_runner(properties, strategy="head", rows=10).run_checks(
            table="sales.labels", schema=None, checks=[_NOT_NULL_ID]
        )
    message = str(raised.value)
    assert "a 10-row sample of table 'sales.labels'" in message
    assert "the largest holds 200 rows" in message
    assert f"would need about {need:,} bytes" in message
    assert "lower the sample size" in message


def test_a_monitor_fallback_refusal_never_advises_sampling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A monitor's scan ignores the suite's sampling, so advising it would go in a circle."""
    monkeypatch.setenv("RUN_MAX_SCAN_ROWS_ICEBERG", "2")
    get_settings.cache_clear()
    fake = _FakeTable(
        pd.DataFrame({"id": [1, 2, 3]}),
        snapshot=_FakeSnapshot({"op": "append"}),
        files=[_bounds_file(1, None, record_count=3)],
    )
    with pytest.raises(ScanTooLargeError) as raised:
        iceberg_mod.enforce_iceberg_row_cap(fake, target="sales.orders")
    assert "sampling strategy" not in str(raised.value)
    assert "never sampled" in str(raised.value)


def test_the_builder_threads_the_sample_to_the_runner() -> None:
    from backend.app.datasources.base import SampleSpec

    spec = SampleSpec(strategy="random", rows=5, seed=2)
    runner = build_iceberg_runner(
        config=_REST_CONFIG, secret_ref=None, secret_store=FakeSecretStore(), sampling=spec
    )
    assert runner._sampling == spec


# ───────────────── aggregate monitor (#1602), over a REAL local catalog ─


def _amount_table(catalog: Any, name: str, amounts: list[Any] | None) -> Any:
    schema = pa.schema(
        [("id", pa.int64()), ("amount", pa.decimal128(9, 2)), ("label", pa.string())]
    )
    table = catalog.create_table(name, schema=schema)
    if amounts:
        table.append(
            pa.table(
                {
                    "id": pa.array(range(len(amounts)), pa.int64()),
                    "amount": pa.array(amounts, pa.decimal128(9, 2)),
                    "label": pa.array(["x"] * len(amounts), pa.string()),
                },
                schema=schema,
            )
        )
    return table


def _aggregate(aggregate: str, column: str = "amount", **bounds: Any) -> MonitorSpec:
    return MonitorSpec(
        kind="aggregate",
        config={
            "aggregate": aggregate,
            "column": column,
            **(bounds or {"min_value": 0}),
        },
    )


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
def test_an_iceberg_aggregate_reads_the_decimal_column_skipping_nulls(
    tmp_path: Any, aggregate: str, expected: float
) -> None:
    catalog, properties = _local_catalog(tmp_path)
    _amount_table(
        catalog,
        "sales.orders",
        [Decimal("10.50"), None, Decimal("20.50"), Decimal("30.00")],
    )
    [outcome] = _local_runner(properties).run_monitors(
        table="sales.orders", schema=None, monitors=[_aggregate(aggregate)]
    )
    assert outcome.errored is False, outcome.error_message
    assert outcome.metric_value == pytest.approx(expected)
    assert outcome.observed_value is not None
    assert outcome.observed_value["source"] == "scan"


@pytest.mark.parametrize("amounts", [None, [None, None]], ids=["empty", "all-null"])
def test_an_iceberg_aggregate_with_no_values_errors_rather_than_reading_zero(
    tmp_path: Any, amounts: list[Any] | None
) -> None:
    catalog, properties = _local_catalog(tmp_path)
    _amount_table(catalog, "sales.orders", amounts)
    [outcome] = _local_runner(properties).run_monitors(
        table="sales.orders", schema=None, monitors=[_aggregate("sum", min_value=1)]
    )
    assert outcome.errored is True
    assert outcome.metric_value is None
    assert "SUM(amount) is NULL" in str(outcome.error_message)


def test_an_iceberg_aggregate_over_a_bad_column_errors_alone(tmp_path: Any) -> None:
    catalog, properties = _local_catalog(tmp_path)
    _amount_table(catalog, "sales.orders", [Decimal("1.00")])
    missing, text, ok = _local_runner(properties).run_monitors(
        table="sales.orders",
        schema=None,
        monitors=[
            _aggregate("max", "nope"),
            _aggregate("max", "label"),
            _aggregate("max"),
        ],
    )
    assert "unknown aggregate column" in str(missing.error_message)
    assert "non-numeric" in str(text.error_message)
    assert ok.errored is False and ok.metric_value == 1.0


def test_an_oversized_iceberg_aggregate_is_refused_before_the_scan(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RUN_MAX_SCAN_ROWS_ICEBERG", "2")
    get_settings.cache_clear()
    catalog, properties = _local_catalog(tmp_path)
    _amount_table(catalog, "sales.orders", [Decimal("1"), Decimal("2"), Decimal("3")])
    [outcome] = _local_runner(properties).run_monitors(
        table="sales.orders", schema=None, monitors=[_aggregate("mean")]
    )
    assert outcome.errored is True
    assert "over the scan cap of 2" in str(outcome.error_message)


def test_an_iceberg_aggregate_runs_and_previews_end_to_end(db_session: Any, tmp_path: Any) -> None:
    """Author → `execute_run` → `results.metric_value`, and `dry_run_check`, over the local
    catalog with the shared lane dataset."""
    from backend.tests.support.aggregate_lane import (
        AMOUNTS,
        assert_run_path_and_dry_run,
    )

    catalog, properties = _local_catalog(tmp_path)
    _amount_table(catalog, "sales.amounts", AMOUNTS)
    assert_run_path_and_dry_run(
        db_session,
        conn_type="iceberg",
        config=properties,
        secret_ref=None,
        secret_store=FakeSecretStore({}),
        target={"namespace": "sales", "table": "amounts"},
        column="amount",
    )


# ───────────────────────── per-run catalog scope (#2032) ─────────────


def _counting_load_catalog(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Count real catalog constructions, recording the properties each received."""
    from pyiceberg import catalog as pyiceberg_catalog

    real = pyiceberg_catalog.load_catalog
    built: list[dict[str, Any]] = []

    def counting(name: str, **props: Any) -> Any:
        built.append(props)
        return real(name, **props)

    monkeypatch.setattr("pyiceberg.catalog.load_catalog", counting)
    return built


def test_a_scope_builds_the_catalog_once_for_every_table_load(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, _ = _sql_catalog_with_table(tmp_path)
    cfg = IcebergConfig.model_validate(config)
    built = _counting_load_catalog(monkeypatch)

    with iceberg_mod.iceberg_catalog_scope():
        for _ in range(5):
            iceberg_mod.load_iceberg_table(cfg, None, "sales.orders")

    assert len(built) == 1


def test_outside_a_scope_every_load_builds_its_own_catalog(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, _ = _sql_catalog_with_table(tmp_path)
    cfg = IcebergConfig.model_validate(config)
    built = _counting_load_catalog(monkeypatch)

    with iceberg_mod.iceberg_catalog_scope():
        iceberg_mod.load_iceberg_table(cfg, None, "sales.orders")
    iceberg_mod.load_iceberg_table(cfg, None, "sales.orders")
    iceberg_mod.load_iceberg_table(cfg, None, "sales.orders")

    assert len(built) == 3


def test_a_rotated_credential_is_never_served_the_cached_handle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    built: list[dict[str, Any]] = []

    def fake_load_catalog(name: str, **props: Any) -> object:
        built.append(props)
        return object()

    monkeypatch.setattr("pyiceberg.catalog.load_catalog", fake_load_catalog)
    cfg = IcebergConfig.model_validate(_REST_CONFIG)

    with iceberg_mod.iceberg_catalog_scope():
        first = iceberg_mod.load_iceberg_catalog(cfg, "old-token")
        assert iceberg_mod.load_iceberg_catalog(cfg, "old-token") is first
        rotated = iceberg_mod.load_iceberg_catalog(cfg, "new-token")

    assert rotated is not first
    assert [p["token"] for p in built] == ["old-token", "new-token"]


def test_leaving_the_scope_disposes_each_sql_catalog_engine(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, _ = _sql_catalog_with_table(tmp_path)
    cfg = IcebergConfig.model_validate(config)
    disposed: list[bool] = []

    with iceberg_mod.iceberg_catalog_scope():
        catalog = iceberg_mod.load_iceberg_catalog(cfg, None)
        monkeypatch.setattr(catalog.engine, "dispose", lambda: disposed.append(True))

    assert disposed == [True]


def test_a_failing_dispose_does_not_escape_the_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Engine:
        def dispose(self) -> None:
            raise RuntimeError("pool already gone")

    class _Catalog:
        engine = _Engine()

    monkeypatch.setattr("pyiceberg.catalog.load_catalog", lambda name, **props: _Catalog())
    with iceberg_mod.iceberg_catalog_scope():
        iceberg_mod.load_iceberg_catalog(IcebergConfig.model_validate(_REST_CONFIG), "tok")
