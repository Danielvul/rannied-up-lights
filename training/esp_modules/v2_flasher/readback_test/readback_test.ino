// READ-ONLY test of the V2's I2C back door: reads the model area at 0x400000 and prints it. Writes nothing.
// A diagnostic only. On this board (2026-12-04) 0x28 ACKs and every read mode is stable, but every byte through the
// XIP window reads 00, even right after the V2 ran its model. The flasher doesn't depend on it: it never reads the
// V2's flash.
//
// Built with V2F_READ_ONLY 1, so the flasher's write code isn't even in the binary, and the register helper
// refuses anything but the address registers and the "read" command.
//
// Needs: the V2 app running normally (it turns XIP on, which is how flash is visible at 0x3A000000), the XIAO
// stacked on it (D4 = SDA, D5 = SCL), and nothing else using the board. Open Serial Monitor at 115200.
// If it hangs, press the V2's reset button: nothing was changed.
//
// What it prints:
//   1. whether 0x28 ACKs
//   2. the first 256 bytes at 0x400000 (a Vela model starts "xx 00 00 00 54 46 4c 33" = "....TFL3")
//   3. the same 256 bytes again (reads are stable?), then with the two faster read modes (same bytes?)
//   4. the SHA-256 of the first READBACK_HASH_BYTES bytes and how long it took (README: compare on the Mac)
//
// The flasher tab is a symlink to ../v2_flasher.ino.

#define V2F_READ_ONLY 1
#include "v2_flasher.h"

#define READBACK_BYTES 256
#define READBACK_HASH_BYTES 47008  // size of opencorn-night-fomo-20261107-003950-160_vela.tflite; 0 to skip

static uint8_t first[READBACK_BYTES], again[READBACK_BYTES];

static void dump(const uint8_t *p, size_t n) {
  for (size_t i = 0; i < n; i += 16) {
    Serial.printf("  %06x ", (unsigned)(V2F_MODEL_START + i));
    for (size_t k = 0; k < 16; k++) Serial.printf(" %02x", p[i + k]);
    Serial.print("  ");
    for (size_t k = 0; k < 16; k++) Serial.print(isprint(p[i + k]) ? (char)p[i + k] : '.');
    Serial.println();
  }
}

// Reads n bytes with a read mode; prints how long per word.
static int timedRead(uint8_t *buf, size_t n, uint8_t mode, const char *name) {
  uint32_t t0 = micros();
  int err = v2fReadFlash(V2F_MODEL_START, buf, n, mode);
  uint32_t us = micros() - t0;
  Serial.printf("%s: %s, %u us per 4 bytes\n", name, v2fErrName(err), (unsigned)(us / (n / 4)));
  return err;
}

void setup() {
  Serial.begin(115200);
  delay(2000);
  Serial.println("\nV2 read-back test (read-only)");
  if (!v2fBegin()) {
    Serial.println("Wire didn't start");
    return;
  }
  bool ack = v2fProbe();
  Serial.printf("I2C 0x%02x on D4/D5: %s\n", V2F_I2C_ADDR, ack ? "ACK" : "no answer");
  if (!ack) return;

  if (timedRead(first, sizeof(first), 0, "Plain read") != V2F_OK) {
    Serial.println("Reads don't work this way. Nothing was written. Report the line above.");
    return;
  }
  dump(first, sizeof(first));
  bool tfl = memcmp(first + 4, "TFL3", 4) == 0;
  Serial.printf("TFL3 at bytes 4-7: %s\n", tfl ? "YES, a model is there and read-back works" : "no");
  bool allSame = true;
  for (size_t i = 1; i < sizeof(first); i++) allSame &= first[i] == first[0];
  if (allSame) Serial.printf("All bytes are %02x: probably not real flash data (XIP off?)\n", first[0]);

  if (timedRead(again, sizeof(again), 0, "Plain read again") == V2F_OK)
    Serial.printf("  same bytes: %s\n", memcmp(first, again, sizeof(first)) ? "NO" : "yes");
  if (timedRead(again, sizeof(again), 1, "Mode 1 (only changed address bytes)") == V2F_OK)
    Serial.printf("  same bytes: %s\n", memcmp(first, again, sizeof(first)) ? "NO" : "yes");
  if (timedRead(again, sizeof(again), 2, "Mode 2 (4 data bytes in one read)") == V2F_OK)
    Serial.printf("  same bytes: %s\n", memcmp(first, again, sizeof(first)) ? "NO" : "yes");
  if (timedRead(again, sizeof(again), 3, "Mode 3 (both)") == V2F_OK)
    Serial.printf("  same bytes: %s\n", memcmp(first, again, sizeof(first)) ? "NO" : "yes");

#if READBACK_HASH_BYTES
  Serial.printf("Hashing the first %u bytes (plain reads)...\n", (unsigned)READBACK_HASH_BYTES);
  mbedtls_sha256_context sha;
  mbedtls_sha256_init(&sha);
  mbedtls_sha256_starts(&sha, 0);
  uint8_t buf[256];
  uint32_t t0 = millis();
  int err = V2F_OK;
  for (uint32_t at = 0; at < READBACK_HASH_BYTES && !err; at += sizeof(buf)) {
    uint32_t k = min((uint32_t)sizeof(buf), (uint32_t)READBACK_HASH_BYTES - at);
    err = v2fReadFlash(V2F_MODEL_START + at, buf, (k + 3) & ~3UL, 0);
    mbedtls_sha256_update(&sha, buf, k);
  }
  uint8_t d[32];
  mbedtls_sha256_finish(&sha, d);
  mbedtls_sha256_free(&sha);
  Serial.printf("%s after %u ms. SHA-256: ", v2fErrName(err), (unsigned)(millis() - t0));
  for (int i = 0; i < 32; i++) Serial.printf("%02x", d[i]);
  Serial.println();
#endif
  Serial.println("Done. Nothing was written.");
}

void loop() { delay(1000); }
