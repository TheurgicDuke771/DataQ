"""Regenerate the dataq-client package's generated layer from the committed OpenAPI spec (#1829).

    python scripts/generate-dataq-client.py          # rewrite packages/dataq-client/.../generated
    python scripts/generate-dataq-client.py --check  # fail if the committed client is stale
    python scripts/generate-dataq-client.py --requirements OUT  # the generator's env, for pip-audit

The spec is `docs/site/reference/openapi.json`, itself checked against the app in CI, so a route
change must regenerate both. Generation runs into a temporary directory and is compared file by
file, so `--check` never touches the tree.

The generator (pinned in packages/dataq-client/generator.txt) runs through `uvx` in an environment
of its own, since its httpx range excludes the backend's. Its post-hooks format with ruff, so that
environment gets the ruff version uv.lock pins: the output must not depend on which ruff the
generator happens to resolve. Everything else in it resolves as of a fixed date, so the same
releases run everywhere until that date is moved.
"""

from __future__ import annotations

import filecmp
import shutil
import subprocess  # nosec B404 — runs the pinned generator, fixed argv
import sys
import tempfile
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "packages" / "dataq-client"
TARGET = PACKAGE / "src" / "dataq_client" / "generated"
SPEC = ROOT / "docs" / "site" / "reference" / "openapi.json"
GENERATOR_PIN = PACKAGE / "generator.txt"
# The generator's dependencies resolve to the newest releases uploaded before this. Move it when the
# audit names one of them or the pin needs a later release; keep it a week or more in the past, so a
# compromised release has had time to be found.
DEPENDENCIES_AS_OF = "2026-12-13T00:00:00Z"


def generator_requirement() -> str:
    """The one requirement line generator.txt pins, without its comment."""
    lines = [line.split("#", 1)[0].strip() for line in GENERATOR_PIN.read_text().splitlines()]
    pins = [line for line in lines if line]
    if len(pins) != 1 or "==" not in pins[0]:
        raise SystemExit(f"{GENERATOR_PIN.name} must pin exactly one requirement with ==")
    return pins[0]


def locked_ruff() -> str:
    """The ruff version uv.lock pins: the one the backend formats and lints with (#2533)."""
    lock = tomllib.loads((ROOT / "uv.lock").read_text())
    versions = {p["version"] for p in lock["package"] if p["name"] == "ruff"}
    if len(versions) != 1:
        raise SystemExit(f"uv.lock must pin one ruff version, found {sorted(versions)}")
    return str(versions.pop())


def _generate(into: Path) -> None:
    subprocess.run(  # noqa: S603  # nosec B603 B607 — fixed argv, no shell
        [  # noqa: S607 — uvx from uv, which every env this runs in has (ADR 0054)
            "uvx",
            "--exclude-newer",
            DEPENDENCIES_AS_OF,
            # Pinned by uv.lock instead, whose ruff may be newer than the date.
            "--exclude-newer-package",
            "ruff=false",
            "--from",
            generator_requirement(),
            "--with",
            f"ruff=={locked_ruff()}",
            "openapi-python-client",
            "generate",
            "--path",
            str(SPEC),
            "--meta",
            "none",
            "--output-path",
            str(into),
            "--config",
            str(PACKAGE / "openapi-config.yaml"),
            "--overwrite",
        ],
        check=True,
        capture_output=True,
        text=True,
    )


def _write_requirements(out: Path) -> None:
    """The releases `_generate` runs, hashed: what the audit must cover, not a later resolution."""
    subprocess.run(  # noqa: S603  # nosec B603 B607 — fixed argv, no shell
        [  # noqa: S607 — uv, which every env this runs in has (ADR 0054)
            "uv",
            "pip",
            "compile",
            "--quiet",
            "--no-config",
            "--upgrade",  # ignore the versions in an OUT that already exists
            "--exclude-newer",
            DEPENDENCIES_AS_OF,
            "--exclude-newer-package",
            "ruff=false",
            "--generate-hashes",
            "--output-file",
            str(out),
            str(GENERATOR_PIN),
            "-",
        ],
        check=True,
        input=f"ruff=={locked_ruff()}\n",
        text=True,
    )


def _differences(left: Path, right: Path) -> list[str]:
    compared = filecmp.dircmp(left, right, ignore=["__pycache__", ".ruff_cache"])
    found = [f"only in the fresh client: {n}" for n in compared.left_only]
    found += [f"only in the committed client: {n}" for n in compared.right_only]
    found += [f"differs: {n}" for n in compared.diff_files]
    for name in compared.subdirs:
        found += [f"{name}/{line}" for line in _differences(left / name, right / name)]
    return found


def main() -> int:
    if sys.argv[1:2] == ["--requirements"]:
        if len(sys.argv) != 3:
            raise SystemExit("--requirements takes the file to write")
        _write_requirements(Path(sys.argv[2]))
        return 0
    check = "--check" in sys.argv[1:]
    with tempfile.TemporaryDirectory() as tmp:
        fresh = Path(tmp) / "generated"
        _generate(fresh)
        if check:
            found = _differences(fresh, TARGET) if TARGET.exists() else ["no committed client"]
            if found:
                print("packages/dataq-client is stale — run scripts/generate-dataq-client.py")
                print("\n".join(found[:40]))
                return 1
            return 0
        shutil.rmtree(TARGET, ignore_errors=True)
        shutil.copytree(fresh, TARGET, ignore=shutil.ignore_patterns("__pycache__", ".ruff_cache"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
