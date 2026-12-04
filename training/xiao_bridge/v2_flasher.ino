// v2_flasher: put a model into the V2's flash at 0x400000 over I2C, check it runs, and put the previous one back if
// it doesn't. Settings, register map, sources and the list of calls: v2_flasher.h.
//
// It never reads the V2's flash: on this board the XIP window reads back all zeros over I2C (readback_test,
// 2026-12-04). So there's no copy taken from the V2 and no read-back. Instead:
//
// v2fFlashModel() in order:
//   1. checks the new file on the ESP (TFL3, size, "ethos-u", SHA-256) before touching the V2
//   2. resets the V2 (D3), waits for 0x28 to ACK and turns ISP mode on at once (the engine only programs pages
//      right after a reset, not while the app runs), checks the control word reads back, then writes 256-byte
//      pages; the ISP engine erases each 4 KB sector as it reaches it, and after each page we wait for its
//      page-done counter and compare its write and read CRCs when it flags one (as Seeed's
//      we2_iic_bootloader_recover does). A CRC mismatch or a page that never finishes fails the write
//   3. ISP off, resets the V2 (D3) again so it boots, waits for it to answer AT+ID?
//   4. AT+INVOKE=1,0,1: the run's own answer ("type": 1) must have code 0
//   5. worked: keeps a copy of the file in the second half of the ESP's "spiffs" partition, the previous good model
//   6. failed: if there is a previous good model, writes it back the same way (steps 2-4). If there isn't, the V2
//      may be left without a working model: flash one over its USB (v2_firmware/flash.py --model)

volatile bool v2fBusy = false;
static int32_t v2fAddrCache = -1;  // high 24 bits last written to the address registers (READ_MODE bit 0)

static bool v2fStarted = false;

bool v2fBegin() {
  if (v2fStarted) return true;
  Wire.setBufferSize(300);  // a page packet is 261 bytes; must be set before begin()
  if (!Wire.begin(V2F_SDA_PIN, V2F_SCL_PIN, V2F_I2C_HZ)) return false;
  Wire.setTimeOut(V2F_I2C_TIMEOUT_MS);
  v2fStarted = true;
  return true;
}

// Frees the I2C driver and its buffers (~2 KB) when a flash is over: the bridge needs the heap for TLS.
void v2fEnd() {
  if (!v2fStarted) return;
  Wire.end();
  v2fStarted = false;
}

bool v2fProbe() {
  Wire.beginTransmission(V2F_I2C_ADDR);
  return Wire.endTransmission(true) == 0;
}

// One register of the back door. In a read-only build only the read registers can be touched.
static bool v2fRegWrite(uint8_t reg, uint8_t val) {
#if V2F_READ_ONLY
  bool readReg = reg <= V2F_REG_ADDR + 3 || (reg == V2F_REG_CMD && val == 0);
  if (!readReg) return false;
#endif
  uint8_t b[2] = {reg, val};
  Wire.beginTransmission(V2F_I2C_ADDR);
  Wire.write(b, 2);
  return Wire.endTransmission(true) == 0;
}

static bool v2fRegRead(uint8_t reg, uint8_t *val, size_t n) {
  Wire.beginTransmission(V2F_I2C_ADDR);
  Wire.write(reg);
  if (Wire.endTransmission(false) != 0) return false;  // repeated start, as Seeed's tool does
  if (Wire.requestFrom((uint8_t)V2F_I2C_ADDR, n, true) != n) return false;
  for (size_t i = 0; i < n; i++) {
    int c = Wire.read();
    if (c < 0) return false;
    val[i] = c;
  }
  return true;
}

static bool v2fWaitIdle() {  // status register reads 0 when the AHB access is done
  for (int i = 0; i < 1000; i++) {
    uint8_t s = 0xFF;
    if (v2fRegRead(V2F_REG_STATUS, &s, 1) && s == 0) return true;
  }
  return false;
}

