# v2_flasher: put a model into the V2's flash from the XIAO

Writes a Vela model to the Grove Vision AI V2's flash at offset 0x400000 (SSCMA model 1). It goes over the WE2
chip's I2C-to-AHB back door: I2C address 0x28, XIAO D4 = SDA, D5 = SCL. That address ACKs even while the V2 app
runs. After writing it resets the V2 (D3), checks the model loads (AT+INVOKE on the D6/D7 UART at 921600), and
if it doesn't, writes back the previous good model kept on the ESP (if there is one). It **never reads the V2's
flash**: on this board reads through the XIP window come back all zeros (readback_test, 2026-12-04), so the
2026-12-04 design writes "raw", checked by the ISP engine's own per-page CRC. It has two test sketches, and it's
wired into `xiao_bridge`'s training mode. `xiao_bridge/` holds copies of `v2_flasher.ino` and `v2_flasher.h`: change them here,
then copy them over.

| File | What |
|---|---|
| `v2_flasher.h` | settings, register map, hard limits, types, list of calls. The sketch includes it near the top |
| `v2_flasher.ino` | the tab |
| `readback_test/` | **read-only** diagnostic: reads 0x400000 and prints it. Built with `V2F_READ_ONLY 1`. On this board it reads all 00 |
| `write_test/` | writes the model in `model_data.h` (made by `tools/model_to_header.py`, not in git), only with `#define I_UNDERSTAND_THIS_WRITES` |

Both test sketches symlink `v2_flasher.ino` and `v2_flasher.h` from this folder.

## Where the protocol comes from

- **Seeed `we2_iic_bootloader_recover`** (`ep2_isp_i2c.cpp`, also in
  `~/Documents/Arduino/libraries/Seeed_Arduino_SSCMA/examples/`). This is the I2C protocol, followed exactly:
  - registers 0x00-0x03 hold the AHB address, 0x04-0x07 the write data, 0x08-0x0B the read data.
  - register 0x0C is the command (1 = write the word, 0 = read it). Register 0x0F reads 0 when the access is done.
  - `D8 = 0x03` turns ISP mode on, `D8 = 0x00` turns it off.
  - the ISP control word 0x0288208F is written to 0x51010000.
  - each page is one I2C write: `0xFA` + 4-byte address (0x38000000 + flash offset) + 256 bytes.
  - after each page, the page-done counter at 0x51010040 is polled. Its top nibble 1 or 3 flags a CRC problem;
    then the CRCs at +0x04 and +0x08 are compared, and +0x30 is read to clear it.
- **Seeed `sscma_client_flasher_we2_spi.c`**: the same engine over SPI. It writes models at 0x400000. It shows
  the boot magic sits at 16 MB - 4 KB (0xFFF000), and is only cleared when firmware is flashed at offset 0.
- **Himax `swdflash.py`** (in `v2_firmware/work/sscma-example-we2/swd_debugging/`):
  - the control word is "sector erase" mode (0x0288208B + clock bits). So the engine **erases each 4 KB sector by
    itself** as pages arrive. That's why neither Seeed tool erases explicitly, and why writes start on a sector.
  - 0x028820BB is "erase ALL". A `static_assert` makes sure that word can never be built.
  - flash is read through the XIP window at **0x3A000000** + offset.
- **SSCMA-Micro `el_flash_we2.cpp`**: the models partition is 0x400000 + 0xA00000. Model 1 is the first file
  with "TFL3" at bytes 4-7, found on a 1 KB step.

## Safety

- **Hard guard**:
  - `v2fGuard()` refuses any range that isn't 4 KB aligned, starts below 0x400000, or runs past 0xE00000 (the
    end of the model area). It's written so it can't overflow.
  - every single page is checked again right before it goes out (`v2fPageAllowed`).
  - the boot magic (0xFFF000) and everything below 0x400000 can't be reached.
  - the only bus word ever written is the ISP control register, with one fixed value (sector-erase mode). A
    `static_assert` makes sure the "erase ALL" word can never be built.
  - `v2fFlashModel` only writes at 0x400000.
- **Read-only build** (`V2F_READ_ONLY 1`): the write functions aren't compiled. `nm` on the readback_test ELF
  shows no `v2fWrite`, `v2fSendPage` or `v2fFlashModel`.
