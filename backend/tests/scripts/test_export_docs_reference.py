import re
from typing import Literal

import pytest

from backend.app.core import config
from backend.scripts import export_docs_reference as export


def test_every_setting_has_an_operator_description() -> None:
    undocumented = [
        name
        for name, f in config.Settings.model_fields.items()
        if not (f.description or "").strip()
    ]
    assert undocumented == []


def test_no_setting_description_cites_a_ticket() -> None:
    cited = {
        name: f.description
        for name, f in config.Settings.model_fields.items()
        if re.search(r"#\d{2,}", f.description or "")
    }
    assert cited == {}


def test_the_page_lists_every_setting_once_under_a_heading() -> None:
    page = export.build_configuration()
    for name in config.Settings.model_fields:
        assert page.count(f"| `{name.upper()}` |") == 1, name
    assert page.count("\n## ") == len(export.CONFIG_SECTIONS)
    assert page.index("## Runtime") < page.index("| `ENVIRONMENT` |")


def test_an_undocumented_setting_fails_the_build(monkeypatch: pytest.MonkeyPatch) -> None:
    class Undocumented(config.Settings):
        brand_new_knob: int = 3

    monkeypatch.setattr(config, "Settings", Undocumented)
    with pytest.raises(SystemExit, match="brand_new_knob"):
        export.build_configuration()


def test_a_section_naming_a_missing_field_fails_the_build(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(export, "CONFIG_SECTIONS", [*export.CONFIG_SECTIONS, ("gone", "Gone")])
    with pytest.raises(SystemExit, match="gone"):
        export.build_configuration()


@pytest.mark.parametrize(
    ("annotation", "rendered"),
    [
        (Literal["a", "b"], "`a` \\| `b`"),
        (str | None, "string"),
        (bool | None, "boolean"),
        (int, "integer"),
        (float, "number"),
    ],
)
def test_types_render_for_a_reader(annotation: object, rendered: str) -> None:
    assert export._type(annotation) == rendered


def test_defaults_and_bounds_render_for_a_reader() -> None:
    fields = config.Settings.model_fields
    assert export._default(None) == "*unset*"
    assert export._default("") == "*empty*"
    assert export._default(True) == "`true`"
    assert export._bounds(fields["telemetry_export_interval_s"].metadata) == "≥ 1, ≤ 3600"
    assert export._bounds(fields["gx_context_wait_seconds"].metadata) == "> 0"