// Read one 32-bit word anywhere on the V2's bus. Reads don't change anything on the V2.
int v2fAhbRead(uint32_t addr, uint32_t *val, uint8_t mode) {
  for (int i = 0; i < 4; i++) {
    if ((mode & 1) && i > 0 && v2fAddrCache == (int32_t)(addr >> 8)) break;  // high bytes already there
    if (!v2fRegWrite(V2F_REG_ADDR + i, addr >> (8 * i))) {
      v2fAddrCache = -1;
      return V2F_E_I2C;
    }
  }
  v2fAddrCache = addr >> 8;
  if (!v2fRegWrite(V2F_REG_CMD, 0x00)) return V2F_E_I2C;  // 0 = read
  if (!v2fWaitIdle()) return V2F_E_AHB_TIMEOUT;
  uint8_t b[4];
  if (mode & 2) {
    if (!v2fRegRead(V2F_REG_RDATA, b, 4)) return V2F_E_I2C;
  } else {
    for (int i = 0; i < 4; i++)
      if (!v2fRegRead(V2F_REG_RDATA + i, b + i, 1)) return V2F_E_I2C;
  }
  *val = b[0] | b[1] << 8 | b[2] << 16 | (uint32_t)b[3] << 24;
  return V2F_OK;
}

// Read flash bytes through the XIP window. Model area only. off must be a multiple of 4.
int v2fReadFlash(uint32_t off, uint8_t *buf, size_t n, uint8_t mode) {
  if (off % 4 || off < V2F_MODEL_START || off >= V2F_MODEL_END || n > V2F_MODEL_END - off) return V2F_E_GUARD;
  for (size_t i = 0; i < n; i += 4) {
    uint32_t w;
    int err = v2fAhbRead(V2F_XIP_READ_BASE + off + i, &w, mode);
    if (err) return err;
    for (size_t k = 0; k < 4 && i + k < n; k++) buf[i + k] = w >> (8 * k);
  }
  return V2F_OK;
}

// The hard guard: a sector-aligned range inside the model area, clear of the boot magic.
bool v2fGuard(uint32_t off, uint32_t len) {
  if (len == 0 || off % V2F_SECTOR) return false;
  if (off < V2F_MODEL_START || off >= V2F_MODEL_END) return false;
  if (len > V2F_MODEL_END - off) return false;  // written this way round so it can't overflow
  if (off + len > V2F_BOOT_MAGIC) return false;
  return true;
}

bool v2fReadPart(void *ctx, uint32_t off, uint8_t *buf, size_t n) {
  V2fPart *p = (V2fPart *)ctx;
  return p->part && esp_partition_read(p->part, p->base + off, buf, n) == ESP_OK;
}

bool v2fReadRam(void *ctx, uint32_t off, uint8_t *buf, size_t n) {
  V2fRam *r = (V2fRam *)ctx;
  if (off + n > r->n) return false;
  memcpy(buf, r->p + off, n);
  return true;
}

static const char V2F_VELA_MARKER[] = "ethos-u";

// Before flashing: "TFL3" at bytes 4-7, not too big, Vela's "ethos-u" op inside, and (if given) the SHA-256.
int v2fCheckModel(V2fRead src, void *ctx, uint32_t size, const uint8_t *wantSha, uint8_t *outSha) {
  if (size < 16) return V2F_E_NOT_TFLITE;
  if (size > V2F_MAX_MODEL || size > V2F_MODEL_END - V2F_MODEL_START) return V2F_E_TOO_BIG;
  uint8_t *buf = (uint8_t *)malloc(1024);
  if (!buf) return V2F_E_MEMORY;
  mbedtls_sha256_context sha;
  mbedtls_sha256_init(&sha);
  mbedtls_sha256_starts(&sha, 0);
  int err = V2F_OK;
  uint8_t match = 0;
  bool marker = false;
  for (uint32_t off = 0; off < size; off += 1024) {
    size_t k = min((uint32_t)1024, size - off);
    if (!src(ctx, off, buf, k)) {
      err = V2F_E_SOURCE;
      break;
    }
    if (off == 0 && memcmp(buf + 4, "TFL3", 4) != 0) {
      err = V2F_E_NOT_TFLITE;
      break;
    }
    mbedtls_sha256_update(&sha, buf, k);
    for (size_t i = 0; i < k && !marker; i++) {
      match = buf[i] == V2F_VELA_MARKER[match] ? match + 1 : buf[i] == V2F_VELA_MARKER[0];
      marker = match == sizeof(V2F_VELA_MARKER) - 1;
    }
  }
  uint8_t got[32];
  mbedtls_sha256_finish(&sha, got);
  mbedtls_sha256_free(&sha);
  free(buf);
  if (!err && !marker) err = V2F_E_NO_VELA;
  if (!err && wantSha && memcmp(got, wantSha, 32) != 0) err = V2F_E_SHA;
  if (outSha) memcpy(outSha, got, 32);
  return err;
}

