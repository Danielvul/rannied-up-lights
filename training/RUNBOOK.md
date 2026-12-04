# Runbook: connect, change, deploy (no internet needed)

Every command here runs from this folder. Open a terminal and start with:

```bash
cd ~/Documents/Code/OpenCorn/rannied-up-lights/training
```

## What needs internet

| Job | Without internet? |
|---|---|
| Live camera, recording, Review page | Works |
| Change and flash the ESP code | Works |
| Train a dot model at the default size, flash it to the V2 | Works |
| Rebuild the V2 firmware | Works, as long as `v2_firmware/work/` stays in place |
| AI labelling (SayGM) | **Needs internet.** Clips still save; label them later (see Recording) |
| Training mode (clips up to the VM, new models down) | **Needs internet.** Without it the camera just plays |
| Installing anything new (Python packages, Arduino libraries) | **Needs internet** |
| `git push`, opening a PR | **Needs internet.** `git commit` works |

## Which board is plugged in

```bash
ls /dev/cu.usbmodem*
```

| Port | Board |
|---|---|
| `/dev/cu.usbmodem5B421370831` | V2 (AI camera board), its own USB-C |
| `/dev/cu.usbmodem1101` | ESP, its own USB-C (the number can change with the USB port) |

`no matches found` means nothing is plugged in, or the cable only carries power.

**Power:** use one supply at a time. Unplug the power bank before plugging the ESP's USB-C into the Mac, and the other way round. The V2's USB doesn't power the ESP. The Mac's USB is the weakest supply, so run the real thing from the power bank.

## Connect to the camera

The viewer page is always <http://localhost:8765>. Ctrl+C stops the viewer. Only one program can use the camera at a time.

### Over USB (simplest, needs no network)

Plug in the V2's USB-C. Keep the ESP off.

```bash
.venv/bin/python viewer.py --port /dev/cu.usbmodem5B421370831 --model-name OpenGlass --target "glass of water"
```

### Over WiFi, on a router

The Mac and ESP must be on the same WiFi. A router with no internet is fine.

```bash
.venv/bin/python viewer.py --port socket://boardcam.local:3333 --model-name OpenGlass --target "glass of water"
```

If `boardcam.local` isn't found, use the IP address, last seen as `192.168.1.105`. `tools/esp_log.py` prints the current one.

### Over WiFi, with no router

At startup the ESP scans, then tries the networks saved from its setup page (newest first, up to 3), then the one in `xiao_bridge/secrets.h`. One that isn't in range is skipped; each try gives up after 15 seconds. If none joins, it starts its own network called **BoardCam**. The password is `AP_PASSWORD` in that file. Join BoardCam from the Mac, then:

```bash
.venv/bin/python viewer.py --port socket://192.168.4.1:3333 --model-name OpenGlass --target "glass of water"
```

To move the camera to another WiFi without reflashing: join BoardCam from a phone, open <http://192.168.4.1>, pick the network, type its password and press "Save and restart". A wrong password just brings BoardCam back. The page only exists while BoardCam is up. More: `esp_modules/wifi_setup/README.md`.

### If the viewer says "No route to host"

macOS is blocking Python from the local network, even if `ping` works.

1. Go to **System Settings → Privacy & Security → Local Network**. Turn on Python and the app you're running the terminal in. If they're already on, turn them off and on again.
2. Restart the viewer.

If that doesn't help, use the tunnel. It goes through `nc`, which macOS may still allow. Run it in a second terminal:

```bash
python3 tools/esp_tunnel.py 192.168.1.105
```

Then start the viewer through it:

```bash
.venv/bin/python viewer.py --port socket://127.0.0.1:3334 --model-name OpenGlass --target "glass of water"
```

The tunnel didn't work from every terminal when tested. If it connects and drops over and over, try Terminal.app, or use USB.

## Check the boards

Is the ESP on the network?

```bash
ping -c 3 boardcam.local
```

Is the V2 answering through the ESP? Stop the viewer first, because a new connection replaces the old one:

```bash
python3 tools/v2_check.py
```

Read the ESP's own log, with its USB-C in the Mac. This restarts the ESP:

```bash
.venv/bin/python tools/esp_log.py
```

