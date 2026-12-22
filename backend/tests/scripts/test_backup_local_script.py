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
out=""
prev=""
for a in "$@"; do
  if [ "${prev}" = "-v" ] && [ "${a%:/out}" != "${a}" ]; then out="${a%:/out}"; fi
  prev="${a}"
done
# Writes an archive holding the members a restore needs, unless FAKE_THIN_ARCHIVE is set.
archive() {
  local w; w="$(mktemp -d "${TMPDIR:-/tmp}/dataq-fake-archive.XXXXXX")"
  echo "${w}" >> "${FAKE_LOG}.dirs"
  if [ -z "${FAKE_THIN_ARCHIVE:-}" ]; then
    mkdir -p "${w}/file/raft" "${w}/certs" "${w}/ca-key"
    for f in file/seal.key file/root.json certs/ca.pem ca-key/ca.key; do : >"${w}/${f}"; done
  fi
  tar -czf "${out}/$1" -C "${w}" .
  rm -rf "${w}"
}
case "${args}" in
  "compose "*"ps -q --status running postgres"*)
    if [ -n "${FAKE_COMPOSE_FAIL:-}" ]; then
      echo "required variable OPENBAO_TOKEN is missing a value" >&2
      exit 1
    fi
    [ -n "${FAKE_PG_DOWN:-}" ] || echo pgctr ;;
  "compose "*"ps -q --status running") [ -z "${FAKE_RUNNING:-}" ] || echo somectr ;;
  *"ps -a -q openbao"*) echo vaultctr ;;
  *"ps -a -q local-ca"*) echo cactr ;;
  *"ps -a -q postgres"*) echo pgctr ;;
  "inspect "*) echo postgres:16-alpine ;;
  *"exec -T postgres pg_dump"*) [ -z "${FAKE_PGDUMP_FAIL:-}" ] || exit 1; echo PGDMP ;;
  *"exec -T postgres pg_restore -f /dev/null"*) cat >/dev/null ;;
  *"exec"*"psql"*"-tAc"*"count(*) FROM suites"*) echo "${FAKE_SUITES:-3} 5 7" ;;
  *"exec"*"psql"*"-tAc"*"alembic_version"*) echo abc123 ;;
  *"--volumes-from vaultctr:ro"*)
    [ -z "${FAKE_VAULT_TAR_FAIL:-}" ] || exit 1
    archive openbao.tgz ;;
  *"--volumes-from cactr:ro"*) archive ca.tgz ;;
  *"--volumes-from pgctr"*"ls -A"*) [ -z "${FAKE_PGDATA:-}" ] || echo PG_VERSION ;;
  *"--volumes-from vaultctr"*"ls -A"*) [ -z "${FAKE_VAULTDATA:-}" ] || echo seal.key ;;
  *"--volumes-from cactr"*"ls -A"*) ;;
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
    scratch = tmp_path / "tmp"
    scratch.mkdir(exist_ok=True)
    result = subprocess.run(
        ["bash", str(script), "-f", str(compose), *args],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        cwd=tmp_path,
        env={
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "FAKE_LOG": str(log),
            "TMPDIR": str(scratch),
            **env,
        },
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


@pytest.mark.parametrize("thin", ["", "1"])
def test_a_backup_leaves_nothing_in_the_temp_directory(tmp_path: Path, thin: str) -> None:
    _run(_BACKUP, tmp_path, "-d", str(tmp_path / "b"), FAKE_THIN_ARCHIVE=thin)

    built = [Path(d) for d in (tmp_path / "docker.log.dirs").read_text().split()]
    assert len(built) == 2, "both archives built"
    # Under the test's TMPDIR, not the system one: macOS `mktemp -d` ignores TMPDIR without
    # a template, so only the path proves the leak would land where this test looks.
    assert all(d.parent == tmp_path / "tmp" and not d.exists() for d in built), built
    assert list((tmp_path / "tmp").iterdir()) == []


def test_a_compose_failure_is_not_reported_as_a_stopped_stack(tmp_path: Path) -> None:
    """Under cron without the stack's variables, compose fails on `ps`; say that, not 'down'."""
    result, _ = _run(_BACKUP, tmp_path, "-d", str(tmp_path / "b"), FAKE_COMPOSE_FAIL="1")
    assert result.returncode == 1
    assert "OPENBAO_TOKEN is missing" in result.stderr
    assert "docker compose failed" in result.stderr
    assert "not running" not in result.stderr


def test_an_archive_missing_what_a_restore_needs_fails_the_set(tmp_path: Path) -> None:
    dest = tmp_path / "b"
    result, _ = _run(_BACKUP, tmp_path, "-d", str(dest), FAKE_THIN_ARCHIVE="1")
    assert result.returncode == 1
    assert "openbao.tgz has no file/seal.key" in result.stderr
    assert _sets(dest) == []


def test_verify_runs_before_rotation_and_an_empty_workspace_keeps_older_sets(
    tmp_path: Path,
) -> None:
    dest = tmp_path / "b"
    for old in ("20200101T000000Z", "20200102T000000Z"):
        (dest / old).mkdir(parents=True)

    result, calls = _run(_BACKUP, tmp_path, "-d", str(dest), "-k", "1", "--verify", FAKE_SUITES="0")

    assert result.returncode == 0, result.stderr
    assert "older sets are kept" in result.stderr
    assert len(_sets(dest)) == 3, "nothing rotated away on an empty workspace"
    restore = next(
        i for i, c in enumerate(calls) if "pg_restore -U dataq -d dataq_restore_check" in c
    )
    assert restore > 0


def test_verify_passes_then_rotates(tmp_path: Path) -> None:
    dest = tmp_path / "b"
    (dest / "20200101T000000Z").mkdir(parents=True)
    result, _ = _run(_BACKUP, tmp_path, "-d", str(dest), "-k", "1", "--verify")
    assert result.returncode == 0, result.stderr
    assert "PASS" in result.stdout and "3 suites, 5 checks, 7 runs" in result.stdout
    assert _sets(dest) != ["20200101T000000Z"] and len(_sets(dest)) == 1


def test_a_killed_run_s_partial_set_is_cleared_next_time(tmp_path: Path) -> None:
    dest = tmp_path / "b"
    (dest / "20200101T000000Z.partial").mkdir(parents=True)
    result, _ = _run(_BACKUP, tmp_path, "-d", str(dest))
    assert result.returncode == 0, result.stderr
    assert not (dest / "20200101T000000Z.partial").exists()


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


@pytest.mark.parametrize(
    ("env", "message"),
    [
        ({"FAKE_RUNNING": "1"}, "the stack is running"),
        ({"FAKE_PGDATA": "1"}, "database directory is not empty"),
        ({"FAKE_VAULTDATA": "1"}, "refusing to overwrite a vault"),
    ],
)
def test_restore_refuses_before_writing_anything(
    tmp_path: Path, env: dict[str, str], message: str
) -> None:
    """Checked inside the stack's own volumes: a host path misses DATAQ_DATA_DIR from .env."""
    s = _complete_set(tmp_path)
    result, calls = _run(_RESTORE, tmp_path, str(s), **env)
    assert result.returncode == 1
    assert message in result.stderr
    assert not any("tar -xzpf" in c for c in calls), "nothing restored"
    assert not any(c.startswith("compose") and " up " in f" {c} " for c in calls)


def test_restore_writes_ca_vault_then_database(tmp_path: Path) -> None:
    s = _complete_set(tmp_path)
    result, calls = _run(_RESTORE, tmp_path, str(s))
    assert result.returncode == 0, result.stderr
    order = [
        next(i for i, c in enumerate(calls) if "tar -xzpf /in/ca.tgz" in c),
        next(i for i, c in enumerate(calls) if "tar -xzpf /in/openbao.tgz" in c),
        next(i for i, c in enumerate(calls) if "pg_restore -U dataq -d dataq" in c),
    ]
    assert order == sorted(order)
