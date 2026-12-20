"""Catalog↔GX contract test (#205)."""

import functools
import json
from pathlib import Path
from typing import Any

import great_expectations.expectations as gxe
import pytest

from backend.app.datasources import monitors
from backend.app.datasources.databricks_dqx import DQX_EXPECTATION_TYPES
from backend.app.datasources.gx_runner import _expectation_class_name
from backend.app.datasources.snowflake_dmf import DMF_EXPECTATION_TYPES
from backend.app.services.custom_sql import CUSTOM_SQL_EXPECTATION_TYPE, QUERY_KEY

_FIXTURE = Path(__file__).parent.parent / "fixtures" / "expectation_catalog.json"


@functools.cache
def _catalog() -> list[dict[str, Any]]:
    """Parse lazily (and once): a missing/corrupt fixture must fail THESE tests,
    not abort the whole session as a collection error.
    """
    with _FIXTURE.open() as f:
        data: list[dict[str, Any]] = json.load(f)
    return data


def _expectations() -> list[dict[str, Any]]:
    """GX expectations only — dmf:* types share `kind == 'expectation'` but aren't GX."""
    return [
        e
        for e in _catalog()
        if e["kind"] == "expectation"
        and e["type"] not in (*DMF_EXPECTATION_TYPES, *DQX_EXPECTATION_TYPES)
    ]


def _dmf_entries() -> list[dict[str, Any]]:
    return [e for e in _catalog() if e["type"] in DMF_EXPECTATION_TYPES]


def _monitors() -> list[dict[str, Any]]:
    return [e for e in _catalog() if e["kind"] in monitors.MONITOR_KINDS]


def _comparisons() -> list[dict[str, Any]]:
    return [e for e in _catalog() if e["kind"] == "comparison"]


# Parametrization ids come from a SEPARATE minimal read that tolerates a broken
# fixture (falling back to indices), so collection itself never hard-fails.
def _expectation_params() -> list[Any]:
    try:
        entries = _expectations()
    except Exception:
        # Broken fixture: emit one placeholder param so the body's _catalog()
        # call reports the parse error as an ordinary test failure.
        return [pytest.param(None, id="fixture-unreadable")]
    return [pytest.param(e, id=e["type"]) for e in entries]


def test_fixture_is_present_and_nonempty() -> None:
    """A gutted fixture must fail loudly, not vacuously pass the loops below."""
    assert len(_expectations()) >= 8
    # freshness, volume, schema_drift (#592), anomaly (#593), aggregate (#1602),
    # pii_drift (#1675, ADR 0049 phase 2)
    assert len(_monitors()) == 6
    assert len(_comparisons()) == 2  # records + columns grains (#799)
    assert len(_dmf_entries()) == len(DMF_EXPECTATION_TYPES)  # ADR 0036 §6


def test_dmf_entries_match_backend_capability() -> None:
    """Each dmf:* entry's fields ARE the config its type accepts (`DMF_CONFIG_KEYS`)."""
    from backend.app.datasources.snowflake_dmf import DMF_CONFIG_KEYS

    entries = _dmf_entries()
    assert {e["type"] for e in entries} == set(DMF_EXPECTATION_TYPES)
    assert all(e["kind"] == "expectation" for e in entries)
    for entry in entries:
        assert set(entry["fields"]) == set(DMF_CONFIG_KEYS[entry["type"]]), entry["type"]


def test_catalog_no_thresholds_flag_matches_the_backend_unbandable_sets() -> None:
    """The editor's `noThresholds` flag must cover exactly the types the backend rejects any
    threshold on: `DMF_UNBANDABLE_TYPES` (ADR 0036) plus the GX types whose result carries no
    unexpected-% (`UNBANDED_EXPECTATION_TYPES`, #1607) — hiding more or fewer than the backend
    422s is a drift bug either way.
    """
    from backend.app.datasources.expectation_allowlist import UNBANDED_EXPECTATION_TYPES
    from backend.app.datasources.snowflake_dmf import DMF_UNBANDABLE_TYPES

    flagged = {e["type"] for e in _catalog() if e.get("noThresholds")}
    # The aggregate monitor's bands are two-sided and live in config (#1602).
    aggregate = monitors.monitor_expectation_type(monitors.AGGREGATE)
    assert flagged == set(DMF_UNBANDABLE_TYPES) | set(UNBANDED_EXPECTATION_TYPES) | {aggregate}


def test_catalog_dataframe_only_flag_matches_the_runner_set() -> None:
    """The editor's per-spec datasource gate must cover exactly the types GX cannot evaluate on a
    SQL batch — the picker hiding more (or fewer) than the backend 422s is a drift bug either way.
    """
    from backend.app.datasources.expectation_allowlist import (
        ALLOWLIST_ONLY_TYPES,
        DATAFRAME_ONLY_EXPECTATION_TYPES,
    )

    flagged = {e["type"] for e in _catalog() if e.get("dataframeOnly")}
    assert flagged == set(DATAFRAME_ONLY_EXPECTATION_TYPES) - ALLOWLIST_ONLY_TYPES


