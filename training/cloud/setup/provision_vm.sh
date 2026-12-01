#!/usr/bin/env bash
# Set up a fresh Hippius VM (Ubuntu 24.04) as the OpenCorn server, from the Mac.
#
#   cloud/setup/provision_vm.sh [VM_IP]        VM_IP defaults to OPENCORN_VM_IP in site.env
#
# Safe to run again on the same VM (it updates code, secrets, cert and services) or on a new one.
# Needs: SSH key ~/.ssh/opencorn_vm (or its .pub with the key in an SSH agent such as Bitwarden's), Keychain
# items saygm-api-key, opencorn-s3 (account = access key id, password = secret), opencorn-hub (account = the Hub
# key's robot login, password = its secret: a per-project key, never the console token), opencorn-cloudflare,
# opencorn-ca (made by make_ca.sh).
#
# Settings (environment):
#   OPENCORN_VM_USER   login user, default ubuntu
#   OPENCORN_SSH_KEY   default ~/.ssh/opencorn_vm
#   OPENCORN_HOSTNAME, OPENCORN_VM_IP, OPENCORN_ZONE, OPENCORN_BUCKET: from site.env (see site.env.example)
#   OPENCORN_SKIP_DNS=1  leave DNS alone (automatic when there's no opencorn-cloudflare Keychain item:
#                        then point the A record at VM_IP by hand, DNS only)
#   OPENCORN_SKIP_HARDEN=1  don't run harden_vm.sh at the end
#   OPENCORN_UFW=0       don't turn on the ufw firewall (22 and 443 open)
#   OPENCORN_SKIP_TRAIN_VENV=1  don't make the pipeline's training venv on a first run
#
# Secrets never go on a command line (visible in `ps`) or into a log: they're read from the Keychain into
# variables and piped over SSH stdin, or to curl's config on stdin.
set -euo pipefail
source "$(dirname "$0")/_common.sh"

VM_IP="${1:-${OPENCORN_VM_IP:-}}"
need_site OPENCORN_HOSTNAME
[[ "$VM_IP" =~ ^[0-9]{1,3}(\.[0-9]{1,3}){3}$ ]] || die "usage: $0 VM_IP (or set OPENCORN_VM_IP in site.env)"
ZONE="${OPENCORN_ZONE:-}"
BUCKET="${OPENCORN_BUCKET:-opencorn}"
[ -f "$SSH_KEY" ] || die "no SSH key at $SSH_KEY"

# 1. secrets from the Keychain (fail early, print nothing)
need() { kc_get "$1" || die "Keychain item $1 is missing"; }
SAYGM_API_KEY=$(need saygm-api-key)
S3_SECRET_KEY=$(need opencorn-s3)
S3_ACCESS_KEY=$(kc_account opencorn-s3)
[ -n "$S3_ACCESS_KEY" ] || die "Keychain item opencorn-s3 has no account (the access key id goes there)"
HUB_SECRET=$(need opencorn-hub)
HUB_LOGIN=$(kc_account opencorn-hub)
[ -n "$HUB_LOGIN" ] || die "Keychain item opencorn-hub has no account (the Hub key's robot login goes there)"
HUB_TOKEN=$(printf '%s:%s' "$HUB_LOGIN" "$HUB_SECRET" | base64 | tr -d '\n')  # HTTP Basic, see pipeline hub.py
unset HUB_SECRET
if [ "${OPENCORN_SKIP_DNS:-0}" != 1 ] && ! kc_has opencorn-cloudflare; then
  say "no Keychain item opencorn-cloudflare: leaving DNS alone (set the A record by hand)"
  OPENCORN_SKIP_DNS=1
