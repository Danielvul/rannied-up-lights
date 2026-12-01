# OpenCorn cloud: device API and portal

Two small servers on the Hippius VM, both reading and writing Hippius S3 (`opencorn`). The spec is
[`../CONTRACT.md`](../CONTRACT.md); this is how it's built, plus the parts the contract leaves open.

| | Listens on | Code |
|---|---|---|
| Device API, what the camera calls | `0.0.0.0:443`, HTTPS with the VM cert (signed by the OpenCorn CA) | `opencorn_api/device_app.py` |
| Portal, what you look at | `127.0.0.1:8080` only, through `ssh -L` (`../setup/portal.sh`) | `opencorn_api/portal_app.py`, `opencorn_api/portal/` |

Shared pieces: `store.py` (S3: JSON with conditional writes, presigned PUTs), `state.py` (config and mode, device keys,
rounds and the bar, installs and rollback), `clipbin.py` (the `clip.bin` format), `serve.py` (starts either server),
`cli.py` (the same jobs from a shell on the VM).

The VM keeps nothing of its own: all state is in S3, so a VM can be deleted and rebuilt (`../setup/TEARDOWN.md`).

## Tests

```bash
cd training/cloud/api
python3.12 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt   # once
.venv/bin/python -m pytest -q
```

They use moto (a fake S3 in memory). No network, no Hippius. They cover auth (hash match, revoked keys, rate limits,
body limits), mode expiry, `clip.bin` unpacking, the presigned URL's shape, the bar never going back, round closing,
installs and rollback requests, the portal's guards and pages, `certs.py` and `new_device_key.sh`.

## Run it on the Mac

```bash
.venv/bin/pip install "moto[server]"
.venv/bin/python dev_local.py            # fake S3 seeded with a few real clips from training/dataset
.venv/bin/python dev_local.py --smoke    # plus one camera round trip over real HTTPS, then exit
```

