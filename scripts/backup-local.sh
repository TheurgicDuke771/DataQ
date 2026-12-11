#!/usr/bin/env bash
# Back up the prebuilt-image stack (docker-compose.ghcr.yml): an example to schedule, not a
# managed feature. Each run writes one set, <dest>/<UTC timestamp>/, holding
#   dataq.dump    pg_dump --format=custom of the database, read back with pg_restore --list
#   openbao.tgz   the vault directory: raft data and seal key together, copied with OpenBao
#                 stopped for a few seconds so the two are consistent
#   ca.tgz        the generated CA and its key (both volumes)
# then keeps the newest --keep sets. --verify restores the newest dump into a scratch database,
# reads its schema revision and row counts, and drops it.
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
    -h | --help) sed -n '2,17p' "$0"; exit 0 ;;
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

pg_ctr="$(dc ps -q --status running postgres 2>/dev/null || true)"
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

take_backup() {
  local ts set_dir part vault_ctr ca_ctr
  ts="$(date -u +%Y%m%dT%H%M%SZ)"
  umask 077
  mkdir -p "${dest}"
  set_dir="$(cd "${dest}" && pwd)/${ts}"
  part="${set_dir}.partial"
  [ ! -e "${set_dir}" ] || die "a set named ${ts} already exists"
  mkdir "${part}"
  # A failed run leaves no set behind that rotation could count as good.
  trap 'rm -rf "${part}"' EXIT

  dc exec -T postgres pg_dump -U dataq --format=custom --no-owner --no-privileges "${live_db}" \
    >"${part}/dataq.dump" || die "pg_dump failed"
  [ -s "${part}/dataq.dump" ] || die "pg_dump wrote nothing"
  dc exec -T postgres pg_restore --list <"${part}/dataq.dump" >/dev/null ||
    die "the dump does not read back with pg_restore --list"

  vault_ctr="$(dc ps -a -q openbao 2>/dev/null || true)"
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

  ca_ctr="$(dc ps -a -q local-ca 2>/dev/null || true)"
  [ -n "${ca_ctr}" ] || die "no local-ca container: the CA volumes cannot be found"
  docker run --rm --user 0:0 --volumes-from "${ca_ctr}:ro" -v "${part}:/out" "${pg_image}" \
    sh -c "tar -czf /out/ca.tgz -C / certs ca-key && chown $(id -u):$(id -g) /out/ca.tgz" ||
    die "copying the CA volumes failed"

  chmod 600 "${part}"/*
  mv "${part}" "${set_dir}"
  trap - EXIT
  echo "backup-local: wrote ${set_dir}"

  local sets n
  sets="$(find "$(dirname "${set_dir}")" -mindepth 1 -maxdepth 1 -type d -name '20*Z' | sort)"
  n="$(printf '%s\n' "${sets}" | grep -c . || true)"
  if [ "${n}" -gt "${keep}" ]; then
    printf '%s\n' "${sets}" | head -n "$((n - keep))" | while read -r old; do
      rm -rf "${old}"
      echo "backup-local: removed ${old}"
    done
  fi
}

verify_newest() {
  local newest dump rev live_rev counts
  newest="$(find "${dest}" -mindepth 1 -maxdepth 1 -type d -name '20*Z' | sort | tail -n 1)"
  [ -n "${newest}" ] || die "no backup set in ${dest} to verify"
  dump="${newest}/dataq.dump"
  [ -s "${dump}" ] || die "${dump} is missing or empty"

  psql_in -d postgres -c "DROP DATABASE IF EXISTS ${scratch_db}" -c "CREATE DATABASE ${scratch_db}" ||
    die "could not create the scratch database ${scratch_db}"
  trap 'psql_in -d postgres -c "DROP DATABASE IF EXISTS ${scratch_db}" >/dev/null 2>&1 || true' EXIT
  dc exec -T postgres pg_restore -U dataq -d "${scratch_db}" --no-owner --exit-on-error <"${dump}" ||
    die "FAIL: ${dump} did not restore into ${scratch_db}"

  rev="$(psql_in -d "${scratch_db}" -tAc 'SELECT version_num FROM alembic_version')" ||
    die "FAIL: the restored database has no schema revision"
  [ -n "${rev}" ] || die "FAIL: the restored database has no schema revision"
  live_rev="$(psql_in -d "${live_db}" -tAc 'SELECT version_num FROM alembic_version' || echo '?')"
  counts="$(psql_in -d "${scratch_db}" -tAc \
    "SELECT (SELECT count(*) FROM suites) || ' suites, ' || (SELECT count(*) FROM checks) || ' checks, ' || (SELECT count(*) FROM runs) || ' runs'")"

  psql_in -d postgres -c "DROP DATABASE ${scratch_db}" >/dev/null
  trap - EXIT
  echo "backup-local: PASS ${dump} restores: schema ${rev} (live ${live_rev}), ${counts}"
}

if [ "${backup}" -eq 1 ]; then take_backup; fi
if [ "${verify}" -eq 1 ]; then verify_newest; fi
