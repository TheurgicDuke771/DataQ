"""`scripts/run-pinned-tool.py` — the hook's env must match uv.lock."""

from __future__ import annotations

import importlib.util
import sys
from importlib.metadata import version
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "run-pinned-tool.py"
_SPEC = importlib.util.spec_from_file_location("run_pinned_tool", _SCRIPT)
assert _SPEC is not None and _SPEC.loader is not None
rp = importlib.util.module_from_spec(_SPEC)
sys.modules["run_pinned_tool"] = rp
_SPEC.loader.exec_module(rp)


def _repo(tmp_path: Path, lock: dict[str, list[str]], typecheck: list[str]) -> Path:
    packages = "".join(
        f'[[package]]\nname = "{name}"\nversion = "{v}"\n\n'
        for name, versions in lock.items()
        for v in versions
    )
    (tmp_path / "uv.lock").write_text("version = 1\n\n" + packages)
    group = ", ".join(f'"{item}"' for item in typecheck)
    (tmp_path / "pyproject.toml").write_text(f"[dependency-groups]\ntypecheck = [{group}]\n")
    return tmp_path


def test_the_repository_env_matches_the_lock() -> None:
    for tool in rp.TOOLS:
        assert rp.mismatches(tool) == []


def test_a_tool_at_another_version_is_refused(tmp_path: Path) -> None:
    root = _repo(tmp_path, {"ruff": ["0.0.1"]}, [])
    assert rp.mismatches("ruff", root) == [f"  ruff: locked 0.0.1, found {version('ruff')}"]


def test_mypy_also_checks_the_typecheck_group(tmp_path: Path) -> None:
    root = _repo(
        tmp_path,
        {"mypy": [version("mypy")], "pydantic": ["0.0.1"]},
        ["pydantic==0.0.1", "types-PyYAML==1"],
    )
    assert rp.mismatches("mypy", root) == [
        f"  pydantic: locked 0.0.1, found {version('pydantic')}",
        "  types-pyyaml: not in uv.lock",
    ]


def test_a_forked_lock_accepts_any_of_its_versions(tmp_path: Path) -> None:
    root = _repo(tmp_path, {"black": ["0.0.1", version("black")]}, [])
    assert rp.mismatches("black", root) == []


def test_an_unknown_tool_is_a_usage_error(capsys: pytest.CaptureFixture[str]) -> None:
    assert rp.main(["pylint"]) == 2
    assert "usage" in capsys.readouterr().err
