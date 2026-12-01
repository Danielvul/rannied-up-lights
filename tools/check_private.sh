#!/usr/bin/env bash
# Stops a commit or push that contains this deployment's private values: the hostname, its domain and the VM's
# IP, read from training/cloud/setup/site.env (gitignored). The repo is public; those stay on this Mac.
#
#   tools/check_private.sh staged      what's about to be committed (pre-commit hook)
#   tools/check_private.sh push        every commit about to be pushed (pre-push hook; reads git's stdin)
#   tools/check_private.sh all         the working tree and the whole history
#   tools/install_hooks.sh             installs it as this repo's pre-commit and pre-push hooks
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"
SITE=training/cloud/setup/site.env
[ -f "$SITE" ] || exit 0  # nothing private on this machine to leak
patterns=()
while IFS='=' read -r k v; do
  v="${v%%#*}"; v="${v//[[:space:]]/}"
  case "$k" in OPENCORN_HOSTNAME|OPENCORN_ZONE|OPENCORN_VM_IP) [ -n "$v" ] && patterns+=("$v");; esac
done < <(grep -E '^OPENCORN_(HOSTNAME|ZONE|VM_IP)=' "$SITE")
[ ${#patterns[@]} -gt 0 ] || exit 0
args=(); for p in "${patterns[@]}"; do args+=(-e "$p"); done

fail() { echo "BLOCKED: $1 contains a private value from site.env (hostname, domain or VM IP)." >&2
         echo "Use a placeholder (cam.example.com, example.com, <VM_IP>) instead." >&2; exit 1; }

case "${1:-staged}" in
  staged)
    git diff --cached --name-only -z | xargs -0 -I{} sh -c 'git show ":{}" 2>/dev/null' | grep -qiF "${args[@]}" && fail "the staged changes"
    git diff --cached --name-only | grep -qiF "${args[@]}" && fail "a staged file name"
    ;;
  push)
    z=0000000000000000000000000000000000000000
    while read -r _ local_sha _ remote_sha; do
      [ "$local_sha" = "$z" ] && continue
      range=$([ "$remote_sha" = "$z" ] && echo "$local_sha --not --remotes" || echo "$remote_sha..$local_sha")
      for c in $(git rev-list $range); do
        git show "$c" | grep -qiF "${args[@]}" && fail "commit $(git rev-parse --short "$c")"
      done
    done
    ;;
  all)
    git grep -qiF "${args[@]}" -- . && fail "the working tree (tracked files)"
    for p in "${patterns[@]}"; do [ -n "$(git log --all --oneline -S "$p")" ] && fail "the history"; done
    echo "clean: no private values in tracked files or history"
    ;;
esac
exit 0