- **The file, before the V2 is touched** (`v2fCheckModel`, on the ESP's own copy, streamed in 1 KB pieces):
  "TFL3" at bytes 4-7, size 16 B to 704 KB, Vela's `ethos-u` op inside, and the SHA-256 the VM (or
  `model_data.h`) gave.
- **The write** (`v2fWrite`), as Seeed's `we2_iic_bootloader_recover` does it:
  - **reset first**: D3 low 50 ms, released, then poll until 0x28 ACKs (up to 500 ms; 4-5 ms on the board; it
    doesn't ACK while held in reset), then at once ISP mode on (`D8 = 0x03`) and the control word. The engine only
    programs pages in this window: with the app running it takes the control word but never finishes a page.
    So no `AT+BREAK` is needed.
  - the control word must read back exactly `0288208f` (`V2F_CHECK_READS`), or nothing is written
    (`V2F_E_NO_READS`). The value is always logged.
  - each 256-byte page, then the page-done counter (0x51010040) until it reaches this page. Its top nibble 1 or 3
    flags a CRC problem: the write and read CRCs (+0x04, +0x08) are compared and +0x30 is read to clear it. A
    mismatch (`V2F_E_CRC`) or a page that doesn't finish in 3 s (`V2F_E_PP_TIMEOUT`) fails the write.
  - ISP mode off, always.
- **After writing** (and after a failed write too, so the V2 never stays in ISP limbo): reset via D3 again, wait
  for `AT+ID?`, then `AT+INVOKE=1,0,1`. Its `"type": 1` event (the run
  itself) must answer `"code": 0`; a non-zero code in the `"type": 0` answer or the event fails.
- **The previous good model** (instead of a copy read from the V2):
  - after a model goes in and runs, the ESP copies **its own file** of it into the second half of the raw
    `spiffs` partition, checks the copy against its SHA-256, and records size + SHA-256 in NVS (namespace `v2f`).
  - if a later install fails, that copy is written back the same way (write, reset, `AT+ID?`, test run). It's
    only used if it still passes every file check.
  - there is none until the first install through this code works. The model the V2 came with was flashed over
    USB and can't be read, so **a failure before then leaves the V2 without a working model**: flash one over its
    own USB with `v2_firmware/flash.py --model`. The user accepted this (2026-12-04).
- **Power cut mid-write**: just before the first page, `{pending: bytes}` goes into NVS. It's cleared once the new
  model runs or the previous one is back. At boot `v2fRecover()` (the bridge calls it straight after `startLink()`)
  finds it still set: with a previous good model it writes that back; without one it says the V2 may need a USB
  flash and forgets the marker. It's kept only if the rewrite itself fails (e.g. I2C), so the next boot tries again.

## Calls

```cpp
V2fPart src = {vmModelPartition(), 0};     // vm_client's download, first half of "spiffs"
V2fResult res;
int err = v2fFlashModel(v2fReadPart, &src, vmModel.size, vmModel.sha256, &V2, progress, &res);
// err == V2F_OK: new model running (res.kept: stored as the previous good model).
// Otherwise res.hadPrevious / res.rolledBack / res.rollbackConfirmed say what's on the V2 now.
```

The other calls are `v2fGoodModel()`, `v2fRecover()`, `v2fPendingLen()`, `v2fCheckModel()`, `v2fWrite()`,
`v2fResetV2()`, `v2fWaitBoot()`, `v2fConfirm()`, `v2fErrName()`, and the diagnostic `v2fReadFlash()`. All are
listed in the header.

## Memory and time

| Build (2026-12-04) | Flash | Static RAM |
|---|---|---|
| `readback_test` | 304,144 B | 14,584 B |
| `write_test` (refusing, default) | 300,190 B | 14,072 B |
| `write_test` armed, with v5's 46,976-byte model in `model_data.h` | 375,020 B | 14,440 B |

While it runs it needs a 1 KB buffer and the 300-byte Wire buffers. No TLS is open while it works. Time: the
184 pages of a 47 KB model took 2.5 s on the board (400 kHz); then the V2's boot (a few seconds) and the test run.
Under 20 s in all, about twice that if the previous model has to go back. Keeping the copy on the ESP takes under a second.

## Integration into xiao_bridge

`installModel()` in `xiao_bridge/training.ino`, called between clips once vm_client has a checked download. It
sends `AT+BREAK` and empties the link first (only to quiet the link; the flasher's own reset does the rest), passes `v2Serial()` (the bridge's `V2`), draws the progress on the
strip (phase "write"), and queues the `/installed` report:
- sent for a good install, and for a model fault: `NO_BOOT` or `INVOKE` while the V2 itself is shown to be fine
  (the previous model ran again after going back, or the test run gave a real non-zero code).
- not sent for the camera's own faults (I2C, no ACK after the reset, page CRC or timeout, the control word not
  reading back, the ESP's own copy failing its
  checks), unless `REPORT_CAMERA_FAULTS` is 1, since the VM rolls its model back on any failure report.

