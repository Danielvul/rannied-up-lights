// v2_flasher: writes a model into the Grove Vision AI V2's flash from the XIAO, over the WE2 chip's I2C-to-AHB
// back door (I2C address 0x28 on XIAO D4 = SDA, D5 = SCL). It ACKs while the V2 app runs, but the ISP engine only
// programs pages right after a reset, so every write session starts with one (v2fWrite).
//
// Where it comes from:
//   Seeed_Arduino_SSCMA examples/we2_iic_bootloader_recover/ep2_isp_i2c.cpp (the I2C register protocol,
//     the 0xFA page packet, the page-done counter, the CRC check) - also in ~/Documents/Arduino/libraries
//   sscma-example-esp32 components/sscma-client/src/sscma_client_flasher_we2_spi.c (same ISP engine over SPI;
//     writes models at 0x400000; clears the boot magic at 16 MB - 4 KB only when it flashes firmware at 0)
//   Himax swd_debugging/swdflash/swdflash.py (in v2_firmware/work/sscma-example-we2): the ISP control word is
//     "sector erase" mode (0x0288208B + clock bits), so the engine erases each 4 KB sector itself as pages arrive;
//     flash reads go through the XIP window at 0x3A000000 (over I2C that window reads all zeros on this board, so
//     the flasher never reads the V2's flash; only readback_test still tries, as a diagnostic)
//   SSCMA-Micro porting/himax/we2/el_flash_we2.cpp: the models partition is 0x400000 + 0xA00000; model 1 is the
//     first "TFL3" file found there on a 1 KB step
//
// The I2C slave's registers (Seeed ep2_isp_i2c.cpp):
//   0x00-0x03 AHB address (LSB first)   0x04-0x07 write data   0x08-0x0B read data
//   0x0C command: 1 = write the word, 0 = read it      0x0F status: 0 = done
//   0xD8 ISP mode: 0x03 = on (ISP enable + test mode), 0x00 = off
//   0xFA page packet: 0xFA, 4-byte address (0x38000000 + flash offset), 256 data bytes, in one I2C write
//
// The main sketch must #include "v2_flasher.h" near its top (Arduino's generated prototypes use these types).
#pragma once
#include <Arduino.h>
#include <Preferences.h>
#include <Wire.h>
#include <esp_partition.h>
#include <mbedtls/sha256.h>

// 1 = build without any code that can write the V2's flash (the read-back test sets this).
#ifndef V2F_READ_ONLY
#define V2F_READ_ONLY 0
#endif

#define V2F_I2C_ADDR 0x28
#define V2F_SDA_PIN D4
#define V2F_SCL_PIN D5
#define V2F_RESET_PIN D3        // the V2's reset line, as in xiao_bridge.ino resetV2()
#define V2F_I2C_HZ 400000       // Seeed's tool uses 900 kHz; the C3 is rated to 800 kHz. 400 kHz is the safe start
#define V2F_I2C_TIMEOUT_MS 100

// Faster reads, only after readback_test says they give the same bytes:
//   bit 0: rewrite only the address bytes that changed   bit 1: read the 4 data registers in one go
#ifndef V2F_READ_MODE
#define V2F_READ_MODE 0
#endif

// 1 = before the first page, the ISP control word must read back exactly as written, or nothing is written.
// Right after a reset it does (board test 2026-12-04). Set 0 only to write anyway (the value is logged).
#ifndef V2F_CHECK_READS
#define V2F_CHECK_READS 1
#endif
#define V2F_ACK_AFTER_RESET_MS 500  // after the D3 reset, 0x28 must ACK within this (4-5 ms on the board)

// WE2 addresses
#define V2F_ISP_WRITE_BASE 0x38000000UL  // ISP write port: page address = this + flash offset
#define V2F_XIP_READ_BASE 0x3A000000UL   // flash as memory, while XIP is on (the SSCMA app turns it on)
#define V2F_ISP_CTRL 0x51010000UL
#define V2F_ISP_CTRL_SECTOR_ERASE 0x0288208FUL  // Seeed's I2C value: sector-erase mode. NEVER 0x028820BB (erase ALL)
#define V2F_ISP_CRC_W (V2F_ISP_CTRL + 0x04)
#define V2F_ISP_CRC_R (V2F_ISP_CTRL + 0x08)
#define V2F_ISP_STATUS_CLR (V2F_ISP_CTRL + 0x30)
#define V2F_ISP_PP_COUNT (V2F_ISP_CTRL + 0x40)
#define V2F_REG_ADDR 0x00
#define V2F_REG_WDATA 0x04
#define V2F_REG_RDATA 0x08
#define V2F_REG_CMD 0x0C
#define V2F_REG_STATUS 0x0F
#define V2F_REG_ISP 0xD8
#define V2F_ISP_ON 0x03
#define V2F_ISP_OFF 0x00
#define V2F_PAGE_CMD 0xFA

// Flash map (16 MB). Hard limits: nothing below the model area, nothing past it, never the boot magic.
#define V2F_MODEL_START 0x400000UL   // SSCMA model 1
#define V2F_MODEL_END 0xE00000UL     // end of SSCMA's models partition
#define V2F_BOOT_MAGIC 0xFFF000UL    // boot slot magic, last 4 KB
#define V2F_PAGE 256
#define V2F_SECTOR 4096
#define V2F_MAX_MODEL 0xB0000UL      // 704 KB: half the default "spiffs" partition (also limited by the real half)

