"""The client generator runs isolated from the backend env, formatting with the locked ruff."""

from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

_ROOT = Path(__file__).resolve().parents[3]
_SCRIPT = _ROOT / "scripts" / "generate-dataq-client.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("generate_dataq_client", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_generator_runs_through_uvx_with_its_pin_and_the_locked_ruff(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    gen = _load()
    seen: list[list[str]] = []

    def fake_run(argv: list[str], **_kw: Any) -> None:
        seen.append(argv)

    monkeypatch.setattr(subprocess, "run", fake_run)
    gen._generate(tmp_path / "out")
    argv = seen[0]
    assert argv[:9] == [
        "uvx",
        "--exclude-newer",
        gen.DEPENDENCIES_AS_OF,
        "--exclude-newer-package",
        "ruff=false",
        "--from",
        "openapi-python-client==0.29.1",
        "--with",
        f"ruff=={gen.locked_ruff()}",
    ]
    assert argv[9:11] == ["openapi-python-client", "generate"]


def test_the_audited_requirements_resolve_as_the_generator_does(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Same date, same ruff exemption, same two pins: else the audit covers releases nobody runs."""
    gen = _load()
    seen: list[tuple[list[str], dict[str, Any]]] = []

    def fake_run(argv: list[str], **kw: Any) -> None:
        seen.append((argv, kw))

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr("sys.argv", ["generate", "--requirements", str(tmp_path / "out.txt")])
    assert gen.main() == 0
    ((argv, kw),) = seen
    assert argv[:3] == ["uv", "pip", "compile"]
    assert "--generate-hashes" in argv
    assert argv[argv.index("--exclude-newer") + 1] == gen.DEPENDENCIES_AS_OF
    assert argv[argv.index("--exclude-newer-package") + 1] == "ruff=false"
    assert argv[argv.index("--output-file") + 1] == str(tmp_path / "out.txt")
    assert argv[-2:] == [str(gen.GENERATOR_PIN), "-"]
    assert kw["input"] == f"ruff=={gen.locked_ruff()}\n"


def test_ci_audits_the_requirements_the_script_writes() -> None:
    ci = (_ROOT / ".github" / "workflows" / "ci.yml").read_text()
    assert 'generate-dataq-client.py --requirements "$RUNNER_TEMP/generator.txt"' in ci
    assert '--disable-pip -r "$RUNNER_TEMP/generator.txt"' in ci
    assert "-r packages/dataq-client/generator.txt" not in ci


def test_the_ruff_is_the_one_the_backend_lock_pins() -> None:
    import tomllib

    lock = tomllib.loads((_ROOT / "uv.lock").read_text())
    (ruff,) = {p["version"] for p in lock["package"] if p["name"] == "ruff"}
    assert _load().locked_ruff() == ruff


def test_the_pin_file_must_hold_exactly_one_exact_pin(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    gen = _load()
    for text in ("# nothing\n", "a==1\nb==2\n", "openapi-python-client>=0.29\n"):
        pin = tmp_path / "generator.txt"
        pin.write_text(text)
        monkeypatch.setattr(gen, "GENERATOR_PIN", pin)
        with pytest.raises(SystemExit):
            gen.generator_requirement()


def test_the_generator_is_not_in_the_backend_env_or_the_client_dev_requirements() -> None:
    """Back in one env, its httpx<0.29 clashes with the backend's httpx pin."""
    import tomllib

    lock = tomllib.loads((_ROOT / "uv.lock").read_text())
    assert "openapi-python-client" not in {p["name"] for p in lock["package"]}
    dev = (_ROOT / "packages" / "dataq-client" / "requirements-dev.txt").read_text()
    assert "openapi-python-client==" not in dev
