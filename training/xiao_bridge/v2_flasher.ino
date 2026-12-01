// v2_flasher: put a model into the V2's flash at 0x400000 over I2C, check it, and roll back if it doesn't load.
// Settings, register map, sources and the list of calls: v2_flasher.h.
//
// v2fFlashModel() in order:
//   1. checks the new file (TFL3, size, "ethos-u", SHA-256) before touching the V2
//   2. copies the bytes it will overwrite out of the V2 (read-back) into ESP flash: the rollback copy
//   3. stops the V2's model (AT+BREAK), turns ISP mode on, writes 256-byte pages; the ISP engine erases each
//      4 KB sector as it reaches it and CRC-checks every page itself
//   4. ISP off, resets the V2 (D3), waits for it to answer
//   5. reads the model back through XIP and compares the SHA-256
//   6. AT+INVOKE=1,0,1 must answer code 0
//   Any failure after step 3 started: writes the rollback copy back the same way, resets, checks again.

volatile bool v2fBusy = false;
static int32_t v2fAddrCache = -1;  // high 24 bits last written to the address registers (READ_MODE bit 0)

bool v2fBegin() {
  static bool started = false;
  if (started) return true;
  Wire.setBufferSize(300);  // a page packet is 261 bytes; must be set before begin()
  if (!Wire.begin(V2F_SDA_PIN, V2F_SCL_PIN, V2F_I2C_HZ)) return false;
  Wire.setTimeOut(V2F_I2C_TIMEOUT_MS);
  started = true;
  return true;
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
    case V2F_E_VERIFY: return "read-back differs";
    case V2F_E_NO_BACKUP: return "no rollback copy";
    case V2F_E_BACKUP_STORE: return "ESP flash error";
    case V2F_E_NO_BOOT: return "V2 didn't boot";
    case V2F_E_INVOKE: return "model doesn't load";
    case V2F_E_READ_ONLY: return "read-only build";
    case V2F_E_MEMORY: return "out of memory";
    case V2F_E_PENDING: return "an earlier write never finished";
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
  for (int i = 0; i < 4; i++)
    if (!v2fRegWrite(V2F_REG_ADDR + i, addr >> (8 * i)) || !v2fRegWrite(V2F_REG_WDATA + i, val >> (8 * i)))
      return V2F_E_I2C;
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
int v2fWrite(uint32_t off, V2fRead src, void *ctx, uint32_t size, V2fProgress cb) {
  uint32_t pages = (size + V2F_PAGE - 1) / V2F_PAGE;
  if (!v2fGuard(off, pages * V2F_PAGE)) return V2F_E_GUARD;
  if (!v2fBegin() || !v2fProbe()) return V2F_E_I2C;
  if (!v2fRegWrite(V2F_REG_ISP, V2F_ISP_ON)) return V2F_E_I2C;
  int err = v2fSetIspControl();
  uint32_t junk;
  if (!err) err = v2fAhbRead(V2F_ISP_STATUS_CLR, &junk, 0);  // reading it clears old CRC info
  uint8_t page[V2F_PAGE];
  uint32_t t0 = millis();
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

// Read the V2's flash in 4 KB pieces into an ESP partition slice (the rollback copy).
static int v2fBackup(uint32_t len, V2fPart *bk, V2fProgress cb) {
  if (!bk->part || bk->base + len > bk->part->size) return V2F_E_BACKUP_STORE;
  if (esp_partition_erase_range(bk->part, bk->base, len) != ESP_OK) return V2F_E_BACKUP_STORE;
  uint8_t *buf = (uint8_t *)malloc(V2F_SECTOR);
  if (!buf) return V2F_E_MEMORY;
  int err = V2F_OK;
  for (uint32_t at = 0; at < len && !err; at += V2F_SECTOR) {
    err = v2fReadFlash(V2F_MODEL_START + at, buf, V2F_SECTOR, V2F_READ_MODE);
    if (!err && esp_partition_write(bk->part, bk->base + at, buf, V2F_SECTOR) != ESP_OK) err = V2F_E_BACKUP_STORE;
    if (cb) cb("backup", at + V2F_SECTOR, len);
  }
  // A rollback copy is only worth having if it holds the old model: "TFL3" must be at bytes 4-7.
  // (This also catches a read-back that "works" but returns junk.)
  if (!err && esp_partition_read(bk->part, bk->base, buf, 8) == ESP_OK && memcmp(buf + 4, "TFL3", 4) != 0) {
    Serial.printf("[v2f] the bytes at 0x400000 don't start like a model: %02x %02x %02x %02x %02x %02x %02x %02x\n",
                  buf[0], buf[1], buf[2], buf[3], buf[4], buf[5], buf[6], buf[7]);
    err = V2F_E_NO_BACKUP;
  }
  free(buf);
  return err;
}

// Read size bytes back through XIP and hash them.
static int v2fReadbackSha(uint32_t size, uint8_t *out, V2fProgress cb) {
  uint8_t *buf = (uint8_t *)malloc(1024);
  if (!buf) return V2F_E_MEMORY;
  mbedtls_sha256_context sha;
  mbedtls_sha256_init(&sha);
  mbedtls_sha256_starts(&sha, 0);
  int err = V2F_OK;
  for (uint32_t at = 0; at < size && !err; at += 1024) {
    uint32_t k = min((uint32_t)1024, size - at);
    err = v2fReadFlash(V2F_MODEL_START + at, buf, (k + 3) & ~3UL, V2F_READ_MODE);
    if (!err) mbedtls_sha256_update(&sha, buf, k);
    if (cb && (at % 8192 == 0 || at + k >= size)) cb("verify", at + k, size);
  }
  mbedtls_sha256_finish(&sha, out);
  mbedtls_sha256_free(&sha);
  free(buf);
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

// The whole job. src gives the new model's bytes (size of them); sha is what the VM said (or null).
// uart: the V2's serial link (D6/D7) for the boot and INVOKE checks; null skips them (not recommended).
int v2fFlashModel(V2fRead src, void *ctx, uint32_t size, const uint8_t *sha, Stream *uart, V2fProgress cb,
                  V2fResult *res) {
  *res = {V2F_OK, false, false, false, -1, false, false};
  uint8_t fileSha[32];
  int err = v2fCheckModel(src, ctx, size, sha, fileSha);
  uint32_t len = (size + V2F_SECTOR - 1) & ~(uint32_t)(V2F_SECTOR - 1);
  if (!err && !v2fGuard(V2F_MODEL_START, len)) err = V2F_E_GUARD;
  if (!err && v2fPendingLen()) err = V2F_E_PENDING;  // a new copy now could save a half-written model over the good one
  if (!err && (!v2fBegin() || !v2fProbe())) err = V2F_E_I2C;
  if (err) return res->err = err;

  v2fBusy = true;
  // 2. The rollback copy: exactly the sectors we're about to overwrite, read from the V2 itself.
  const esp_partition_t *part =
    esp_partition_find_first(ESP_PARTITION_TYPE_DATA, ESP_PARTITION_SUBTYPE_ANY, V2F_BACKUP_PART_LABEL);
  uint32_t half = part ? (part->size / 2) & ~(uint32_t)(V2F_SECTOR - 1) : 0;
  V2fPart bk = {part, half};  // the second half
  if (len > half) {
    v2fBusy = false;
    return res->err = V2F_E_BACKUP_STORE;
  }
  err = v2fBackup(len, &bk, cb);
  if (err) {
    Serial.printf("[v2f] no rollback copy (%s): not flashing\n", v2fErrName(err));
    v2fBusy = false;
    return res->err = V2F_E_NO_BACKUP;
  }
  res->backedUp = true;

  // 3. Stop the model so nothing reads flash through XIP while ISP mode has it, then write.
  if (uart) {
    uart->print("AT+BREAK\r\n");
    delay(300);
  }
  v2fSetPending(len);  // from here a power cut leaves a half-written model: the next boot puts the copy back
  err = v2fWrite(V2F_MODEL_START, src, ctx, size, cb);

  // 4-6. Reset, read back, run it.
  bool booted = false;
  if (!err) {
    v2fRestart(uart, &booted);
    if (!booted) err = V2F_E_NO_BOOT;
  }
  if (!err) {
    uint8_t back[32];
    int rerr = v2fReadbackSha(size, back, cb);
    if (rerr) {
      Serial.printf("[v2f] read-back not possible (%s); relying on the ISP CRC and INVOKE\n", v2fErrName(rerr));
    } else if (memcmp(back, fileSha, 32) != 0) {
      err = V2F_E_VERIFY;
    } else {
      res->verified = true;
    }
  }
  if (!err && uart) {
    err = v2fConfirm(*uart, 5000, &res->invokeCode);
    res->confirmed = !err;
  }
  if (!err) {
    v2fSetPending(0);
    v2fBusy = false;
    return res->err = V2F_OK;
  }

  // Rollback: put the old sectors back, the same way.
  Serial.printf("[v2f] new model failed (%s): rolling back\n", v2fErrName(err));
  res->err = err;
  if (v2fWrite(V2F_MODEL_START, v2fReadPart, &bk, len, cb) == V2F_OK) {
    res->rolledBack = true;
    v2fSetPending(0);  // the old bytes are back (if this write failed, the marker stays and the next boot retries)
    v2fRestart(uart, &booted);
    int code;
    if (booted && uart) res->rollbackConfirmed = v2fConfirm(*uart, 5000, &code) == V2F_OK;
  }
  v2fBusy = false;
  return err;
}

// At boot, before anything else talks to the V2: if a write was cut off (the NVS marker is still there), write the
// rollback copy back over exactly those sectors, reset the V2 and check the old model runs. Nothing pending: V2F_OK.
// The copy is never retaken here. The marker is cleared once the copy is back in; it stays if that write fails.
int v2fRecover(Stream *uart, V2fProgress cb, bool *confirmed) {
  *confirmed = false;
  uint32_t len = v2fPendingLen();
  if (!len) return V2F_OK;
  const esp_partition_t *part =
    esp_partition_find_first(ESP_PARTITION_TYPE_DATA, ESP_PARTITION_SUBTYPE_ANY, V2F_BACKUP_PART_LABEL);
  uint32_t half = part ? (part->size / 2) & ~(uint32_t)(V2F_SECTOR - 1) : 0;
  V2fPart bk = {part, half};
  uint8_t head[8];
  if (!part || len > half || len % V2F_SECTOR || !v2fGuard(V2F_MODEL_START, len) ||
      esp_partition_read(part, half, head, sizeof(head)) != ESP_OK || memcmp(head + 4, "TFL3", 4) != 0) {
    Serial.println("[v2f] interrupted write, but the rollback copy isn't usable: forgetting it. Reflash the model "
                   "over the V2's USB (v2_firmware/flash.py --model)");
    v2fSetPending(0);
    return V2F_E_NO_BACKUP;
  }
  if (!v2fBegin() || !v2fProbe()) return V2F_E_I2C;  // marker kept: tried again next boot
  v2fBusy = true;
  Serial.printf("[v2f] a model write was cut off: putting the old model back (%lu bytes)\n", (unsigned long)len);
  if (uart) {
    uart->print("AT+BREAK\r\n");
    delay(300);
  }
  int err = v2fWrite(V2F_MODEL_START, v2fReadPart, &bk, len, cb);
  if (!err) {
    v2fSetPending(0);
    bool booted = false;
    v2fRestart(uart, &booted);
    int code;
    *confirmed = booted && uart && v2fConfirm(*uart, 5000, &code) == V2F_OK;
  }
  v2fBusy = false;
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