void v2fResetV2() {
  pinMode(V2F_RESET_PIN, OUTPUT);
  digitalWrite(V2F_RESET_PIN, LOW);
  delay(50);
  pinMode(V2F_RESET_PIN, INPUT);  // release: the V2 holds its own reset high
}

// One line from the V2 (its replies start with \r and end with \n). Long lines keep only the start.
static int v2fLine(Stream &uart, char *buf, size_t max, uint32_t deadline) {
  size_t n = 0;
  while ((int32_t)(deadline - millis()) > 0) {
    int c = uart.read();
    if (c < 0) {
      delay(1);
      continue;
    }
    if (c == '\r' || c == '\n') {
      if (n) break;
      continue;
    }
    if (n + 1 < max) buf[n++] = c;
  }
  buf[n] = 0;
  return n;
}

static void v2fDrain(Stream &uart) {
  for (int i = 0; i < 100000 && uart.available(); i++) uart.read();
}

// After a reset: ask AT+ID? every half second until it answers.
bool v2fWaitBoot(Stream &uart, uint32_t ms) {
  char line[160];
  uint32_t end = millis() + ms, lastAsk = 0;
  while ((int32_t)(end - millis()) > 0) {
    if (millis() - lastAsk > 500) {
      lastAsk = millis();
      uart.print("AT+ID?\r\n");
    }
    if (v2fLine(uart, line, sizeof(line), min(end, millis() + 100)) && strstr(line, "\"ID?\"")) return true;
  }
  return false;
}

// Runs the model once with results only. Returns V2F_OK only if the run itself answered code 0.
// The V2 answers twice: "type": 0 when the command is taken (the model is set up), then a "type": 1 event with the
// run's result. A non-zero code in either fails; only the type 1 answer with code 0 passes. code -1 = no answer.
int v2fConfirm(Stream &uart, uint32_t ms, int *code) {
  char line[200];
  *code = -1;
  v2fDrain(uart);
  uart.print("AT+INVOKE=1,0,1\r\n");
  uint32_t end = millis() + ms;
  while ((int32_t)(end - millis()) > 0) {
    if (!v2fLine(uart, line, sizeof(line), end)) continue;
    if (!strstr(line, "\"INVOKE\"")) continue;
    const char *c = strstr(line, "\"code\":"), *t = strstr(line, "\"type\":");
    if (!c || !t) continue;
    int got = atoi(c + 7), type = atoi(t + 7);  // atoi skips the space after the colon
    if (got != 0) {
      *code = got;
      return V2F_E_INVOKE;
    }
    if (type == 1) {
      *code = 0;
      return V2F_OK;
    }
  }
  return V2F_E_INVOKE;
}

uint32_t v2fPendingLen() {
  Preferences p;
  if (!p.begin(V2F_NVS_NAMESPACE, true)) return 0;  // never written: nothing pending
  uint32_t len = p.getUInt("pending", 0);
  p.end();
  return len;
}

const char *v2fErrName(int err) {
  switch (err) {
    case V2F_OK: return "ok";
    case V2F_E_GUARD: return "outside the model area";
    case V2F_E_NOT_TFLITE: return "not a TFLite file";
    case V2F_E_NO_VELA: return "not compiled by Vela";
    case V2F_E_TOO_BIG: return "too big";
    case V2F_E_SHA: return "SHA-256 mismatch";
    case V2F_E_SOURCE: return "can't read the new model";
    case V2F_E_I2C: return "I2C error";
    case V2F_E_AHB_TIMEOUT: return "back door timeout";
    case V2F_E_PP_TIMEOUT: return "page program timeout";
    case V2F_E_CRC: return "ISP CRC error";
    case V2F_E_NO_READS: return "ISP control word didn't read back";
    case V2F_E_NO_BACKUP: return "no previous model stored";
    case V2F_E_NO_BOOT: return "V2 didn't boot";
    case V2F_E_INVOKE: return "model doesn't load";
    case V2F_E_READ_ONLY: return "read-only build";
    case V2F_E_MEMORY: return "out of memory";
    default: return "?";
  }
}

