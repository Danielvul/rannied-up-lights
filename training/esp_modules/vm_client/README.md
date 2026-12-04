# vm_client: the camera's side of the OpenCorn cloud

Camera code for `training/cloud/CONTRACT.md`. It asks the mode, keeps a short clip of photos around motion,
uploads it to Hippius S3, reports it, follows training, and downloads a new model for `v2_flasher` to flash.
It has an offline test sketch, and it's wired into `xiao_bridge` (see "Integration" below). `xiao_bridge/` holds
copies of the four files: change them here, then copy them over (`cmp` should show no difference).

| File | What |
|---|---|
| `vm_client.h` | settings, types, the list of calls. The sketch includes it near the top |
| `vm_client.ino` | TLS, a small HTTP/1.1 client, the device API, the S3 upload, the model download, background jobs |
| `vm_clip.ino` | the clip buffer: base64 photos decoded as they stream past, then written out as `clip.bin` |
| `vm_ca.h` | the certificates it trusts (the OpenCorn CA + public roots for Hippius) |
| `vm_client_test/` | offline test sketch. Its tabs are symlinks to the files above |

## Design

**Trust.** The camera never uses `setInsecure()` or the core's built-in CA bundle.
- The VM (`VM_HOST`, from the gitignored `xiao_bridge/device_secrets.h`; `cam.example.com` in the repo) is
  checked only against `OPENCORN_CA_PEM`: the text of `cloud/setup/opencorn-ca.pem` (EC P-256, made by
  `cloud/setup/make_ca.sh`), pasted in on 2026-11-30, so `OPENCORN_CA_IS_PLACEHOLDER` is 0. While the CA or
  `VM_HOST` is a placeholder (`VM_HOST_IS_PLACEHOLDER`, set when device_secrets.h is missing), every VM call fails
  with `VM_E_CONFIG`, so the camera plays.
- Hosts ending in `.hippius.com` (S3, the model registry, a CDN redirect) are checked against `PUBLIC_CA_PEM`.
  Every other host is refused, including a redirect to one.
- The device key (`Authorization: Bearer`) only ever goes to the VM. The model download is
  `https://registry.hippius.com/v2/opencorn/cornhole-bag-point-detector/blobs/sha256:<hex>` with a short-lived pull token from
  `/status` (`install.token`). The token goes only to that first host (`vm_client.ino`, `vmDownloadModel`), never
  to another host on a redirect. The registry answers 200 with the file directly (checked from the Mac on
  2026-11-30: `application/octet-stream`, chain Let's Encrypt YE1 -> Root YE -> ISRG Root X2).

**One TLS session at a time** (`vmTls`). VM calls keep it open (keep-alive). If the server has already dropped it,
the call retries once on a fresh session. A call to S3 or the registry closes it first. `vmLoop()` closes a session that
has been idle for 20 s. While training, `/status` is asked every 10 s, so that session stays open and pays for
one handshake.

**HTTP.** A small client handles Content-Length, chunked bodies, `Connection: close` and `Location`. JSON goes
through ArduinoJson 7.4.3, which is already installed. Answers are capped at 4 KB, which is room for a presigned
URL, or for a `/status` with a registry pull token (~1-1.5 KB).

**Clip buffer** (`vm_clip.ino`, 48 KB, allocated only by `clipBegin()` in training mode):
- While watching, it keeps the last 0.25 s of photos, about 5.
- `clipTrigger()` keeps everything for the next 0.5 s. That's about 15 photos (~45 KB at 640 mode, where a JPEG
  is ~2.9 KB). If the buffer fills first, the clip stops there.
- Photos are decoded from base64 as each character arrives. Nothing is buffered twice.
- Each photo has its arrival `millis()` and its best box score. The score is the 5th number of each
  `"boxes": [[x, y, w, h, score, class]]` entry.
