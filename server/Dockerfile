# Floating slim tags: a rebuild pulls the latest patched base image. Pin each
# FROM by digest (`@sha256:<digest>`) if you need byte-reproducible builds.

# --- web build stage: bundle static/*.jsx -> static/app.bundle.js (esbuild) ---
FROM node:20-slim AS web
WORKDIR /web
# npm ci installs exactly the committed lockfile and never mutates it.
COPY package.json package-lock.json ./
RUN npm ci --no-fund
COPY static ./static
RUN npm run build

# --- runtime ---
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /srv

# gosu lets the entrypoint start as root to fix /data ownership, then drop to
# the non-root `linkid` user before exec'ing uvicorn.
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates gosu \
 && rm -rf /var/lib/apt/lists/* \
 && useradd --system --uid 10001 --no-create-home --shell /usr/sbin/nologin linkid

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
# static comes from the web stage so it carries the built app.bundle.js
COPY --from=web /web/static ./static
COPY templates ./templates
COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

# Data dir owned by the non-root runtime user; the entrypoint re-chowns the
# mounted volume at startup so it stays writable after dropping privileges.
RUN mkdir -p /data/media && chown -R linkid:linkid /data

# Build stamp for cache-busting + PWA auto-reload. Pass at build time:
#   docker build --build-arg LINKID_BUILD_VERSION="$(git rev-parse --short HEAD)"
# If unset, the app falls back to a process-start timestamp (see app/version.py).
ARG LINKID_BUILD_VERSION=""
ENV LINKID_BUILD_VERSION=${LINKID_BUILD_VERSION}

EXPOSE 8080

# USER stays root so entrypoint.sh can fix the data-volume ownership; it then
# drops to `linkid` via gosu before exec'ing uvicorn.
ENTRYPOINT ["/entrypoint.sh"]