Portal at <http://localhost:8080>; device API at `https://127.0.0.1:8443` with a throwaway CA. The dev device key is
in `dev_local.py` (it's only for the fake S3).

## Device API, as built

All calls need `Authorization: Bearer <64 hex chars>`. The VM hashes the key (SHA-256 of the hex text) and compares
it against every entry in `state/devices.json` with `hmac.compare_digest`; revoked entries never match. `devices.json`
is cached for up to 10 s, so a revoke takes effect within 10 s.

Answers are compact JSON with `Content-Length` and no chunking (uvicorn's `Server` and `Date` headers are off too).
All are well under 1 KB except, possibly, `GET /status` while a model install with a pull token is offered (below).
Errors are `{"error": "..."}`: 400 bad request, 401 bad key, 404, 409 (training off / nothing to roll back),
411/413 (request bodies must have `Content-Length` and be under 2 KB), 422 bad `clip.bin`, 429 rate limit,
503 S3 unreachable.

Limits: 60 calls a minute per device (sliding window), and 20 failed key checks a minute per IP.

| Call | Notes |
|---|---|
| `GET /api/v1/mode` | `train` only while `config.mode == "train"` and `train_until` is in the future; else `play`, `expires_in_s: 0`. |
| `POST /api/v1/clips` | 409 `training is off` in play mode (the camera asks for the mode only at startup, so this is how it learns training ended). `clip_id` is the VM's UTC time, `YYYYMMDD-HHMMSS-mmm`, unique per device. Optional body field `size` (see deviations). |
| `POST /api/v1/clips/<id>/done` | Checks `clips/<device>/<id>/clip.bin` exists (404 if not), deletes it and answers 413 if over 512 KB, unpacks to `NNN.jpg` + `meta.json` (422 and deleted if malformed), counts it. Safe to retry: `meta.json` marks a clip as unpacked and a clip is never counted twice. The clip that fills a round gets `collected == round_size`. |
| `GET /api/v1/status` | `install` is `state/current_model.json` unless: this camera already reported it installed, it reported that version as failed, or a rollback is pending. |
| `POST /api/v1/installed` | Recorded in `state/installs/<device>.json`. `ok: false` for the current version writes a rollback request. A version that failed on a camera is never offered to that camera again. |

### Uploading `clip.bin`

The camera PUTs the bytes to `upload_url` with a plain `Content-Length` (no chunked encoding). The URL is SigV4,
path style (`https://s3.hippius.com/opencorn/clips/...`), valid 600 s, region `decentralized`, no checksum
parameters. Send `Content-Type: application/octet-stream` (it isn't signed, but some S3 servers treat a missing or
form type oddly).

**Size limit.** A presigned PUT can't say "at most 512 KB". So:

1. If the camera sends `"size": <bytes>` in `POST /clips` (1 to 524288), the VM signs `Content-Length` into the URL.
   S3 then refuses any upload that isn't exactly that size. This is the strong check.
2. Always: `/done` checks the stored size and deletes anything over 512 KB without counting it.

So without `size`, someone with a stolen device key could store up to whatever S3 accepts for 10 minutes, until
`/done` (or a cleanup) removes it. A presigned POST policy with `content-length-range` would enforce a range, but
needs a multipart/form-data upload from the camera and Hippius support for POST uploads, which isn't confirmed.

## Rounds and the bar

The device API is the only writer of the collecting round. It keeps one file per round:

```
state/rounds/0001.json   {"round": 1, "goal": "improve", "round_size": 25, "status": "collecting",
                          "clips": ["boardcam/20261129-030000-000", ...], "opened_at": "...", "closed_at": null}
```

When `len(clips)` reaches the round size (from `config.json` at that moment, so a size changed in the portal
applies to the round being collected), the API sets `status: "ready"` and `closed_at`, moves
`progress.json` to the next round with `collected: 0`, and sets `progress.training: true`.

The bar never goes back: `round` never decreases and, within a round, `collected` never drops. Each update takes the
max of what's in `progress.json`, the round file's clip count, and the highest value this API process has answered
with. A stale or lowered `progress.json` heals on the next clip.

Writes to `progress.json`, `config.json`, `devices.json` and round files use S3 conditional writes (`If-Match` /
`If-None-Match`) and retry on conflict. If Hippius doesn't support them, `store.py` falls back to plain writes.

## Handoff to the pipeline (`cloud/pipeline/`)

| What | Who writes | Who acts |
|---|---|---|
| `state/rounds/<NNNN>.json`, `status: "collecting"` → `"ready"` | API | pipeline trains every `ready` round, then sets `training` → `done` / `failed` |
| `progress.json`: `round`, `goal`, `round_size`, `collected` | API | |
| `progress.json`: `training: true` when a round closes | API | pipeline clears it when no round is `ready` or `training` |
| `progress.json`: `training_started_at`, `last_result` | pipeline | API passes `last_result` to cameras as `result` |
| New clips to label: `meta.json` present, `boxes.json` missing | API | pipeline labels them (also listed in the round file) |
| `state/rollback.json` `{status: "pending", reason: "portal"\|"device", from_version, to_version, device, error, requested_at, applied_at, result}` | API (camera `ok: false`) or portal | pipeline moves Hub tag `current` and `current_model.json`, sets `status: "done"`/`"failed"` |
| `state/current_model.json` (+ optional `hub.token_url`) | pipeline | API offers it in `/status`; with `token_url` it fetches an anonymous pull token (cached until a minute before expiry) |
| `state/installs/<device>.json` `{version, ok, last: {version, ok, error, at}, failed: [...]}` | API | portal shows it |

`to_version: null` means "the better model that was current before `from_version`". While a rollback is pending
the API offers no install.

The pipeline's own systemd units in `cloud/pipeline/systemd/` are installed and started by `provision_vm.sh` along
with ours. Its training venv (`cloud/pipeline/setup_train_venv.sh`) is built on the first provisioning.

## Portal

One page, four tabs: **Training** (on/off, which sets `mode` and `train_until = now + 3 h`; goal, round sizes,
labellers, decider and better-rule numbers; the bar, whether a model is training, the last result; recent rounds;
current model), **Clips** (newest first, thumbnails and label summaries, a frame viewer with the label boxes and
both labellers' guesses, like `training/review.html`), **Models** (test results, which is current, roll back or make
an older better model current), **Devices** (add with a hash from `new_device_key.sh`, or have the portal make a key
and show it once; revoke).

No login: it relies on listening on 127.0.0.1 only. It refuses requests whose `Host` isn't localhost (DNS
rebinding) and any change without an `X-OpenCorn: 1` header or with a foreign `Origin` (so another web page open in
your browser can't post to it). Images are read from S3 and served by the portal; nothing in the bucket is public.
No external scripts, fonts or CSS.

## Provisioning (from the Mac, `../setup/`)

First time:

1. Make the bucket `opencorn` in the Hippius console, and an S3 key for it.
2. Keychain items: `saygm-api-key`, `opencorn-s3` (account = access key id, password = secret), `opencorn-hub`,
   `opencorn-cloudflare` (a token that can edit DNS in zone `example.com`).
3. `../setup/make_ca.sh` makes the CA (key in Keychain item `opencorn-ca`, cert in `../setup/opencorn-ca.pem`:
   commit it; the camera build needs it).
4. `../setup/new_device_key.sh boardcam` writes `training/xiao_bridge/device_secrets.h` (gitignored) and prints
   `boardcam <sha256>`.
5. `../setup/provision_vm.sh <vm-ip>`: issues a server cert with the IP as a SAN, SSHes in with
   `~/.ssh/opencorn_vm` (user `ubuntu`, or `OPENCORN_VM_USER`), installs packages, copies `training/` code (no data,
   venvs or secrets) to `/opt/opencorn/training`, makes `/opt/opencorn/venv`, writes `/etc/opencorn/opencorn.env`
   (settings) and `/etc/opencorn/secrets.env` (600, root), installs the cert, our units and the pipeline's,
   turns on ufw (22 and 443), points `cam.example.com` at the IP in Cloudflare (A, DNS only, TTL 60), and
   checks the API answers 401 over TLS with our CA.
6. `../setup/portal.sh`, Devices tab: add `boardcam` with the hash. Or on the VM:
   `cd /opt/opencorn/training/cloud/api && sudo /opt/opencorn/venv/bin/python -m opencorn_api.cli add-device boardcam <sha256>`

Secrets never appear on a command line or in output: they go from the Keychain into shell variables and through
pipes (SSH stdin, `security -i` stdin, curl `-K -`). The services load them with systemd `EnvironmentFile`; the API
and portal units drop `SAYGM_API_KEY` and `HUB_TOKEN`.

Later runs of `provision_vm.sh` update code, secrets, cert and services in place.

## Open questions / deviations

- **`size` in `POST /clips`** is an addition to the contract (optional). Without it, the 512 KB limit is enforced
  only after upload, at `/done`. Suggest the camera always sends it; it knows the size before uploading if it
  builds the clip in PSRAM/flash first. If it streams, it can't, and we should consider a presigned POST.
- **Pull token size.** If `current_model.json` has `hub.token_url`, `/status` includes the registry's pull token.
  Harbor-style JWTs are often 700-1500 bytes, which would push that one answer over 1 KB. Options: the camera reads
  a bigger body only when `install` is set; or the camera fetches the token itself from a short URL. Public
  namespaces may not need a token at all, which is the best case.
- **Extra state files** not in the contract: `state/rounds/<NNNN>.json`, `state/rollback.json`,
  `state/installs/<device>.json`. Also `progress.training` is set by the API when a round closes, so the camera sees
  "training" at once.
- **Concurrent writes.** The API writes `progress.json` with `If-Match`. The pipeline writes it with a plain
  read-change-write, so a pipeline write landing between the API's read and write can still lose the API's
  `collected` bump for a moment; it heals on the next clip (counts come from the round file). Using `If-Match` in
  the pipeline too would close that. Whether Hippius S3 honours `If-Match`/`If-None-Match` isn't verified; the code
  falls back to plain writes if it says "not implemented", but if it silently ignores them we're back to the
  small race above.
- **Trigger** (`motion`/`model`) is kept in memory between `POST /clips` and `/done`. If the API restarts in
  between, `meta.json` says `motion`.
- **Upload links after training ends.** A link issued just before `train_until` still works for its 10 minutes, and
  its `/done` still counts.
- **Hippius S3 region** is `decentralized` and addressing is path style, as used by the `hippius-publish` skill.
  Not tested against the real service from here.
- **Camera TLS to S3 and Hub.** The camera trusts only the OpenCorn CA for the API, but the upload URL and the Hub
  are on Hippius's public certificates, so the camera needs their root CA too (an `esp_modules/` question).