#if !V2F_READ_ONLY

static void v2fSetPending(uint32_t len) {
  Preferences p;
  if (!p.begin(V2F_NVS_NAMESPACE, false)) return;
  if (len) p.putUInt("pending", len);
  else p.remove("pending");
  p.end();
}

// Write one word on the V2's bus. Only ever used for the ISP control register, with the one allowed value.
static int v2fSetIspControl() {
  const uint32_t addr = V2F_ISP_CTRL, val = V2F_ISP_CTRL_SECTOR_ERASE;
  v2fAddrCache = -1;
  // all four address bytes, then all four data bytes, in Seeed's order (interleaving them didn't take on the board)
  for (int i = 0; i < 4; i++)
    if (!v2fRegWrite(V2F_REG_ADDR + i, addr >> (8 * i))) return V2F_E_I2C;
  for (int i = 0; i < 4; i++)
    if (!v2fRegWrite(V2F_REG_WDATA + i, val >> (8 * i))) return V2F_E_I2C;
  if (!v2fRegWrite(V2F_REG_CMD, 0x01)) return V2F_E_I2C;  // 1 = write
  return v2fWaitIdle() ? V2F_OK : V2F_E_AHB_TIMEOUT;
}

// The last line of defence: every page address is checked again right before it goes out.
static bool v2fPageAllowed(uint32_t abs) {
  return abs >= V2F_ISP_WRITE_BASE + V2F_MODEL_START && abs <= V2F_ISP_WRITE_BASE + V2F_MODEL_END - V2F_PAGE &&
         abs % V2F_PAGE == 0;
}

static int v2fSendPage(uint32_t abs, const uint8_t *data) {
  if (!v2fPageAllowed(abs)) return V2F_E_GUARD;
  static uint8_t pkt[5 + V2F_PAGE];
  pkt[0] = V2F_PAGE_CMD;
  pkt[1] = abs, pkt[2] = abs >> 8, pkt[3] = abs >> 16, pkt[4] = abs >> 24;
  memcpy(pkt + 5, data, V2F_PAGE);
  Wire.beginTransmission(V2F_I2C_ADDR);
  if (Wire.write(pkt, sizeof(pkt)) != sizeof(pkt)) {
    Wire.endTransmission(true);
    return V2F_E_I2C;
  }
  return Wire.endTransmission(true) == 0 ? V2F_OK : V2F_E_I2C;
}

