#!/usr/bin/env bash
# Run the `mssql` live lane against a throwaway local Babelfish. See README.md.
#
#   backend/tests/integration/babelfish/run.sh [pytest args]   # build, start, seed, test, remove
#   KEEP=1 …/run.sh                                            # leave the server running
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$HERE/../../../.." && pwd)"
IMAGE=dataq-babelfish:5.6.0
NAME=dataq-babelfish
PORT="${BABELFISH_PORT:-11433}"
WORK="$(mktemp -d)"

cleanup() {
  if [ "${KEEP:-}" = 1 ]; then
    echo "left running: $NAME on localhost:$PORT; CA and passwords in $WORK"
  else
    docker rm -f "$NAME" >/dev/null 2>&1 || true
    rm -rf "$WORK"
  fi
}
trap cleanup EXIT

# The first build compiles PostgreSQL and the extensions: ten minutes or more, once.
docker image inspect "$IMAGE" >/dev/null 2>&1 || docker build -t "$IMAGE" "$HERE"

# A private CA and a certificate that names only the DNS host, so the hostname check is real:
# the same server by IP must be refused.
mkdir "$WORK/tls"
openssl req -x509 -newkey rsa:2048 -nodes -days 2 -subj "/CN=dataq babelfish test CA" \
  -addext "basicConstraints=critical,CA:TRUE" -addext "keyUsage=critical,keyCertSign" \
  -keyout "$WORK/ca.key" -out "$WORK/ca.crt" 2>/dev/null
openssl req -newkey rsa:2048 -nodes -subj "/CN=localhost" \
  -keyout "$WORK/tls/server.key" -out "$WORK/server.csr" 2>/dev/null
printf 'subjectAltName=DNS:localhost\nbasicConstraints=CA:FALSE\n' >"$WORK/ext"
openssl x509 -req -days 2 -in "$WORK/server.csr" -CA "$WORK/ca.crt" -CAkey "$WORK/ca.key" \
  -CAcreateserial -extfile "$WORK/ext" -out "$WORK/tls/server.crt" 2>/dev/null
chmod 644 "$WORK/tls/server.key" # read by the container's own user; the key lives two days

(umask 077 && printf 'BABELFISH_PASSWORD=%s\nREADER_PASSWORD=%s\n' \
  "$(openssl rand -hex 16)" "$(openssl rand -hex 16)" >"$WORK/env")
set -a
# shellcheck disable=SC1091
. "$WORK/env"
set +a

docker rm -f "$NAME" >/dev/null 2>&1 || true
docker run -d --name "$NAME" -p "127.0.0.1:$PORT:1433" -e BABELFISH_PASSWORD \
  -v "$WORK/tls:/tls:ro" "$IMAGE" >/dev/null

cd "$ROOT"
export DATAQ_MSSQL_LIVE_HOST=localhost DATAQ_MSSQL_LIVE_PORT="$PORT" \
  DATAQ_MSSQL_LIVE_DATABASE=dataq_live DATAQ_MSSQL_LIVE_USER=dq_reader \
  DATAQ_MSSQL_LIVE_PASSWORD="$READER_PASSWORD" DATAQ_MSSQL_LIVE_CA_FILE="$WORK/ca.crt" \
  DATAQ_MSSQL_LIVE_SERVER=babelfish
uv run --locked python -m backend.tests.integration.babelfish.seed ||
  { docker logs --tail 40 "$NAME"; exit 1; }
uv run --locked pytest backend/tests/integration/test_mssql_live.py --no-cov "$@"
