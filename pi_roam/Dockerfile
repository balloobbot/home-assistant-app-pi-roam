FROM docker.io/library/node:26.15.1-trixie-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates curl git jq openssh-client python3 ripgrep tini \
    && rm -rf /var/lib/apt/lists/*

# What npm installs: a registry version, or the URLs of tarballs. List every changed package.
# npm takes the listed ones instead of the registry's, if their versions match.
# This build is 1.12.0 with path prefix support, from the base-path branch of balloobbot/pi. Ingress needs it.
ARG PI_ROAM_PACKAGES="https://github.com/balloobbot/home-assistant-app-pi-roam/releases/download/roam-1.12.0-base-path-2b966aaa5/pi-roam-1.12.0-base-path-2b966aaa5.tgz"
RUN mkdir /opt/pi-roam \
    && cd /opt/pi-roam \
    && npm init --yes > /dev/null \
    && npm install --ignore-scripts --no-audit --no-fund ${PI_ROAM_PACKAGES} \
    && npm cache clean --force \
    && ln -s /opt/pi-roam/node_modules/.bin/pi-roam /usr/local/bin/pi-roam

# A branch, a tag or a commit. ADD downloads it at each build, so a branch is never a stale cached layer.
ARG PLUGIN_REF="initial"
ADD https://github.com/balloobbot/pi-roam-home-assistant/archive/${PLUGIN_REF}.tar.gz /tmp/plugin.tar.gz
RUN mkdir -p /opt/pi-roam-home-assistant \
    && tar -xzf /tmp/plugin.tar.gz -C /opt/pi-roam-home-assistant --strip-components=1 --no-same-owner \
    && rm /tmp/plugin.tar.gz \
    && cd /opt/pi-roam-home-assistant \
    && npm install --omit=dev --omit=peer --ignore-scripts --no-audit --no-fund \
    && npm cache clean --force

COPY policy.json /etc/pi/pi.json
COPY start.mjs /usr/local/lib/pi-roam-app/start.mjs

ENV HOME=/data/home
ENTRYPOINT ["tini", "--"]
CMD ["node", "/usr/local/lib/pi-roam-app/start.mjs"]
