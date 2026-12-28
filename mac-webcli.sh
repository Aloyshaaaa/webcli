#!/usr/bin/env bash
# Open webcli running on a remote dev box from macOS/Linux:
# establishes an SSH local port forward, starts webcli remotely if needed, and opens the browser.
#
# Configure via environment variables (or edit the defaults below):
#   WEBCLI_SSH_HOST="user@your-dev-box" ./mac-webcli.sh
#   WEBCLI_SSH_HOST="user@your-dev-box" WEBCLI_SSH_PORT=2222 WEBCLI_REMOTE_DIR="~/webcli" ./mac-webcli.sh
set -euo pipefail

SSH_HOST="${WEBCLI_SSH_HOST:-}"
SSH_PORT="${WEBCLI_SSH_PORT:-22}"
LOCAL_PORT="${WEBCLI_LOCAL_PORT:-7788}"
REMOTE_PORT="${WEBCLI_PORT:-7788}"
REMOTE_DIR="${WEBCLI_REMOTE_DIR:-~/webcli}"
URL="http://localhost:${LOCAL_PORT}/"

if [[ -z "$SSH_HOST" ]]; then
  echo "Usage: WEBCLI_SSH_HOST=user@host [WEBCLI_SSH_PORT=22] [WEBCLI_REMOTE_DIR=~/webcli] $0" >&2
  exit 1
fi

open_browser() {
  if command -v open >/dev/null 2>&1; then
    open "$1"
  elif command -v xdg-open >/dev/null 2>&1; then
    xdg-open "$1" >/dev/null 2>&1 &
  else
    echo "Open in browser: $1"
  fi
}

# If a tunnel is already up, just open the browser.
if curl -sf -m 2 -o /dev/null "${URL}api/meta"; then
  open_browser "$URL"
  exit 0
fi

# Open the browser once the service answers through the tunnel.
(
  for _ in $(seq 60); do
    if curl -sf -m 2 -o /dev/null "${URL}api/meta"; then
      open_browser "$URL"
      exit 0
    fi
    sleep 0.5
  done
  echo "webcli did not respond; check ${REMOTE_DIR}/logs/webcli.log on ${SSH_HOST}" >&2
) &

ssh -t -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 \
  -L "${LOCAL_PORT}:127.0.0.1:${REMOTE_PORT}" -p "$SSH_PORT" "$SSH_HOST" \
  "bash ${REMOTE_DIR}/webcli.sh start; echo \"Connected: ${URL} (Ctrl+C to disconnect)\"; exec sleep infinity"
