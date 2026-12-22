# Orca, the Linux screen reader, with Playwright and Guidepup, for `run.sh`. Ubuntu 26.04 is the
# oldest release Guidepup drives Orca on. Orca is a tool here, never a DataQ dependency.
FROM ubuntu:26.04
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
      dbus-x11 dconf-cli libglib2.0-bin orca pulseaudio python3-dasbus x11-utils xauth xdotool xvfb \
      speech-dispatcher at-spi2-core nodejs npm socat ca-certificates \
    && rm -rf /var/lib/apt/lists/*
ARG PLAYWRIGHT GUIDEPUP GUIDEPUP_PLAYWRIGHT GUIDEPUP_SETUP
WORKDIR /sr
RUN npm init -y >/dev/null \
    && npm install --save-exact "@playwright/test@${PLAYWRIGHT}" "@guidepup/guidepup@${GUIDEPUP}" \
         "@guidepup/playwright@${GUIDEPUP_PLAYWRIGHT}" \
    && npx playwright install --with-deps chromium firefox \
    && npx --yes "@guidepup/setup@${GUIDEPUP_SETUP}" install
COPY entrypoint.sh /usr/local/bin/entrypoint.sh
ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
