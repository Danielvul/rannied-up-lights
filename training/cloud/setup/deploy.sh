#!/usr/bin/env bash
# Update the code on the VM, nothing else: copy training/, install Python packages, reinstall the service files and
# restart the services. Secrets, certificates, DNS and hardening stay as provision_vm.sh / harden_vm.sh left them.
#
#   cloud/setup/deploy.sh [VM_IP]        VM_IP defaults to OPENCORN_VM_IP in site.env
#   ONLY="api portal" cloud/setup/deploy.sh    restart just those services: a model training on the VM keeps going
#                                               (restarting opencorn-trainer stops it; the round then starts over)
#
# Run the tests first (cloud/api and cloud/pipeline: .venv/bin/python -m pytest -q).
set -euo pipefail
source "$(dirname "$0")/_common.sh"

VM_IP="${1:-${OPENCORN_VM_IP:-}}"
[[ "$VM_IP" =~ ^[0-9]{1,3}(\.[0-9]{1,3}){3}$ ]] || die "usage: $0 VM_IP (or set OPENCORN_VM_IP in site.env)"
[ -f "$SSH_KEY" ] || die "no SSH key at $SSH_KEY"

ctl_dir=$(mktemp -d)
trap 'ssh -o ControlPath="$ctl_dir/c" -O exit x 2>/dev/null || true; rm -rf "$ctl_dir"' EXIT
SSH_OPTS=(-i "$SSH_KEY" -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new -o ConnectTimeout=15
          -o ControlMaster=auto -o ControlPath="$ctl_dir/c" -o ControlPersist=300)
remote() { ssh "${SSH_OPTS[@]}" "$VM_USER@$VM_IP" "$@"; }

say "connecting to $VM_USER@$VM_IP"
remote true || die "can't SSH to $VM_IP"
say "copying training/ code"
sync_code
say "installing Python packages"
install_packages

ONLY="${ONLY:-}"
[[ "$ONLY" =~ ^[a-z\ ]*$ ]] || die "ONLY is service names like \"api portal labeller trainer\""
say "restarting ${ONLY:-all} services"
remote "sudo -n env ONLY='$ONLY' bash -s" <<'REMOTE'
set -euo pipefail
units=()
for f in /opt/opencorn/training/cloud/setup/systemd/*.service \
         /opt/opencorn/training/cloud/pipeline/systemd/*.service \
         /opt/opencorn/training/cloud/pipeline/systemd/*.timer; do
  [ -f "$f" ] || continue
  n=$(basename "$f"); short=${n#opencorn-}; short=${short%.*}
  if [ -n "$ONLY" ] && [[ " $ONLY " != *" $short "* ]]; then continue; fi
  install -m 644 "$f" /etc/systemd/system/
  units+=("$n")
done
[ ${#units[@]} -gt 0 ] || { echo "no services match ONLY=$ONLY"; exit 1; }
systemctl daemon-reload
systemctl restart "${units[@]}"
sleep 3
for u in "${units[@]}"; do echo "  - $u: $(systemctl is-active "$u")"; done
REMOTE

say "checking the API answers"
ok=0
for i in 1 2 3 4 5; do
  code=$(remote "curl -sk -o /dev/null -w '%{http_code}' https://127.0.0.1/api/v1/mode" || true)
  [ "$code" = 401 ] && { ok=1; break; }  # 401 without a device key = up and checking keys
  sleep 2
done
[ "$ok" = 1 ] || die "the API isn't answering on the VM (last HTTP $code): sudo journalctl -u opencorn-api"
say "done"
