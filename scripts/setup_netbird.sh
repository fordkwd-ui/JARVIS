#!/usr/bin/env bash
set -euo pipefail

# Configure NetBird and render local Caddy HTTPS/WSS reverse-proxy config on macOS / Linux.
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROXY_PORT="${NETBIRD_REVERSE_PROXY_PORT:-443}"
APP_PORT="${JARVIS_PORT:-8000}"

if ! command -v netbird >/dev/null 2>&1; then
  echo "ERROR: 'netbird' CLI not found. Install via: brew install netbirdio/tap/netbird" >&2
  exit 1
fi

echo "NetBird version: $(netbird version 2>/dev/null || true)"

if [ "${1:-}" = "--up" ]; then
  shift
  netbird up "$@"
fi

STATUS_JSON="$(netbird status --json 2>/dev/null || true)"
NB_HOST="$(python3 -c '
import json, sys
raw = sys.stdin.read().strip()
if not raw:
    print("127.0.0.1")
    sys.exit(0)
data = json.loads(raw)
fqdn = (data.get("fqdn") or "").rstrip(".")
ip = (data.get("netbirdIp") or "").split("/")[0]
print(fqdn or ip or "127.0.0.1")
' <<< "$STATUS_JSON")"

TEMPLATE="$SCRIPT_DIR/Caddyfile.netbird.template"
RENDERED="$SCRIPT_DIR/Caddyfile.netbird"
sed \
  -e "s/__NETBIRD_HOST__/${NB_HOST}/g" \
  -e "s/__PROXY_PORT__/${PROXY_PORT}/g" \
  -e "s/__APP_PORT__/${APP_PORT}/g" \
  "$TEMPLATE" > "$RENDERED"

echo "Rendered Caddyfile: $RENDERED"
echo "NetBird private target: https://${NB_HOST}:${PROXY_PORT}/dashboard -> 127.0.0.1:${APP_PORT}"
echo "Make sure JARVIS_HOST=127.0.0.1 and NETBIRD_ENABLED=true are set in .env."
echo "Run reverse proxy: caddy run --config \"$RENDERED\""
