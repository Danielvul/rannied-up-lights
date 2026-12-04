#!/usr/bin/env bash
# Harden the OpenCorn VM. Run after provision_vm.sh, from the Mac. Safe to run again.
#
#   cloud/setup/harden_vm.sh [VM_IP]        VM_IP defaults to OPENCORN_VM_IP in site.env
#
# What it does on the VM:
#   - automatic security updates (unattended-upgrades), with a reboot at 15:00 UTC (04:00 NZDT) when one needs it,
#     and needrestart restarting services after library updates (never netbird or hippius-*: they carry the public IP)
#   - SSH: key only, user ubuntu only, no root, no passwords, few tries, only local port forwarding (the portal)
#   - fail2ban: bans an address for an hour (doubling, up to a week) after 5 failed SSH logins in 10 minutes
#   - ufw: deny in, allow out; 443 open; 22 open but rate-limited
#   - kernel network and info-leak settings (sysctl)
#   - logs: the journal kept on disk for 3 months (max 500 MB); auditd records changes to secrets, SSH config,
#     sudo, users, SSH keys and services
#   - extra systemd sandboxing for the opencorn-* services
# Then cloud/setup/vm_check.sh shows what it's seeing.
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

say "hardening (packages, SSH, fail2ban, firewall, kernel, logs, audit, services)"
remote "sudo -n env VM_USER=$VM_USER bash -s" <<'EOF'
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
note() { echo "  - $*"; }

apt-get update -q >/dev/null
apt-get install -y -q unattended-upgrades needrestart fail2ban auditd ufw >/dev/null
note "packages: unattended-upgrades needrestart fail2ban auditd ufw"

# 1. automatic security updates. The stock 50unattended-upgrades already limits them to the security pocket.
cat > /etc/apt/apt.conf.d/20auto-upgrades <<'X'
APT::Periodic::Update-Package-Lists "1";
APT::Periodic::Unattended-Upgrade "1";
APT::Periodic::AutocleanInterval "7";
X
cat > /etc/apt/apt.conf.d/52opencorn-unattended <<'X'
// OpenCorn: reboot when an update needs it, at a quiet time. All state is in S3, so training picks up again.
Unattended-Upgrade::Automatic-Reboot "true";
Unattended-Upgrade::Automatic-Reboot-WithUsers "true";
Unattended-Upgrade::Automatic-Reboot-Time "15:00";
Unattended-Upgrade::Remove-Unused-Dependencies "true";
Unattended-Upgrade::Remove-Unused-Kernel-Packages "true";
X
mkdir -p /etc/needrestart/conf.d
# Restart services after library updates, except the ones that carry the VM's network: on Hippius the public IP
# comes in through netbird's WireGuard tunnel (wt0) and hippius-* services, and restarting netbird on a running VM
# cut the public IP off until a reboot (seen 2026-12-04). Those pick up new libraries at the next reboot instead.
cat > /etc/needrestart/conf.d/opencorn.conf <<'NR'
$nrconf{restart} = 'a';
$nrconf{override_rc}{qr(^netbird)} = 0;
$nrconf{override_rc}{qr(^hippius-)} = 0;
$nrconf{override_rc}{qr(^systemd-networkd)} = 0;
NR
systemctl enable --now unattended-upgrades >/dev/null 2>&1 || true
note "automatic security updates on; reboots at 15:00 UTC if needed"

# 2. SSH. Files in sshd_config.d are read in order and the first value wins, so 10- beats cloud-init's 50-.
cat > /etc/ssh/sshd_config.d/10-opencorn.conf <<X
PubkeyAuthentication yes
AuthenticationMethods publickey
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitRootLogin no
PermitEmptyPasswords no
AllowUsers $VM_USER
MaxAuthTries 3
LoginGraceTime 20
MaxStartups 10:30:60
X11Forwarding no
AllowAgentForwarding no
AllowTcpForwarding local
PermitTunnel no
GatewayPorts no
ClientAliveInterval 120
ClientAliveCountMax 3
LogLevel VERBOSE
X
sshd -t || { rm -f /etc/ssh/sshd_config.d/10-opencorn.conf; echo "sshd config test failed; left SSH as it was"; exit 1; }
systemctl reload ssh 2>/dev/null || systemctl restart ssh
note "SSH: key only, $VM_USER only, no root, 3 tries, local forwarding only (portal tunnel)"

# 3. fail2ban
cat > /etc/fail2ban/jail.d/opencorn.local <<'X'
[DEFAULT]
backend = systemd
banaction = ufw
bantime = 1h
bantime.increment = true
bantime.maxtime = 1w
findtime = 10m
maxretry = 5