- A photo that doesn't start with FF D8, or doesn't fit, is dropped.
- Photos sit one after another. When the end of the buffer is near, the kept ones are moved back to the start
  with one memmove.
- The upload writes `clip.bin` straight from the buffer: a 9-byte header, then the JPEG, for each photo. There is
  no full copy. Content-Length is known in advance.
- `clipFreeze()` leaves out a photo that's still arriving, so the size can't change after it. `POST /clips` sends
  that size (`VM_SEND_CLIP_SIZE 1`) and the VM signs it into the S3 link, so S3 takes exactly that many bytes.
  Set it to 0 if S3 ever refuses those links (the VM then checks the 512 KB limit at `/done` only).

**Model download** goes to a flash partition first, not straight into the flasher:
- the SHA-256 and size are checked before the V2 is touched. A broken or wrong download never reaches it.
- the V2 keeps running its old model during the download, which can be slow over WiFi.
- the I2C write then runs from local flash with no network in the loop. That's quick and predictable, and there
  are no retries halfway through a V2 write.
- the flasher checks the stored copy again (SHA, TFL3, `ethos-u`) before writing.

The partition is the raw `spiffs` partition. Nothing mounts a file system on it. The first half is the
download, the second half is `v2_flasher`'s previous good model (a copy of the last file that installed and ran). The data arrives in 4 KB pieces, with mbedTLS
SHA-256 (hardware-accelerated) and a TFL3 + `ethos-u` check computed as it streams. The download fails on any
size or hash mismatch.

**Background jobs.** `vmJobClip/Status/Download/Installed` run the slow part in a short-lived FreeRTOS task
(8 KB stack, deleted when done). `loop()` keeps draining the camera and animating the strip meanwhile, so the
"uploading" glimmer really moves. Poll with `vmJobPoll()`.

## Memory

From `arduino-cli compile` (ESP32 core 3.3.12, XIAO_ESP32C3, default partitions):

| Build | Flash | Static RAM |
|---|---|---|
| `xiao_bridge` today | 1,065,267 B (81%) | 52,792 B |
| `xiao_bridge` + vm_client + v2_flasher (scratch copy, all calls linked) | 1,215,267 B (92%) | 55,344 B |
| **`xiao_bridge` integrated (2026-11-30: + vm_client, v2_flasher, wifi_setup, review fixes)** | **1,274,539 B (97%)** | **56,152 B** |
| same, `PartitionScheme=no_ota` | 1,274,571 B (60% of 2 MB) | 56,152 B |
| `vm_client_test` (offline) | 603,026 B | 27,336 B |
| `vm_client_test` with `VM_TEST_NETWORK 1` | 1,067,763 B | 43,004 B |

