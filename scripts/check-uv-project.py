#!/usr/bin/env python3
"""The requirement files and pyproject.toml's [project] declare the same pins (ADR 0054).

While the uv rollout is under way both exist: CI and the image still install from the
requirement files, and uv.lock is resolved from pyproject.toml. A bump in one place only
would leave the two disagreeing about what ships. Exit 0 when they agree, 1 otherwise.
"""

from __future__ import annotations

import re
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# requirement file -> where pyproject.toml declares the same pins
PAIRS = {
    "backend/requirements.txt": "dependencies",
    "backend/requirements-typecheck.txt": "typecheck",
    "backend/requirements-tooling.txt": "tooling",
    "backend/requirements-dev.txt": "test",
    "requirements-docs.txt": "docs",
    "backend/requirements-mutation.txt": "mutation",
}
REQUIREMENT = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)(\[[^\]]*\])?\s*([<>=!~][^;#]*?)\s*$")


def _key(name: str, extras: str | None) -> str:
    base = re.sub(r"[-_.]+", "-", name).lower()
    if not extras:
        return base
    return f"{base}[{','.join(sorted(e.strip().lower() for e in extras[1:-1].split(',')))}]"


def parse(lines: list[str], source: str) -> tuple[dict[str, str], list[str]]:
    pins: dict[str, str] = {}
    problems: list[str] = []
    for raw in lines:
        line = raw.split("#", 1)[0].strip()
        if not line or line.startswith("-r "):
            continue
        m = REQUIREMENT.match(line)
        if m is None:
            problems.append(f"{source}: can't read {raw.strip()!r}")
            continue
        key = _key(m.group(1), m.group(2))
        if key in pins:
            problems.append(f"{source}: {key} declared twice")
        pins[key] = m.group(3).replace(" ", "")
    return pins, problems


def check(root: Path = ROOT) -> list[str]:
    project = tomllib.loads((root / "pyproject.toml").read_text())
    groups = project.get("dependency-groups", {})
    problems: list[str] = []
    for req_file, where in PAIRS.items():
        declared = (
            project.get("project", {}).get("dependencies")
            if where == "dependencies"
            else groups.get(where)
        )
        if declared is None:
            problems.append(f"pyproject.toml: no {where} for {req_file}")
            continue
        req, p1 = parse((root / req_file).read_text().splitlines(), req_file)
        toml, p2 = parse([d for d in declared if isinstance(d, str)], f"pyproject.toml {where}")
        problems += p1 + p2
        for key in sorted(req.keys() | toml.keys()):
            if key not in toml:
                problems.append(f"{key}{req[key]}: in {req_file}, not in pyproject.toml {where}")
            elif key not in req:
                problems.append(f"{key}{toml[key]}: in pyproject.toml {where}, not in {req_file}")
            elif req[key] != toml[key]:
                problems.append(
                    f"{key}: {req_file} says {req[key]}, pyproject.toml {where} says {toml[key]}"
                )
    return problems


def main() -> int:
    problems = check()
    for problem in problems:
        print(problem, file=sys.stderr)
    if problems:
        print("Change the pin in both places, then run `uv lock`.", file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