def test_comparison_entries_match_backend_canonical_types() -> None:
    """The comparison catalog entries (ADR 0015 + #799) must carry exactly the
    backend's canonical expectation_types; they bypass GX (no fields — the
    dedicated side-by-side form authors them).
    """
    from backend.app.services.check_service import COMPARISON_EXPECTATION_TYPES

    entries = _comparisons()
    assert sorted(e["type"] for e in entries) == sorted(COMPARISON_EXPECTATION_TYPES)
    assert all(e["fields"] == [] for e in entries)


@pytest.mark.parametrize("entry", _expectation_params())
def test_catalog_type_resolves_to_a_gx_class(entry: dict[str, Any] | None) -> None:
    entry = entry if entry is not None else _expectations()[0]
    class_name = _expectation_class_name(entry["type"])
    assert hasattr(gxe, class_name), (
        f"Catalog type {entry['type']!r} does not resolve to a GX expectation "
        f"(no gxe.{class_name}) — a catalog typo, or the pinned GX renamed it"
    )


@pytest.mark.parametrize("entry", _expectation_params())
def test_catalog_fields_are_accepted_gx_kwargs(entry: dict[str, Any] | None) -> None:
    entry = entry if entry is not None else _expectations()[0]
    cls = getattr(gxe, _expectation_class_name(entry["type"]))
    # GX 1.17 models ride pydantic's v1-compat layer: the accepted-kwargs dict
    # is `__fields__` (there is no class-level `model_fields` under pydantic 2.13).
    accepted = set(cls.__fields__)
    unknown = [name for name in entry["fields"] if name not in accepted]
    assert not unknown, (
        f"{entry['type']}: field(s) {unknown} are not kwargs of {cls.__name__} — "
        f"the check would save fine and blow up in the Celery runner"
    )


@pytest.mark.parametrize("entry", _expectation_params())
def test_catalog_entry_constructs_with_representative_kwargs(entry: dict[str, Any] | None) -> None:
    """Beyond field-name membership: the class actually instantiates with the
    catalog's fields populated (pydantic validators accept the shape).
    """
    entry = entry if entry is not None else _expectations()[0]
    samples: dict[str, Any] = {
        "column": "ORDER_ID",
        "min_value": 1,
        "max_value": 10,
        "value_set": ["a", "b"],
        "regex": r"^\d+$",
        "regex_list": [r"^\d+$", r"^[A-Z]+$"],
        "match_on": "any",
        "value": 2,
        "type_": "int64",
        "type_list": ["int64", "float64"],
        "mostly": 0.95,
        "column_list": ["ORDER_ID", "LINE_NO"],
        "column_A": "ENDED_AT",
        "column_B": "STARTED_AT",
        "or_equal": True,
        "sum_total": 100,
        "strftime_format": "%Y-%m-%d",
        QUERY_KEY: "SELECT * FROM {batch} WHERE amount < 0",
    }
    missing = [name for name in entry["fields"] if name not in samples]
    assert not missing, (
        f"{entry['type']}: new catalog field(s) {missing} have no representative "
        f"sample here — add one to `samples` so construction stays exercised"
    )
    cls = getattr(gxe, _expectation_class_name(entry["type"]))
    kwargs = {name: samples[name] for name in entry["fields"]}
    cls(**kwargs)  # raises if the pinned GX rejects the catalog's shape


def test_custom_sql_entry_matches_backend_constants() -> None:
    """ADR 0019: the custom-SQL type + query key are shared constants on both
    sides; the catalog must carry exactly those.
    """
    entry = next(e for e in _catalog() if e["type"] == CUSTOM_SQL_EXPECTATION_TYPE)
    assert entry["fields"] == [QUERY_KEY]


# Kinds the BACKEND supports that the frontend catalog does not offer yet, because their authoring
# UI ships in a separate PR.
_KINDS_PENDING_A_CATALOG_ENTRY: set[str] = set()


def test_monitor_entries_match_backend_kinds() -> None:
    """Monitor kinds bypass GX (ADR 0012); their catalog types must match the
    backend's canonical `monitor:<kind>` mapping and known kinds.
    """
    catalog_kinds = {e["kind"] for e in _monitors()}
    assert catalog_kinds == set(monitors.MONITOR_KINDS) - _KINDS_PENDING_A_CATALOG_ENTRY
    for entry in _monitors():
        assert entry["type"] == monitors.monitor_expectation_type(entry["kind"])


