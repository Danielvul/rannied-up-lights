# Deleting or replacing the VM

Nothing lives only on the VM. Clips, labels, models, config, progress, devices and rollback requests are all in
Hippius S3 (`opencorn`); models are also on Hippius Hub. The CA key is in the Mac's Keychain. So a VM can be
deleted at any time, and a new one picks up where the old one stopped.

## Before deleting

1. Check no model is training: portal > Training, "No model training". If one is, wait, or accept that the round
   restarts training on the new VM (its round file in `state/rounds/` stays `ready` or `training`; see
   `cloud/api/README.md`).
2. Optional: turn training off (portal > Stop training) so cameras stop asking for upload links during the gap.
   Cameras treat an unreachable VM as play mode anyway.
3. Close any portal tunnel (`portal.sh`, Ctrl+C).

That's all. There's no data to copy off. `/etc/opencorn/secrets.env` and the TLS key are copies of what's on the Mac.

## After deleting

- DNS: `cam.example.com` still points at the old IP. Either run `provision_vm.sh NEW_IP` on the new VM (it moves
  the record), or delete the A record in Cloudflare if there's no new VM.
- The old server key in `cloud/setup/out/` is no longer needed; `make_ca.sh` makes a fresh one each provisioning.
- If you think the old VM was compromised: rotate the S3 keys, Hub token and SayGM key, update the Keychain items,
  revoke and reissue device keys (`new_device_key.sh NAME --force`, reflash, portal > Devices), then provision again.
  The CA key was never on the VM, so the cameras' CA stays valid.

## New VM

1. In Hippius: Ubuntu 24.04, public IPv4 add-on, your SSH key (Bitwarden "Hippius-Agent-1"), firewall inbound
   TCP 22 and 443 from anywhere. No published ports.
2. On the Mac, from `training/`:
   ```bash
   cloud/setup/provision_vm.sh NEW_IP
   ```
   It installs everything, copies the secrets from the Keychain, makes a fresh server certificate from our CA,
   starts the services, checks the API, then runs `harden_vm.sh` (updates, SSH, fail2ban, firewall, kernel,
   logs, audit, sandboxing).
3. In Cloudflare: change the `opencorn` A record to NEW_IP, grey cloud. (Skipped if there's a Cloudflare token
   in the Keychain: the script does it.)
4. `cloud/setup/vm_check.sh NEW_IP` to see it's all right.

Cameras need no reflash and no re-registering: they trust the CA, not the VM, find it by name, and the list of
cameras is in S3. If the new VM reuses an old IP, first run `ssh-keygen -R NEW_IP` (its SSH identity changed).

Don't use `ssh-keyscan` on the VM: each scan is several SSH connections that never log in, fail2ban counts them as
failed logins and bans your IP for an hour, on every port, so the camera (same home IP) can't reach the API either.
After `ssh-keygen -R NAME` and `ssh-keygen -R IP`, the scripts' first normal login accepts the new identity.
