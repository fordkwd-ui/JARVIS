#!/usr/bin/env bash
set -euo pipefail

JARVIS_PORT="${1:-8000}"
HTTPS_PORT="${2:-443}"

if ! command -v tailscale >/dev/null 2>&1; then
  echo "Error: Tailscale CLI not found. Install Tailscale for macOS/Linux first." >&2
  exit 1
fi

# Explicitly ensure Tailscale Funnel is disabled (public exposure prohibited)
tailscale funnel --https="${HTTPS_PORT}" off >/dev/null 2>&1 || true

# Configure private tailnet-only HTTPS reverse proxy to localhost JARVIS
tailscale serve --bg --https="${HTTPS_PORT}" "http://127.0.0.1:${JARVIS_PORT}"

echo ""
echo "Tailscale Serve status (private tailnet only):"
tailscale serve status
