#!/usr/bin/env bash
# Back up the prebuilt-image stack (docker-compose.ghcr.yml): an example to schedule, not a
# managed feature. Each run writes one set, <dest>/<UTC timestamp>/, holding
#   dataq.dump    pg_dump --format=custom of the database, read through to the end
#   openbao.tgz   the vault directory: raft data and seal key together, copied with OpenBao
#                 stopped so the two are consistent
#   ca.tgz        the generated CA and its key (both volumes)
# then keeps the newest --keep sets. --verify restores the new dump into a scratch database,
# reads its schema revision and row counts, and drops it; a set that fails it removes nothing.
#
# Every file holds secrets or personal data: the set is 0600 and must be encrypted before it
# leaves the host. A backup on the same disk as the stack is not a backup.
#
# Usage: scripts/backup-local.sh [-f COMPOSE_FILE] [-d DEST] [-k KEEP] [--verify | --verify-only]
#                                [--scratch-db NAME]
set -euo pipefail

compose_file="docker-compose.ghcr.yml"
dest="${DATAQ_BACKUP_DIR:-./dataq-backups}"
keep="${DATAQ_BACKUP_KEEP:-7}"
backup=1
verify=0
live_db="dataq"
scratch_db="dataq_restore_check"

die() {
  echo "backup-local: $*" >&2
  exit 1
}

usage_error() {
  echo "backup-local: $*" >&2
  echo "usage: $0 [-f COMPOSE_FILE] [-d DEST] [-k KEEP] [--verify | --verify-only] [--scratch-db NAME]" >&2
  exit 2
}

need() { [ $# -ge 2 ] && [ -n "$2" ] || usage_error "$1 needs a value"; }

while [ $# -gt 0 ]; do
  case "$1" in
    -f | --file) need "$@"; compose_file="$2"; shift 2 ;;
    -d | --dest) need "$@"; dest="$2"; shift 2 ;;
    -k | --keep) need "$@"; keep="$2"; shift 2 ;;
    --verify) verify=1; shift ;;
    --verify-only) verify=1; backup=0; shift ;;
    --scratch-db) need "$@"; scratch_db="$2"; shift 2 ;;
    -h | --help) sed -n '2,15p' "$0"; exit 0 ;;
    *) usage_error "unknown argument: $1" ;;
  esac
done

case "${keep}" in
  '' | *[!0-9]* | 0) usage_error "--keep must be a whole number of at least 1, got '${keep}'" ;;
esac
case "${scratch_db}" in
  "${live_db}" | postgres | template0 | template1)
    usage_error "refusing scratch database '${scratch_db}': it must not be the live or a system database" ;;
esac
[[ "${scratch_db}" =~ ^[a-z_][a-z0-9_]{0,62}$ ]] ||
  usage_error "scratch database name must be lower-case letters, digits and underscores"
[ -f "${compose_file}" ] || die "compose file not found: ${compose_file}"

dc() { docker compose -f "${compose_file}" "$@"; }

# Compose reads every variable the file requires on every command, `ps` included: under cron,
# without the stack's environment, it fails here rather than looking like a stopped stack.
pg_ctr="$(dc ps -q --status running postgres)" ||
  die "docker compose failed (above). Run with the environment the stack starts with: put OPENBAO_TOKEN and DATAQ_SIGNIN_EMAIL in the .env beside ${compose_file}, or export them first"
[ -n "${pg_ctr}" ] || die "the stack is not running (no postgres container); start it with: docker compose -f ${compose_file} up -d"
pg_image="$(docker inspect -f '{{.Config.Image}}' "${pg_ctr}")"

psql_in() {
  dc exec -T -e PGOPTIONS='-c client_min_messages=warning' postgres \
    psql -U dataq -v ON_ERROR_STOP=1 -X -q "$@"
}

# `bao status` exits 0 only when the vault answers and is unsealed.
wait_unsealed() {
  local _
  for _ in $(seq 1 60); do
    if docker exec "$1" bao status -address=https://openbao:8200 -ca-cert=/certs/ca.pem \
      >/dev/null 2>&1; then
      return 0
    fi
    sleep 1
  done
  die "OpenBao is not unsealed 60 s after the copy: check 'docker logs $1'"
}

# The archives must hold what a restore needs, not merely open.
check_archives() {
  local set="$1" listing member
  listing="$(tar -tzf "${set}/openbao.tgz")" || die "FAIL: ${set}/openbao.tgz does not read"
  for member in file/seal.key file/root.json file/raft/; do
    grep -qxF -e "${member}" -e "./${member}" <<<"${listing}" ||
      die "FAIL: ${set}/openbao.tgz has no ${member}"
  done
  listing="$(tar -tzf "${set}/ca.tgz")" || die "FAIL: ${set}/ca.tgz does not read"
  for member in certs/ca.pem ca-key/ca.key; do
    grep -qxF -e "${member}" -e "./${member}" <<<"${listing}" ||
      die "FAIL: ${set}/ca.tgz has no ${member}"
  done
}

new_set=""

