#!/usr/bin/env bash
# A new device key for one camera.
#
#   cloud/setup/new_device_key.sh DEVICE [--force]
#
# Writes training/xiao_bridge/device_secrets.h (gitignored, mode 600) with DEVICE_NAME and DEVICE_KEY, and
# prints only the SHA-256 to register on the VM. The key itself is never printed. Then build and flash the
# ESP as usual. --force replaces an existing device_secrets.h (the old key stops being useful).
set -euo pipefail
source "$(dirname "$0")/_common.sh"

DEVICE="${1:-}"
FORCE="${2:-}"
OUT="${OPENCORN_DEVICE_SECRETS:-$TRAINING_DIR/xiao_bridge/device_secrets.h}"
GITIGNORE="$TRAINING_DIR/.gitignore"

need_site OPENCORN_HOSTNAME
[[ "$DEVICE" =~ ^[a-z0-9][a-z0-9-]{0,30}$ ]] || die "usage: $0 DEVICE [--force]  (lower case, digits and -, e.g. boardcam)"
if [ -e "$OUT" ] && [ "$FORCE" != "--force" ]; then
  die "$OUT already exists. Use --force to replace it, then revoke the old key in the portal"
fi
if [ -z "${OPENCORN_DEVICE_SECRETS:-}" ] && ! grep -qx 'xiao_bridge/device_secrets.h' "$GITIGNORE" 2>/dev/null; then
  echo 'xiao_bridge/device_secrets.h' >> "$GITIGNORE"
  say "added xiao_bridge/device_secrets.h to training/.gitignore"
fi

key=$(openssl rand -hex 32)
[[ "$key" =~ ^[0-9a-f]{64}$ ]] || die "openssl rand failed"
sha=$(printf '%s' "$key" | shasum -a 256 | cut -d' ' -f1)

umask 077
tmp="$OUT.tmp.$$"
{
  printf '// Made by cloud/setup/new_device_key.sh. Gitignored: never commit it.\n'
  printf '// The VM knows only the SHA-256 of DEVICE_KEY.\n'
  printf '#pragma once\n'
  printf '#define DEVICE_NAME "%s"\n' "$DEVICE"
  printf '#define DEVICE_KEY "%s"\n' "$key"
  printf '#define VM_HOST "%s"  // from site.env\n' "$OPENCORN_HOSTNAME"
} > "$tmp"
chmod 600 "$tmp"
mv "$tmp" "$OUT"
unset key

echo "Wrote $OUT"
echo "Register it on the VM: portal > Devices > Add a camera, name $DEVICE, with this hash"
echo "(or on the VM: python -m opencorn_api.cli add-device $DEVICE <hash>):"
echo
echo "$DEVICE $sha"
