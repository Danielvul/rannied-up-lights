// WRITE test of the V2 flasher. It WRITES the V2's flash at 0x400000, with no reads of the V2's flash at all.
//
// It refuses to do anything unless I_UNDERSTAND_THIS_WRITES is defined below.
//
// What it writes: the model in model_data.h, made on the Mac with
//     python3 tools/model_to_header.py <model_vela.tflite>
// (git ignores model_data.h). It goes through exactly the path the bridge uses, v2fFlashModel():
// checks of the file (TFL3, size, "ethos-u", SHA-256), a reset of the V2 with ISP mode on as soon as 0x28 ACKs
// (the engine only programs pages right after a reset), the page writes with the ISP engine's page-done counter
// and CRC checks, ISP off, another reset, AT+ID?, then AT+INVOKE whose run must answer code 0.
// If it worked, a copy is kept on the ESP (second half of "spiffs") as the previous good model, which the bridge
// will use to undo a later install that fails. If it fails with no previous model stored, the V2 may be left
// without a working model: flash one over its own USB (v2_firmware/flash.py --model).
//
// Needs: the XIAO stacked on the V2 (I2C D4/D5, reset D3, UART D7 <- V2 TX, D6 -> V2 RX). The bridge sketch must
// not be running: this sketch replaces it. Serial Monitor at 115200.
//
// The flasher tab is a symlink to ../v2_flasher.ino.

// #define I_UNDERSTAND_THIS_WRITES

#include "v2_flasher.h"
#if __has_include("model_data.h")
#include "model_data.h"
#define HAVE_MODEL 1
#else
#define HAVE_MODEL 0
#endif

#if defined(I_UNDERSTAND_THIS_WRITES) && HAVE_MODEL
HardwareSerial V2(1);

static void progress(const char *phase, uint32_t done, uint32_t total) {
  static const char *last = nullptr;
  static uint32_t lastPct = 101;
  uint32_t pct = total ? done * 100 / total : 100;
  if (phase != last || pct / 10 != lastPct / 10) Serial.printf("  %s %u%%\n", phase, (unsigned)pct);
  last = phase, lastPct = pct;
}

static void printSha(const uint8_t *sha) {
  for (int i = 0; i < 32; i++) Serial.printf("%02x", sha[i]);
}
#endif

void setup() {
  Serial.begin(115200);
  delay(2000);
  Serial.println("\nV2 flasher WRITE test (no reads)");
#if !HAVE_MODEL
  Serial.println("No model_data.h: make it with tools/model_to_header.py. Nothing was touched.");
#elif !defined(I_UNDERSTAND_THIS_WRITES)
  Serial.println("Refusing: this test writes the V2's flash. Define I_UNDERSTAND_THIS_WRITES to run it.");
  Serial.println("Nothing was touched (I2C, UART and reset were not even started).");
#else
  Serial.printf("1. Model %s, %u bytes, SHA-256 ", MODEL_NAME, (unsigned)MODEL_SIZE);
  printSha(MODEL_SHA256);
  Serial.println();
  V2fRam ram = {MODEL_DATA, MODEL_SIZE};
  int err = v2fCheckModel(v2fReadRam, &ram, MODEL_SIZE, MODEL_SHA256, nullptr);
  Serial.printf("2. File checks (TFL3, ethos-u, size, SHA-256): %s\n", v2fErrName(err));
  if (err) return;
  V2.begin(921600, SERIAL_8N1, D7, D6);
  bool ack = v2fBegin() && v2fProbe();
  Serial.printf("3. I2C 0x28: %s\n", ack ? "ACK" : "no ACK");
  if (!ack) return;
  bool up = v2fWaitBoot(V2, 5000);
  if (!up) {
    Serial.println("   No answer to AT+ID?; resetting the V2 once");
    v2fResetV2();
    up = v2fWaitBoot(V2, 10000);
  }
  Serial.printf("4. V2 answers AT+ID?: %s\n", up ? "yes" : "no");
  if (!up) {
    Serial.println("   Stopping, nothing written.");
    return;
  }
  V2fPart good;
  uint32_t goodLen = 0;
  bool hasGood = v2fGoodModel(&good, &goodLen);
  Serial.printf("5. Previous good model stored on this ESP: %s", hasGood ? "yes, " : "none");
  if (hasGood) Serial.printf("%u bytes", (unsigned)goodLen);
  Serial.println(hasGood ? " (put back if this fails)" : " (if this fails, the V2 needs a USB flash)");
  Serial.println("6. Writing (reset, ACK, ISP on, pages, ISP off, reset, AT+ID?, AT+INVOKE)...");
  V2fResult res;
  uint32_t t0 = millis();
  err = v2fFlashModel(v2fReadRam, &ram, MODEL_SIZE, MODEL_SHA256, &V2, progress, &res);
  Serial.printf("Result after %u ms: %s\n", (unsigned)(millis() - t0), v2fErrName(err));
  Serial.printf("  test run code %d (ok %d), had a previous model %d, put back %d (it runs %d), kept on the ESP %d\n",
                res.invokeCode, res.confirmed, res.hadPrevious, res.rolledBack, res.rollbackConfirmed, res.kept);
#endif
}

void loop() { delay(1000); }