So both modules add about **150 KB of flash** and **2.5 KB of static RAM**, and wifi_setup ~40 KB more. That
leaves ~36 KB in the default 1.25 MB app slot, so the bridge still builds with the default partitions. When it
stops fitting, build with `--board-options PartitionScheme=no_ota` (2 MB app; the camera doesn't use OTA). NVS
(the saved WiFi networks) is at the same place in both tables, so switching keeps them. The download and rollback
slots size themselves from the raw `spiffs` partition: half each, so 704 KB on default, 960 KB on no_ota, 448 KB
on huge_app (`v2_flasher` also caps a model at 704 KB; a FOMO model is ~47 KB).

Heap. These are **estimates; measure with `vmHeap()` on the board**:

| What | Heap |
|---|---|
| A TLS session (this core: 16 KB in + 16 KB out record buffers, no dynamic buffers) | ~33 KB buffers + ~10-15 KB handshake/session ≈ **40-48 KB peak** |
| Parsed CA certs while a session is open | ~9 KB (6 public roots); ~1.5 KB for the VM's one CA |
| Clip buffer | 48 KB + 0.3 KB table, training mode only |
| Background job stack | 8 KB while a job runs |
| JSON answer buffer | up to 4 KB, during a call |

The bridge has ~50 KB free after startup, and 96 KB of that went to the V2 serial receive buffer. So:
- **`/mode` must run before `startLink()`**, as `askVmForMode()` already does. Then call `vmClose()` straight away
  so that session's ~45 KB is free before the 96 KB buffer is taken.
- **Training mode needs a smaller receive buffer.** At 16 KB it frees 80 KB, giving ~130 KB free:
  48 (clip) + 8 (job) + 48 (TLS) ≈ 104 KB, about 25 KB spare. 16 KB holds 0.18 s of photo stream. The loop drains
  it constantly, and nothing is captured during an upload anyway. Try 24 KB if photos tear.
- Measured on the board (2026-12-04): a TLS session peaks at ~72 KB with all 6 public roots, ~62 KB with
  `VM_TRUST_SLIM` (X2 + YE), ~54 KB to the VM, and holds ~47 KB while connected. This core's mbedTLS is built
  with fixed 16 KB in + 16 KB out record buffers (`CONFIG_MBEDTLS_SSL_MAX_CONTENT_LEN 16384`, no dynamic or
  variable-length buffers), and NetworkClientSecure has no max-fragment-length setting, so nothing in the sketch
  can shrink that; only a rebuilt core could.
- So training mode now uses an 8 KB receive buffer (`V2_RX_TRAINING`), and play mode 48 KB, which leaves room for
  its 30 s `/mode` check.
- Each job's task is deleted by `vmJobPoll()` (it used to delete itself, and then its 8 KB stack stayed taken
  until the idle task ran, which it hardly does while loop() streams photos). The download's link and pull token
  are freed after it, and the I2C driver after a flash (`v2fEnd()`). Every job logs `[vm] heap after <job>:
  ... lowest during it ..., job stack spare ...`.
- Play mode opens a TLS session only for the 30 s mode check, and closes it straight after.

**Per throw (2026-12-04).** The upload link is fetched ahead with `vmJobTicket()` (POST /clips `{}`, kept in
`vmTicket`; no size is signed into it, the VM checks the size at /done). `vmJobClip(trigger, &vmTicket)` then only
does the PUT (or POST /clips with size first, when there's no fresh link, and once more if S3 refuses a fetched
link). `vmJobDone(clipId, trigger)` sends POST /clips/<id>/done `{"trigger"}` and then GET /status, as its own
job. training.ino counts the clip as soon as the PUT is through and queues the /done (up to 4, 3 tries each).
- `startLink()` checks the biggest free block before taking the 96 KB buffer. If the `/mode` session left the
  heap split up it takes a smaller one (halving, down to 16 KB) and prints `V2 receive buffer cut to ...`.

## Integration into xiao_bridge (done 2026-11-30)

The steps below were the plan; how each was done follows them. Compiled, not yet run on the board.

1. Copy (or symlink) `vm_client.ino`, `vm_clip.ino`, `vm_client.h`, `vm_ca.h` into `xiao_bridge/`. Near the top
   of `xiao_bridge.ino`, after `#include "secrets.h"`, add:
   ```cpp
   #include "device_secrets.h"   // DEVICE_NAME, DEVICE_KEY, VM_HOST from cloud/setup/new_device_key.sh
   #include "vm_client.h"
   ```
2. `training.ino`: replace the mock `askVmForMode()`:
   ```cpp
   bool askVmForMode() {
     VmModeInfo m;
     vmBegin(DEVICE_KEY, VM_HOST);
     bool train = vmAskMode(&m);   // 8 s max; any failure = play
     vmClose();                    // free the ~45 KB before startLink() takes 96 KB
     if (train) {
       tRound = m.roundSize;
       tCollected = m.collected;
     }
     return train;
   }
   ```
   Delete `MOCK_VM_SAYS_TRAIN`, `MOCK_UPLOAD_MS`, `MOCK_TRAIN_MS` and `MOCK_GOOD_PERCENT`.
