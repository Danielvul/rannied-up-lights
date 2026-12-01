# v2_flasher: put a model into the V2's flash from the XIAO

Writes a Vela model to the Grove Vision AI V2's flash at offset 0x400000 (SSCMA model 1). It goes over the WE2
chip's I2C-to-AHB back door: I2C address 0x28, XIAO D4 = SDA, D5 = SCL. That address ACKs even while the V2 app
runs. After writing it resets the V2 (D3), checks the model loads (AT+INVOKE on the D6/D7 UART at 921600), and
puts the old bytes back if anything fails. It has two test sketches, and it's wired into `xiao_bridge`'s
training mode (2026-11-30). `xiao_bridge/` holds copies of `v2_flasher.ino` and `v2_flasher.h`: change them here,
then copy them over.

| File | What |
|---|---|
| `v2_flasher.h` | settings, register map, hard limits, types, list of calls. The sketch includes it near the top |
| `v2_flasher.ino` | the tab |
| `readback_test/` | **read-only**: reads 0x400000 and prints it. Built with `V2F_READ_ONLY 1` |
| `write_test/` | writes, but only with `#define I_UNDERSTAND_THIS_WRITES`. By default it rewrites the bytes already there |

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
  - the only bus word ever written is the ISP control register, with one fixed value.
  - `v2fFlashModel` only writes at 0x400000.
- **Read-only build** (`V2F_READ_ONLY 1`): the write functions aren't compiled. `nm` on the readback_test ELF
  shows no `v2fWrite`, `v2fSendPage` or `v2fFlashModel`. The register helper also refuses anything except the
  address registers and the "read" command.
- **Pre-flash check** (`v2fCheckModel`), streamed in 1 KB pieces:
  - "TFL3" at bytes 4-7.
  - size from 16 B up to 704 KB. The ESP slot also limits it.
  - Vela's custom op name `ethos-u` somewhere in the file. In our FOMO models it's 8 bytes from the end.
  - SHA-256 equals what the VM said.
- **Rollback copy**:
  - before writing, it reads back exactly the sectors it's about to overwrite (size rounded up to 4 KB) and
    stores them in the second half of the ESP's raw `spiffs` partition.
  - only those bytes change, so restoring them restores the old model, whatever its size.
  - the copy must itself start with "TFL3" at bytes 4-7. That also catches a read-back that returns junk.
  - no good copy means no flash (`V2F_E_NO_BACKUP`).
- **After writing**:
  - ISP mode off, then reset via D3, then wait for `AT+ID?`.
  - read the written bytes back through XIP and compare SHA-256.
  - `AT+INVOKE=1,0,1` must answer with a `"type": 1` INVOKE event (the run itself) with `"code": 0`. The
    `"type": 0` answer only says the command was taken; a non-zero code in either fails.
  - any failure rewrites the rollback copy the same way, resets, and checks the old model answers.
- **Power cut mid-write**: just before the first page, `{pending: bytes}` goes into NVS (namespace `v2f`). It's
  cleared once the new model runs, or once the old bytes are back. At boot `v2fRecover()` (the bridge calls it
  straight after `startLink()`) finds it still set and writes the rollback copy back, without taking a new one.
  While it's set, `v2fFlashModel` refuses (`V2F_E_PENDING`), so a half-written model can never be copied over the
  good rollback copy.
- Before ISP mode goes on it sends `AT+BREAK`, so the running model isn't reading flash through XIP while the ISP
  engine has it.

## Calls

```cpp
V2fPart src = {vmModelPartition(), 0};     // vm_client's download, first half of "spiffs"
V2fResult res;
int err = v2fFlashModel(v2fReadPart, &src, vmModel.size, vmModel.sha256, &V2, progress, &res);
// err == V2F_OK: new model running. Otherwise res.rolledBack / res.rollbackConfirmed say what's on the V2 now.
```

The other calls are `v2fReadFlash()` (model area only), `v2fCheckModel()`, `v2fWrite()`, `v2fResetV2()`,
`v2fWaitBoot()`, `v2fConfirm()` and `v2fErrName()`. All are listed in the header.

## Memory (from compile)

| Build | Flash | Static RAM |
|---|---|---|
| `readback_test` | 304,154 B | 14,584 B |
| `write_test` (refusing, default) | 300,174 B | 14,072 B |
| `write_test` armed (`-DI_UNDERSTAND_THIS_WRITES`) | 317,218 B | 14,424 B |

The flasher itself is ~17 KB of flash and ~0.35 KB of static RAM (a 261-byte page packet). While it runs, it
needs ~4 KB of heap (backup buffer), a 1 KB hash buffer, and the 300-byte Wire buffers. No TLS is open while it
works.

Time, **estimated** at 400 kHz:
- a read costs ~10 I2C transactions per 4 bytes, ~1.5 ms. So a 48 KB rollback copy takes ~20 s, and the
  read-back takes the same again.
- writing 48 KB is ~192 pages plus 12 sector erases, ~3 s.
- so a whole install is ~45-60 s.

`readback_test` measures the real per-word time. It also tests two faster read modes:
- mode 1 rewrites only the address bytes that changed.
- mode 2 reads the 4 data registers in one go.

If they give the same bytes, set `V2F_READ_MODE` to 3, for roughly 2-3x faster reads.

## Integration into xiao_bridge (done 2026-11-30, compiled, not yet run on the board)

