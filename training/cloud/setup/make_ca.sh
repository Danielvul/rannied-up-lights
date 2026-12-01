#!/usr/bin/env bash
# The OpenCorn CA, and a server certificate for the VM signed by it.
#
#   cloud/setup/make_ca.sh [VM_IP]
#
# 1. If Keychain item `opencorn-ca` doesn't exist, make a new EC P-256 CA key and store it there
#    (the PEM, base64-encoded onto one line). The CA key never touches the disk.
# 2. Write the public CA cert to cloud/setup/opencorn-ca.pem (safe to commit; the camera trusts it).
#    An existing one is kept if it matches the key.
# 3. Issue a 2-year server cert for OPENCORN_HOSTNAME (plus VM_IP as an IP SAN if given) into
#    cloud/setup/out/opencorn-vm.crt and .key (gitignored). provision_vm.sh copies them to the VM.
#
# Rebuilding the VM only needs step 3 again; the camera keeps trusting the same CA.
set -euo pipefail
source "$(dirname "$0")/_common.sh"

VM_IP="${1:-${OPENCORN_VM_IP:-}}"
need_site OPENCORN_HOSTNAME
if [ -n "$VM_IP" ] && ! [[ "$VM_IP" =~ ^[0-9]{1,3}(\.[0-9]{1,3}){3}$ ]]; then
  die "VM_IP should look like 203.0.113.7"
fi

if kc_has opencorn-ca; then
  say "using the CA key in Keychain item opencorn-ca"
else
  say "no Keychain item opencorn-ca: making a new CA key"
  ca_b64=$(py "$SETUP_DIR/certs.py" new-key | base64 | tr -d '\n')
  kc_put opencorn-ca opencorn-ca "$ca_b64"
  unset ca_b64
  rm -f "$CA_PEM"  # a cert for an older key would be wrong now
fi

ca_key() { kc_get opencorn-ca | base64 -d; }

if [ -f "$CA_PEM" ] && ca_key | py "$SETUP_DIR/certs.py" check-ca --cert "$CA_PEM"; then
  say "kept $CA_PEM (matches the key)"
else
  ca_key | py "$SETUP_DIR/certs.py" ca-cert --out "$CA_PEM"
fi

mkdir -p "$OUT_DIR"
chmod 700 "$OUT_DIR"
ip_args=()
[ -n "$VM_IP" ] && ip_args=(--ip "$VM_IP")
ca_key | py "$SETUP_DIR/certs.py" server --ca-cert "$CA_PEM" --name "$VM_NAME" "${ip_args[@]+"${ip_args[@]}"}" \
  --cert-out "$OUT_DIR/opencorn-vm.crt" --key-out "$OUT_DIR/opencorn-vm.key"
say "done. Commit $CA_PEM; never commit $OUT_DIR"