3. `startTraining()`: call `clipBegin()`. In `startLink()`, use
   `V2.setRxBufferSize(trainingMode ? 16384 : 98304)`.
4. `loop()`: right after `scanHits(up, n);` add `if (trainingMode) clipFeed(up, n);`. Near `updateStrip()` add
   `vmLoop();`. Or, instead of `clipFeed`, call `clipImageStart/Char/End` and `clipSetScore` from inside
   `scanHits()`. Both ways are shown at the top of `vm_clip.ino`.
5. `trainingMotion()`: when it goes `T_READY` to `T_CLIP`, also call `clipTrigger()`. Remember the trigger:
   `"model"` when it came from `trainingDot()`, else `"motion"`.
6. `trainingStep()`, `T_CLIP` (after `CLIP_AFTER_MS`):
   ```cpp
   if (clipFreeze() && vmJobClip(tTrigger)) { tStep = T_UPLOAD; tStepAt = now; }
   else { clipRelease(); tStep = T_SETTLE; tStepAt = now; }   // nothing to send, or busy: doesn't count
   ```
7. The mock `T_UPLOAD` becomes real. Instead of waiting `MOCK_UPLOAD_MS`:
   ```cpp
   case T_UPLOAD: {
     int err;
     VmJobState s = vmJobPoll(&err);
     if (s == VM_JOB_OK) {
       tCollected = vmLastDone.collected;    // the VM's bar (it never goes back)
       tRound = vmLastDone.roundSize;
       bool roundDone = vmLastDone.training && !tModelTraining;
       tModelTraining = vmLastDone.training;
       tDoneAt = now; tStep = T_SETTLE; tStepAt = now;
       startSong(roundDone ? SND_ROUND : SND_DONE);
     } else if (s == VM_JOB_FAILED) {
       Serial.printf("Training: upload failed (%d, HTTP %d)\n", err, vmLastHttp);
       tStep = T_SETTLE; tStepAt = now;    // the clip is dropped; the bar doesn't move
     }
     break;
   }
   ```
   In `T_SETTLE`, drop the mock "bar full: train" block. The VM starts training itself, and `training: true`
   comes back in `vmLastDone` / `vmLastStatus`.
8. The mock training timer becomes polling:
   - while `tModelTraining`, and no job is running, call `vmJobStatus()` every 10 s.
   - when it's OK, read `vmLastStatus`. Set `tModelTraining = vmLastStatus.training`.
   - when a new `hasResult` round appears, set `tResultGood = resultBetter`, `tResultAt = now`, and play
     `SND_GOOD` or `SND_BAD`.
   - if `hasInstall` and its version isn't one already tried this boot, call `vmJobDownload()`.
   - when that's OK, `vmModel.ready` is set. Flash it with `v2_flasher` (see its README), then
     `vmJobInstalled(vmModel.version, ok, v2fErrName(err))`.
9. Optional: print `vmHeap("...")` after `startLink()` and around the first upload, to replace the estimates
   above with real numbers.

The training mode already in the bridge stays the same (the strip bar, the glimmer, the sounds). Only the
timers are replaced by real calls.

How it was done (`xiao_bridge/training.ino`, `xiao_bridge.ino`):
1. Copied, not symlinked. `device_secrets.h` is included only if it exists (`__has_include`); without it
   `DEVICE_KEY` is empty and `VM_HOST` the placeholder, so the camera plays. `v2_flasher.h` is included next.
2. As written, plus a message when the key or the CA/host is missing. `tRound`/`tCollected` come from `/mode`.
   The training window (`expires_in_s`) is remembered: see 8.
3. As written. `startTraining()` returns false (so play) if the clip buffer can't be had. `startLink()` also has
   the smaller-buffer fallback above.