1. Copy `v2_flasher.ino` and `v2_flasher.h` into `xiao_bridge/`, and add `#include "v2_flasher.h"` near the top.
   D4/D5 are free in the bridge; D3 is already its V2 reset.
2. The training step after `vmJobDownload()` succeeds (see vm_client's README, step 8) becomes a `T_FLASH`
   step. It runs blocking from `loop()`: the link to the V2 is down anyway, and the flasher uses the `V2`
   serial itself.
   ```cpp
   V2fPart src = {vmModelPartition(), 0};
   V2fResult res;
   int err = v2fFlashModel(v2fReadPart, &src, vmModel.size, vmModel.sha256, &V2, flashProgress, &res);
   vmJobInstalled(vmModel.version, err == V2F_OK, err ? v2fErrName(err) : nullptr);
   linkReset();        // drop whatever the V2 said meanwhile
   startGame(true);    // clears startGame's "running" so the model is started again
   ```
   `flashProgress(phase, done, total)` can draw a bar on the strip (phases: backup, write, verify).
3. If flashing ever moves to a background task, make `watchV2()` start with `if (v2fBusy) return;`. Otherwise it
   resets the V2 after 15 s of silence, in the middle of a write.

How it was done: `installModel()` in `xiao_bridge/training.ino`, called between clips once vm_client has a
checked download. It sends `AT+BREAK` and empties the link first (the V2 is quiet during the copy, as in
`readback_test`), passes `v2Serial()` (the bridge's `V2`), draws the progress on the strip, and queues the
`/installed` report (`v2fErrName(err)` as the error) when it worked or the model was at fault (`V2F_E_NOT_TFLITE`,
`NO_VELA`, `TOO_BIG`, `SHA`, `NO_BOOT`, `INVOKE`); other errors are the camera's and are only logged, unless
`REPORT_CAMERA_FAULTS` is 1, since the VM rolls its model back on any failure report. After it, `lastFromV2` is set so `watchV2()` doesn't restart
the V2 for having been "silent" during the flash, and `startGame(true)` restarts the model with photos. Only with
the serial link (`LINK_SPI 0`); `INSTALL_MODELS 0` in training.ino turns installs off. Flashing stays blocking, so
step 3 isn't needed. If the read-back doesn't work on this board, `v2fFlashModel` refuses with "no rollback copy"
before writing anything, and the camera logs it.

## What's confirmed and what isn't

Confirmed:
- it compiles cleanly with `--warnings all`
- the read-only binary has no write code
- the guard constants match SSCMA-Micro's flash map and both Seeed flashers
- 0x28 ACKs on the board (the user's earlier test)

Unverified, needs the board:
- **I2C read-back.** The Seeed I2C tool only uses single-word reads of ISP registers. Reading *flash* through the
  XIP window (0x3A000000 + offset) is what Himax's SWD tool does, but over I2C that's untested. It should work
  while the SSCMA app runs, because the app turns XIP on to use the model in place. `readback_test` answers this.
  If it shows "TFL3", reads work. All bytes the same (00/FF) or a timeout means they don't, and then the
  flasher refuses to flash (no rollback copy).
- writing while the app runs. The Seeed I2C tool is meant for a dead V2. Stopping the model and resetting
  afterwards should cover it, but it's untested.
- that the I2C control word 0x0288208F (Seeed's I2C value) is right for this board. The SPI tool uses
  0x028C208B; the only difference is the clock bits.
- the page-done counter resetting per ISP session, as both Seeed tools assume
- the exact INVOKE reply text (`"name": "INVOKE"` ... `"code": 0`), and boot timing after reset
- the speed estimates above

## Test order on the board (when it's free; nothing has been uploaded yet)

1. **`readback_test`** (read-only). The V2 must be running normally with the bridge not running. Upload, then
   open Serial at 115200. Expect:
   - `ACK`
   - a hex dump starting `20 00 00 00 54 46 4c 33` ("....TFL3")
   - `same bytes: yes`, then the speed of each read mode
   - a SHA-256 of the first 47,008 bytes
   If the board holds `train/models/opencorn-night-fomo-20261107-003950-160_vela.tflite` (memory says version 3),
   that SHA should be `4c1fd3fa95301cfb8b4a9b4917ec99a2269f8723784efeefaa55a17da35d1ff0`. If it doesn't match,
   find which local model it is from the first 256 bytes:
   ```bash
   python3 -c "import glob,sys;h=bytes.fromhex(sys.argv[1]);[print(f) for f in glob.glob('train/models/*_vela.tflite') if open(f,'rb').read(len(h))==h]" "<first bytes as hex, no spaces>"
   ```
2. If (and only if) step 1 showed TFL3 and stable bytes: set `V2F_READ_MODE` to the fastest mode that matched.
3. **`write_test`**: uncomment `#define I_UNDERSTAND_THIS_WRITES` and upload. It reads 48 KB at 0x400000, checks
   it's a Vela model, and writes **the same bytes** back through the full path (copy, write, reset, read-back,
   INVOKE). Expect `Result: ok`, `read-back verified 1`, `INVOKE code 0`. Then comment the define out again.
   - If anything goes wrong, the rollback restores the same bytes.
   - The last resort is `v2_firmware/flash.py --model` over the V2's own USB.
4. Only then let the bridge install a real model. It's integrated with installs on (`INSTALL_MODELS 1` in
   `xiao_bridge/training.ino`); set it to 0 to collect clips before steps 1-3 have passed.
