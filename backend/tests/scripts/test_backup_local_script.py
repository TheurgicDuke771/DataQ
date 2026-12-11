"""`scripts/backup-local.sh` and `scripts/restore-local.sh` against a fake `docker` (#2642).

The end-to-end run (back up, destroy, restore, run a suite) is on a real stack and recorded on
the PR; these pin the failure paths a real stack makes hard to reach.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

_SCRIPTS = Path(__file__).resolve().parents[3] / "scripts"
_BACKUP = _SCRIPTS / "backup-local.sh"
_RESTORE = _SCRIPTS / "restore-local.sh"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")

# Records every call, then answers like the parts of docker the scripts use. FAKE_* switch on
# the failures under test.
_FAKE_DOCKER = r"""#!/usr/bin/env bash
echo "$*" >> "${FAKE_LOG}"
args="$*"
case "${args}" in
  *"ps -q --status running postgres"*) [ -n "${FAKE_PG_DOWN:-}" ] || echo pgctr ;;
  *"ps -a -q openbao"*) echo vaultctr ;;
  *"ps -a -q local-ca"*) echo cactr ;;
  *"ps -a -q postgres"*) echo pgctr ;;
  "inspect "*) echo postgres:16-alpine ;;
  *"exec -T postgres pg_dump"*) [ -z "${FAKE_PGDUMP_FAIL:-}" ] || exit 1; echo PGDMP ;;
  *"exec -T postgres pg_restore --list"*) cat >/dev/null ;;
  *"--volumes-from vaultctr:ro"*) [ -z "${FAKE_VAULT_TAR_FAIL:-}" ] || exit 1 ;;
  *) ;;
esac
exit 0
"""


def _run(
    script: Path, tmp_path: Path, *args: str, **env: str
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    fake = bin_dir / "docker"
    fake.write_text(_FAKE_DOCKER)
    fake.chmod(0o755)
    log = tmp_path / "docker.log"
    log.touch()
    compose = tmp_path / "docker-compose.ghcr.yml"
    compose.write_text("services: {}\n")
    result = subprocess.run(
        ["bash", str(script), "-f", str(compose), *args],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        cwd=tmp_path,
        env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "FAKE_LOG": str(log), **env},
    )
    return result, log.read_text().splitlines()


def _sets(dest: Path) -> list[str]:
    return sorted(p.name for p in dest.iterdir()) if dest.exists() else []


def test_both_scripts_parse() -> None:
    for script in (_BACKUP, _RESTORE):
        assert subprocess.run(["bash", "-n", str(script)], check=False).returncode == 0


@pytest.mark.parametrize("name", ["dataq", "postgres", "template1", "Bad-Name"])
def test_verify_refuses_a_scratch_database_that_is_not_scratch(tmp_path: Path, name: str) -> None:
    result, calls = _run(_BACKUP, tmp_path, "--verify-only", "--scratch-db", name)
    assert result.returncode == 2
    assert calls == [], "refused before touching the stack"


@pytest.mark.parametrize("keep", ["0", "-1", "x", ""])
def test_keep_must_be_a_positive_count(tmp_path: Path, keep: str) -> None:
    result, _ = _run(_BACKUP, tmp_path, "--keep", keep)
    assert result.returncode == 2


def test_a_stopped_stack_fails_loudly(tmp_path: Path) -> None:
    result, _ = _run(_BACKUP, tmp_path, "-d", str(tmp_path / "b"), FAKE_PG_DOWN="1")
    assert result.returncode == 1
    assert "not running" in result.stderr
    assert _sets(tmp_path / "b") == []


def test_a_failed_dump_leaves_no_set_behind(tmp_path: Path) -> None:
    dest = tmp_path / "b"
    result, calls = _run(_BACKUP, tmp_path, "-d", str(dest), FAKE_PGDUMP_FAIL="1")
    assert result.returncode == 1
    assert "pg_dump failed" in result.stderr
    assert _sets(dest) == [], "no partial set for rotation to count as good"
    assert not any("stop vaultctr" in c for c in calls)


def test_a_failed_vault_copy_starts_the_vault_again(tmp_path: Path) -> None:
    dest = tmp_path / "b"
    result, calls = _run(_BACKUP, tmp_path, "-d", str(dest), FAKE_VAULT_TAR_FAIL="1")
    assert result.returncode == 1
    assert "stop vaultctr" in calls
    assert calls[-1] == "start vaultctr", "the vault is never left stopped"
    assert _sets(dest) == []


def test_a_backup_is_private_and_rotates_to_keep(tmp_path: Path) -> None:
    dest = tmp_path / "b"
    for old in ("20200101T000000Z", "20200102T000000Z", "20200103T000000Z"):
        (dest / old).mkdir(parents=True)

    result, calls = _run(_BACKUP, tmp_path, "-d", str(dest), "-k", "2")

    assert result.returncode == 0, result.stderr
    sets = _sets(dest)
    assert len(sets) == 2
    assert sets[0] == "20200103T000000Z" and sets[1].startswith("20")
    new = dest / sets[1]
    assert (new / "dataq.dump").read_text().strip() == "PGDMP"
    assert stat.S_IMODE((new / "dataq.dump").stat().st_mode) == 0o600
    assert stat.S_IMODE(new.stat().st_mode) == 0o700
    assert calls.index("stop vaultctr") < calls.index("start vaultctr")
    assert any("bao status" in c for c in calls), "waits for the vault to unseal"


def _complete_set(tmp_path: Path) -> Path:
    s = tmp_path / "set"
    s.mkdir()
    for f in ("dataq.dump", "openbao.tgz", "ca.tgz"):
        (s / f).write_text("x")
    return s


def test_restore_refuses_an_incomplete_set(tmp_path: Path) -> None:
    s = _complete_set(tmp_path)
    (s / "openbao.tgz").unlink()
    result, calls = _run(_RESTORE, tmp_path, str(s))
    assert result.returncode == 1
    assert "openbao.tgz" in result.stderr
    assert calls == []


def test_restore_refuses_to_overwrite_a_vault(tmp_path: Path) -> None:
    s = _complete_set(tmp_path)
    data = tmp_path / "data"
    (data / "openbao").mkdir(parents=True)
    (data / "openbao" / "seal.key").write_text("k")
    result, calls = _run(_RESTORE, tmp_path, str(s), DATAQ_DATA_DIR=str(data))
    assert result.returncode == 1
    assert "refusing to overwrite a vault" in result.stderr
    assert calls == []