4. `clipFeed()` (option 1), `vmLoop()` after `updateStrip()`.
5. As written: the trigger is "model" when `trainingDot()` started the clip, else "motion".
6. Different: if another call (a `/status` poll, a download) is still running, the frozen clip waits for it, up
   to 10 s (`CLIP_WAIT_MS`), glimmering, instead of being dropped at once. `clipFreeze()` now also leaves out a
   photo that's half in, so the clip's size can't change after it's sent in `POST /clips`.
7. As written, except the bar-full test is `collected >= round_size` from the `/done` answer (coins), and the bar
   empties at the end of `T_SETTLE`, as the mock did (the VM's next answer starts the new round at 0).
8. As written, plus:
   - one `/status` at startup (before any clip) says which result is old news; only a later new result plays.
   - the jobs run one at a time from `trainingIdle()`, only between clips: flash a downloaded model, report it,
     download an offered one, or poll.
   - each offered version is tried once per boot (download and flash). `POST /installed` is tried 3 times, 10 s
     apart. It's sent for a good flash, and for a failure that's the model's fault (bad file, the V2 didn't boot
     or run it). Download failures and the camera's own flash faults (I2C, page CRC or timeout) are only logged:
     the VM rolls its current model back on any `ok: false` (`REPORT_CAMERA_FAULTS 1` reports them anyway).
   - the flash is a blocking step from `loop()` (`installModel()`): `AT+BREAK` first, the strip fills violet
     through backup / write / check, then `startGame(true)` and `lastFromV2` is set so `watchV2()` doesn't restart
     the V2 straight after.
   - training ends by itself: when `expires_in_s` from `/mode` runs out, or `POST /clips` answers 409 (training
     off) or any call answers 401 (key revoked), no new clips start; once no model is training, the ESP restarts
     and asks `/mode` again, which says play.
Timeouts (changed 2026-11-30 after timing the real VM from NZ: round trip ~0.5 s, fresh TLS ~1.6 s, `/mode` and
`/status` ~2.1 s cold, `/done` ~4.4 s, S3 stalls of ~3 s): `/mode` 8 s in all (`VM_MODE_TIMEOUT_MS`), the other VM
calls 15 s in all (`VM_TIMEOUT_MS`; they run in the background job, so waiting only slows the bar), the S3 PUT 30 s
(`VM_UPLOAD_TIMEOUT_MS`), the model download 120 s. A failed PUT or `/done` drops the clip and the bar doesn't move.
A `/done` that gets no answer (timeout or dropped connection) is asked once more for the same `clip_id`, which the
VM counts once; the photos never go out again under a new `POST /clips`, which would count them twice.

After a review (2026-11-30):
- 401 and 409 from the VM come back as `VM_E_AUTH` / `VM_E_CONFLICT`. Only those end training: a 401 from the
  registry or a 409 from S3 is a plain `VM_E_HTTP` (it used to look the same through `vmLastHttp`).
- `clipFeed()`: inside a boxes list, any character that can't be in one (lost bytes, and with them a `]`) ends the
  list there. Before, the depth never got back to 0 and no photo was ever seen again.
- `clipWatchErrors(&linkErrors)`: a photo during which the bridge counted lost bytes is dropped (a UART overrun
  while flash is erased leaves a JPEG that still starts FF D8). The bridge also starts no clip and ignores motion
  while a model downloads, and `scanHits` leaves those photos out of the motion check.
- each photo takes the box score at its start, kept or not, so a score never lands on a later photo.
- `vmJobClip()` marks the clip as sending before the job starts; the caller releases it after `vmJobPoll()`. The
  job's state is published with release/acquire, so its results are seen whole.
- `vmOpen` splits one timeout between the TCP connect (a third) and the handshake, so `/mode` stays within 8 s
  (plus DNS). The PUT's 30 s now covers sending the body, and a PUT with no answer or a 5xx is sent once more.
  204/304/1xx answers have no body; a 2xx PUT whose body never comes still counts.

9. `vmHeap()` prints: before and after `/mode`, after the clip buffer, after `startLink()`, around the first upload,
   and around a flash.

