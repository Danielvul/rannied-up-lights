# Setting up Hippius and the DNS (first time)

About 30–45 minutes. Parts A–D are in web consoles; part E is scripts on the Mac. Secrets go straight into the
Mac's Keychain: never paste them into a chat, a file or a terminal command line.

Hippius console names may differ a little from the wording here.

## A. SSH key for the VM

**With Bitwarden (recommended):** the private key stays in Bitwarden and it asks you to approve each use.

1. Bitwarden desktop → Settings → turn on the SSH agent.
2. New item → SSH key → name it `opencorn-vm`. Bitwarden makes the key.
3. Copy its public key and save it as `~/.ssh/opencorn_vm.pub` (the scripts use it to pick the key):
   ```bash
   pbpaste > ~/.ssh/opencorn_vm.pub
   ```
4. Point SSH at Bitwarden's agent. Add one line to `~/.zshrc`, then open a new Terminal:
   - Mac App Store Bitwarden:
     `export SSH_AUTH_SOCK=$HOME/Library/Containers/com.bitwarden.desktop/Data/.bitwarden-ssh-agent.sock`
   - Bitwarden downloaded as a .dmg: `export SSH_AUTH_SOCK=$HOME/.bitwarden-ssh-agent.sock`
5. Check: `ssh-add -l` lists the key.
6. Settings → "Ask for authorization when using SSH agent" sets how often it asks. Pick the "remember until
   locked" kind of option if your version has it.

The portal then needs one approval each time you open it; `provision_vm.sh` needs about one per run. A locked
vault asks you to unlock first.

**Or a key file:** `ssh-keygen -t ed25519 -f ~/.ssh/opencorn_vm -C opencorn-vm`. The scripts use
`~/.ssh/opencorn_vm` if it exists.

Either way, paste the public key into Hippius when you make the VM:

```bash
pbcopy < ~/.ssh/opencorn_vm.pub
```

## B. Hippius

1. **Storage bucket.** Storage / S3 → create bucket `opencorn`. Leave it **private**.
2. **S3 key.** Create an access key, limited to `opencorn` if the console offers that. You get an access key
   id and a secret. Save them:
   ```bash
   security add-generic-password -s opencorn-s3 -a ACCESS_KEY_ID -w
   ```
   Replace `ACCESS_KEY_ID` with the id (not secret). It then asks for the password twice: paste the **secret**.
3. **Hub.** Create the namespace `opencorn` and make it **public**. Then a per-project key for the VM, so the
   account's console ("master") token never leaves the Mac:
   - Save the console token from console settings: `security add-generic-password -s hippius-master -a hippius -w`
   - Install Hippius's tool: `pipx install hippius_hub==0.7.2`
   - Make key `opencorn-vm`, role `push-delete`, straight into Keychain item `opencorn-hub` (account = its robot
     login, password = its secret). Don't use `hippius-hub registry keys create`: it prints the secret. Use the
     tool's `console._request("POST", "/api/registry/keys/", token=<console token>, json_body={"name":
     "opencorn-vm", "role": "push-delete"})` and save `robot_login`/`robot_secret` with `security -i` (done
     2026-11-30; key id 1773).
   - The key works only in `opencorn`: upload, label, delete. If it leaks, rotate it with the console token
     (`/api/registry/keys/1773/rotate/`), save the new secret, run `provision_vm.sh` again.
   - Copy into Bitwarden: `security find-generic-password -s opencorn-hub -w | pbcopy`, then `pbcopy < /dev/null`.
4. **VM.**
   - Image: Ubuntu 24.04. Size: Medium.
   - Add the public IPv4 add-on.
   - SSH key: paste the public key from step A.
   - Firewall: allow inbound TCP **443** from anywhere (the camera at home, whose IP changes) and TCP **22**
     from anywhere (login is by key only). Nothing else.
   - Do **not** use "published ports": their edge can read the traffic.
   - Note the VM's public IP.
   - Billing runs even when the VM is stopped. Delete it to stop paying (see `TEARDOWN.md`).

## C. Cloudflare token (for the DNS)

1. dash.cloudflare.com → My Profile → API Tokens → Create Token → template **Edit zone DNS**.
2. Zone Resources: Include → Specific zone → `example.com`. Create.
3. Save it:
   ```bash
   security add-generic-password -s opencorn-cloudflare -a cloudflare -w
   ```

You don't add the DNS record by hand: `provision_vm.sh` makes `cam.example.com` → the VM's IP, grey cloud
(DNS only), TTL 60. Grey cloud matters: the camera checks our own certificate, which Cloudflare's proxy would
replace.

## D. SayGM key

Already in the Keychain as `saygm-api-key`. Nothing to do.

## E. On the Mac (from `training/`)

```bash
cloud/setup/make_ca.sh
```
Makes the OpenCorn CA. Its private key stays in the Keychain (`opencorn-ca`); the public `opencorn-ca.pem` gets
committed.

```bash
cloud/setup/new_device_key.sh boardcam
```
Writes the camera's key into `xiao_bridge/device_secrets.h` (never committed) and prints `boardcam <hash>`. Keep
the hash for step 4.

```bash
cloud/setup/provision_vm.sh VM_IP
```
Sets up the VM, copies the code, installs the secrets and the certificate, turns on the firewall, sets the DNS
and checks the API answers. Safe to run again.

```bash
cloud/setup/harden_vm.sh VM_IP
```
Locks the VM down: automatic security updates (reboot at 15:00 UTC if needed), SSH key-only for `ubuntu` with
fail2ban, firewall 22 (rate-limited) and 443 only, kernel network settings, the journal kept 3 months, auditd on
secrets/SSH/sudo/users/keys/services, and extra sandboxing for the services. Safe to run again.

```bash
cloud/setup/vm_check.sh VM_IP
```
A security look any time: services, recent logins, failed SSH attempts, bans, updates, audited changes.

```bash
cloud/setup/portal.sh
```
Opens the portal through an SSH tunnel. Devices → Add a camera: name `boardcam`, the hash from above.

## F. Then

- Test set and starting model: `cloud/pipeline/tools/build_test_set.py` (see `cloud/pipeline/README.md`), with
  `--seed-current` for the model that's on the board.
- A test Hub upload, to check the token and that the namespace is public.
- The camera only uses the VM once the WiFi, VM client and flasher modules are in the firmware. Until then it
  stays in mock training mode.
