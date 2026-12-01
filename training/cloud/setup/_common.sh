# Shared bits for the setup scripts. Sourced, not run.
# Secrets are kept in shell variables and only ever passed through pipes, never as command arguments
# (arguments show up in `ps`). printf is a shell builtin, so `printf ... "$secret" | cmd` is safe.

SETUP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TRAINING_DIR="$(cd "$SETUP_DIR/../.." && pwd)"
API_DIR="$TRAINING_DIR/cloud/api"
OUT_DIR="${OPENCORN_OUT_DIR:-$SETUP_DIR/out}"  # VM server cert and key (gitignored)
CA_PEM="${OPENCORN_CA_PEM:-$SETUP_DIR/opencorn-ca.pem}"  # public, safe to commit
# This deployment's own values (hostname, VM address, zone, bucket) live in site.env, which is gitignored so they
# never reach the public repo. Environment variables already set win over it.
SITE_ENV="${OPENCORN_SITE_ENV:-$SETUP_DIR/site.env}"
if [ -f "$SITE_ENV" ]; then
  while IFS='=' read -r k v; do
    case "$k" in OPENCORN_*) v="${v%%#*}"; v="${v%"${v##*[![:space:]]}"}"; [ -z "${!k:-}" ] && export "$k=$v";; esac
  done < <(grep -E '^OPENCORN_[A-Z_]+=' "$SITE_ENV")
fi
VM_NAME="${OPENCORN_HOSTNAME:-}"
need_site() {  # need_site VAR...: stop with a pointer to site.env if a setting is missing
  local k
  for k in "$@"; do
    [ -n "${!k:-}" ] || die "$k isn't set. Copy cloud/setup/site.env.example to cloud/setup/site.env and fill it in"
  done
}
VM_USER="${OPENCORN_VM_USER:-ubuntu}"         # Ubuntu 24.04 cloud images log in as ubuntu
# The private key file, or, when the key lives in an SSH agent such as Bitwarden's, just its public half
# (~/.ssh/opencorn_vm.pub): ssh then asks the agent (SSH_AUTH_SOCK) to sign, and Bitwarden asks you to approve.
if [ -n "${OPENCORN_SSH_KEY:-}" ]; then
  SSH_KEY="$OPENCORN_SSH_KEY"
elif [ -f "$HOME/.ssh/opencorn_vm" ]; then
  SSH_KEY="$HOME/.ssh/opencorn_vm"
else
  SSH_KEY="$HOME/.ssh/opencorn_vm.pub"
fi
KEYCHAIN="${OPENCORN_KEYCHAIN:-}"             # empty = the login keychain; tests point it at a scratch one

die() { echo "error: $*" >&2; exit 1; }
say() { echo "==> $*"; }

# A Python with `cryptography`: the API's dev venv, made on first use.
py() {
  if [ ! -x "$API_DIR/.venv/bin/python" ]; then
    say "making $API_DIR/.venv (first run only)"
    python3 -m venv "$API_DIR/.venv" >/dev/null || die "python3 -m venv failed"
    "$API_DIR/.venv/bin/pip" install -q -r "$API_DIR/requirements-dev.txt" || die "pip install failed"
  fi
  "$API_DIR/.venv/bin/python" "$@"
}

# kc_get NAME: the secret of Keychain item NAME on stdout (by service name, then by label). Never echo it.
kc_get() {
  local v
  v=$(security find-generic-password -s "$1" -w ${KEYCHAIN:+"$KEYCHAIN"} 2>/dev/null) ||
    v=$(security find-generic-password -l "$1" -w ${KEYCHAIN:+"$KEYCHAIN"} 2>/dev/null) || return 1
  printf '%s' "$v"
}

# kc_account NAME: the account field of item NAME (not secret: the S3 access key id lives there).
kc_account() {
  { security find-generic-password -s "$1" ${KEYCHAIN:+"$KEYCHAIN"} 2>/dev/null ||
    security find-generic-password -l "$1" ${KEYCHAIN:+"$KEYCHAIN"} 2>/dev/null; } |
    sed -n 's/^ *"acct"<blob>="\(.*\)"$/\1/p' | head -1
}

kc_has() { security find-generic-password -s "$1" ${KEYCHAIN:+"$KEYCHAIN"} >/dev/null 2>&1; }

# kc_put NAME ACCOUNT VALUE: store a one-line value. The command goes to `security -i` on stdin, so the value
# never appears in a process list.
kc_put() {
  case "$3" in *[[:space:]\"\\]*) die "kc_put: value must be one line with no spaces or quotes";; esac
  local where=""
  [ -n "$KEYCHAIN" ] && where="\"$KEYCHAIN\""
  printf 'add-generic-password -U -s %s -a %s -w %s %s\n' "$1" "$2" "$3" "$where" | security -i >/dev/null 2>&1
  kc_has "$1" || die "couldn't save Keychain item $1"
}

# sync_code / install_packages: copy training/ (no data, venvs, firmware builds or secrets) to the VM, then install
# the API's and the pipeline's Python packages. Need VM_IP, SSH_OPTS and remote() from the calling script.
sync_code() {
  rsync -rlptz --delete \
    --exclude '.git' --exclude '.venv*' --exclude '__pycache__' --exclude '.pytest_cache' \
    --exclude 'dataset/' --exclude 'snapshots/' --exclude 'runs/' \
    --exclude 'train/work/' --exclude 'train/models/' --exclude '*.pt' \
    --exclude 'v2_firmware/work/' --exclude 'v2_firmware/images/' \
    --exclude 'xiao_bridge/secrets.h' --exclude 'xiao_bridge/device_secrets.h' --exclude 'test_secrets.h' \
    --exclude 'cloud/setup/out/' --exclude 'cloud/setup/site.env' --exclude '*.gif' --exclude 'ribbon-*.jpg' \
    --exclude 'saygm-blog-draft.md' \
    -e "ssh ${SSH_OPTS[*]}" --rsync-path="sudo -n rsync" \
    "$TRAINING_DIR/" "$VM_USER@$VM_IP:/opt/opencorn/training/"
}

install_packages() {
  remote 'sudo -n bash -s' <<'REMOTE'
set -euo pipefail
[ -x /opt/opencorn/venv/bin/python ] || python3 -m venv /opt/opencorn/venv
/opt/opencorn/venv/bin/pip install -q --upgrade pip
/opt/opencorn/venv/bin/pip install -q -r /opt/opencorn/training/cloud/api/requirements.txt
if [ -f /opt/opencorn/training/cloud/pipeline/requirements.txt ]; then
  /opt/opencorn/venv/bin/pip install -q -r /opt/opencorn/training/cloud/pipeline/requirements.txt
fi
REMOTE
}
