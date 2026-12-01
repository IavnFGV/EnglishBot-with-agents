# Heroine artist: Codex CLI that draws word pictures for EnglishBot.
# It gets no bot secrets and no database; see worker.py for the shared-folder protocol.
FROM node:22-slim

# SECURITY_REFRESH (a timestamp, set by the deploy workflow) re-runs this layer
# on every deploy, so the build cache never hides a Debian security fix.
ARG SECURITY_REFRESH=0
RUN apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && apt-get install -y --no-install-recommends python3 ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Codex version: package.json + package-lock.json (Dependabot bumps it there).
# npm and corepack are needed only to install it; the worker never calls them.
# Removing them drops npm's own dependencies (pacote, sigstore, ...) and their
# security findings, which a rebuild cannot fix while npm comes from the base image.
WORKDIR /opt/heroine-artist
COPY package.json package-lock.json ./
RUN npm ci --omit=dev --no-audit --no-fund \
    && npm cache clean --force \
    && rm -rf /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/corepack \
              /usr/local/bin/npm /usr/local/bin/npx /usr/local/bin/corepack /root/.npm
ENV PATH=/opt/heroine-artist/node_modules/.bin:$PATH

COPY worker.py /opt/heroine-artist/worker.py

USER node
ENV HOME=/home/node \
    HEROINE_DIR=/work

CMD ["python3", "-u", "/opt/heroine-artist/worker.py"]
