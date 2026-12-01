# OpenCorn training pipeline (Hippius VM)

The VM's background side of training mode: label the clips cameras upload, train a new dot model when a
round's bar is full, give it the fair test against the current model, and publish it to Hippius Hub.
The shared layout is [`../CONTRACT.md`](../CONTRACT.md); the device API and portal are `../api/`.

```
camera ──clip──> device API ──unpacks──> s3 clips/<device>/<clip_id>/{NNN.jpg, meta.json}
                                                 │
   opencorn-labeller: two labellers vote per frame, decider on disagreements ──> boxes.json
                                                 │
   device API: bar full ──> state/rounds/NNNN.json status "ready", progress.training true
                                                 │
   opencorn-trainer: wait until the round's clips are labelled ──> sync dataset ──> train_fomo.py ──> Vela
                     ──> fair test (new and current, on s3 test/ only) ──> models/vN/ + report.json
                     ──> Hub tag vN; if better: tag current + state/current_model.json
                     ──> round "done", progress.training false, last_result
                     also: state/rollback.json (pending) ──> move current back
```

## Files

| | |
|---|---|
| `opencorn_pipeline/worker.py` | The service loop (`--only label`, `--only train`, `--once`) |
| `opencorn_pipeline/labelling.py` | Labelling: autobox.py's `Boxer` and prompt, the viewer's vote rule, plus the decider |
| `opencorn_pipeline/rounds.py` | Which rounds are due (`state/rounds/`), and whether their clips are labelled |
| `opencorn_pipeline/trainer.py` | One round: dataset sync, training, fair test, `models/vN/`, publish |
| `opencorn_pipeline/rules.py` | The "better" rule |
| `opencorn_pipeline/models.py` | Versions, tag `current`, `state/current_model.json`, rollbacks |
| `opencorn_pipeline/hub.py` | Hippius Hub publishing, and the camera's download URL |
| `opencorn_pipeline/store.py`, `settings.py` | S3 helpers; environment and config defaults |
| `scripts/fomo_launch.py` | Runs `train/train_fomo.py` unchanged on the VM's dataset, optionally from the current model's weights |
| `scripts/fair_test.py` | Scores one 8-bit model on the test set |
| `tools/build_test_set.py` | From the Mac: uploads the fixed test set (and optionally the older recordings and a seed model) |
| `systemd/opencorn-labeller.service`, `systemd/opencorn-trainer.service` | The two services |
| `setup_train_venv.sh` | On the VM: makes `training/.venv-train` (TensorFlow, Vela) |
| `tests/` | pytest, with fake S3 (moto) and fake SayGM, Hub and training |

Nothing in `training/` outside this folder was changed. `autobox.py`, `labels.py` and `train_fomo.py` are
imported and called as they are.

## Running it