| Log line | Meaning |
|---|---|
| `Wiring check: ... looks right` | The V2 is powered and its output reaches the ESP on D7 |
| `no signal on either pin` | The V2 isn't powered or booted, or the D7 link is broken |
| `bytes to V2` climbing, `from V2: 0` | Commands went out and nothing came back: suspect D6 |
| `from V2` climbing | The link works |
| `V2 found: ring white` / `V2 lost: ring red` | The ring changed colour |

## Change and flash the ESP

The code is `xiao_bridge/xiao_bridge.ino`. WiFi settings are in `xiao_bridge/secrets.h`, and the camera's VM settings (`DEVICE_NAME`, `DEVICE_KEY`, `VM_HOST`) in `xiao_bridge/device_secrets.h`, made by `cloud/setup/new_device_key.sh`. Git ignores both. Templates showing what goes in them: `xiao_bridge/secrets.example.h` (copy to `secrets.h` and fill in) and `xiao_bridge/device_secrets.example.h` (don't copy it: run the script, which makes a fresh key). Without `device_secrets.h` it still builds, and the camera always plays.

The VM, flasher and WiFi-setup code in `xiao_bridge/` (`vm_client.ino`, `vm_clip.ino`, `vm_client.h`, `vm_ca.h`, `v2_flasher.ino`, `v2_flasher.h`, `wifi_setup.ino`) are copies from `esp_modules/`. Change them there, copy them over, and check with `cmp esp_modules/vm_client/vm_client.ino xiao_bridge/vm_client.ino` (no output = same).

1. Edit the code.
2. Check it compiles (default partitions; it uses about 97% of the 1.25 MB app space):
   ```bash
   arduino-cli compile -b esp32:esp32:XIAO_ESP32C3 --warnings all xiao_bridge
   ```
   The last lines should say `Sketch uses 1274xxx bytes (97%)`. The only warnings are old ones in `sound.ino` and `xiao_bridge.ino` (`volatile`, `%u`).
