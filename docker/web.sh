#!/bin/sh
# The web process: nginx on 8080, serving what the updater rendered into /data/www/current. Until
# the first build is there it serves a page that says what the updater is waiting for.
#
# With CESSPOOL_SETTINGS_PAGE=1 (Umbrel, which has no settings form of its own) it also runs the small
# server behind the form on /about/, on loopback, and tells nginx to pass it POST /settings. That
# needs /data writable here; it writes /data/settings.json and nothing else.
set -e
rm -f /tmp/cesspool-nginx-settings.conf
case "${CESSPOOL_SETTINGS_PAGE:-}" in
  1|true|yes|on)
    cat > /tmp/cesspool-nginx-settings.conf <<'NGX'
location = /settings {
    limit_except POST { deny all; }
    client_max_body_size 1k;
    proxy_pass http://127.0.0.1:8081;
    add_header Cache-Control "no-store" always;
    add_header X-Content-Type-Options nosniff always;
    add_header Content-Security-Policy "default-src 'none'" always;
}
NGX
    # Restarted if it ever exits, so a crash costs a failed save, not the form for good.
    ( while :; do python3 /app/tools/settings_server.py --port 8081 || true; sleep 2; done ) &
    ;;
esac
# Two things the updater serves and nginx passes on, from the address CESSPOOL_UPDATER_HOST names:
# loopback where both processes share one network (StartOS), the updater's own address elsewhere (Umbrel).
#   /tx/preview/check  Check a transaction's checker (tools/preview_server.py, port 8082)
#   /d/m/              the mempool, from the watcher's memory (tools/mempool.py, port 8083); its block
#                      audits, /d/m/audit/, are files and nginx serves them itself (nginx.conf)
# A host only, so that nothing else can end up in nginx's configuration.
# 0.3.0's first builds read CESSPOOL_PREVIEW_UPSTREAM (host:port): its host still serves.
UPDATER="${CESSPOOL_UPDATER_HOST:-${CESSPOOL_PREVIEW_UPSTREAM%:*}}"
UPDATER="${UPDATER:-127.0.0.1}"
case "$UPDATER" in
  *[!A-Za-z0-9.-]*|"") echo "the updater's address (CESSPOOL_UPDATER_HOST) is a host name or IPv4 address, with no port: \"$UPDATER\" is not; using 127.0.0.1" >&2; UPDATER=127.0.0.1 ;;
esac
if [ -n "${CESSPOOL_PREVIEW_UPSTREAM:-}" ] && [ -z "${CESSPOOL_UPDATER_HOST:-}" ]; then
  echo "CESSPOOL_PREVIEW_UPSTREAM is read for its host only; set CESSPOOL_UPDATER_HOST instead" >&2
fi
cat > /tmp/cesspool-nginx-preview.conf <<NGX
location = /tx/preview/check {
    limit_except POST { deny all; }
    client_max_body_size 1m;
    proxy_pass http://${UPDATER}:8082;
    proxy_read_timeout 300s;
    add_header Cache-Control "no-store" always;
    add_header X-Content-Type-Options nosniff always;
    add_header Content-Security-Policy "default-src 'none'" always;
}
# The watcher answers from memory. While it is off or starting nothing listens there: the pages get a
# 404 and say so, and the error log is spared a line for every poll. A watcher that is there but slow
# gets a 503, which the pages take for "try again" and ride out.
location /d/m/ {
    limit_except GET { deny all; }
    proxy_pass http://${UPDATER}:8083;
    proxy_connect_timeout 3s;
    proxy_read_timeout 15s;
    gunzip on;
    error_log stderr crit;
    error_page 502 =404 @mempool_off;
    error_page 504 =503 @mempool_busy;
    proxy_hide_header Cache-Control;
    add_header Cache-Control "no-cache" always;
    add_header Vary Accept-Encoding always;
    add_header X-Content-Type-Options nosniff always;
    add_header Content-Security-Policy "default-src 'none'" always;
}
location @mempool_off {
    default_type application/json;
    add_header Cache-Control "no-store" always;
    add_header X-Content-Type-Options nosniff always;
    add_header Content-Security-Policy "default-src 'none'" always;
    return 404 '{"error":"the mempool view is off or starting"}\n';
}
location @mempool_busy {
    default_type application/json;
    add_header Cache-Control "no-store" always;
    add_header X-Content-Type-Options nosniff always;
    add_header Content-Security-Policy "default-src 'none'" always;
    return 503 '{"error":"busy"}\n';
}
NGX
# CESSPOOL_WEB_CHECK=1: check the configuration, with what this script adds to it, and stop (the image build).
if [ "${CESSPOOL_WEB_CHECK:-}" = 1 ]; then
  exec nginx -t -c /app/docker/nginx.conf -e stderr
fi
exec nginx -c /app/docker/nginx.conf -e stderr -g 'daemon off;'