// Writes size bytes from src at flash offset off (padded with 0xFF to whole pages). The range must pass the
// guard. ISP mode is on only inside this call.
//
// The ISP engine only programs pages right after a reset: with the V2 app running it takes the control word but
// never finishes a page (board test 2026-12-04, and Seeed's tool is meant for a V2 that isn't running either). So
// every session starts by resetting the V2 (D3), waiting for 0x28 to ACK again (4-5 ms on the board; it doesn't
// ACK while held in reset), and turning ISP mode on at once, before the app gets going. The V2 is left in ISP limbo
// afterwards: the caller resets it again to boot it (v2fWriteAndRun).
int v2fWrite(uint32_t off, V2fRead src, void *ctx, uint32_t size, V2fProgress cb) {
  uint32_t pages = (size + V2F_PAGE - 1) / V2F_PAGE;
  if (!v2fGuard(off, pages * V2F_PAGE)) return V2F_E_GUARD;
  if (!v2fBegin()) return V2F_E_I2C;
  v2fResetV2();
  uint32_t t0 = millis();
  bool ack = false;
  while (!(ack = v2fProbe()) && millis() - t0 < V2F_ACK_AFTER_RESET_MS) {}
  if (!ack) {
    Serial.printf("[v2f] no ACK from 0x28 within %u ms of the reset: not writing\n", (unsigned)V2F_ACK_AFTER_RESET_MS);
    return V2F_E_I2C;
  }
  uint32_t ackMs = millis() - t0;
  if (!v2fRegWrite(V2F_REG_ISP, V2F_ISP_ON)) return V2F_E_I2C;
  int err = v2fSetIspControl();
  // The page-done counter and the CRCs are read through the back door. Before the first page, the control word just
  // written must read back exactly: otherwise nothing is written (every page would time out, after the first sector
  // had already been erased). Right after a reset it does (board test).
  uint32_t ctrl = 0;
  if (!err) err = v2fAhbRead(V2F_ISP_CTRL, &ctrl, 0);
  Serial.printf("[v2f] ACK %lu ms after the reset, ISP on, control word reads back %08lx\n", (unsigned long)ackMs,
                (unsigned long)ctrl);
  if (!err && ctrl != V2F_ISP_CTRL_SECTOR_ERASE && V2F_CHECK_READS) {
    Serial.printf("[v2f] expected %08lx: the ISP engine didn't take it, not writing\n",
                  (unsigned long)V2F_ISP_CTRL_SECTOR_ERASE);
    err = V2F_E_NO_READS;
  }
  uint32_t junk;
  if (!err) err = v2fAhbRead(V2F_ISP_STATUS_CLR, &junk, 0);  // reading it clears old CRC info
  uint8_t page[V2F_PAGE];
  t0 = millis();
  for (uint32_t p = 0; !err && p < pages; p++) {
    uint32_t at = p * V2F_PAGE, k = min((uint32_t)V2F_PAGE, size - at);
    memset(page, 0xFF, sizeof(page));
    if (!src(ctx, at, page, k)) {
      err = V2F_E_SOURCE;
      break;
    }
    if ((err = v2fSendPage(V2F_ISP_WRITE_BASE + off + at, page)) != V2F_OK) break;
    // Wait for the page-done counter to reach this page (or the CRC flag), like Seeed's tool
    uint32_t st = 0, since = millis();
    do {
      if ((err = v2fAhbRead(V2F_ISP_PP_COUNT, &st, V2F_READ_MODE & 2)) != V2F_OK) break;
      if (millis() - since > 3000) {
        err = V2F_E_PP_TIMEOUT;
        break;
      }
    } while (!((st >> 28) == 1 || (st & 0xFFFFF) == p + 1));
    if (err) break;
    if ((st >> 28) == 1 || (st >> 28) == 3) {  // the engine flags a CRC problem: compare its two CRCs
      uint32_t crcW = 0, crcR = 0;
      v2fAhbRead(V2F_ISP_CRC_W, &crcW, 0);
      v2fAhbRead(V2F_ISP_CRC_R, &crcR, 0);
      v2fAhbRead(V2F_ISP_STATUS_CLR, &junk, 0);
      if (crcW != crcR) {
        Serial.printf("[v2f] CRC error at 0x%06lx: wrote %08lx, read %08lx\n", (unsigned long)(off + at),
                      (unsigned long)crcW, (unsigned long)crcR);
        err = V2F_E_CRC;
      }
    }
    if (cb && (p % 16 == 15 || p + 1 == pages)) cb("write", (p + 1) * V2F_PAGE, pages * V2F_PAGE);
  }
  v2fAhbRead(V2F_ISP_STATUS_CLR, &junk, 0);
  v2fRegWrite(V2F_REG_ISP, V2F_ISP_OFF);  // always leave ISP mode
  Serial.printf("[v2f] wrote %lu pages at 0x%06lx in %lu ms: %s\n", (unsigned long)pages, (unsigned long)off,
                (unsigned long)(millis() - t0), v2fErrName(err));
  return err;
}

static void v2fRestart(Stream *uart, bool *booted) {
  v2fResetV2();
  if (uart) {
    *booted = v2fWaitBoot(*uart, 10000);
  } else {
    delay(3000);
    *booted = true;
  }
}

static void v2fSetGood(uint32_t len, const uint8_t *sha) {
  Preferences p;
  if (!p.begin(V2F_NVS_NAMESPACE, false)) return;
  if (len) {
    p.putBytes("goodSha", sha, 32);
    p.putUInt("goodLen", len);
  } else {
    p.remove("goodLen");
    p.remove("goodSha");
  }
  p.end();
}