static_assert((V2F_ISP_CTRL_SECTOR_ERASE & 0x30) == 0, "that ISP control word would erase the whole chip");
static_assert(V2F_MODEL_END <= V2F_BOOT_MAGIC, "model area must stop before the boot magic");
static_assert(V2F_MODEL_START % V2F_SECTOR == 0, "model area must start on a sector");

// The previous good model: a copy of the file of the last model that went in and ran, in the second half of the
// ESP's raw "spiffs" partition (vm_client downloads into the first half). Made from the ESP's own file after a good
// install, never read from the V2. NVS (namespace "v2f") keeps its size ("goodLen") and SHA-256 ("goodSha").
#define V2F_GOOD_PART_LABEL "spiffs"
// "A write is under way" marker in NVS (key "pending" = bytes being written), set just before the first page and
// cleared once the new model runs or the previous one is back. Still set at boot means the power went mid-write:
// v2fRecover() writes the previous good model back if there is one, and otherwise says the V2 needs a USB flash.
#define V2F_NVS_NAMESPACE "v2f"

enum V2fErr : int {
  V2F_OK = 0,
  V2F_E_GUARD = -1,       // outside the model area: refused before any I2C
  V2F_E_NOT_TFLITE = -2,  // no "TFL3" at bytes 4-7
  V2F_E_NO_VELA = -3,     // no "ethos-u" (not compiled by Vela)
  V2F_E_TOO_BIG = -4,
  V2F_E_SHA = -5,         // the file isn't the one the VM named
  V2F_E_SOURCE = -6,      // couldn't read the new model (ESP flash)
  V2F_E_I2C = -7,         // no ACK / bus error
  V2F_E_AHB_TIMEOUT = -8, // the back door never said done
  V2F_E_PP_TIMEOUT = -9,  // a page never finished programming
  V2F_E_CRC = -10,        // the ISP engine's own read-after-write CRC differed
  V2F_E_NO_READS = -11,   // the ISP control word didn't read back as written: nothing was written
  V2F_E_NO_BACKUP = -12,  // no previous good model stored on the ESP (v2fRecover)
  V2F_E_NO_BOOT = -14,    // the V2 didn't answer after the reset
  V2F_E_INVOKE = -15,     // AT+INVOKE didn't answer code 0: the model doesn't load
  V2F_E_READ_ONLY = -16,
  V2F_E_MEMORY = -17,
};

typedef bool (*V2fRead)(void *ctx, uint32_t off, uint8_t *buf, size_t n);  // where the new model's bytes come from
typedef void (*V2fProgress)(const char *phase, uint32_t done, uint32_t total);

struct V2fPart {  // an ESP partition slice: the downloaded model, or the previous good one
  const esp_partition_t *part;
  uint32_t base;
};

struct V2fRam {
  const uint8_t *p;
  uint32_t n;
};

struct V2fResult {
  int err;
  bool hadPrevious;       // a previous good model was stored on the ESP, so a failure could be undone
  bool confirmed;         // AT+INVOKE's run answered code 0
  int invokeCode;         // what AT+INVOKE said (-1 = no answer)
  bool rolledBack;        // the previous good model was written back
  bool rollbackConfirmed; // and it answered its test run with code 0
  bool kept;              // the new model was copied to the ESP as the previous good model for next time
};

// ---- calls (v2_flasher.ino) ----
bool v2fBegin();                         // Wire on D4/D5
void v2fEnd();                           // frees Wire again (v2fFlashModel and v2fRecover do it when they're done)
bool v2fProbe();                         // 0x28 ACKs
int v2fAhbRead(uint32_t addr, uint32_t *val, uint8_t mode);  // one 32-bit word through the back door
int v2fReadFlash(uint32_t off, uint8_t *buf, size_t n, uint8_t mode);  // model area only, via XIP (diagnostic only)
bool v2fGuard(uint32_t off, uint32_t len);
int v2fCheckModel(V2fRead src, void *ctx, uint32_t size, const uint8_t *wantSha, uint8_t *outSha);
bool v2fReadPart(void *ctx, uint32_t off, uint8_t *buf, size_t n);
bool v2fReadRam(void *ctx, uint32_t off, uint8_t *buf, size_t n);
void v2fResetV2();
bool v2fWaitBoot(Stream &uart, uint32_t ms);
int v2fConfirm(Stream &uart, uint32_t ms, int *code);
int v2fWrite(uint32_t off, V2fRead src, void *ctx, uint32_t size, V2fProgress cb);
int v2fFlashModel(V2fRead src, void *ctx, uint32_t size, const uint8_t *sha, Stream *uart, V2fProgress cb,
                  V2fResult *res);
uint32_t v2fPendingLen();                // 0, or the bytes an interrupted write was putting in (NVS marker)
bool v2fGoodModel(V2fPart *slot, uint32_t *len);  // the previous good model on the ESP, checked against its SHA
int v2fRecover(Stream *uart, V2fProgress cb, bool *confirmed);  // at boot: writes the previous good model back
const char *v2fErrName(int err);
extern volatile bool v2fBusy;            // true while flashing: the bridge must not reset or talk to the V2
