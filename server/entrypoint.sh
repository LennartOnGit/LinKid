#!/usr/bin/env sh
# Serves plain HTTP on 8080; the reverse proxy (Caddy or Apache) terminates TLS.
# The bind is always 0.0.0.0 so the proxy can reach the app; exposure is set by
# the compose port mapping. BIND_HOST/BIND_PORT only override the bind — leave
# them unless you also change the compose port mapping.
set -eu

BIND_HOST="${BIND_HOST:-0.0.0.0}"
BIND_PORT="${BIND_PORT:-8080}"

# Upstreams uvicorn trusts for X-Forwarded-* headers. '*' is safe on the Caddy
# path (port only `expose`d, never published). If you PUBLISH the port (Apache
# path), pin this to your proxy's address or any client reaching the port can
# spoof X-Forwarded-For.
FORWARDED_ALLOW_IPS="${FORWARDED_ALLOW_IPS:-*}"

# If started as root (uid 0), fix data-volume ownership then re-exec this script
# as the non-root `linkid` user. Chown only the mount roots, non-recursive: a
# fresh named volume mounts its top dir as root, but blobs underneath are written
# by `linkid`. Both dirs always exist (the image does `mkdir -p /data/media`).
if [ "$(id -u)" = "0" ]; then
  chown linkid:linkid /data /data/media 2>/dev/null || true
  exec gosu linkid "$0" "$@"
fi

exec uvicorn app.main:app \
  --host "$BIND_HOST" \
  --port "$BIND_PORT" \
  --proxy-headers \
  --forwarded-allow-ips "$FORWARDED_ALLOW_IPS" \
  --ws-ping-interval 20 \
  --ws-ping-timeout 20