take_backup() {
  local ts part vault_ctr ca_ctr base
  ts="$(date -u +%Y%m%dT%H%M%SZ)"
  umask 077
  mkdir -p "${dest}"
  base="$(cd "${dest}" && pwd)"
  # A run killed mid-copy leaves its partial set; it never counts, so clear it.
  find "${base}" -mindepth 1 -maxdepth 1 -type d -name '20*Z.partial' -exec rm -rf {} +
  new_set="${base}/${ts}"
  part="${new_set}.partial"
  [ ! -e "${new_set}" ] || die "a set named ${ts} already exists"
  mkdir "${part}"
  # A failed run leaves no set behind that rotation could count as good.
  trap 'rm -rf "${part}"' EXIT

  dc exec -T postgres pg_dump -U dataq --format=custom --no-owner --no-privileges "${live_db}" \
    >"${part}/dataq.dump" || die "pg_dump failed"
  [ -s "${part}/dataq.dump" ] || die "pg_dump wrote nothing"
  # Reads every entry, data included: --list would stop at the table of contents.
  dc exec -T postgres pg_restore -f /dev/null <"${part}/dataq.dump" ||
    die "the dump does not read through to the end"

  vault_ctr="$(dc ps -a -q openbao)" || die "docker compose failed (above)"
  [ -n "${vault_ctr}" ] || die "no openbao container: the vault cannot be backed up"
  # Stopped, so the raft data is not copied mid-write; the static seal unseals it on start.
  # docker, not compose: compose would also re-run the one-shot services it depends on.
  docker stop "${vault_ctr}" >/dev/null
  trap 'docker start "${vault_ctr}" >/dev/null 2>&1 || true; rm -rf "${part}"' EXIT
  docker run --rm --user 0:0 --volumes-from "${vault_ctr}:ro" -v "${part}:/out" "${pg_image}" \
    sh -c "tar -czf /out/openbao.tgz -C /openbao file && chown $(id -u):$(id -g) /out/openbao.tgz" ||
    die "copying the vault directory failed"
  docker start "${vault_ctr}" >/dev/null || die "OpenBao did not start again after the copy"
  trap 'rm -rf "${part}"' EXIT
  wait_unsealed "${vault_ctr}"

  ca_ctr="$(dc ps -a -q local-ca)" || die "docker compose failed (above)"
  [ -n "${ca_ctr}" ] || die "no local-ca container: the CA volumes cannot be found"
  docker run --rm --user 0:0 --volumes-from "${ca_ctr}:ro" -v "${part}:/out" "${pg_image}" \
    sh -c "tar -czf /out/ca.tgz -C / certs ca-key && chown $(id -u):$(id -g) /out/ca.tgz" ||
    die "copying the CA volumes failed"

  check_archives "${part}"
  chmod 600 "${part}"/*
  mv "${part}" "${new_set}"
  trap - EXIT
  echo "backup-local: wrote ${new_set}"
}

rotate() {
  local sets n old
  sets="$(find "${dest}" -mindepth 1 -maxdepth 1 -type d -name '20*Z' | sort)"
  n="$(printf '%s\n' "${sets}" | grep -c . || true)"
  [ "${n}" -gt "${keep}" ] || return 0
  while IFS= read -r old; do
    rm -rf "${old}" || die "could not remove ${old}"
    echo "backup-local: removed ${old}"
  done < <(printf '%s\n' "${sets}" | head -n "$((n - keep))")
}

# Returns 1, after printing PASS, when the workspace is empty: see the caller.
verify_set() {
  local set="$1" dump rev live_rev counts n_suites n_checks n_runs
  dump="${set}/dataq.dump"
  [ -s "${dump}" ] || die "FAIL: ${dump} is missing or empty"
  check_archives "${set}"

  psql_in -d postgres -c "DROP DATABASE IF EXISTS ${scratch_db}" -c "CREATE DATABASE ${scratch_db}" ||
    die "could not create the scratch database ${scratch_db}"
  trap 'psql_in -d postgres -c "DROP DATABASE IF EXISTS ${scratch_db}" >/dev/null 2>&1 || true' EXIT
  dc exec -T postgres pg_restore -U dataq -d "${scratch_db}" --no-owner --exit-on-error <"${dump}" ||
    die "FAIL: ${dump} did not restore into ${scratch_db}"

  rev="$(psql_in -d "${scratch_db}" -tAc 'SELECT version_num FROM alembic_version')" ||
    die "FAIL: the restored database has no schema revision"
  [ -n "${rev}" ] || die "FAIL: the restored database has no schema revision"
  live_rev="$(psql_in -d "${live_db}" -tAc 'SELECT version_num FROM alembic_version')" ||
    die "could not read the live database's schema revision"
  counts="$(psql_in -d "${scratch_db}" -tAc \
    "SELECT (SELECT count(*) FROM suites) || ' ' || (SELECT count(*) FROM checks) || ' ' || (SELECT count(*) FROM runs)")" ||
    die "FAIL: the restored database cannot be counted"
  read -r n_suites n_checks n_runs <<<"${counts}"

  psql_in -d postgres -c "DROP DATABASE ${scratch_db}" >/dev/null ||
    die "could not drop the scratch database ${scratch_db}"
  trap - EXIT
  echo "backup-local: PASS ${dump} restores: schema ${rev} (live ${live_rev}), ${n_suites} suites, ${n_checks} checks, ${n_runs} runs"
  [ "${n_suites}" != "0" ]
}

if [ "${backup}" -eq 1 ]; then
  take_backup
  # An empty workspace restores fine, but rotating on it could replace every real backup with
  # empty ones (a stack started on a new data directory, say): keep the older sets.
  if [ "${verify}" -eq 1 ] && ! verify_set "${new_set}"; then
    echo "backup-local: WARNING the backed-up workspace has no suites; older sets are kept" >&2
    exit 0
  fi
  rotate
else
  newest="$(find "${dest}" -mindepth 1 -maxdepth 1 -type d -name '20*Z' | sort | tail -n 1)"
  [ -n "${newest}" ] || die "no backup set in ${dest} to verify"
  verify_set "${newest}" ||
    echo "backup-local: WARNING the backed-up workspace has no suites" >&2
fi
