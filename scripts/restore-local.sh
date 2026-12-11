#!/usr/bin/env bash
# Restore a set written by backup-local.sh into a prebuilt-image stack (docker-compose.ghcr.yml)
# that has no data: a new machine, or the same one after its data directory was lost. It never
# overwrites data: before writing anything it refuses a running stack, a database directory,
# vault directory or CA that is not empty.
#
#   1. creates the stack's containers and volumes without starting them;
#   2. puts back the CA (both volumes) and the vault directory (raft data and seal key);
#   3. starts Postgres alone and restores the dump into the empty `dataq` database;
#   4. starts the rest: migrate brings the schema up to the images' release, vault-init re-issues
#      the app's vault token (set OPENBAO_TOKEN as for any start).
#
# Run it from the directory holding the compose file, with the same .env, DATAQ_DATA_DIR,
# image tags and environment the stack starts with.
#
# Usage: scripts/restore-local.sh [-f COMPOSE_FILE] SET_DIR
set -euo pipefail

compose_file="docker-compose.ghcr.yml"
set_dir=""

die() {
  echo "restore-local: $*" >&2
  exit 1
}

usage_error() {
  echo "restore-local: $*" >&2
  echo "usage: $0 [-f COMPOSE_FILE] SET_DIR" >&2
  exit 2
}

need() { [ $# -ge 2 ] && [ -n "$2" ] || usage_error "$1 needs a value"; }

while [ $# -gt 0 ]; do
  case "$1" in
    -f | --file) need "$@"; compose_file="$2"; shift 2 ;;
    -h | --help) sed -n '2,17p' "$0"; exit 0 ;;
    -*) usage_error "unknown argument: $1" ;;
    *) [ -z "${set_dir}" ] || usage_error "one set at a time"; set_dir="$1"; shift ;;
  esac
done
[ -n "${set_dir}" ] || usage_error "name the set to restore (a directory written by backup-local.sh)"
[ -f "${compose_file}" ] || die "compose file not found: ${compose_file}"
for f in dataq.dump openbao.tgz ca.tgz; do
  [ -s "${set_dir}/${f}" ] || die "${set_dir}/${f} is missing or empty: not a complete set"
done
set_dir="$(cd "${set_dir}" && pwd)"

dc() { docker compose -f "${compose_file}" "$@"; }

running="$(dc ps -q --status running)" || die "docker compose failed (above)"
[ -z "${running}" ] ||
  die "the stack is running: restore only into a stack with no data (docker compose -f ${compose_file} down)"

dc create >/dev/null || die "docker compose could not create the stack's containers (above)"
ca_ctr="$(dc ps -a -q local-ca)"
vault_ctr="$(dc ps -a -q openbao)"
pg_ctr="$(dc ps -a -q postgres)"
[ -n "${ca_ctr}" ] && [ -n "${vault_ctr}" ] && [ -n "${pg_ctr}" ] ||
  die "the compose file has no local-ca, openbao or postgres service"
image="$(docker inspect -f '{{.Config.Image}}' "${pg_ctr}")"

# What a container sees, not a host path: compose resolves DATAQ_DATA_DIR from .env and
# relative to the compose file, which this script cannot reproduce.
holds() {
  local ctr="$1" path="$2" out
  out="$(docker run --rm --user 0:0 --volumes-from "${ctr}" "${image}" ls -A "${path}")" ||
    die "could not read ${path} in the stack's volumes (above)"
  [ -n "${out}" ]
}
if holds "${pg_ctr}" /var/lib/postgresql/data; then
  die "the database directory is not empty: refusing to restore over it"
fi
if holds "${vault_ctr}" /openbao/file; then
  die "the vault directory is not empty: refusing to overwrite a vault"
fi
if holds "${ca_ctr}" /certs || holds "${ca_ctr}" /ca-key; then
  die "a CA already exists in this stack's volumes: refusing to replace it"
fi

restored=0
trap '[ "${restored}" = 1 ] || echo "restore-local: the stack is partly restored. To retry, run: docker compose -f ${compose_file} down -v, then empty the postgres/ and openbao/ directories under the data directory (sudo on Linux)" >&2' EXIT

docker run --rm --user 0:0 --volumes-from "${ca_ctr}" -v "${set_dir}:/in:ro" "${image}" \
  tar -xzpf /in/ca.tgz -C / || die "restoring the CA volumes failed"
docker run --rm --user 0:0 --volumes-from "${vault_ctr}" -v "${set_dir}:/in:ro" "${image}" \
  tar -xzpf /in/openbao.tgz -C /openbao || die "restoring the vault directory failed"
echo "restore-local: CA and vault directory restored"

dc up -d --wait postgres || die "Postgres did not start (above)"
dc exec -T postgres pg_restore -U dataq -d dataq --no-owner --exit-on-error <"${set_dir}/dataq.dump" ||
  die "pg_restore failed"
echo "restore-local: database restored"

dc up -d --wait || die "the stack did not come up healthy: check docker compose -f ${compose_file} ps"
restored=1
echo "restore-local: done; the stack is up on the restored data"