On the VM, `cloud/setup/provision_vm.sh` (the setup agent's) already copies `training/`, installs
`requirements.txt` into `/opt/opencorn/venv`, and installs, enables and starts every unit in `systemd/`.
Two more steps, once:

1. **Training venv** (about 1.5 GB). On the VM:
   ```bash
   sudo bash /opt/opencorn/training/cloud/pipeline/setup_train_venv.sh
   ```
   Until it exists the trainer waits and says so in its log. The first `new` round downloads MobileNetV2's
   ImageNet weights (about 2 MB) into `/var/lib/opencorn/.keras`.
2. **Fixed test set**, from the Mac (see [Test set](#the-fixed-test-set)):
   ```bash
   cd ~/Documents/Code/OpenCorn/rannied-up-lights/training/cloud/pipeline
   python3 -m venv .venv && .venv/bin/pip install -r requirements-test.txt
   .venv/bin/python tools/build_test_set.py --dry-run
   .venv/bin/python tools/build_test_set.py --sessions --seed-current opencorn-night+opencorn-day-fomo-20261107-082425 --version v5
   ```

Logs: `journalctl -u opencorn-labeller -f` and `journalctl -u opencorn-trainer -f`.
One pass by hand, with the services' user and environment (secrets never on a command line):

```bash
sudo systemd-run --wait --pty -p User=opencorn -p EnvironmentFile=/etc/opencorn/opencorn.env \
  -p EnvironmentFile=/etc/opencorn/secrets.env -p WorkingDirectory=/opt/opencorn/training/cloud/pipeline \
  /opt/opencorn/venv/bin/python -m opencorn_pipeline.worker --only train --once
```

Two services, so labelling the next round never waits for a training run. The trainer also handles
rollbacks and retries Hub uploads, each pass before it looks for work.

### Environment

From `/etc/opencorn/opencorn.env` and `secrets.env`:

| Variable | Default | |
|---|---|---|
| `S3_ENDPOINT`, `S3_BUCKET`, `S3_REGION` | `https://s3.hippius.com`, `opencorn`, `decentralized` | |
| `S3_ACCESS_KEY`, `S3_SECRET_KEY` | | both services |
| `SAYGM_API_KEY`, `SAYGM_BASE_URL` | `https://api.saygm.com/v1` | labeller only (read by autobox.py) |
| `HUB_TOKEN` | | trainer only |
| `HUB_BACKEND` | `hf` | `hf` or `oci`, see [Hippius Hub](#hippius-hub) |
| `HUB_ENDPOINT` | `https://hub.hippius.com` | `hf` backend |
| `HUB_REGISTRY` | `https://registry.hippius.com` | `oci` backend |
| `HUB_NAMESPACE`, `HUB_REPO` | `opencorn`, `cornhole-bag-point-detector` | |
| `OPENCORN_WORK` | `/var/lib/opencorn/pipeline` | local dataset, test set and training runs |
| `OPENCORN_TRAIN_PYTHON` | `/opt/opencorn/training/.venv-train/bin/python` | |

### config.json

Read fresh every pass, so portal changes apply without a restart. Used here: `goal`, `labellers`, `decider`,
`better_rule`. One optional key that isn't in CONTRACT.md, with these defaults:

```json
"train": {"epochs_new": 80, "epochs_improve": 40, "min_passes_improve": 10, "imgsz": 160}
```

## Labelling

For each `clips/<device>/<clip_id>/` with `meta.json` and no `boxes.json`, oldest first, up to 20 per pass:

- Every frame goes to both labellers (`config.labellers`), 16 frames in flight, with autobox's prompt for
  `"cornhole bean bag"` and `CAMERA_NOTES["opencorn"]` (only a bag in the white paper counts), images
  enlarged 2x, GLM at `reasoning_effort: "low"` as the viewer does.
- Stalls: autobox's client gives up on a request after 30 s and retries 6 times on its own; on top of that
  each frame's request is retried 3 times. If every frame of a clip fails (SayGM down), the clip is
  retried next pass; after 3 such passes it's written with every frame `"error"` so its round isn't stuck.
- Votes, as the viewer: both empty: `"none"`. Both box it with overlap > 0.3: `"agree"`, the first labeller's
  box. Anything else is a disagreement and goes to the decider (`config.decider`, default
  `claude-fable-5-2`, same SayGM API and prompt). Its answer is final: `"agree"` with its boxes, or `"none"`,
  plus `"decided_by"`. If the decider fails too: `"unsure"`, left out of training. A labeller that fails
  after retries: `"error"`, left out.

`boxes.json` is the dataset format, so `labels.py` and `train_fomo.py` read it unchanged
(`votes` keyed `qwen`, `glm`, `claude`).

## A training round

`state/rounds/NNNN.json` is the device API's. When it says `"status": "ready"`:

1. Wait until every clip in its `clips` list has `boxes.json`.
2. Set the round to `"training"` and `progress.training_started_at`.
3. Sync to `$OPENCORN_WORK`: `test/` into `testset/` (wiped first), then into `dataset/` every labelled clip
   (as `cloud-<device>-cycle-01/<clip_id>`) and every `sessions/<group>/<clip>/`, skipping any test recording.
4. Train: `fomo_launch.py` runs `train_fomo.py --model-name <every group> --imgsz 160`, with
   `--epochs 80` for goal `new` (from ImageNet), or `--epochs 40 --min-passes 10` for `improve`, starting
   from the current model's `fomo.keras`. `train_fomo.py` holds back 2 recordings of the training data for its
   own early stopping, as on the Mac; that is not the fair test. Then its 8-bit export and Vela.
5. Fair test (below) on the new and the current model.
6. Upload `models/vN/`: `model_vela.tflite`, `model_int8.tflite`, `fomo.keras`, `train.json`
   (train_fomo's own report) and `report.json`.
7. Publish `model_vela.tflite` to the Hub as tag `vN`. If better, also tag `current` and write
   `state/current_model.json`.
8. Round `"done"` with `result {version, better, reason, at}` (or `"failed"` with `error`);
   `progress.training` false unless another round is already waiting; `progress.last_result`.

A failed round isn't retried by itself: set its status back to `"ready"` to retry. A round left at
`"training"` (the VM restarted mid-run) is trained again.

`report.json`: `{version, parent, created_at, round, goal, started_from, test, current_test, better, reason,
sha256, size, hub, train_recordings, test_recordings}`. `test` is `{bags_found, bags_total, false_alarms,
frames_total, empty_frames, centre_error_px, threshold, recordings}`; `parent` is the model it was compared
with.

### The fair test

`scripts/fair_test.py` runs the model before Vela (`fomo_int8.tflite`, the same graph; the Vela file only
runs on the V2's NPU) on every frame of `test/` that has a hand label in `review.json`, and scores it with
`train_fomo.score()` at `better_rule.score_threshold` / 100:

- **bags found**: frames with a bag where a cell above the threshold is within 1.5 cells of its centre
- **false alarms**: frames with no bag where any cell is above the threshold

**Better** = bags found ≥ current's + `min_bags_found_delta`, and false alarms ≤ current's +
`max_false_alarm_increase`, on the same test set. With no current model the first one is better. Finding
more bags never makes up for many more false alarms (the tests include that case).

Measured on the Mac on the 22 test recordings (434 frames, 35 with a bag) at 0.70:

| Model | Bags found | False alarms |
|---|---|---|
| v4, `opencorn-night+opencorn-day-fomo-20261107-080602` | 31 / 35 | 17 / 399 |
| v5, `opencorn-night+opencorn-day-fomo-20261107-082425` | 34 / 35 | 19 / 399 |

So v5 beats v4 by the rule (+3 bags, +2 false alarms). At 0.5 they score 34/42 and 34/30, close to
train_fomo's float numbers (33/38 and 34/28).

### The fixed test set

`tools/build_test_set.py` uploads the 22 recordings held back for the v4/v5 comparison (the
`test_recordings` of both models' `train/models/*.json`: 17 night, 5 day). Every frame of them has a hand
label; the tool refuses to upload a recording with unchecked frames. They go to
`test/<group>/<clip>/{NNN.jpg, meta.json, boxes.json, review.json}`. The VM never trains on them and never
sends them to the labellers.

- `--sessions`: also uploads the other `opencorn-night`/`opencorn-day` recordings to `sessions/` as
  training data (129 recordings).
- `--seed-current RUN --version v5`: uploads that local run as `models/v5/` and makes it current, if
  there's no current model yet, so the first cloud round has something to beat. The trainer publishes it
  to the Hub on its next pass. Use the model that's actually on the board.
- `--dry-run` touches nothing. S3 keys come from `S3_ACCESS_KEY`/`S3_SECRET_KEY` or the Keychain item
  `opencorn-s3` (account = access key id, password = secret).

## Hippius Hub

What I found, from docs.hippius.com/registry (+ /push, /pull, /cli), the
[hippius-hub](https://github.com/thenervelab/hippius-hub) README, `llms.txt` and its source, and a few
anonymous read-only GETs on the public repo its smoke tests pin (`hipc-vm-test/hello-artifact`):

- The docs pages still say `hippius-hub upload <ns>/<repo> <file> --revision <tag>`. But the hippius-hub
  README and tests (November 2026) say registry.hippius.com's projects moved from Harbor to the Hippius
  Hub, which **refuses this package's model pushes** (`403 DENIED: the registry API takes container images,
  not models`, pointing at `huggingface_hub`), and serves models made through the Hugging Face API only
  through that API.
- `https://hub.hippius.com` is that Hugging Face API. Anonymous `GET /api/models/<repo>` and
  `GET /api/models/<repo>/refs` answer like Hugging Face's (git tags under `refs/tags/`), and
  `GET /<repo>/resolve/<tag or commit>/<file>` returns the bytes: `200`, `content-length`, `x-repo-commit`,
  no redirect, no token.
- `registry.hippius.com` still serves OCI reads: anonymous `GET /v2/<repo>/manifests/<digest>` and
  `GET /v2/<repo>/blobs/sha256:<file sha256>` both return `200` with no token for a public repo. A token
  endpoint exists too (`/service/token?service=harbor-registry&scope=repository:<repo>:pull`, anonymous,
  `expires_in` 86400), but a public repo doesn't need it.

So the default backend is **`hf`**: `huggingface_hub.HfApi(endpoint="https://hub.hippius.com",
token=HUB_TOKEN)`. Each version is `upload_file(path_in_repo="model_vela.tflite")` on `main`, then
`create_tag("vN")` on that commit. `current` is moved with `delete_tag` + `create_tag` on the better
version's commit. `HUB_BACKEND=oci` keeps the CONTRACT.md way (`hippius_hub.upload_file(...,
revision="vN")`, then again with `revision="current"`) for if Hippius allows it again.

### Download recipe for the camera

One plain HTTPS GET, no token, for a public namespace. With the default backend:

```
GET https://hub.hippius.com/opencorn/cornhole-bag-point-detector/resolve/<commit>/model_vela.tflite
→ 200, Content-Length = size, body = the .tflite
```

By commit, not by tag, so the bytes can't change between the VM saying "install v7" and the camera
fetching it. With `HUB_BACKEND=oci` the URL is
`https://registry.hippius.com/v2/opencorn/cornhole-bag-point-detector/blobs/sha256:<sha256>` instead, with the same answer.

The camera:
1. Gets `install {version, sha256, size, url, token}` from `GET /status`.
2. GETs `url`. Follow up to 2 redirects to another https host, but never send a token across hosts.
   None were seen, but Hugging Face-style servers can redirect large or xet-stored files to a storage host.
3. Checks the byte count against `size` and the SHA-256 against `sha256` (both computed by the VM from
   its own file), then flashes.

For the device API, `state/current_model.json` holds everything:

```json
{"version": "v7", "sha256": "<hex>", "size": 46976,
 "hub": {"repo": "opencorn/cornhole-bag-point-detector", "tag": "v7", "digest": "sha256:<hex>", "commit": "<hf commit>",
         "url": "https://hub.hippius.com/opencorn/cornhole-bag-point-detector/resolve/<commit>/model_vela.tflite",
         "token_url": null},
 "current_tag": "current", "history": ["v5", "v6"], "updated_at": "..."}
```

`token_url` null means no token is needed (`install.token = null`, which `cloud/api` already sends). If the
namespace is ever made private, `token_url` would be set: any GET of it returns `{"token"}` to pass as
`Authorization: Bearer`. `opencorn_pipeline.hub.install_info(current, hub)` builds the `install` object, if
the API wants to import it. That private path is untested: a private repo's token needs credentials, and
nothing here sends them yet.

## Handoff with the device API (cloud/api)

| File | Written by | Read by | This side does |
|---|---|---|---|
| `state/rounds/NNNN.json` | API: `clips`, `status` collecting → ready | pipeline | `status` training → done/failed, `training_started_at`, `finished_at`, `result` or `error` |
| `state/progress.json` | API: `round`, `collected`, `training` true | both | `training` (false when nothing waits), `training_started_at`, `last_result {round, version, better, at[, error]}` |
| `state/rollback.json` | API (`ok: false`) or portal: `status: "pending"`, `from_version`, `to_version` | pipeline | moves `current`, sets `status` done/failed, `applied_at`, `result` ("ok" or "stale: ...") and `to_version` |
| `state/current_model.json` | pipeline | API (install offers) | as above |
| `models/vN/report.json` | pipeline | portal | adds `rolled_back: true` to a model that was rolled back |

Rollback target: `to_version` if given, else the last entry in `current_model.json.history` that wasn't
itself rolled back, else the rolled-back model's `parent`. If the Hub is down the request stays pending
and is tried again next pass (the API offers no installs meanwhile).

## Tests

```bash
cd training/cloud/pipeline
python3 -m venv .venv && .venv/bin/pip install -r requirements-test.txt   # once
.venv/bin/python -m pytest -q
```

No network: S3 is moto, and SayGM, the Hub and training are fakes. Covered: vote rule and decider path,
retries, a clip that fails outright, `labels.py` trusting decided frames, round detection, the better
rule (including more bags but many more false alarms = worse, and the measured v4/v5 numbers), a full
round better and worse, training never seeing the test set, `improve` starting from the current model,
Hub tags and `current`, publishing after a Hub outage, rollbacks (automatic, chosen, stale, nothing
earlier, Hub down), and the test-set tool.

`scripts/fomo_launch.py` (with `--start-from`, through Vela) and `scripts/fair_test.py` were also run for
real on the Mac with `.venv-train`, on local data.

## Costs

- **SayGM**: about 20 frames a clip, so about 40 cheap labeller calls a clip. On the 151 opencorn
  recordings so far, 15% of frames were disagreements, so about 3 decider calls a clip. A 25-clip
  `improve` round is about 1,000 labeller calls and 75 decider calls; a 50-clip `new` round twice that.
  Every frame is sent: there's no motion pre-filter (autobox's has a known problem with bags at rest).
  The decider is the one to watch, as it's likely the priciest per call.
- **VM CPU**: a 2-pass smoke run on 434 frames took 20 s on the Mac, export and Vela included. A real
  round is 40-80 passes over 3,000+ frames, so expect tens of minutes on a small VM. The device API keeps
  priority (`Nice=10`).
- **S3**: a clip is about 100 KB (20 frames at 240x240); each model version adds about 0.6 MB
  (`fomo.keras` 0.5 MB, the two .tflite files 0.1 MB).
  The sync only downloads new JPEGs.
- **Hub**: one 46 KB file per version.

## Open questions / deviations

1. **Hub publishing path (deviation).** CONTRACT.md says `hippius-hub` CLI or package; the hippius-hub
   README and tests say the Hub refuses that package's model pushes now. Default is `HUB_BACKEND=hf`
   against `https://hub.hippius.com`. Not tried with a real account (nothing here authenticates): check
   that `HUB_TOKEN` (Keychain `opencorn-hub`) is a key the Hugging Face API accepts (the hippius-hub CI uses
   a `hip_` key), that `create_repo`/`create_tag`/`delete_tag` work there, and that the `opencorn`
   namespace is public. One manual `upload_file` + `create_tag` to a scratch repo would settle it.
2. **Camera TLS.** CONTRACT.md says the camera trusts only the OpenCorn CA, but the model comes from
   `hub.hippius.com` (and uploads go to `s3.hippius.com`), which have public certificates. The camera
   needs those roots too, or the VM must proxy the download. For the esp_modules agent.
3. **Redirects.** None seen for a 37-byte file. A real `.tflite` may be stored with xet/LFS and
   `resolve` may then redirect to a storage host (whose certificate the camera must also trust). Check with
   the first real upload: `curl -sI <url>`.
4. **`current_model.json` additions:** `hub.commit` (hf backend), `hub.token_url`, `current_tag`, `history`,
   `updated_at`, and `hub.tag` is the version's own tag (`vN`), not `current`. `report.json` adds `goal`,
   `started_from`, `current_test`, `reason`, `train_recordings`, `test_recordings`, `rolled_back`.
5. **`sessions/` and the `test/` layout** are new prefixes (not in CONTRACT.md): local-format recordings,
   `sessions/<group>/<clip>/` and `test/<group>/<clip>/`. CONTRACT.md should list them.
6. **Decider frames are marked `"agree"`/`"none"`** (with `decided_by`) so `labels.py` trusts them
   unchanged; its `TRUSTED` list only knows those two words.
7. **The fair test runs the 8-bit model before Vela**, as the Vela file can't run on a CPU. Vela compiles
   the same int8 graph, so the scores should match the board, but that isn't proven.
8. **`improve` from the current model** needs its `fomo.keras`, so `models/vN/` keeps it. The seed model
   comes from `train/work/<run>/`. If it's missing, the round trains from ImageNet and `started_from` says so.
9. **progress.json races.** S3 has no locking. This side re-reads before each write and only changes its own
   fields, but a write by the API in the same instant can still be lost (the API's bar keeps its own
   high-water mark, so the bar itself can't go back).
10. **Which local model is v4/v5.** The test list is the 22 recordings both `…080602` (v4) and `…082425`
    (v5) were held back on; I took v5 = `…082425` from the project notes. `--seed-current` should name the
    model actually on the board.
11. **Old rounds' clips.** Each round trains on every labelled clip so far plus `sessions/`, not just its
    own round's clips. Fine for now; a cap may be needed when there are thousands.