## What's confirmed and what isn't

Confirmed:
- All of it compiles cleanly with `--warnings all` (the test sketch, its network variant, and the integrated
  bridge; the bridge's remaining warnings are older ones in sound.ino and xiao_bridge.ino).
- The clip.bin layout, the API paths and fields match CONTRACT.md and `cloud/api/opencorn_api/device_app.py` as of
  2026-11-30: field names, 512 KB, `size` signed into the PUT as Content-Length, 409 when training is off.
- The model download (registry.hippius.com blob URL + pull token) answers 200 with the file and no redirect
  (checked from the Mac with the token, 2026-11-30).
- The certificate issuers were checked in public CT logs on crt.sh, not by connecting to Hippius:
  - s3.hippius.com is on Let's Encrypt **YE1** (cert valid 2026-09-21 to 2026-12-20).
  - registry.hippius.com and hub.hippius.com have no unexpired cert of their own logged. They're presumably under
    `*.hippius.com`, which has had both Let's Encrypt **YE2** and Google Trust Services **WE1** certs.
  - `*.cdn.hippius.com` is on LE YE2.
  - So the bundle is: ISRG Root X1 + X2, GTS Root R1 + R4 (all four from the macOS system root store, with
    standard SHA-256 fingerprints), plus ISRG Root YE + YR (from letsencrypt.org/certs/gen-y/; YR's fingerprint
    was also found on crt.sh).
  - Let's Encrypt's default chain is YE1/YE2 -> Root YE -> X2 -> X1, so X1/X2 alone would do. YE/YR are there
    for servers that send the short chain. `VM_TRUST_GEN_Y 0` drops them to save ~2.5 KB.
- This core's mbedTLS doesn't check certificate dates (`MBEDTLS_HAVE_TIME_DATE` is off), so no clock or SNTP is
  needed. The flip side is that an expired cert is accepted.

Unverified, needs the board and the network:
- the TLS handshakes really pass with these roots (`VM_TEST_NETWORK 1`)
- the heap numbers
- keep-alive behaviour against the VM's server
- that S3 accepts the PUT with `Content-Type: application/octet-stream` (if the VM signs the URL without a
  content type, an extra unsigned header is normally fine)
- that Hippius S3 takes a PUT whose link has Content-Length signed in (`VM_SEND_CLIP_SIZE`; the VM's own tests
  check the link, not Hippius). If uploads come back HTTP 403, set it to 0.
- that the 8 KB job stack is enough for the handshakes (a stack overflow would show as a panic naming task "vm").

Assumed:
- in each V2 result, `"boxes"` comes before `"image"`, as in the bridge's comment. If it's the other way round,
  each score lands on the next photo.

The offline test hasn't been run on the board yet: no uploads were allowed this session.

## Test order on the board (when it's free)

1. Upload `vm_client_test` as it is (offline). It must end in `PASSED`. It checks:
   - decoding and scores
   - the 0.25 s / 0.5 s windows at 20 photos a second
   - clip.bin parses back with the right Content-Length
   - a full buffer stops cleanly, and long watching keeps compacting
   - URL and host rules
   Note the heap lines.
2. Later, with Hippius and VM calls allowed:
   - copy `vm_client_test/test_secrets.example.h` to `test_secrets.h` and fill in `TEST_WIFI_SSID`, `TEST_WIFI_PASSWORD` and `TEST_DEVICE_KEY`
     (it's gitignored).
   - set `VM_TEST_NETWORK 1`.
   - it calls `/mode` and `/status`, and opens one verified TLS session each to s3.hippius.com and
     registry.hippius.com. The sketch doesn't include device_secrets.h, so `VM_HOST` is the placeholder and the VM
     part fails closed (that's expected); the S3 and registry parts test the public roots.
3. Then the integrated bridge: `training/RUNBOOK.md`, "Training mode", has the steps and what the serial log
   should say at each.