[sshd]
enabled = true
X
systemctl enable --quiet fail2ban
systemctl restart fail2ban
note "fail2ban: 5 failed SSH logins in 10 min -> banned 1 h, doubling up to a week"

# 4. firewall
ufw default deny incoming >/dev/null
ufw default allow outgoing >/dev/null
ufw limit OpenSSH >/dev/null
ufw allow 443/tcp >/dev/null
ufw logging low >/dev/null
ufw --force enable >/dev/null
note "ufw: in = 22 (rate-limited) and 443 only"

# 5. kernel settings
cat > /etc/sysctl.d/90-opencorn.conf <<'X'
net.ipv4.tcp_syncookies = 1
net.ipv4.conf.all.rp_filter = 1
net.ipv4.conf.default.rp_filter = 1
net.ipv4.conf.all.accept_redirects = 0
net.ipv4.conf.default.accept_redirects = 0
net.ipv6.conf.all.accept_redirects = 0
net.ipv6.conf.default.accept_redirects = 0
net.ipv4.conf.all.send_redirects = 0
net.ipv4.conf.default.send_redirects = 0
net.ipv4.conf.all.accept_source_route = 0
net.ipv6.conf.all.accept_source_route = 0
net.ipv4.conf.all.log_martians = 1
net.ipv4.icmp_echo_ignore_broadcasts = 1
kernel.kptr_restrict = 2
kernel.dmesg_restrict = 1
kernel.unprivileged_bpf_disabled = 1
fs.protected_hardlinks = 1
fs.protected_symlinks = 1
fs.suid_dumpable = 0
X
if sysctl -q -p /etc/sysctl.d/90-opencorn.conf 2>/tmp/sysctl.err; then note "kernel settings applied"
else note "kernel settings: some not allowed here ($(wc -l < /tmp/sysctl.err) lines), the rest applied"; fi

# 6. logs: keep the journal on disk, 3 months, at most 500 MB
mkdir -p /etc/systemd/journald.conf.d /var/log/journal
cat > /etc/systemd/journald.conf.d/opencorn.conf <<'X'
[Journal]
Storage=persistent
SystemMaxUse=500M
MaxRetentionSec=3month
X
systemctl restart systemd-journald
note "journal: on disk, 3 months, max 500 MB"

# 7. audit: who changed secrets, SSH, sudo, users, keys or services
cat > /etc/audit/rules.d/opencorn.rules <<X
-w /etc/opencorn/ -p wa -k opencorn-secrets
-w /etc/ssh/sshd_config -p wa -k sshd-config
-w /etc/ssh/sshd_config.d/ -p wa -k sshd-config
-w /etc/sudoers -p wa -k sudoers
-w /etc/sudoers.d/ -p wa -k sudoers
-w /etc/passwd -p wa -k identity
-w /etc/shadow -p wa -k identity
-w /etc/group -p wa -k identity
-w /home/$VM_USER/.ssh/authorized_keys -p wa -k ssh-keys
-w /etc/systemd/system/ -p wa -k services
X
systemctl enable --quiet auditd 2>/dev/null || true
if augenrules --load >/dev/null 2>&1 && systemctl restart auditd 2>/dev/null; then note "auditd: watching secrets, SSH, sudo, users, keys, services"
else note "auditd: couldn't start here (the platform may not allow it); the journal still logs logins and sudo"; fi

# 8. extra sandboxing for our services (on top of what their unit files already set)
for unit in /etc/systemd/system/opencorn-*.service; do
  [ -f "$unit" ] || continue
  d="$unit.d"; mkdir -p "$d"
  cat > "$d/hardening.conf" <<'X'
[Service]
ProtectKernelTunables=true
ProtectKernelModules=true
ProtectKernelLogs=true
ProtectControlGroups=true
ProtectClock=true
ProtectHostname=true
RestrictSUIDSGID=true
RestrictRealtime=true
RestrictNamespaces=true
LockPersonality=true
SystemCallArchitectures=native
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX
UMask=0077
X
done
systemctl daemon-reload
for unit in /etc/systemd/system/opencorn-*.service; do
  n=$(basename "$unit"); systemctl restart "$n"
done
sleep 3
for unit in /etc/systemd/system/opencorn-*.service; do
  n=$(basename "$unit"); echo "  - $n: $(systemctl is-active "$n")"
done
EOF

say "done. Check it any time: cloud/setup/vm_check.sh $VM_IP"
