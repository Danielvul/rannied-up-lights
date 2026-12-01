#!/usr/bin/env bash
# A quick security and health look at the OpenCorn VM, from the Mac. Changes nothing.
#
#   cloud/setup/vm_check.sh [VM]        VM defaults to OPENCORN_HOSTNAME from site.env
set -euo pipefail
source "$(dirname "$0")/_common.sh"

HOST="${1:-${VM_NAME:-${OPENCORN_VM_IP:-}}}"
[ -n "$HOST" ] || need_site OPENCORN_HOSTNAME
[ -f "$SSH_KEY" ] || die "no SSH key at $SSH_KEY"
ssh -i "$SSH_KEY" -o IdentitiesOnly=yes -o ConnectTimeout=15 "$VM_USER@$HOST" 'sudo -n bash -s' <<'EOF'
h() { printf '\n== %s\n' "$*"; }
h "Services"
for u in /etc/systemd/system/opencorn-*.service; do n=$(basename "$u"); echo "$n: $(systemctl is-active "$n")"; done
h "SSH logins in the last 7 days (newest last)"
journalctl -u ssh --since -7days --no-pager -o short-iso 2>/dev/null | grep 'Accepted publickey' | \
  sed -E 's/^([^ ]+) .*Accepted publickey for ([^ ]+) from ([^ ]+).*/\1  \2  from \3/' | tail -10
h "Failed SSH attempts, last 24 h"
journalctl -u ssh --since -24h --no-pager 2>/dev/null | grep -cE 'Invalid user|Failed|Connection closed by authenticating' || true
h "Banned by fail2ban"
fail2ban-client status sshd 2>/dev/null | grep -E 'Currently banned|Total banned|Banned IP' || echo "fail2ban not running"
h "Security updates"
grep -h -E 'Packages that will be upgraded|No packages found' /var/log/unattended-upgrades/unattended-upgrades.log 2>/dev/null | tail -3
echo "waiting: $(apt list --upgradable 2>/dev/null | grep -c security) security updates"
[ -f /var/run/reboot-required ] && echo "reboot needed (it happens by itself at 15:00 UTC)" || echo "no reboot needed"
h "Changes to secrets, SSH, sudo, users, keys or services (audit, last 7 days)"
echo "auditd: $(systemctl is-active auditd 2>/dev/null)"
if command -v ausearch >/dev/null; then
  for k in opencorn-secrets sshd-config sudoers identity ssh-keys services; do
    echo "$k: $(ausearch -k "$k" -ts week-ago 2>/dev/null | grep -c '^type=SYSCALL')"
  done
else echo "auditd not installed"; fi
h "Firewall"
ufw status | sed -n '1,12p'
h "Disk and memory"
df -h / | tail -1; free -h | sed -n 2p
EOF