fi
if [ "${OPENCORN_SKIP_DNS:-0}" != 1 ]; then need_site OPENCORN_ZONE; CF_TOKEN=$(need opencorn-cloudflare); fi
for v in "$SAYGM_API_KEY" "$S3_ACCESS_KEY" "$S3_SECRET_KEY" "$HUB_TOKEN"; do
  case "$v" in *[\"\\\$\`[:space:]]*) die "a Keychain secret has quotes, \\, \$, \` or spaces: systemd can't read it";; esac
done
say "read the secrets from the Keychain"

# 2. a fresh server cert with this IP in it (the CA stays the same)
"$SETUP_DIR/make_ca.sh" "$VM_IP"

# SSH: one shared connection for all the steps
ctl_dir=$(mktemp -d)
trap 'ssh -o ControlPath="$ctl_dir/c" -O exit x 2>/dev/null || true; rm -rf "$ctl_dir"' EXIT
SSH_OPTS=(-i "$SSH_KEY" -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new -o ConnectTimeout=15
          -o ControlMaster=auto -o ControlPath="$ctl_dir/c" -o ControlPersist=300)
TARGET="$VM_USER@$VM_IP"
remote() { ssh "${SSH_OPTS[@]}" "$TARGET" "$@"; }
# put FILE MODE OWNER: stdin -> FILE on the VM, written via a temp file so a half copy never lands
put() { remote "sudo -n sh -c 'umask 077; cat > $1.new && chown $3 $1.new && chmod $2 $1.new && mv $1.new $1'"; }

say "connecting to $TARGET"
remote true || die "can't SSH to $TARGET with $SSH_KEY"

# 3. packages, user, folders
say "installing packages"
remote 'sudo -n bash -s' <<'EOF'
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
apt-get update -q >/dev/null
apt-get install -y -q python3-venv python3-pip rsync curl ufw >/dev/null
id opencorn >/dev/null 2>&1 || useradd --system --home-dir /var/lib/opencorn --create-home --shell /usr/sbin/nologin opencorn
install -d -m 755 /opt/opencorn /opt/opencorn/training
install -d -m 750 -o root -g opencorn /etc/opencorn /etc/opencorn/tls
install -d -m 750 -o opencorn -g opencorn /var/lib/opencorn
EOF

# 4-5. the code and its Python packages (shared with deploy.sh)
say "copying training/ code"
sync_code
say "installing Python packages"
install_packages

# 5b. the pipeline's training venv (TensorFlow + Vela, about 1.5 GB): first time only
if [ "${OPENCORN_SKIP_TRAIN_VENV:-0}" != 1 ] && \
   remote 'test -f /opt/opencorn/training/cloud/pipeline/setup_train_venv.sh && ! test -x /opt/opencorn/training/.venv-train/bin/python'; then
  say "making the training venv (slow, first time only)"
  remote 'sudo -n bash /opt/opencorn/training/cloud/pipeline/setup_train_venv.sh'
fi

# 6. settings and secrets
say "writing /etc/opencorn/opencorn.env and secrets.env (600)"
printf '%s\n' "S3_ENDPOINT=https://s3.hippius.com" "S3_REGION=decentralized" "S3_BUCKET=$BUCKET" \
  "OPENCORN_HOSTNAME=$VM_NAME" "HUB_BACKEND=oci" "OPENCORN_TLS_CERT=/etc/opencorn/tls/server.crt" \
  "OPENCORN_TLS_KEY=/etc/opencorn/tls/server.key" "OPENCORN_STATE_DIR=/var/lib/opencorn" |
  put /etc/opencorn/opencorn.env 644 root:root
printf 'SAYGM_API_KEY="%s"\nS3_ACCESS_KEY="%s"\nS3_SECRET_KEY="%s"\nHUB_TOKEN="%s"\n' \
  "$SAYGM_API_KEY" "$S3_ACCESS_KEY" "$S3_SECRET_KEY" "$HUB_TOKEN" | put /etc/opencorn/secrets.env 600 root:root
unset SAYGM_API_KEY S3_SECRET_KEY HUB_TOKEN

# 7. TLS: the API runs as opencorn, so it may read the key; nobody else can
say "installing the server certificate"
put /etc/opencorn/tls/server.crt 644 root:root < "$OUT_DIR/opencorn-vm.crt"
put /etc/opencorn/tls/server.key 640 root:opencorn < "$OUT_DIR/opencorn-vm.key"
put /etc/opencorn/tls/opencorn-ca.pem 644 root:root < "$CA_PEM"

# 8. services: ours, plus any units the pipeline ships in cloud/pipeline/systemd/
say "starting services"
UFW="${OPENCORN_UFW:-1}"
remote "sudo -n env UFW=$UFW bash -s" <<'EOF'
set -euo pipefail
units=()
for f in /opt/opencorn/training/cloud/setup/systemd/*.service \
         /opt/opencorn/training/cloud/pipeline/systemd/*.service \
         /opt/opencorn/training/cloud/pipeline/systemd/*.timer; do
  [ -f "$f" ] || continue
  install -m 644 "$f" /etc/systemd/system/
  units+=("$(basename "$f")")
done
systemctl daemon-reload
systemctl enable --quiet "${units[@]}"
systemctl restart "${units[@]}"
if [ "$UFW" = 1 ]; then
  ufw allow OpenSSH >/dev/null
  ufw allow 443/tcp >/dev/null
  ufw --force enable >/dev/null
fi
sleep 2
systemctl --no-pager --lines=0 status "${units[@]}" | grep -E '^(●|  *Active:)' || true
EOF

# 9. DNS: A OPENCORN_HOSTNAME -> VM_IP, DNS only (the camera needs our own cert, not Cloudflare's), TTL 60
if [ "${OPENCORN_SKIP_DNS:-0}" != 1 ]; then
  say "pointing $VM_NAME at $VM_IP in Cloudflare"
  cf() {  # METHOD PATH [JSON]: the token goes to curl as config on stdin
    local args=(-sS --fail-with-body -X "$1" -K - "https://api.cloudflare.com/client/v4$2")
    [ -n "${3:-}" ] && args+=(--data "$3")
    printf 'header = "Authorization: Bearer %s"\nheader = "Content-Type: application/json"\n' "$CF_TOKEN" | curl "${args[@]}"
  }
  pick() {  # read a Cloudflare answer on stdin, print result[0].id (or nothing)
    py -c 'import json,sys
r = json.load(sys.stdin)
if not r.get("success"): sys.exit("Cloudflare said: %s" % r.get("errors"))
res = r.get("result")
res = res if isinstance(res, list) else [res]
print(res[0]["id"] if res and res[0] else "")'
  }
  zone_id=$(cf GET "/zones?name=$ZONE" | pick)
  [ -n "$zone_id" ] || die "no Cloudflare zone $ZONE for this token"
  rec_id=$(cf GET "/zones/$zone_id/dns_records?type=A&name=$VM_NAME" | pick)
  body=$(printf '{"type":"A","name":"%s","content":"%s","ttl":60,"proxied":false}' "$VM_NAME" "$VM_IP")
  if [ -n "$rec_id" ]; then
    cf PUT "/zones/$zone_id/dns_records/$rec_id" "$body" | pick >/dev/null
  else
    cf POST "/zones/$zone_id/dns_records" "$body" | pick >/dev/null
  fi
  unset CF_TOKEN
  say "DNS set (TTL 60, not proxied)"
fi

# 10. check the API answers over TLS with our CA (401 = up, no key sent)
say "checking https://$VM_NAME/api/v1/mode"
code=000
for _ in $(seq 1 15); do
  code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 --cacert "$CA_PEM" --resolve "$VM_NAME:443:$VM_IP" \
    "https://$VM_NAME/api/v1/mode" || true)
  [ "$code" = 401 ] && break
  sleep 2
done
[ "$code" = 401 ] || die "the API didn't answer as expected (got $code). On the VM: journalctl -u opencorn-api -n 50"
say "API is up"

# 11. lock it down (updates, SSH, fail2ban, firewall, kernel, logs, audit, service sandboxing)
if [ "${OPENCORN_SKIP_HARDEN:-0}" != 1 ]; then
  "$SETUP_DIR/harden_vm.sh" "$VM_IP"
fi
if [ "${OPENCORN_SKIP_DNS:-0}" = 1 ]; then
  say "DNS: make sure $VM_NAME is an A record to $VM_IP, grey cloud (DNS only)"
fi
say "Portal: cloud/setup/portal.sh $VM_IP    Check: cloud/setup/vm_check.sh $VM_IP"
