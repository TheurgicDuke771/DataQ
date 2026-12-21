#!/usr/bin/env bash
# Run the real-screen-reader specs with Orca in a Linux container against a local full stack,
# changing nothing on the host: `scripts/docs/capture-stack.sh start`, then
# `frontend/e2e-sr/orca/run.sh`. Transcripts land in frontend/test-results/screen-readers/.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
frontend="$(cd "$here/../.." && pwd)"
port="${SR_PORT:-3001}"
version() { node -p "require('$frontend/package.json').devDependencies['$1'].replace(/^[^0-9]*/, '')"; }
docker build -q -t dataq-sr-orca \
  --build-arg PLAYWRIGHT="$(node -p "require('$frontend/node_modules/@playwright/test/package.json').version")" \
  --build-arg GUIDEPUP="$(version @guidepup/guidepup)" \
  --build-arg GUIDEPUP_PLAYWRIGHT="$(version @guidepup/playwright)" \
  --build-arg GUIDEPUP_SETUP="${GUIDEPUP_SETUP:-0.30.0}" \
  "$here" >/dev/null
mkdir -p "$frontend/test-results"
# Docker Desktop reaches the host's loopback as host.docker.internal, so the container forwards
# to it; on Linux the host's loopback is shared directly.
network=()
if [ "$(uname -s)" = Linux ]; then network=(--network host -e SR_FORWARD=0); fi
# The image has Chromium and Firefox; Orca has no WebKit browser to read.
docker run --rm "${network[@]}" \
  -e SR_PORT="$port" -e SR_BASE_URL="http://127.0.0.1:${port}/" -e SR_FULL_STACK=1 \
  -v "$frontend/e2e-sr:/sr/e2e-sr:ro" \
  -v "$frontend/test-results:/sr/test-results" \
  dataq-sr-orca --project=chromium --project=firefox "$@"
