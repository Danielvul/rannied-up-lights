"""Small jobs on the VM without the portal.

  python -m opencorn_api.cli add-device NAME SHA256     register a hash from cloud/setup/new_device_key.sh
  python -m opencorn_api.cli revoke-device NAME
  python -m opencorn_api.cli devices
  python -m opencorn_api.cli training on|off
  python -m opencorn_api.cli show                       config, progress, current model, rollback

On the VM: cd /opt/opencorn/training/cloud/api && sudo /opt/opencorn/venv/bin/python -m opencorn_api.cli ...
(as root it reads /etc/opencorn/opencorn.env and secrets.env itself).
"""
import json
import os
import sys
from pathlib import Path

from . import state
from .store import Store


def load_env(paths=("/etc/opencorn/opencorn.env", "/etc/opencorn/secrets.env")):
    """KEY=value lines, as systemd reads them; values already in the environment win."""
    for p in map(Path, paths):
        if not p.is_file() or not os.access(p, os.R_OK):
            continue
        for line in p.read_text().splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def main(argv):
    load_env()
    if len(argv) < 2:
        sys.exit(__doc__)
    cmd, args, store = argv[1], argv[2:], Store()
    if cmd == "add-device" and len(args) == 2:
        state.add_device(store, args[0], args[1].strip().lower())
        print(f"added {args[0]}")
    elif cmd == "revoke-device" and len(args) == 1:
        state.revoke_device(store, args[0])
        print(f"revoked {args[0]}")
    elif cmd == "devices":
        for name, d in sorted((store.get_json(state.DEVICES, {}) or {}).items()):
            print(f"{name:20} {'revoked' if d.get('revoked') else 'active ':7} {d.get('added_at')}  {d.get('key_sha256', '')[:12]}...")
    elif cmd == "training" and args in (["on"], ["off"]):
        cfg = state.set_training(store, args[0] == "on")
        print(f"mode {cfg['mode']}, until {cfg['train_until']}")
    elif cmd == "show":
        for key in (state.CONFIG, state.PROGRESS, state.CURRENT, state.ROLLBACK):
            print(key, json.dumps(store.get_json(key), indent=1))
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main(sys.argv)
