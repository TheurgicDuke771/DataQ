"""No collected test ID carries a credential from an admin URL (#3147)."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

import backend.tests.conftest as conftest

_ROOT = Path(__file__).resolve().parents[2]
_PASSWORD = "Sentinel-pw"


def test_the_mysql_lane_names_its_servers_without_their_credentials() -> None:
    urls = [f"mysql+pymysql://root:{_PASSWORD}@127.0.0.1:{port}" for port in (3307, 3308)]
    # A plain run: as a "worker", its conftest would split this worker's databases again.
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_XDIST_")}
    proc = subprocess.run(
        [
            sys.executable,
            *("-m", "pytest", "--collect-only", "-q", "--no-cov", "-p", "no:cacheprovider"),
            "backend/tests/integration/test_mysql_datasource.py",
        ],
        cwd=_ROOT,
        env={**env, "MYSQL_TEST_URLS": ",".join(urls)},
        capture_output=True,
        text=True,
        check=False,
    )
    output = proc.stdout + proc.stderr
    assert proc.returncode == 0, output
    assert "[127.0.0.1:3307]" in output
    assert "[127.0.0.1:3308]" in output
    assert _PASSWORD not in output


@pytest.mark.parametrize("url", [f"trino://admin:{_PASSWORD}@127.0.0.1:8080/memory"])
def test_a_url_parameter_without_ids_is_masked(url: str, request: pytest.FixtureRequest) -> None:
    """Through pytest's own ID making, so the hook's name and signature are covered too."""
    assert _PASSWORD in url
    assert request.node.name.endswith("[trino://***@127.0.0.1:8080/memory]")


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (f"redis://:{_PASSWORD}@localhost/0", "redis://***@localhost/0"),
        (f"mysql://root:a/b@{_PASSWORD}@db", "mysql://***@db"),
        ("https://host:8443/a", None),
        ("user@example.com", None),
        (3307, None),
    ],
    ids=["password only", "unescaped password", "no userinfo", "an email", "not a string"],
)
def test_only_url_credentials_are_masked(value: object, expected: str | None) -> None:
    assert conftest.pytest_make_parametrize_id(value) == expected
