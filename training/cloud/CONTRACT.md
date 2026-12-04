# OpenCorn cloud: shared contract

Everything the camera (XIAO ESP32-C3 stacked on a Grove Vision AI V2), the Hippius VM and the Mac agree on. Change it
here first, then in the code.

## Pieces

| Piece | Where | Code |
|---|---|---|
| Device API (camera talks to it) | Hippius VM, HTTPS on 443, `cam.example.com` | `cloud/api/` |
| Portal (you look at it) | Hippius VM, `127.0.0.1:8080` only, reached by `ssh -L 8080:localhost:8080` | `cloud/api/` |
| Training pipeline | Hippius VM, background service | `cloud/pipeline/` |
| Setup scripts | Mac | `cloud/setup/` |
| Camera modules | ESP32-C3, built and tested on their own first | `esp_modules/` |

## Security rules

- The camera never accepts connections from the internet. It only calls out: to the device API, to Hippius S3
  (one-time upload links) and to the Hippius Hub registry (model downloads, `registry.hippius.com`).
- For the device API the camera trusts one certificate authority: the OpenCorn CA. For `s3.hippius.com` and
  `registry.hippius.com` (public certificates) it trusts only their public root CAs, pinned in the firmware. Its private key lives only in the Mac's Keychain
  (item `opencorn-ca`). The VM's certificate for `cam.example.com` is signed by it, so a rebuilt VM needs no
  camera reflash.
- Each camera has a device key (random, 32 bytes, hex). The camera sends `Authorization: Bearer <key>`. The VM
  stores only its SHA-256, in `state/devices.json`. The portal can revoke a key.
- A device key can only: read its mode, get upload links for its own clips, report progress, and read which model
  to install. Nothing else.
- The portal listens on 127.0.0.1 only. Never publish it with Hippius "published ports" (their edge can read it).
- Secrets on the VM live in `/etc/opencorn/secrets.env`, mode 600: `SAYGM_API_KEY`, `S3_ACCESS_KEY`,
  `S3_SECRET_KEY`, `HUB_TOKEN`. On the Mac they're Keychain items: `saygm-api-key`, `opencorn-s3`,
  `opencorn-hub`, `opencorn-cloudflare`, `opencorn-ca`. Scripts read them; nothing prints them.
- Only models ever come down to the camera, never firmware. The camera checks the SHA-256 the VM gives it, then the
  file itself, before flashing, and only ever writes the V2's model area (0x400000 and up).

## Hippius S3 layout (bucket `opencorn`, endpoint `https://s3.hippius.com`)

```
clips/<device>/<clip_id>/clip.bin        what the camera uploads (format below)
clips/<device>/<clip_id>/NNN.jpg          unpacked by the VM
clips/<device>/<clip_id>/meta.json        {device, clip_id, uploaded_at, trigger: "motion"|"model", frames: [{file, t_ms, score}]}
clips/<device>/<clip_id>/boxes.json       labels, same format as training/dataset/*/*/boxes.json
models/<version>/model_vela.tflite
models/<version>/report.json              {version, parent, created_at, round, test: {bags_found, bags_total,
                                           false_alarms, frames_total}, better: bool, sha256, size, hub: {repo, tag, digest, url}}
state/config.json                         see below
state/current_model.json                  {version, sha256, size, hub: {repo, tag, digest, url}}
state/devices.json                        {"<device>": {"key_sha256": "...", "revoked": false, "added_at": "..."}}
state/progress.json                       {round, goal, round_size, collected, training: bool, training_started_at,
                                           last_result: {round, version, better: bool, at}}
state/rounds/NNNN.json                    {round, goal, round_size, clips: ["<device>/<clip_id>"], status, ...}
state/installs/<device>.json              what the camera last reported from POST /installed
state/seen/<device>.json                  {last_seen, last_call, calls: {<call>: at}, mode, last_clip, install,
                                           model, last_error}: the API's note of each camera's calls (portal)
state/activity/labeller.json              what the labeller is doing now: {state, clip, frames_done, frames_total,
                                           queue, queue_size, today, recent, updated_at} (written only by it)
state/activity/trainer.json               what the trainer is doing now: {state, round, version, stage, passes,
                                           passes_done, train_loss, test_loss, history, log_tail, last, updated_at}
state/events/YYYYMMDD/HHMMSS-mmm-<kind>-<rand>.json   one object per event, never rewritten: the portal's feed
                                           (camera_started, clip_uploaded, round_full, clip_labelled,
                                           training_started, model_tested, published, current_moved, installed...)
test/                                     the fixed hand-checked test set, never AI-labelled, never trained on
```

`clip_id` is `YYYYMMDD-HHMMSS-mmm` (UTC). `<device>` is a short name, e.g. `boardcam`.

### `clip.bin`

A run of frames, each:

```
u32 little-endian  jpeg_length
u32 little-endian  t_ms        milliseconds from the clip's first frame
u8                 score       the board model's best score for that frame, 0-100 (0 = no dot)
jpeg_length bytes  the JPEG
```

