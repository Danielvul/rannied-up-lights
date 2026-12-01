#!/usr/bin/env bash
# Open the portal: an SSH tunnel to the VM's 127.0.0.1:8080, then the browser at http://localhost:8080.
#
#   cloud/setup/portal.sh [VM]        VM defaults to OPENCORN_HOSTNAME from site.env. Ctrl+C closes the tunnel.
set -euo pipefail
source "$(dirname "$0")/_common.sh"

HOST="${1:-${VM_NAME:-${OPENCORN_VM_IP:-}}}"
[ -n "$HOST" ] || need_site OPENCORN_HOSTNAME
PORT="${OPENCORN_PORTAL_LOCAL_PORT:-8080}"
[ -f "$SSH_KEY" ] || die "no SSH key at $SSH_KEY"
if lsof -nP -iTCP:"$PORT" -sTCP:LISTEN >/dev/null 2>&1; then
  die "something already listens on localhost:$PORT (another tunnel?). Close it, or set OPENCORN_PORTAL_LOCAL_PORT"
fi

ssh -i "$SSH_KEY" -o IdentitiesOnly=yes -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 \
  -N -L "$PORT:localhost:8080" "$VM_USER@$HOST" &
tunnel=$!
trap 'kill $tunnel 2>/dev/null || true' EXIT INT TERM

for _ in $(seq 1 40); do
  if curl -s -o /dev/null "http://localhost:$PORT/"; then break; fi
  kill -0 $tunnel 2>/dev/null || die "the SSH tunnel closed: check the VM is up and the key is right"
  sleep 0.25
done
say "portal at http://localhost:$PORT (Ctrl+C to close the tunnel)"
open "http://localhost:$PORT"
wait $tunnel
