// WRITE test of the V2 flasher. It WRITES the V2's flash at 0x400000.
//
// It refuses to do anything unless I_UNDERSTAND_THIS_WRITES is defined below. Run readback_test first and only
// go on if it showed "TFL3" and "same bytes: yes".
//
// What it writes, by default: the same bytes that are already there. It reads WRITE_TEST_BYTES from 0x400000
// (enough for the ~47 KB model and the rest of its last sector), checks they're a Vela model, and writes them
// back with the full v2fFlashModel() path: rollback copy, write, reset, read-back, AT+INVOKE. So the V2 ends up
// exactly as it started, and every step is exercised.
//
// Needs: the V2 app running (XIP on), XIAO stacked (I2C D4/D5, reset D3, UART D7 <- V2 TX, D6 -> V2 RX).
// The bridge sketch must not be running: this sketch replaces it. Serial Monitor at 115200.
//
// The flasher tab is a symlink to ../v2_flasher.ino.

// #define I_UNDERSTAND_THIS_WRITES

#include "v2_flasher.h"

#define WRITE_TEST_BYTES 49152  // 12 sectors: covers a 47 KB model

#ifdef I_UNDERSTAND_THIS_WRITES
HardwareSerial V2(1);

static void progress(const char *phase, uint32_t done, uint32_t total) {
  static const char *last = nullptr;
  static uint32_t lastPct = 101;
  uint32_t pct = total ? done * 100 / total : 100;
  if (phase != last || pct / 10 != lastPct / 10) Serial.printf("  %s %u%%\n", phase, (unsigned)pct);
  last = phase, lastPct = pct;
}
#endif

void setup() {
  Serial.begin(115200);
  delay(2000);
  Serial.println("\nV2 flasher WRITE test");
#ifndef I_UNDERSTAND_THIS_WRITES
  Serial.println("Refusing: this test writes the V2's flash. Define I_UNDERSTAND_THIS_WRITES to run it.");
  Serial.println("Nothing was touched (I2C, UART and reset were not even started).");
#else
  V2.begin(921600, SERIAL_8N1, D7, D6);
  if (!v2fBegin() || !v2fProbe()) {
    Serial.println("No ACK from 0x28 on D4/D5. Stopping.");
    return;
  }
  Serial.println("Waiting for the V2 app to answer (XIP must be on for reads)...");
  if (!v2fWaitBoot(V2, 5000)) {
    Serial.println("No answer to AT+ID?; resetting the V2 once");
    v2fResetV2();
    if (!v2fWaitBoot(V2, 10000)) {
      Serial.println("The V2 doesn't answer. Stopping, nothing written.");
      return;
    }
  }
  uint8_t *copy = (uint8_t *)malloc(WRITE_TEST_BYTES);
  if (!copy) {
    Serial.println("No RAM for the copy. Stopping.");
    return;
  }
  Serial.printf("Reading %u bytes from 0x400000...\n", (unsigned)WRITE_TEST_BYTES);
  uint32_t t0 = millis();
  int err = v2fReadFlash(V2F_MODEL_START, copy, WRITE_TEST_BYTES, V2F_READ_MODE);
  Serial.printf("  %s in %u ms\n", v2fErrName(err), (unsigned)(millis() - t0));
  if (err) return;
  V2fRam ram = {copy, WRITE_TEST_BYTES};
  uint8_t sha[32];
  err = v2fCheckModel(v2fReadRam, &ram, WRITE_TEST_BYTES, nullptr, sha);
  if (err) {
    Serial.printf("What's there doesn't pass the model checks (%s). Stopping, nothing written.\n", v2fErrName(err));
    return;
  }
  Serial.print("It's a Vela model. SHA-256 of these bytes: ");
  for (int i = 0; i < 32; i++) Serial.printf("%02x", sha[i]);
  Serial.println("\nWriting the same bytes back...");
  V2fResult res;
  t0 = millis();
  err = v2fFlashModel(v2fReadRam, &ram, WRITE_TEST_BYTES, sha, &V2, progress, &res);
  Serial.printf("Result after %u ms: %s\n", (unsigned)(millis() - t0), v2fErrName(err));
  Serial.printf("  backed up %d, read-back verified %d, INVOKE code %d (ok %d), rolled back %d (old model ok %d)\n",
                res.backedUp, res.verified, res.invokeCode, res.confirmed, res.rolledBack, res.rollbackConfirmed);
  free(copy);
#endif
}

void loop() { delay(1000); }