After it, `lastFromV2` is set so `watchV2()` doesn't restart the V2 for having been "silent" during the flash, and
`startGame(true)` restarts the model with photos. Only with the serial link (`LINK_SPI 0`); `INSTALL_MODELS 0` in
training.ino turns installs off. At every start, `recoverV2Model()` in `xiao_bridge.ino` calls `v2fRecover()`.

## What's confirmed and what isn't

Confirmed on the board (2026-12-04, a scratch sketch with Seeed's exact sequences):
- **works: writing right after a reset.** Release D3, first ACK 4-5 ms later, ISP on at once: the control word
  reads back `0288208f`, the page-done counter starts at 0 and counts each page, write and read CRCs match. All
  184 pages of v5 in 2,488 ms; after a reset the app booted and the bridge's game mode ran the new model.
- **doesn't work: writing while the app runs** (even after `AT+BREAK`): the control word reads back, but no page
  ever completes (counter stays 0). That was the first `write_test` failure (page program timeout).
- **doesn't work: flash reads through the XIP window**: all 00 (readback_test). Register reads work.
- held in reset, 0x28 doesn't ACK.
- the guard constants match SSCMA-Micro's flash map and both Seeed flashers; the read-only binary has no write
  code; everything compiles cleanly with `--warnings all`.

Still to see on the board: this code's own run of the same flow (`write_test`), the INVOKE replies after it, and
a rollback (it uses the same flow).

## Test order on the board

1. `readback_test` was run on 2026-12-04 (all 00): nothing more to do with it.
2. **`write_test`**, which writes v5's model (or any model you make the header from):
   ```bash
   python3 tools/model_to_header.py <path to model_vela.tflite>   # writes esp_modules/v2_flasher/write_test/model_data.h
   ```
   Uncomment `#define I_UNDERSTAND_THIS_WRITES` in `write_test.ino` and upload it (the bridge must not be running).
   Expect, at 115200:
   ```
   V2 flasher WRITE test (no reads)
   1. Model v5_model_vela.tflite, 46976 bytes, SHA-256 45dc7619...
   2. File checks (TFL3, ethos-u, size, SHA-256): ok
   3. I2C 0x28: ACK
   4. V2 answers AT+ID?: yes
   5. Previous good model stored on this ESP: none (if this fails, the V2 needs a USB flash)
   6. Writing (reset, ACK, ISP on, pages, ISP off, reset, AT+ID?, AT+INVOKE)...
   [v2f] no previous model stored on the ESP: if this one fails, nothing to put back
   [v2f] ACK 5 ms after the reset, ISP on, control word reads back 0288208f
     write 8% ... write 100%
   [v2f] wrote 184 pages at 0x400000 in ~2500 ms: ok
   Result after ... ms: ok
     test run code 0 (ok 1), had a previous model 0, put back 0 (it runs 0), kept on the ESP 1
   ```
   A second run should say `Previous good model stored on this ESP: yes, 46976 bytes`. Comment the define out
   again afterwards. If it fails: the `[v2f]` lines say where (`no ACK from 0x28 within 500 ms of the reset` or
   `expected 0288208f: the ISP engine didn't take it` mean nothing was written and the V2 boots its old model;
   `ISP CRC error` or `page program timeout` mean a partial write), and `v2_firmware/flash.py --model`
   over the V2's USB puts a model back.
3. Then the bridge (training mode) can install models. The previous good model `write_test` kept stays on the ESP
   (same partitions, same NVS) when the bridge is flashed, so the bridge can put it back if its first install fails.