// The previous good model: the file of the last model that went in and ran, kept in the second half of "spiffs".
// True only if NVS has one and the stored bytes still pass every check against its SHA-256.
bool v2fGoodModel(V2fPart *slot, uint32_t *len) {
  *len = 0;
  const esp_partition_t *part =
    esp_partition_find_first(ESP_PARTITION_TYPE_DATA, ESP_PARTITION_SUBTYPE_ANY, V2F_GOOD_PART_LABEL);
  if (!part) return false;
  *slot = {part, (part->size / 2) & ~(uint32_t)(V2F_SECTOR - 1)};
  uint8_t sha[32];
  Preferences p;
  if (!p.begin(V2F_NVS_NAMESPACE, true)) return false;
  uint32_t n = p.getUInt("goodLen", 0);
  bool haveSha = p.getBytes("goodSha", sha, 32) == 32;
  p.end();
  if (!n || !haveSha || n > slot->base) return false;
  if (v2fCheckModel(v2fReadPart, slot, n, sha, nullptr) != V2F_OK) return false;
  *len = n;
  return true;
}

// After a good install: copy the new file into the "previous good model" slot. The NVS record goes first, so a
// power cut halfway leaves no record rather than a broken copy with one.
static bool v2fKeepGood(V2fRead src, void *ctx, uint32_t size, const uint8_t *sha) {
  const esp_partition_t *part =
    esp_partition_find_first(ESP_PARTITION_TYPE_DATA, ESP_PARTITION_SUBTYPE_ANY, V2F_GOOD_PART_LABEL);
  if (!part) return false;
  V2fPart slot = {part, (part->size / 2) & ~(uint32_t)(V2F_SECTOR - 1)};
  if (src == v2fReadPart && ((V2fPart *)ctx)->part == slot.part && ((V2fPart *)ctx)->base == slot.base)
    return true;  // it already is the stored copy (a rollback or a recovery)
  uint32_t eraseLen = (size + V2F_SECTOR - 1) & ~(uint32_t)(V2F_SECTOR - 1);
  if (eraseLen > part->size - slot.base) return false;
  v2fSetGood(0, nullptr);
  if (esp_partition_erase_range(part, slot.base, eraseLen) != ESP_OK) return false;
  uint8_t *buf = (uint8_t *)malloc(1024);
  if (!buf) return false;
  bool ok = true;
  for (uint32_t off = 0; ok && off < size; off += 1024) {
    size_t k = min((uint32_t)1024, size - off);
    ok = src(ctx, off, buf, k) && esp_partition_write(part, slot.base + off, buf, k) == ESP_OK;
  }
  free(buf);
  if (ok) ok = v2fCheckModel(v2fReadPart, &slot, size, sha, nullptr) == V2F_OK;
  if (ok) v2fSetGood(size, sha);
  return ok;
}

// Write, reset, wait for the V2 to answer, test run. The same steps for a new model and for a rollback.
// v2fWrite resets the V2 into its ISP window itself, so the running model needs no AT+BREAK first. Afterwards the V2
// is reset again either way, so it boots: into the new model, or (if nothing was written) the one it had.
static int v2fWriteAndRun(V2fRead src, void *ctx, uint32_t size, Stream *uart, V2fProgress cb, int *code) {
  *code = -1;
  int err = v2fWrite(V2F_MODEL_START, src, ctx, size, cb);
  bool booted = false;
  v2fRestart(uart, &booted);
  if (err) return err;
  if (!booted) return V2F_E_NO_BOOT;
  return uart ? v2fConfirm(*uart, 5000, code) : V2F_OK;
}

