#!/usr/bin/env python3
"""Run ruff/black/mypy from the project's env, after checking it matches uv.lock.

The pre-commit hooks for these tools are `language: system` (#2080): they run the
copies `uv sync` installed into the project's .venv from uv.lock, the same lock CI
installs from (ADR 0054). That removes the second, hand-synced list of versions
`.pre-commit-config.yaml` used to carry (hook `rev:`s + mypy's
`additional_dependencies`), which Dependabot never updated.

What an isolated hook env gave us for free, this restores: "pre-commit passed" is
only evidence "CI will pass" (#1473) if the tool AND, for mypy, the typed deps it
checks against (the `typecheck` group) are the versions the lock pins. A stale env
fails here, loudly, rather than silently checking with a different version.

Usage (from .pre-commit-config.yaml):
    uv run --no-sync python scripts/run-pinned-tool.py <tool> [tool args...]

Exit code: the tool's own, or 2 if the env does not match the lock.
"""

from __future__ import annotations

import re
import subprocess
import sys
import tomllib
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
TOOLS = ("ruff", "black", "mypy")
_NAME_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)")


def _norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _locked(root: Path) -> dict[str, set[str]]:
    """Every version uv.lock pins, by package (a universal lock may fork one by platform)."""
    out: dict[str, set[str]] = {}
    for package in tomllib.loads((root / "uv.lock").read_text()).get("package", []):
        if "version" in package:
            out.setdefault(_norm(package["name"]), set()).add(package["version"])
    return out


def _typecheck_names(root: Path) -> list[str]:
    groups = tomllib.loads((root / "pyproject.toml").read_text()).get("dependency-groups", {})
    names = []
    for item in groups.get("typecheck", []):
        match = _NAME_RE.match(item) if isinstance(item, str) else None
        if match:
            names.append(_norm(match.group(1)))
    return names


def mismatches(tool: str, root: Path = REPO_ROOT) -> list[str]:
    names = {tool, *(_typecheck_names(root) if tool == "mypy" else [])}
    locked = _locked(root)
    problems = []
    for name in sorted(names):
        pinned = locked.get(name)
        try:
            installed = version(name)
        except PackageNotFoundError:
            installed = "not installed"
        if not pinned:
            problems.append(f"  {name}: not in uv.lock")
        elif installed not in pinned:
            problems.append(f"  {name}: locked {' or '.join(sorted(pinned))}, found {installed}")
    return problems


def main(argv: list[str]) -> int:
    if not argv or argv[0] not in TOOLS:
        print(f"usage: run-pinned-tool.py {{{'|'.join(TOOLS)}}} [args...]", file=sys.stderr)
        return 2
    tool, args = argv[0], argv[1:]
    problems = mismatches(tool)
    if problems:
        print(
            f"ERROR: the {tool} hook's environment ({sys.executable}) does not match "
            "uv.lock:\n" + "\n".join(problems) + "\n\n"
            "Fix: run `uv sync` in this worktree.",
            file=sys.stderr,
        )
        return 2
    # Same interpreter whose packages were just checked — never whatever is first on PATH.
    # S603: `tool` is allowlisted above; `args` are the hook's own flags + the filenames
    # pre-commit passes, as an argv list (no shell).
    return subprocess.call([sys.executable, "-m", tool, *args])  # noqa: S603


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
