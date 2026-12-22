#!/bin/sh
# Inside the container: forward the app's port to the host (unless SR_FORWARD=0), so the browser loads it as
# localhost (Vite's host check), then give Orca an X server and a session bus before Playwright
# launches the browser.
set -e
port="${SR_PORT:-3001}"
[ "${SR_FORWARD:-1}" = 0 ] || socat "TCP-LISTEN:${port},bind=127.0.0.1,fork,reuseaddr" "TCP:host.docker.internal:${port}" &
Xvfb :99 -screen 0 1280x1024x24 -nolisten tcp >/tmp/xvfb.log 2>&1 &
export DISPLAY=:99
eval "$(dbus-launch --sh-syntax)"
sleep 1
exec npx playwright test -c e2e-sr/playwright.config.ts "$@"