// The whole job. src gives the new model's bytes (size of them); sha is what the VM said (or null).
// uart: the V2's serial link (D6/D7) for the boot and INVOKE checks; null skips them (not recommended).
int v2fFlashModel(V2fRead src, void *ctx, uint32_t size, const uint8_t *sha, Stream *uart, V2fProgress cb,
                  V2fResult *res) {
  *res = {V2F_OK, false, false, -1, false, false, false};
  int err = v2fCheckModel(src, ctx, size, sha, nullptr);  // 1. the file, before the V2 is touched
  uint32_t len = (size + V2F_SECTOR - 1) & ~(uint32_t)(V2F_SECTOR - 1);
  if (!err && !v2fGuard(V2F_MODEL_START, len)) err = V2F_E_GUARD;
  if (!err && (!v2fBegin() || !v2fProbe())) err = V2F_E_I2C;
  if (err) {
    v2fEnd();
    return res->err = err;
  }

  V2fPart good;
  uint32_t goodLen = 0;
  res->hadPrevious = v2fGoodModel(&good, &goodLen);
  if (!res->hadPrevious) Serial.println("[v2f] no previous model stored on the ESP: if this one fails, nothing to put back");

  v2fBusy = true;
  v2fSetPending(len);  // from here a power cut leaves a half-written model: the next boot deals with it
  err = v2fWriteAndRun(src, ctx, size, uart, cb, &res->invokeCode);  // 2-5
  if (!err) {
    res->confirmed = uart != nullptr;
    v2fSetPending(0);
    res->kept = v2fKeepGood(src, ctx, size, sha);  // the rollback for next time
    if (!res->kept) Serial.println("[v2f] couldn't keep a copy of this model on the ESP for next time");
    v2fBusy = false;
    v2fEnd();
    return res->err = V2F_OK;
  }

  Serial.printf("[v2f] new model failed (%s, test run code %d)\n", v2fErrName(err), res->invokeCode);
  res->err = err;
  if (res->hadPrevious) {  // 6. put the previous good model back, the same way
    Serial.printf("[v2f] putting the previous model back (%lu bytes)\n", (unsigned long)goodLen);
    int code;
    int rerr = v2fWriteAndRun(v2fReadPart, &good, goodLen, uart, cb, &code);
    res->rolledBack = rerr == V2F_OK || rerr == V2F_E_NO_BOOT || rerr == V2F_E_INVOKE;  // the bytes went in
    res->rollbackConfirmed = rerr == V2F_OK && uart;
    if (res->rolledBack) v2fSetPending(0);
  } else {
    v2fSetPending(0);  // nothing to put back at boot either
    Serial.println("[v2f] the V2 may have no working model now: flash one over its USB (v2_firmware/flash.py --model)");
  }
  v2fBusy = false;
  v2fEnd();
  return err;
}

// At boot, before anything else talks to the V2: if a write was cut off (the NVS marker is still there), write the
// previous good model back and check it runs. No stored model: just say so and forget the marker.
// Nothing pending: V2F_OK. The marker stays only if the rewrite itself fails, so the next boot tries again.
int v2fRecover(Stream *uart, V2fProgress cb, bool *confirmed) {
  *confirmed = false;
  if (!v2fPendingLen()) return V2F_OK;
  V2fPart good;
  uint32_t goodLen = 0;
  if (!v2fGoodModel(&good, &goodLen)) {
    Serial.println("[v2f] a model write was cut off and no previous model is stored on the ESP: the V2 may need its "
                   "model flashed over USB (v2_firmware/flash.py --model)");
    v2fSetPending(0);
    return V2F_E_NO_BACKUP;
  }
  if (!v2fBegin() || !v2fProbe()) {
    v2fEnd();
    return V2F_E_I2C;  // marker kept: tried again next boot
  }
  v2fBusy = true;
  Serial.printf("[v2f] a model write was cut off: putting the previous model back (%lu bytes)\n", (unsigned long)goodLen);
  int code;
  int err = v2fWriteAndRun(v2fReadPart, &good, goodLen, uart, cb, &code);
  if (err == V2F_OK || err == V2F_E_NO_BOOT || err == V2F_E_INVOKE) v2fSetPending(0);  // the bytes went in
  *confirmed = err == V2F_OK && uart;
  v2fBusy = false;
  v2fEnd();
  return err;
}

#else

int v2fRecover(Stream *, V2fProgress, bool *confirmed) {
  *confirmed = false;
  return v2fPendingLen() ? V2F_E_READ_ONLY : V2F_OK;
}
int v2fWrite(uint32_t, V2fRead, void *, uint32_t, V2fProgress) { return V2F_E_READ_ONLY; }
int v2fFlashModel(V2fRead, void *, uint32_t, const uint8_t *, Stream *, V2fProgress, V2fResult *res) {
  if (res) res->err = V2F_E_READ_ONLY;
  return V2F_E_READ_ONLY;
}

#endif
