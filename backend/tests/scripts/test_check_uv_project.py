"""`scripts/check-uv-project.py` — the requirement files and pyproject.toml agree."""

from __future__ import annotations

import importlib.util
import shutil
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[3]
_SCRIPT = _ROOT / "scripts" / "check-uv-project.py"
_SPEC = importlib.util.spec_from_file_location("check_uv_project", _SCRIPT)
assert _SPEC is not None and _SPEC.loader is not None
cu = importlib.util.module_from_spec(_SPEC)
sys.modules["check_uv_project"] = cu
_SPEC.loader.exec_module(cu)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    for rel in ["pyproject.toml", *cu.PAIRS]:
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(_ROOT / rel, tmp_path / rel)
    return tmp_path


def _edit(path: Path, old: str, new: str) -> None:
    text = path.read_text()
    assert old in text
    path.write_text(text.replace(old, new, 1))


def test_the_repository_agrees() -> None:
    assert cu.check() == []


def test_a_bump_in_the_requirement_file_only_is_caught(repo: Path) -> None:
    _edit(repo / "backend/requirements.txt", "fastapi==", "fastapi==9")
    problems = cu.check(repo)
    assert len(problems) == 1 and "fastapi" in problems[0]


def test_a_bump_in_pyproject_only_is_caught(repo: Path) -> None:
    _edit(repo / "pyproject.toml", '"ruff==', '"ruff==9')
    problems = cu.check(repo)
    assert len(problems) == 1 and "ruff" in problems[0] and "tooling" in problems[0]


def test_a_package_added_to_one_side_is_caught(repo: Path) -> None:
    with (repo / "requirements-docs.txt").open("a") as f:
        f.write("mkdocs-extra==1.0.0  # new\n")
    problems = cu.check(repo)
    assert problems == ["mkdocs-extra==1.0.0: in requirements-docs.txt, not in pyproject.toml docs"]


def test_a_missing_group_is_caught(repo: Path) -> None:
    _edit(repo / "pyproject.toml", "mutation = [", "mutants = [")
    assert any("no mutation" in p for p in cu.check(repo))


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("Celery[Redis]==5.7.0", {"celery[redis]": "==5.7.0"}),
        ("bandit[toml] == 1.9.4  # pinned", {"bandit[toml]": "==1.9.4"}),
        ("types_PyYAML==6.0", {"types-pyyaml": "==6.0"}),
        ("anyio>=4.16", {"anyio": ">=4.16"}),
        ("-r requirements.txt", {}),
        ("# a comment", {}),
    ],
)
def test_parse_normalises(line: str, expected: dict[str, str]) -> None:
    assert cu.parse([line], "f") == (expected, [])


def test_parse_reports_what_it_cannot_read_and_duplicates() -> None:
    pins, problems = cu.parse(["git+https://example.invalid/x.git", "a==1", "A==2"], "f")
    assert pins == {"a": "==2"}
    assert len(problems) == 2