### `state/config.json`

```json
{
  "mode": "play",
  "train_until": null,
  "goal": "improve",
  "round_new": 50,
  "round_improve": 25,
  "labellers": ["qwen3.8-27b-tee", "glm-5.3-flash-tee"],
  "decider": "claude-fable-5-2",
  "better_rule": {"min_bags_found_delta": 0, "max_false_alarm_increase": 2, "score_threshold": 70}
}
```

Turning training on sets `mode: "train"` and `train_until` to now + 3 hours. After that the device API answers
`play`. When a round with goal `new` fills, the API sets `goal` to `improve`: the first round makes a model from
scratch, the rounds after it improve the best model so far.

## Device API (`https://cam.example.com/api/v1`, all need the device key)

| Call | Answer | Notes |
|---|---|---|
| `GET /mode` | `{"mode": "train"\|"play", "goal", "round_size", "collected", "expires_in_s"}` | Asked once at startup. Any failure or timeout (8 s, the camera's whole call) means play. |
| `POST /clips` body `{"trigger", "frames", "size"}` | `{"clip_id", "upload_url", "expires_in_s"}` | `upload_url` is a presigned S3 PUT for `clip.bin`, valid 10 minutes, max 512 KB. |
| `POST /clips/<clip_id>/done` body (optional) `{"trigger"}` | `{"collected", "round_size", "training": bool}` | The VM reads `clip.bin` back and checks it, then answers with the bar; the frames are written and the clip counted just after (Hippius S3 takes 1-2 s a write). A retried `/done` for the same clip counts once. The bar never goes back. A camera may ask for its next link before the throw (`POST /clips` with no size: the link then takes any size up to 512 KB, checked at `/done`) and send the clip's trigger in the `/done` body. |
| `GET /status` | `{"collected", "round_size", "training": bool, "result": null \| {"round", "better": bool, "version"}, "install": null \| {"version", "sha256", "size", "url", "token"}}` | Asked after each upload, and every 10 s while a model trains. `install` is set when a better model is ready for this camera. `url` is the registry blob, `https://registry.hippius.com/v2/<ns>/cornhole-bag-point-detector/blobs/sha256:<hex>`; `token` is a short-lived pull token for it. |
| `POST /installed` body `{"version", "ok": bool, "error"}` | `{}` | The camera reports a flash. `ok: false` keeps the old model as current. |

Errors are JSON `{"error": "..."}` with 4xx/5xx. Rate limit: 60 calls a minute per device.

Timing, measured from NZ on 2026-11-30: a round trip to the VM is about 0.5 s and a fresh TLS connection about
1.5 s. With that, `/mode` and `/status` answer in about 2 s, `/done` in about 4 s, and the S3 PUT of a 60 KB clip
takes about 2 s (Hippius S3 sometimes stalls for a while: retry the PUT, the link lasts 10 minutes). The API
answers from state it keeps in memory and refreshes in the background, so no call waits on more than one S3 read.

## Training rounds

1. Goal `new` needs `round_new` clips, goal `improve` needs `round_improve`. Every uploaded clip counts, bag or
   not. The bar never goes backwards.
2. Labelling runs in the background: the two cheap labellers vote on each frame; where they disagree, the decider
   decides. Same rules and prompt as `autobox.py` (`CAMERA_NOTES["opencorn"]`).
3. A full bar starts training (`train/train_fomo.py`, then Vela). The next round collects meanwhile.
4. The new model is tested on `test/` only. It is better if it finds at least as many bags as the current one
   (plus `min_bags_found_delta`) and adds no more than `max_false_alarm_increase` false alarms, at
   `score_threshold`.
5. Every model is published to Hippius Hub as tag `v<N>`. Only a better one also moves tag `current`, updates
   `state/current_model.json` and is offered to cameras via `GET /status`.
6. A camera that reports `ok: false` makes the VM move `current` back.

## Hippius Hub

Namespace `opencorn`, repo `cornhole-bag-point-detector`. Tags `v1`, `v2`, … and `current`. `current` is moved by giving the chosen version's own entry a second tag (never by uploading the file again), and any untagged entries are deleted after each move, so the Hub page only ever lists one `current`. Published to the OCI registry at
`registry.hippius.com` (`HUB_BACKEND=oci`, the default) with `HUB_TOKEN`: the per-project key `opencorn-vm`
(push-delete, this namespace only), never the account's console token. The Hub's Hugging Face API at
`https://hub.hippius.com` (`HUB_BACKEND=hf`) is kept as an option, but it refuses per-project keys.

The camera downloads `install.url` from `GET /status` with one GET:
`https://registry.hippius.com/v2/opencorn/cornhole-bag-point-detector/blobs/sha256:<hex>`, with `Authorization: Bearer <install.token>`
(the registry's short-lived pull token, which the VM fetches for it). It answers 200 with the file
(`application/octet-stream`), no redirect. The camera checks the size and SHA-256 the VM gave it, and follows at
most 2 redirects, sending the token only to the first host.