3. Unplug the power bank and plug the ESP's USB-C into the Mac.
4. Flash it, using the port from `ls /dev/cu.usbmodem*`:
   ```bash
   arduino-cli compile --upload -b esp32:esp32:XIAO_ESP32C3 -p /dev/cu.usbmodem1101 xiao_bridge
   ```
   If a later change says `Sketch too big`, add `--board-options PartitionScheme=no_ota` to both commands (2 MB for the app; the camera doesn't use OTA). Saved WiFi networks survive the switch. Once switched, always pass it.
5. Check it started:
   ```bash
   .venv/bin/python tools/esp_log.py
   ```

### Main LED strip

The code is `xiao_bridge/strip.ino`, ported from `leds.ino`. It plays the red comet until a hit, then the full win sequence of about 9.5 seconds. Change `LED_COUNT`, `BRIGHTNESS_ATTRACT` and `BRIGHTNESS_WIN` at the top of that file. Power the strip from the power board, not through the ESP, and share its ground.

### Speaker

The code is `xiao_bridge/sound.ino`, ported from `leds.ino`. A small synth plays slot machine bells and coins through the ESP's I2S hardware, in its own task. Each win scene plays its part of the jackpot once, and the ESP beeps once when it finishes starting up. The sounds are the `JACKPOT_` lists at the top of that file: each line is `{note, milliseconds until the next step}`, `COIN` is a clink, and every list ends with `{0, 0}`. Raise `VOLUME` for more loudness, or `BELL_RING` for longer ringing. The speaker is a Jaycar XC3744: S goes to D1, plus power and ground. Turn its trimpot to set the volume. It's rated for 5 V. If the ESP restarts when a win starts on 3.3 V, move its power to 5 V.

### Training mode

The code is `xiao_bridge/training.ino`, with `vm_client.ino` (the calls to the VM, in the background) and `v2_flasher.ino` (writes a new model into the V2). The cloud side is `cloud/CONTRACT.md`. At startup the ESP asks the VM `GET /mode`, once. Training only if the VM clearly says train: no internet, no `device_secrets.h`, a revoked key, no answer within 8 seconds or any error means play. Play mode is unchanged.

Turn training on in the portal (`cloud/setup/portal.sh`). No restart needed: in play mode the ESP asks the VM every 30 seconds (in the background, and not while a laptop viewer is connected), and within about 30 seconds it beeps and restarts itself into training mode. Stop training in the portal as before. When the VM's training time runs out, or it says training is off, the camera stops taking clips, lets a model that's still training finish and install, then restarts by itself and plays.

- Blue bar: one section per clip in the round (the VM says how many: `round_new`, then `round_improve`). It fills from the left as you look at it (`STRIP_REVERSED 1` in `training.ino`, because LED 0 is at the right end; set 0 if the strip is turned round). The next section pulses.
- Rising two notes (a question) and a smooth wave of light running along the whole strip, the same way the bar fills: a clip is being captured and sent to Hippius S3. White means motion only; gold (the whole strip turns gold, also over the blue) means the board's model saw a bag in it. A throw that makes no sound wasn't caught.
- Falling notes back home (the answer) and a short flash: the clip is on S3 and counted. The shimmer lasts about 2.5-3.5 seconds a throw: half a second of recording plus the upload, whose link was fetched ahead. The VM confirms the clip in the background a few seconds later (`/done`), and the next throw can be caught straight away. If the VM counts differently the bar is corrected forward, never back within a round. A full bar plays coins; the VM then trains a model (a violet wave behind the bar) while the next round collects.
- Green sparkle and fanfare: the new model is better. Red glow and dun dun dun: it's worse.
- A better model then downloads in the background, and the strip fills violet for about a minute while it's written into the V2. Falling notes: it's in. Dun dun dun: it didn't go in, or didn't load. Then the ESP writes back the previous good model it keeps (a copy of the last model that installed and ran); before the first good install there is none, and the V2 may be left without a working model until you flash one over its USB (see "Train a model and flash it to the V2"). The V2's flash is never read: that doesn't work over I2C on this board. The ESP tells the VM (`POST /installed`) when it worked, and when the model itself was at fault (the VM then drops it). A failure on the camera's side (I2C, page CRC or timeout) is only logged, unless `REPORT_CAMERA_FAULTS` is 1.
- The ring stays white (it lights the photos), or red when the V2 isn't answering, and then training pauses. If the V2 stays silent for 15 seconds the ESP restarts it.

Settings at the top of `training.ino`: `INSTALL_MODELS` (1 = flash better models into the V2, 0 = just show the result), `STATUS_EVERY_MS`, `MOTION_PERMILLE`, `MOTION_NOISE_FACTOR`, `CLIP_AFTER_MS`, `STRIP_REVERSED`. In `vm_client.h`: `VM_SEND_CLIP_SIZE` (set 0 if every upload fails with HTTP 403).

How motion is decided: every photo's size is compared with the empty scene's usual size. While nothing moves the ESP also learns how much the size normally wobbles (paper moving in the wind, light flicker). A photo counts as motion when its size changes by more than 1% (`MOTION_PERMILLE`) and by more than 3 times that normal wobble (`MOTION_NOISE_FACTOR`). One photo is enough, so a fast bag isn't missed. The board's model seeing a bag always starts a clip, wobble or not. Each motion clip logs `Training: motion, size change 4.2%, normal wobble 0.6% (needs 1.8%)`: if the wind keeps starting clips, raise `MOTION_NOISE_FACTOR` above the wobble those lines show; if real throws are missed, lower it.

What the ESP log (`tools/esp_log.py`, or any serial monitor at 115200) should show after a start, in training mode:

```
WiFi scan: 7 networks nearby
Joining <your WiFi>....
Connected. IP 192.168.1.105
[vm] heap before /mode: free ..., biggest block ..., lowest ever ...
[vm] mode: train (from the VM, 2100 ms)
[vm] heap after /mode: ...
Mode from the VM: training, goal improve, 3 of 25 clips, 10500 s left
[vm] heap clip buffer allocated: ...
Training mode: 3 of 25 clips in this round
Wiring check: ... looks right (V2 TXD on the RX pin)
Link: serial to the V2 at 921600 baud
[vm] heap after startLink: ...
Bridge ready on port 3333 ...
V2 found: ring white
Training: VM status: 3 of 25 clips, no model training, last result v4, nothing to install
Training mode: V2 running the model, with photos
```

and for each throw (the shimmer runs from the first line to `is up`):

```
Training: motion, size change 4.2%, normal wobble 0.6% (needs 1.8%)
[vm] heap before upload: free ..., biggest block ..., lowest ever ...
Training: uploading 11 photos, 44811 bytes (link fetched ahead)
[vm] upload 44811 bytes, 11 photos: ok (HTTP 200, 2000 ms)
[vm] heap after upload: free ..., biggest block ..., lowest during it ..., job stack spare ...
Training: clip 4 of 25 is up, the VM confirms it in the background
[vm] heap before /done: ...
[vm] /done for 20261204-031502-123: the VM has 4 of 25
[vm] heap after /done: ...
[vm] heap before link: ...
Training: next upload link ready (20261204-031509-456)
[vm] heap after link: ...
```

At the start of training mode the first link is fetched the same way (`Training: next upload link ready`). A link older than 8 minutes is fetched again. If a throw comes while there's no link yet, it says `(asking for a link first)` and takes about 2 seconds longer.

In play mode the start says `[vm] mode: play (from the VM, ...)` (or `(failed, so play, ...)` with no VM) and then `Game mode: V2 running the model`, as before. About 30 seconds later: `[vm] heap before the first play-mode check`, `[vm] heap after the first play-mode check` and `[vm] play-mode check: play (...)`. Write down the `[vm] heap` lines from the first start: they replace the estimates in `esp_modules/vm_client/README.md`. In training mode an upload needs about 70,000 free (a TLS session peaks at ~62 KB, plus the job's 8 KB stack), with a `biggest block` of at least about 20,000. `lowest during it` in the `heap after upload` line is the margin that was left: under about 10,000 is too close.

| Log line | Meaning |
|---|---|
| `[vm] no device key (device_secrets.h), so play` | `device_secrets.h` is missing or its key isn't 64 hex characters |
| `[vm] TLS to ... failed: ...` | No internet, wrong `VM_HOST`, or the VM's certificate isn't from the OpenCorn CA |
| `[vm] GET /mode: HTTP 401 ...` | The VM doesn't know this key: `cloud/setup/new_device_key.sh` |
| `Training: upload failed (-4, HTTP 403)` | S3 refused the upload: try `VM_SEND_CLIP_SIZE 0` |
| `Training: upload failed (-8, ...)` | Out of memory: send the `[vm] heap` lines |
| `Training: upload failed (-3, ...)` | Timed out (the VM gets 15 s a call, S3 30 s): slow internet or Hippius. The clip is dropped, the bar doesn't move |
| `[vm] /done for ... got no answer, asking once more` | Normal now and then: the VM counts that clip once |
| `[vm] play-mode check: play (3000 ms), asking every 30 s` | Play mode, 30 s after the start: the VM was asked and said play. Printed once (and again after failures) |
| `[vm] training was turned on in the portal: restarting into training mode` | The 30 s check saw training on: a beep, then the ESP restarts and comes up in training mode |
| `[vm] play-mode check failed (...): still playing, trying again` | No internet or the VM didn't answer: the camera keeps playing and asks again every 30 s |
| `V2 receive buffer cut to ... bytes` | Memory was split up after `/mode`; the camera still works, with less slack for WiFi hiccups |
| `[v2f] ACK 5 ms after the reset, ISP on, control word reads back 0288208f` | Normal start of a model write: the V2 is reset and caught in its ISP window |
| `[v2f] no ACK from 0x28 ...` or `expected 0288208f: the ISP engine didn't take it` | Nothing was written; the V2 boots its old model. Check D3/D4/D5 and send the log |
| `[v2f] CRC error at ...` or `page program timeout` | The write failed partway. The previous good model goes back if there is one; otherwise flash the V2 over its USB |
| `Training: flashing ... took 25 s: ok (...)` | The new model is in and running, and kept on the ESP as the previous good model |
| `A model write into the V2 was cut off: putting the previous model back` | The power went during a flash. The ESP writes its previous good model back before anything else; `Previous model back: ok, it runs` means done. If it says `I2C error`, it tries again at the next start. `No previous model on the ESP` means flash the V2 over its USB |
| `Training: motion, size change 4.2%, normal wobble 0.6% (needs 1.8%)` | A clip started from motion. Compare the change with the wobble to tune `MOTION_NOISE_FACTOR` |
| `[vm] heap after upload: free ..., lowest during it ..., job stack spare ...` | After every network job: how close it came to running out (below about 10,000 is too close) |
| `Training: the VM counts more: bar 4 -> 5 of 25` / `the VM counts 3 of 25, the bar shows 4: keeping the bar` | The VM's `/done` answer differed from the bar (another camera, a clip the VM didn't take). The bar only moves forward within a round |
| `Training: /done for ... failed (...), trying again in 20 s` / `giving up; the bar stays` | The VM didn't confirm a clip (3 tries). The clip is on S3; the VM counts it when it restarts |
| `Training: couldn't fetch the next upload link (...)` | The next throw asks for its link itself (2 seconds slower); fetching is tried again after 10 s |
| `Training: over for 30 minutes, restarting to play` | Training time ran out but the VM still said a model was training: the ESP gave up waiting |

#### First time on the board, in this order

The ESP and the V2 are both needed, plus WiFi with internet for steps 3-6. Each sketch is flashed the same way as the bridge (`arduino-cli compile --upload -b esp32:esp32:XIAO_ESP32C3 -p /dev/cu.usbmodem1101 <folder>`), then watched with `tools/esp_log.py`.

1. `esp_modules/vm_client/vm_client_test` (offline, nothing leaves the board). Ends with `PASSED: 0 failure(s)`.
2. `esp_modules/v2_flasher/readback_test` was run on 2026-12-04: 0x28 ACKs, but the V2's flash reads all 00 over I2C. So the flasher never reads it; nothing more to do with this sketch.
3. `esp_modules/v2_flasher/write_test`: writes a real model, the same way the bridge will: it resets the V2 and writes in the moment straight after (the only time its flash engine takes pages; while the V2 runs its model it doesn't). If the V2 then has no working model, flash one over its USB (see "Train a model and flash it to the V2").
   1. Make its model file (git ignores it): `python3 tools/model_to_header.py <path to model_vela.tflite>`. It prints the size and SHA-256 and writes `esp_modules/v2_flasher/write_test/model_data.h`.
   2. Uncomment `#define I_UNDERSTAND_THIS_WRITES` in `write_test.ino`, flash it, watch the log. Expect `2. File checks ...: ok`, `3. I2C 0x28: ACK`, `4. V2 answers AT+ID?: yes`, `[v2f] ACK 5 ms after the reset, ISP on, control word reads back 0288208f`, `[v2f] wrote 184 pages at 0x400000 in ~2500 ms: ok`, `Result after ... ms: ok` and `test run code 0 (ok 1) ... kept on the ESP 1`. The full expected log is in `esp_modules/v2_flasher/README.md`.
   3. Run it once more (reset the ESP): step 5 should now say `Previous good model stored on this ESP: yes`. Comment the define out again afterwards.
   4. Optional power-cut check: start `write_test` again and pull the ESP's power while it prints `write` progress. Flash the bridge and start it: the log should say `A model write into the V2 was cut off: putting the previous model back`, then `Previous model back: ok, it runs`.
   The kept copy stays on the ESP when the bridge is flashed afterwards (same partitions), so the bridge can put it back if its first install fails.
4. The bridge, with training off in the portal: the log shows `[vm] mode: play (from the VM, ...)`. Throw a bag: the win plays as before. This proves the TLS to the VM, the device key and play mode.
5. Turn training on in the portal and wait up to 30 seconds: `[vm] training was turned on in the portal: restarting into training mode`, then the training start above. Throw once: `clip N of M is up`, and the portal shows the clip. Note the heap lines.
6. Fill the bar (or lower `round_improve` in the portal). Coins, then the violet wave. About 15 minutes later: the fanfare (or dun dun dun). If it was better, `downloading model ...`, `downloaded and checked`, the violet fill, then `flashing ... ok`, and `telling the VM about model ...: done`. The portal shows the install.
7. Turn training off in the portal. The next throw gets `the VM says training is off`, and the ESP restarts into play (or it does so by itself when the time runs out).

### LED ring settings

These are at the top of `xiao_bridge.ino`:

| Setting | Now | Does |
|---|---|---|
| `RING_PIN` | `D0` | Ring data wire |
| `RING_LEDS` | `24` | Number of LEDs |
| `RING_BRIGHTNESS` | `76` | Steady white, out of 255 (about 30%) |
| `V2_ASK_MS` | `1500` | Quiet for this long (ms): the ESP asks if the V2 is there |
| `V2_LOST_MS` | `5000` | No reply for this long (ms): the ring turns red |
| `HIT_SCORE` | `70` | How sure the V2 must be of a dot, out of 100. Also set in `viewer.py` |
| `HIT_FRAMES` | `1` | Frames in a row with a dot before it counts as a hit. Also set in `viewer.py`. Raise this if it fires with no bag |
| `HIT_COOLDOWN_MS` | `3000` | After a hit, ignore dots for this long (ms) |

**Hits:** with no laptop connected, the ESP starts the model on the V2 at full speed and watches its results. A hit plays the strip's win sequence, and the ring matches each scene with whole-ring colours and flashes (`ringScene` in `strip.ino`), then goes back to its status colour. The ESP's log shows `HIT` and `Game mode: V2 running the model`. With the viewer connected, press **Game mode** above the feed: the model runs at full speed and the page counts hits, but there's no live picture and Record is off. The viewer starts in Game mode: press the button to turn it off for the live picture and recording. The boards go straight into game mode whenever no laptop is connected.

**The ring is the status light:**

| Ring | Meaning |
|---|---|
| Red | The ESP can't reach the V2. It's red from start-up until the V2 first answers |
| White | The V2 is answering. This is also the night light |

The ring draws up to about 1.4 A at full white, so power it from the power bank or terminal block, not through the ESP.

## Rebuild and flash the V2 firmware

You only need this to change the camera firmware. Models are separate (next section). The ready-made image is `v2_firmware/images/fast-640.img`.

To rebuild after changing a patch:

```bash
v2_firmware/build.sh
```

Don't delete `v2_firmware/work/`: the build would then need internet to download it all again.

To flash, stop the viewer, unplug the ESP's power, and plug in the V2's USB-C. The board resets itself:

```bash
.venv/bin/python v2_firmware/flash.py /dev/cu.usbmodem5B421370831 v2_firmware/images/fast-640.img
```

Use `fast-640.img`. `fast-640-spi.img` is experimental and can stop the ESP booting. If flashing goes badly, wait a few seconds and run the same command again.

## Recording and labels

1. Start the viewer, with `--model-name` and `--target` set for the run:
   ```bash
   .venv/bin/python viewer.py --port socket://boardcam.local:3333 --model-name opencorn-night --target "cornhole bean bag"
   ```
   Use `opencorn-day` for daylight. The labellers' camera description is `CAMERA_NOTES` in `autobox.py`.

   **The white paper matters.** On `opencorn` runs, the AIs are told only bags in the paper count. That rule is in the prompt, so it's only as good as they follow it. Check clips in Review.
2. Press **R** on the live page. It records the next second and shows you the frames.
3. Press **S** to send them to the AIs, or **D** to discard them. Nothing is saved until you send, and pressing **R** again drops the clip and records a new one. After you send, the AIs label it in the background, so you can record straight away. The clip appears in Review when its labels are done. Keep the viewer running until then.
4. Check labels at <http://localhost:8765/review>.

Clips save to `dataset/<model>-cycle-NN/<timestamp>/`.

**With no internet,** the frames still save, but the labels will fail. When you're back online, label a clip with:

```bash
.venv/bin/python tools/relabel_clip.py dataset/OpenGlass-cycle-01/20261104-104406 --force
```

Swap in your clip's folder name. `--force` replaces the failed `boxes.json`.

## Train a model and flash it to the V2

Train from your reviewed clips. You need at least a few clips, including some with nothing in them. Whole clips are held back for testing.

```bash
.venv-train/bin/python train/train_fomo.py --model-name OpenGlass
```

It holds back the newest clips as its test. Add `--test 001858,002116` (the end of each clip's name) to choose them yourself, and keep a mix of drops, hands and empty clips. It prints the flash command when it finishes, and the model lands in `train/models/`. To train one model on day and night together, use `--model-name opencorn-night,opencorn-day`. Stay on the default `--imgsz 160` offline: other sizes need a download.

To flash it, stop the viewer, unplug the ESP's power, and plug in the V2's USB-C:

```bash
.venv/bin/python v2_firmware/flash.py /dev/cu.usbmodem5B421370831 --model train/models/NAME_vela.tflite
```

Swap `NAME` for the real file name. Firmware and model are separate, so flashing one leaves the other alone.

To see it working, tick **Model boxes (on-board)** on the live page. The viewer always starts with this off. Detection runs at about 45 fps when no photos are being sent, and at the photo rate (about 20 fps) on the live page.

## Saving your work

`git commit` works offline. Push when you're back online.

```bash
git status
```

```bash
git add -A && git commit -m "Say what changed"
```

```bash
git push
```

The branch is `training-camera-pipeline`, and the PR is <https://github.com/Danielvul/rannied-up-lights/pull/1>. `xiao_bridge/secrets.h` is ignored by git; keep it that way.

## Pins (ESP stacked on the V2)

| ESP pin | Job |
|---|---|
| 5V, GND | Power |
| D6 | ESP → V2 RXD (commands) |
| D7 | V2 TXD → ESP (camera data) |
| D3 | Resets the V2 at ESP start |
| D0 | LED ring data. Also joins the V2's PA0, so it can't be used with the SPI link |
| D2 | Main LED strip data (120 LEDs) |
| D1 | Speaker signal (XC3744 S). Also joins the V2's PB11, so it can't be used with the SPI link |
| D4, D5 | I2C to the V2 (SDA, SCL): only used to write a new model into its flash (`v2_flasher.ino`, address 0x28) |

The ESP's signal pins are **3.3 V**. A 5 V Arduino needs a level shifter (Jaycar XC4486), plus a shared ground.

## Cloud (Hippius VM)

First-time setup of Hippius, the VM and the DNS: `cloud/setup/SETUP.md`. Rebuilding or deleting the VM:
`cloud/setup/TEARDOWN.md`. Open the portal: `cloud/setup/portal.sh` (needs internet). Security check:
`cloud/setup/vm_check.sh` (logins, failed attempts, bans, updates, audited changes). The VM is
<VM_IP>; it installs security updates by itself.

Update the code on the VM after a change (run the tests first: `.venv/bin/python -m pytest -q` in `cloud/api` and
in `cloud/pipeline`):

```bash
cloud/setup/deploy.sh
```

It copies `training/`, installs packages and restarts the services; secrets, certificates and hardening stay as
they are. While a model is training, restart only the API and portal so the training keeps going:
`ONLY="api portal" cloud/setup/deploy.sh`.

The portal's **Live** tab shows the whole loop as it runs: the camera's last call, the round's bar, the labeller
(clip, frame, queue), the trainer (stage, pass N of M, loss, last lines), the test result against the current
model, what each camera has installed, and an activity feed. **Settings** holds the goal, round sizes and models.

Test the loop without the board (a pretend camera on the Mac, against the real VM):

```bash
cloud/setup/sim_camera.py add
```

Add the printed hash in the portal (Cameras), turn training on, then:

```bash
cloud/setup/sim_camera.py upload dataset/opencorn-night-cycle-01/<recording> ...
```

```bash
cloud/setup/sim_camera.py follow
```

`follow` polls like the camera and downloads, checks and reports any model it's offered (it doesn't flash).
Its clips count in the real rounds.

If a model's test result looks wrong (for example "bags 0 vs 0"), test it again on the VM and fix its record:
`cloud/pipeline/tools/retest.py v6` prints the new result; `--apply` saves it and, if that model is current but
not better, rolls back to the one it was compared with (see the tool's top comment for the exact command).

## Faults

| You see | Likely cause | Fix |
|---|---|---|
| Ring red, or page says "no reply from the camera" | The V2 isn't answering | Restart the power, then run `tools/v2_check.py` |
| ESP on WiFi, V2 LED on, V2 silent | The D6 link has slipped: it has dropped out several times | Power off and meter ESP D6 to V2 RXD on continuity. No beep: reseat, or solder a thin wire across |
| Picture freezes when you touch the boards | Loose joint | Press and tap to find it, then solder |
| "No route to host" | macOS Local Network block | See "If the viewer says No route to host" above |
| "camera failed to start: check the ribbon" | Camera ribbon | Reseat it, with the latch closed |
| Port "Address already in use" | Another viewer is running | Stop it with Ctrl+C. To find it: `lsof -nP -iTCP:8765 -sTCP:LISTEN` |
| Picture nearly black, about 30 fps | Too dark | Add light, or raise `RING_BRIGHTNESS` |
| Blurry, "lens may be smudged" | Lens dirty, out of focus, or something right up against it | Wipe it, then turn the lens to focus |
| Labels fail on a clip | No internet, or SayGM is down | Run `tools/relabel_clip.py` later |

**Meter (UT61E+):** black lead in COM, red in the VΩ socket. Turn the dial to Ω •))) and press SELECT until •))) shows. Keep the power off. A beep means connected, and `OL` means not.