def test_monitor_fields_match_engine_config_keys() -> None:
    """The monitor engine reads exactly these config keys (monitors.py):
    freshness → column; volume → min_rows/max_rows; anomaly → the AnomalyParams
    shape (#593) — target_metric/column/window/min_points/seasonality.
    """
    by_kind = {e["kind"]: e["fields"] for e in _monitors()}
    assert by_kind[monitors.FRESHNESS] == ["column"]
    assert sorted(by_kind[monitors.VOLUME]) == ["max_rows", "min_rows"]
    assert sorted(by_kind[monitors.ANOMALY]) == [
        "backfill",
        "column",
        "date_column",
        "min_points",
        "period",
        "seasonal_periods",
        "seasonality",
        "settle_hours",
        "spread_floor_hours",
        "spread_floor_pct",
        "target_metric",
        "timezone",
        "value_column",
        "window",
        "yearly",
    ]
    assert set(by_kind[monitors.AGGREGATE]) == {
        "aggregate",
        "column",
        *monitors.AGGREGATE_LOWER_BOUNDS,
        *monitors.AGGREGATE_UPPER_BOUNDS,
    }


# ─────────── catalog ↔ dimension-derivation contract (ADR 0038, #124) ──────────


def _dimension_params() -> list[Any]:
    try:
        return [pytest.param(e, id=e["type"]) for e in _catalog()]
    except Exception:
        return []


@pytest.mark.parametrize("entry", _dimension_params())
def test_catalog_dimension_matches_the_backend_derivation(entry: dict[str, Any]) -> None:
    """The editor pre-fills a check's dimension from the TS catalog, but the
    BACKEND derivation is what actually gets stored (ADR 0038).
    """
    from backend.app.services.check_dimension import derive_dimension

    derived = derive_dimension(expectation_type=entry["type"], kind=entry["kind"])
    assert derived == entry["dimension"], (
        f"{entry['type']}: catalog says {entry['dimension']!r}, "
        f"backend derives {derived!r} — the maps have drifted"
    )


def test_every_catalog_dimension_is_canonical() -> None:
    """A catalog value outside the vocabulary would pass the editor's select and
    then 422 (or violate the table CHECK) at save time.
    """
    from backend.app.db.models import DQ_DIMENSIONS

    for entry in _catalog():
        assert entry["dimension"] is None or entry["dimension"] in DQ_DIMENSIONS


def test_custom_sql_is_deliberately_unclassified_in_both_maps() -> None:
    """Pinned as a decision, not left as an accident (ADR 0038 §3): an arbitrary
    SQL predicate has no derivable dimension, and guessing one would put confident
    nonsense in the scorecard.
    """
    from backend.app.services.check_dimension import derive_dimension

    entry = next(e for e in _catalog() if e["type"] == CUSTOM_SQL_EXPECTATION_TYPE)
    assert entry["dimension"] is None
    assert derive_dimension(expectation_type=entry["type"], kind=entry["kind"]) is None


def test_no_backend_mapping_is_missing_from_the_catalog() -> None:
    """The reverse direction of the drift guard, and the dangerous one.

    Scoped to catalog-or-allowlist since #1510: an allowlist-only type has no catalog entry and is
    still authorable over REST/MCP/import, so it SHOULD carry a dimension — the orphan this guards
    against is a mapping for a type no door accepts at all.
    """
    from backend.app.datasources.expectation_allowlist import ALLOWED_EXPECTATION_TYPES
    from backend.app.services import check_dimension

    catalog_types = {e["type"] for e in _catalog()} | set(ALLOWED_EXPECTATION_TYPES)
    catalog_kinds = {e["kind"] for e in _catalog()}

    orphan_types = set(check_dimension._BY_EXPECTATION_TYPE) - catalog_types
    orphan_kinds = set(check_dimension._BY_KIND) - catalog_kinds
    assert not orphan_types, f"backend maps types absent from the catalog: {sorted(orphan_types)}"
    assert not orphan_kinds, f"backend maps kinds absent from the catalog: {sorted(orphan_kinds)}"


def test_every_dqx_type_has_exactly_the_config_its_rule_builder_takes() -> None:
    """ADR 0036 §6: the editor's fields for each dqx:* type ARE the rule builder's keys, so the
    form can never submit a config the backend's closed vocabulary refuses."""
    from backend.app.datasources.databricks_dqx import DQX_MODE_KEY, DQX_TYPES

    entries = {e["type"]: e for e in _catalog() if e["type"] in DQX_EXPECTATION_TYPES}
    assert set(entries) == set(DQX_EXPECTATION_TYPES)
    for expectation_type, (_function, keys) in DQX_TYPES.items():
        # `mode` (snapshot | stream, #2227) is the one optional key every dqx type takes.
        assert set(entries[expectation_type]["fields"]) == {*keys, DQX_MODE_KEY}, expectation_type
