// vm_client: TLS, a tiny HTTP/1.1 client, the device API (CONTRACT.md), the clip upload and the model download.
// Types, settings and the list of calls are in vm_client.h. Plain-English rules there too.
//
// One TLS session at a time (vmTls). Calls to the VM keep it open (keep-alive) so a run of calls pays for one
// handshake; a call to another host (S3, the registry) closes it first. vmLoop() closes it when idle.

#include "vm_ca.h"

static NetworkClientSecure vmTls;
static char vmTlsHost[64] = "";
static uint16_t vmTlsPort = 0;
static uint32_t vmTlsUsedAt = 0;
static char vmKey[65] = "";
static char vmHost[64] = VM_HOST;
int vmLastHttp = 0;  // the last HTTP status (0 = none)

// ---- setup ----

// deviceKey: 64 hex characters (32 random bytes), from secrets.h or wherever setup keeps it.
// host: normally VM_HOST.
bool vmBegin(const char *deviceKey, const char *host) {
  vmKey[0] = 0;
  if (!deviceKey || strlen(deviceKey) != 64) return false;
  for (int i = 0; i < 64; i++)
    if (!isxdigit((unsigned char)deviceKey[i])) return false;
  strlcpy(vmKey, deviceKey, sizeof(vmKey));
  if (host && *host) strlcpy(vmHost, host, sizeof(vmHost));
  return true;
}

#ifndef VM_HOST_IS_PLACEHOLDER
#define VM_HOST_IS_PLACEHOLDER 0
#endif
bool vmCaIsPlaceholder() { return OPENCORN_CA_IS_PLACEHOLDER || VM_HOST_IS_PLACEHOLDER; }  // either: play only

void vmHeap(const char *tag) {
  Serial.printf("[vm] heap %s: free %u, biggest block %u, lowest ever %u\n", tag, (unsigned)ESP.getFreeHeap(),
                (unsigned)ESP.getMaxAllocHeap(), (unsigned)ESP.getMinFreeHeap());
}

static bool vmEndsWith(const char *s, const char *suffix) {
  size_t a = strlen(s), b = strlen(suffix);
  return a > b && strcasecmp(s + a - b, suffix) == 0;
}

// Which CA a host gets. Null = we don't talk to it.
static const char *vmCaFor(const char *host) {
  if (strcasecmp(host, vmHost) == 0) return vmCaIsPlaceholder() ? nullptr : OPENCORN_CA_PEM;
  if (vmEndsWith(host, VM_PUBLIC_SUFFIX)) return PUBLIC_CA_PEM;
  return nullptr;
}

void vmClose() {
  if (vmTlsHost[0]) vmTls.stop();
  vmTlsHost[0] = 0;
  vmTlsPort = 0;
}

// timeoutMs covers the TCP connect and the TLS handshake together: a third for the connect (one round trip), the
// rest for the handshake. The connect's share is also the session's per-write stall limit. DNS isn't in it.
static int vmOpen(const char *host, uint16_t port, bool *reused, uint32_t timeoutMs) {
  *reused = false;
  if (WiFi.status() != WL_CONNECTED) return VM_E_CONNECT;
  const char *ca = vmCaFor(host);
  if (!ca) {
    Serial.printf("[vm] refusing %s: no trusted CA for it\n", host);
    return VM_E_CONFIG;
  }
  if (vmTlsHost[0] && vmTls.connected() && port == vmTlsPort && strcasecmp(host, vmTlsHost) == 0) {
    *reused = true;
    return VM_OK;
  }
  vmClose();
  vmTls.setCACert(ca);
  if (timeoutMs < 2000) timeoutMs = 2000;
  uint32_t connectMs = timeoutMs / 3;
  vmTls.setHandshakeTimeout((timeoutMs - connectMs) / 1000);  // whole seconds, rounded down
  if (!vmTls.connect(host, port, connectMs)) {
    char err[100];
    vmTls.lastError(err, sizeof(err));
    Serial.printf("[vm] TLS to %s failed: %s\n", host, err);
    vmTls.stop();
    return VM_E_CONNECT;
  }
  strlcpy(vmTlsHost, host, sizeof(vmTlsHost));
  vmTlsPort = port;
  return VM_OK;
}

// Splits https://host[:port]/path?query. Only https.
static bool vmParseUrl(const char *url, char *host, size_t hostMax, uint16_t *port, const char **path) {
  if (strncasecmp(url, "https://", 8) != 0) return false;
  const char *h = url + 8;
  const char *end = h + strcspn(h, ":/?");
  size_t n = end - h;
  if (!n || n >= hostMax) return false;
  memcpy(host, h, n);
  host[n] = 0;
  *port = 443;
  if (*end == ':') {
    *port = atoi(end + 1);
    end += strcspn(end, "/?");
  }
  *path = *end ? end : "/";
  return *port != 0;
}

// ---- HTTP ----

static int vmByte(uint32_t deadline) {  // one byte, or -1 on timeout/closed
  while ((int32_t)(deadline - millis()) > 0) {
    int c = vmTls.read();
    if (c >= 0) return c;
    if (!vmTls.connected() && !vmTls.available()) return -1;
    delay(1);
  }
  return -1;
}

// One header line without CRLF. Longer lines are cut to max-1. Returns the length, or -1.
static int vmLine(char *buf, size_t max, uint32_t deadline, bool *gotAny) {
  size_t n = 0;
  for (;;) {
    int c = vmByte(deadline);
    if (c < 0) return -1;
    if (gotAny) *gotAny = true;
    if (c == '\n') break;
    if (c != '\r' && n + 1 < max) buf[n++] = c;
  }
  buf[n] = 0;
  return n;
}

// Sends the request line and headers in one write. bodyLen < 0 = no Content-Length.
static bool vmSendHead(const char *method, const char *host, const char *path, const char *bearer,
                       const char *contentType, int32_t bodyLen) {
  size_t cap = strlen(path) + strlen(host) + (bearer ? strlen(bearer) : 0) + 256;
  char *h = (char *)malloc(cap);
  if (!h) return false;
  int n = snprintf(h, cap, "%s %s HTTP/1.1\r\nHost: %s\r\nUser-Agent: opencorn-cam/1\r\nConnection: keep-alive\r\n",
                   method, path, host);
  if (bearer) n += snprintf(h + n, cap - n, "Authorization: Bearer %s\r\n", bearer);
  if (contentType) n += snprintf(h + n, cap - n, "Content-Type: %s\r\n", contentType);
  if (bodyLen >= 0) n += snprintf(h + n, cap - n, "Content-Length: %ld\r\n", (long)bodyLen);
  n += snprintf(h + n, cap - n, "\r\n");
  bool ok = n < (int)cap && vmTls.write((const uint8_t *)h, n) == (size_t)n;
  free(h);
  vmTlsUsedAt = millis();
  return ok;
}

// Reads the status line and the headers we care about. VM_E_CONNECT if the server closed before a byte
// (a kept-alive session the server already dropped: the caller retries once on a fresh one).
static int vmReadHead(VmResp *r, uint32_t deadline) {
  *r = {0, -1, false, false, nullptr};
  char *line = (char *)malloc(VM_MAX_LOCATION + 32);
  if (!line) return VM_E_MEMORY;
  bool gotAny = false;
  int err = VM_OK;
  int n = vmLine(line, VM_MAX_LOCATION + 32, deadline, &gotAny);
  if (n < 0) {
    err = gotAny ? VM_E_TIMEOUT : VM_E_CONNECT;
  } else if (strncmp(line, "HTTP/1.", 7) != 0 || n < 12) {
    err = VM_E_PROTOCOL;
  } else {
    r->status = atoi(line + 9);
    while ((n = vmLine(line, VM_MAX_LOCATION + 32, deadline, nullptr)) > 0) {
      char *colon = strchr(line, ':');
      if (!colon) continue;
      *colon = 0;
      char *v = colon + 1;
      while (*v == ' ') v++;
      if (!strcasecmp(line, "Content-Length")) r->length = atol(v);
      else if (!strcasecmp(line, "Transfer-Encoding")) r->chunked = strcasestr(v, "chunked") != nullptr;
      else if (!strcasecmp(line, "Connection")) r->close = strcasestr(v, "close") != nullptr;
      else if (!strcasecmp(line, "Location") && !r->location) r->location = strdup(v);
    }
    if (n < 0) err = VM_E_TIMEOUT;
  }
  free(line);
  vmLastHttp = r->status;
  return err;
}

// Body bytes go to sink(ctx, data, n); it returns false to stop. Handles Content-Length, chunked, or until close.
static int vmReadBody(VmResp *r, VmSink sink, void *ctx, uint32_t deadline) {
  if ((r->status >= 100 && r->status < 200) || r->status == 204 || r->status == 304) return VM_OK;  // never a body
  uint8_t buf[512];
  auto pump = [&](int32_t want) -> int {  // want < 0: until closed
    while (want != 0) {
      if ((int32_t)(deadline - millis()) <= 0) return VM_E_TIMEOUT;
      size_t ask = want < 0 || want > (int32_t)sizeof(buf) ? sizeof(buf) : want;
      int got = vmTls.read(buf, ask);
      if (got <= 0) {
        if (!vmTls.connected() && !vmTls.available()) return want < 0 ? VM_OK : VM_E_PROTOCOL;
        delay(1);
        continue;
      }
      if (want > 0) want -= got;
      if (!sink(ctx, buf, got)) return VM_E_TOO_BIG;
    }
    return VM_OK;
  };
  int err;
  if (r->chunked) {
    char line[24];
    for (;;) {
      if (vmLine(line, sizeof(line), deadline, nullptr) < 0) return VM_E_TIMEOUT;
      long size = strtol(line, nullptr, 16);
      if (size <= 0) break;
      if ((err = pump(size)) != VM_OK) return err;
      if (vmLine(line, sizeof(line), deadline, nullptr) < 0) return VM_E_TIMEOUT;  // CRLF after the data
    }
    while (vmLine(line, sizeof(line), deadline, nullptr) > 0) {}  // trailers
    err = VM_OK;
  } else if (r->length >= 0) {
    err = pump(r->length);
  } else {
    r->close = true;
    err = pump(-1);
  }
  vmTlsUsedAt = millis();
  return err;
}

static bool vmSinkDiscard(void *, const uint8_t *, size_t) { return true; }

static bool vmSinkBuf(void *ctx, const uint8_t *data, size_t n) {
  VmBuf *b = (VmBuf *)ctx;
  if (b->n + n > b->max) return false;
  memcpy(b->p + b->n, data, n);
  b->n += n;
  return true;
}

// A JSON call to the device API. body may be null. The answer is parsed into doc. timeoutMs covers all of it:
// connecting, the handshake, the request and the whole answer.
static int vmJson(const char *method, const char *path, const char *body, JsonDocument &doc, uint32_t timeoutMs) {
  if (!vmKey[0] || vmCaIsPlaceholder()) return VM_E_CONFIG;
  char full[128];
  snprintf(full, sizeof(full), VM_API "%s", path);
  size_t bodyLen = body ? strlen(body) : 0;
  uint32_t deadline = millis() + timeoutMs;
  for (int attempt = 0; attempt < 2; attempt++) {
    bool reused;
    int32_t left = deadline - millis();
    if (left <= 0) return VM_E_TIMEOUT;
    int err = vmOpen(vmHost, VM_PORT, &reused, left);
    if (err) return err;
    bool post = strcmp(method, "GET") != 0;
    bool ok = vmSendHead(method, vmHost, full, vmKey, body ? "application/json" : nullptr, post ? (int32_t)bodyLen : -1);
    if (ok && bodyLen) ok = vmTls.write((const uint8_t *)body, bodyLen) == bodyLen;
    VmResp r = {0, -1, false, false, nullptr};
    err = ok ? vmReadHead(&r, deadline) : VM_E_CONNECT;
    if (err == VM_E_CONNECT && reused) {  // the server closed our kept-alive session: once more, fresh
      vmClose();
      continue;
    }
    if (err) {
      free(r.location);
      vmClose();
      return err;
    }
    free(r.location);
    VmBuf b = {(char *)malloc(VM_MAX_BODY + 1), 0, VM_MAX_BODY};
    if (!b.p) {
      vmClose();
      return VM_E_MEMORY;
    }
    err = vmReadBody(&r, vmSinkBuf, &b, deadline);
    if (err || r.close) vmClose();
    if (!err) {
      b.p[b.n] = 0;
      if (r.status < 200 || r.status > 299) {
        Serial.printf("[vm] %s %s: HTTP %d %s\n", method, path, r.status, b.p);
        // 401 and 409 are the VM's own decisions (key unknown, training off); vmLastHttp alone can't tell, as S3
        // and the registry set it too
        err = r.status == 401 ? VM_E_AUTH : r.status == 409 ? VM_E_CONFLICT : VM_E_HTTP;
      } else if (deserializeJson(doc, (const char *)b.p, b.n)) {
        err = VM_E_JSON;
      }
    }
    free(b.p);
    return err;
  }
  return VM_E_CONNECT;
}

// ---- the device API ----

// GET /mode into m (play unless the VM clearly says train).
static int vmModeQuery(VmModeInfo *m) {
  *m = {false, "", 0, 0, 0};
  JsonDocument doc;
  int err = vmJson("GET", "/mode", nullptr, doc, VM_MODE_TIMEOUT_MS);
  if (!err) {
    const char *mode = doc["mode"] | "play";
    m->train = strcmp(mode, "train") == 0;
    strlcpy(m->goal, doc["goal"] | "", sizeof(m->goal));
    m->roundSize = doc["round_size"] | 0;
    m->collected = doc["collected"] | 0;
    m->expiresInS = doc["expires_in_s"] | 0;
  }
  return err;
}

// GET /mode, once at startup. Any failure or timeout means play (returns false).
bool vmAskMode(VmModeInfo *out) {
  VmModeInfo m;
  uint32_t t0 = millis();
  int err = vmModeQuery(&m);
  Serial.printf("[vm] mode: %s (%s, %u ms)\n", m.train ? "train" : "play", err ? "failed, so play" : "from the VM",
                (unsigned)(millis() - t0));
  if (out) *out = m;
  return m.train;
}

void vmTicketFree(VmClipTicket *t) {
  free(t->uploadUrl);
  t->uploadUrl = nullptr;
}

// POST /clips with a JSON body, into t.
static int vmPostClips(const char *body, VmClipTicket *t) {
  memset(t, 0, sizeof(*t));
  JsonDocument doc;
  int err = vmJson("POST", "/clips", body, doc, VM_TIMEOUT_MS);
  if (err) return err;
  const char *id = doc["clip_id"], *url = doc["upload_url"];
  if (!id || !url) return VM_E_JSON;
  strlcpy(t->clipId, id, sizeof(t->clipId));
  t->uploadUrl = strdup(url);
  t->expiresInS = doc["expires_in_s"] | 0;
  return t->uploadUrl ? VM_OK : VM_E_MEMORY;
}

// POST /clips for a frozen clip: asks for a one-time upload link. trigger is "motion" or "model". With
// VM_SEND_CLIP_SIZE it also sends the clip's size: the VM signs it into the link, so S3 takes exactly that many
// bytes and no more. Used when there's no fresh prefetched link.
int vmStartClip(const char *trigger, uint16_t frames, VmClipTicket *t) {
  memset(t, 0, sizeof(*t));
  if (strcmp(trigger, "motion") && strcmp(trigger, "model")) return VM_E_CONFIG;
  char body[80];
  uint32_t size = VM_SEND_CLIP_SIZE ? clipBinSize() : 0;
  if (size && size <= VM_UPLOAD_MAX)
    snprintf(body, sizeof(body), "{\"trigger\":\"%s\",\"frames\":%u,\"size\":%lu}", trigger, frames, (unsigned long)size);
  else
    snprintf(body, sizeof(body), "{\"trigger\":\"%s\",\"frames\":%u}", trigger, frames);
  return vmPostClips(body, t);
}

// POST /clips with {}: a link for the next throw, fetched ahead (CONTRACT.md). No size is signed into it, so it
// takes any clip up to 512 KB (the VM checks at /done); the trigger goes with /done instead.
int vmNewTicket(VmClipTicket *t) { return vmPostClips("{}", t); }

// (Here, not in vm_client.h: a function body in the header would make Arduino put its generated prototypes
// above the sketch's includes.) Passes writes on until a deadline, then refuses them. One write can still stall for the socket's own timeout,
// but no new one starts after the deadline (the upload's 30 s covers sending the body too).
class VmDeadlinePrint : public Print {
 public:
  VmDeadlinePrint(Print &out, uint32_t deadline) : out_(out), deadline_(deadline) {}
  size_t write(uint8_t c) override { return write(&c, 1); }
  size_t write(const uint8_t *p, size_t n) override {
    if ((int32_t)(deadline_ - millis()) <= 0) return 0;
    size_t w = out_.write(p, n);
    vTaskDelay(1);  // a breath between pieces: loop() keeps the strip and the camera link smooth
    return w;
  }
  bool late() const { return (int32_t)(deadline_ - millis()) <= 0; }

 private:
  Print &out_;
  uint32_t deadline_;
};

// One PUT of clip.bin, everything (connect, body, answer) within VM_UPLOAD_TIMEOUT_MS.
static int vmPutClip(const char *host, uint16_t port, const char *path, uint32_t size) {
  uint32_t t0 = millis(), deadline = t0 + VM_UPLOAD_TIMEOUT_MS;
  bool reused;
  vmClose();  // one session at a time: the VM's goes
  int err = vmOpen(host, port, &reused, VM_TIMEOUT_MS);
  if (err) return err;
  // Presigned: no Authorization header, the link carries the signature. Never the device key.
  if (!vmSendHead("PUT", host, path, nullptr, "application/octet-stream", size)) {
    vmClose();
    return VM_E_CONNECT;
  }
  VmDeadlinePrint out(vmTls, deadline);
  uint32_t sent = clipWrite(out);
  if (sent != size) {
    Serial.printf("[vm] upload cut short: %u of %u bytes%s\n", (unsigned)sent, (unsigned)size, out.late() ? ", out of time" : "");
    vmClose();
    return out.late() ? VM_E_TIMEOUT : VM_E_CONNECT;
  }
  VmResp r;
  err = vmReadHead(&r, deadline);
  free(r.location);
  if (!err) {
    bool good = r.status >= 200 && r.status <= 299;
    int bodyErr = vmReadBody(&r, vmSinkDiscard, nullptr, deadline);
    if (!good) err = VM_E_HTTP;
    else if (bodyErr) Serial.printf("[vm] upload: S3 said %d, the rest of its answer didn't come (%d): counts as sent\n", r.status, bodyErr);
  }
  vmClose();  // S3 isn't reused
  Serial.printf("[vm] upload %u bytes, %u photos: %s (HTTP %d, %u ms)\n", (unsigned)size, clipFrameCount(),
                err ? "failed" : "ok", r.status, (unsigned)(millis() - t0));
  return err;
}

// PUT clip.bin to the presigned S3 link, streamed from the clip buffer. The clip must be frozen (clipFreeze()).
// A PUT that gets no answer or a 5xx is sent once more: the link lasts 10 minutes and a PUT can be repeated.
int vmUploadClip(const VmClipTicket *t) {
  if (!t->uploadUrl) return VM_E_CONFIG;
  uint32_t size = clipBinSize();
  if (!size) return VM_E_NO_CLIP;
  if (size > VM_UPLOAD_MAX) return VM_E_TOO_BIG;
  char host[64];
  uint16_t port;
  const char *path;
  if (!vmParseUrl(t->uploadUrl, host, sizeof(host), &port, &path)) return VM_E_REDIRECT;
  int err = vmPutClip(host, port, path, size);
  bool again = err == VM_E_CONNECT || err == VM_E_TIMEOUT || err == VM_E_PROTOCOL || (err == VM_E_HTTP && vmLastHttp >= 500);
  if (again) {
    Serial.printf("[vm] upload failed (%d), sending it once more\n", err);
    vTaskDelay(pdMS_TO_TICKS(1000));  // lets the network stack let go of the dropped connection's buffers first
    err = vmPutClip(host, port, path, size);
  }
  return err;
}

// POST /clips/<id>/done: the VM unpacks it and moves the bar. trigger ("motion"/"model", or null) goes in the body.
int vmClipDone(const char *clipId, const char *trigger, VmDone *out) {
  char path[64], body[32];
  snprintf(path, sizeof(path), "/clips/%s/done", clipId);
  if (trigger && *trigger) snprintf(body, sizeof(body), "{\"trigger\":\"%s\"}", trigger);
  JsonDocument doc;
  int err = vmJson("POST", path, trigger && *trigger ? body : nullptr, doc, VM_TIMEOUT_MS);
  if (err) return err;
  if (out) {
    out->collected = doc["collected"] | 0;
    out->roundSize = doc["round_size"] | 0;
    out->training = doc["training"] | false;
  }
  return VM_OK;
}

void vmStatusFree(VmStatus *s) {
  free(s->install.url);
  free(s->install.token);
  s->install.url = s->install.token = nullptr;
  s->hasInstall = false;
}

// GET /status: after each upload, and every 10 s while a model trains. Call vmStatusFree() when done with it.
int vmStatus(VmStatus *s) {
  memset(s, 0, sizeof(*s));
  JsonDocument doc;
  int err = vmJson("GET", "/status", nullptr, doc, VM_TIMEOUT_MS);
  if (err) return err;
  s->collected = doc["collected"] | 0;
  s->roundSize = doc["round_size"] | 0;
  s->training = doc["training"] | false;
  JsonObject res = doc["result"];
  if (!res.isNull()) {
    s->hasResult = true;
    s->resultRound = res["round"] | 0;
    s->resultBetter = res["better"] | false;
    strlcpy(s->resultVersion, res["version"] | "", sizeof(s->resultVersion));
  }
  JsonObject in = doc["install"];
  const char *url = in["url"], *sha = in["sha256"], *token = in["token"];
  if (!in.isNull() && (!url || !sha || strlen(sha) != 64 || !(in["size"] | 0UL))) {
    Serial.println("[vm] /status: install offer without url, sha256 or size, ignored");  // the rest still counts
  } else if (!in.isNull()) {
    strlcpy(s->install.version, in["version"] | "", sizeof(s->install.version));
    strlcpy(s->install.sha256, sha, sizeof(s->install.sha256));
    s->install.size = in["size"] | 0UL;
    s->install.url = strdup(url);
    s->install.token = token && *token ? strdup(token) : nullptr;
    if (!s->install.url) return VM_E_MEMORY;
    s->hasInstall = true;
  }
  vmStatusCount++;
  return VM_OK;
}

// POST /installed: reports a flash. ok false keeps the old model as current.
int vmInstalled(const char *version, bool ok, const char *error) {
  JsonDocument req;
  req["version"] = version;
  req["ok"] = ok;
  if (error && *error) req["error"] = error;
  else req["error"] = nullptr;
  char body[160];
  serializeJson(req, body, sizeof(body));
  JsonDocument doc;
  return vmJson("POST", "/installed", body, doc, VM_TIMEOUT_MS);
}

// ---- model download ----

static bool vmHexToBytes(const char *hex, uint8_t *out, size_t n) {
  for (size_t i = 0; i < n; i++) {
    char b[3] = {hex[2 * i], hex[2 * i + 1], 0};
    if (!isxdigit((unsigned char)b[0]) || !isxdigit((unsigned char)b[1])) return false;
    out[i] = strtoul(b, nullptr, 16);
  }
  return true;
}

const esp_partition_t *vmModelPartition() {
  return esp_partition_find_first(ESP_PARTITION_TYPE_DATA, ESP_PARTITION_SUBTYPE_ANY, VM_MODEL_PART_LABEL);
}

uint32_t vmSlotBytes(const esp_partition_t *part) { return part ? (part->size / 2) & ~4095UL : 0; }

static const char VM_VELA_MARKER[] = "ethos-u";  // Vela's custom operator name, near the end of the file

static bool vmDlFlush(VmDl *d) {
  if (!d->bufN) return true;
  if (esp_partition_write(d->part, d->base + d->got - d->bufN, d->buf, d->bufN) != ESP_OK) {
    d->flashFailed = true;
    return false;
  }
  d->bufN = 0;
  return true;
}

static bool vmSinkModel(void *ctx, const uint8_t *data, size_t n) {
  VmDl *d = (VmDl *)ctx;
  if (d->got + n > d->limit) return false;  // longer than the VM said: stop
  mbedtls_sha256_update(&d->sha, data, n);
  for (size_t i = 0; i < n; i++) {
    uint32_t at = d->got + i;
    if (at < 8) d->head[at] = data[i];
    if (!d->hasMarker) {
      d->marker = data[i] == VM_VELA_MARKER[d->marker] ? d->marker + 1 : data[i] == VM_VELA_MARKER[0];
      if (d->marker == sizeof(VM_VELA_MARKER) - 1) d->hasMarker = true;
    }
  }
  // Copy into the 4 KB buffer and write it to flash each time it fills
  while (n) {
    size_t k = min((size_t)(4096 - d->bufN), n);
    memcpy(d->buf + d->bufN, data, k);
    d->bufN += k, d->got += k, data += k, n -= k;
    if (d->bufN == 4096) {
      if (!vmDlFlush(d)) return false;
      vTaskDelay(1);  // a breath after each 4 KB: loop() keeps drawing
    }
  }
  return true;
}

VmModelFile vmModel = {false, 0, {0}, ""};

// Downloads install->url to the model slot, checking size, SHA-256 and that it looks like a Vela TFLite file.
// The URL is registry.hippius.com/v2/opencorn/cornhole-bag-point-detector/blobs/sha256:<hex> (CONTRACT.md), fetched with the
// short-lived pull token from /status as "Authorization: Bearer". It answers 200 with the file, no redirect.
// Follows up to VM_REDIRECTS redirects, only to https hosts ending in VM_PUBLIC_SUFFIX. The pull token goes only to
// the first host (and back to it if a redirect stays on that host), never to another one; the device key never
// goes anywhere but the VM.
int vmDownloadModel(const VmInstall *in, VmModelFile *out) {
  out->ready = false;
  uint8_t want[32];
  if (!in->url || !in->size || !vmHexToBytes(in->sha256, want, 32)) return VM_E_CONFIG;
  const esp_partition_t *part = vmModelPartition();
  if (!part) return VM_E_FLASH;
  if (in->size > vmSlotBytes(part)) return VM_E_TOO_BIG;
  uint32_t base = 0;  // the first half
  uint32_t eraseLen = (in->size + 4095) & ~4095UL;
  if (esp_partition_erase_range(part, base, eraseLen) != ESP_OK) return VM_E_FLASH;

  VmDl d = {};
  d.part = part, d.base = base, d.limit = in->size;
  d.buf = (uint8_t *)malloc(4096);
  if (!d.buf) return VM_E_MEMORY;
  mbedtls_sha256_init(&d.sha);
  mbedtls_sha256_starts(&d.sha, 0);

  char *url = strdup(in->url);
  char firstHost[64] = "";
  int err = VM_E_REDIRECT;
  uint32_t t0 = millis(), deadline = millis() + VM_DOWNLOAD_TIMEOUT_MS;
  vmClose();
  for (int hop = 0; url && hop <= VM_REDIRECTS; hop++) {
    char host[64];
    uint16_t port;
    const char *path;
    if (!vmParseUrl(url, host, sizeof(host), &port, &path) || !vmEndsWith(host, VM_PUBLIC_SUFFIX)) {
      Serial.printf("[vm] model link refused: %.80s\n", url);
      err = VM_E_REDIRECT;
      break;
    }
    if (!hop) strlcpy(firstHost, host, sizeof(firstHost));
    bool reused;
    if ((err = vmOpen(host, port, &reused, VM_TIMEOUT_MS)) != VM_OK) break;
    const char *bearer = in->token && strcasecmp(host, firstHost) == 0 ? in->token : nullptr;
    if (!vmSendHead("GET", host, path, bearer, nullptr, -1)) {
      err = VM_E_CONNECT;
      break;
    }
    VmResp r;
    if ((err = vmReadHead(&r, deadline)) != VM_OK) {
      free(r.location);
      break;
    }
    if (r.status >= 300 && r.status < 400 && r.location) {
      vmReadBody(&r, vmSinkDiscard, nullptr, deadline);
      char *next;
      if (r.location[0] == '/') {  // same host
        size_t cap = strlen(host) + strlen(r.location) + 16;
        next = (char *)malloc(cap);
        if (next) snprintf(next, cap, "https://%s%s", host, r.location);
      } else {
        next = strdup(r.location);
      }
      free(r.location);
      free(url);
      url = next;
      vmClose();
      err = VM_E_REDIRECT;
      continue;
    }
    free(r.location);
    if (r.status != 200) {
      err = VM_E_HTTP;
      break;
    }
    if (r.length >= 0 && (uint32_t)r.length != in->size) {
      Serial.printf("[vm] model is %ld bytes, the VM said %u\n", (long)r.length, (unsigned)in->size);
      err = VM_E_SIZE;
      break;
    }
    err = vmReadBody(&r, vmSinkModel, &d, deadline);
    if (err == VM_E_TOO_BIG) err = VM_E_SIZE;
    if (!err && !vmDlFlush(&d)) err = VM_E_FLASH;
    if (d.flashFailed) err = VM_E_FLASH;
    break;
  }
  free(url);
  vmClose();
  free(d.buf);
  uint8_t got[32];
  mbedtls_sha256_finish(&d.sha, got);
  mbedtls_sha256_free(&d.sha);
  if (!err && d.got != in->size) err = VM_E_SIZE;
  if (!err && memcmp(got, want, 32) != 0) err = VM_E_SHA;
  if (!err && (memcmp(d.head + 4, "TFL3", 4) != 0 || !d.hasMarker)) err = VM_E_NOT_MODEL;
  Serial.printf("[vm] model %s: %u bytes in %u ms: %s (%d)\n", in->version, (unsigned)d.got, (unsigned)(millis() - t0),
                err ? "REJECTED" : "ok", err);
  if (!err) {
    out->ready = true;
    out->size = in->size;
    memcpy(out->sha256, want, 32);
    strlcpy(out->version, in->version, sizeof(out->version));
  }
  return err;
}

// ---- background jobs ----
// One at a time. Start one, keep calling vmJobPoll() from loop(); the result lands in the globals below.

VmDone vmLastDone = {0, 0, false};
VmStatus vmLastStatus = {};
VmModeInfo vmLastMode = {false, "", 0, 0, 0};
uint32_t vmStatusCount = 0;
// The job's state crosses between the job's task and loop(): written with release, read with acquire, so
// everything the job wrote (vmLastDone, vmLastStatus, vmModel, vmJobErr) is seen once its end is seen.
static uint32_t vmJobSt = VM_JOB_IDLE;
static VmJobState vmJobState() { return (VmJobState)__atomic_load_n(&vmJobSt, __ATOMIC_ACQUIRE); }
static void vmJobSetState(VmJobState s) { __atomic_store_n(&vmJobSt, (uint32_t)s, __ATOMIC_RELEASE); }
static VmJob vmJobKind = VM_JOB_NONE;
static int vmJobErr = VM_OK;
static char vmJobTrigger[8] = "motion";
static char vmJobClipId[32] = "";
static VmClipTicket vmJobLink = {"", nullptr, 0};  // the clip job's prefetched link (taken over), or none
VmClipTicket vmTicket = {"", nullptr, 0};          // the prefetched link for the next throw, from vmJobTicket
uint32_t vmTicketAt = 0;                           // millis() when it came
char vmLastClipId[32] = "";                        // the clip the last clip job put on S3
static char vmJobVersion[32] = "";
static bool vmJobOk = false;
static char vmJobError[64] = "";

static TaskHandle_t vmJobHandle = nullptr;
static uint32_t vmJobStackLeft = 0, vmJobLowest = 0;

static void vmJobTask(void *) {
  int err = VM_OK;
  switch (vmJobKind) {
    case VM_JOB_CLIP: {  // the PUT only; /done is its own job (vmJobDone), so the camera can go on at once
      // The clip is already marked sending (vmJobClip); loop() releases it when this job is over.
      VmClipTicket t = vmJobLink;
      vmJobLink.uploadUrl = nullptr;
      bool prefetched = t.uploadUrl != nullptr;
      if (!prefetched) err = vmStartClip(vmJobTrigger, clipFrameCount(), &t);
      if (!err) err = vmUploadClip(&t);
      if (err && prefetched && err == VM_E_HTTP && vmLastHttp >= 400 && vmLastHttp < 500) {
        Serial.printf("[vm] the prefetched link was refused (HTTP %d): asking for a fresh one\n", vmLastHttp);
        vmTicketFree(&t);
        err = vmStartClip(vmJobTrigger, clipFrameCount(), &t);
        if (!err) err = vmUploadClip(&t);
      }
      vmLastClipId[0] = 0;
      if (!err) strlcpy(vmLastClipId, t.clipId, sizeof(vmLastClipId));
      vmTicketFree(&t);
      break;
    }
    case VM_JOB_DONE:
      err = vmClipDone(vmJobClipId, vmJobTrigger, &vmLastDone);
      // No answer: once more for the same clip_id (the VM counts a clip once, however often /done comes).
      // Never a new POST /clips for the same photos: that would count them twice.
      if (err == VM_E_TIMEOUT || err == VM_E_CONNECT) {
        Serial.printf("[vm] /done for %s got no answer (%d), asking once more\n", vmJobClipId, err);
        err = vmClipDone(vmJobClipId, vmJobTrigger, &vmLastDone);
      }
      if (!err) {  // CONTRACT: ask /status after each upload (same kept-alive session)
        vmStatusFree(&vmLastStatus);
        if (vmStatus(&vmLastStatus)) vmStatusFree(&vmLastStatus);
      }
      break;
    case VM_JOB_TICKET:
      vmTicketFree(&vmTicket);
      err = vmNewTicket(&vmTicket);
      if (!err) vmTicketAt = millis();
      else vmTicketFree(&vmTicket);
      break;
    case VM_JOB_STATUS:
      vmStatusFree(&vmLastStatus);
      err = vmStatus(&vmLastStatus);
      break;
    case VM_JOB_DOWNLOAD:
      err = vmLastStatus.hasInstall ? vmDownloadModel(&vmLastStatus.install, &vmModel) : VM_E_CONFIG;
      break;
    case VM_JOB_MODE: {
      VmModeInfo m;
      err = vmModeQuery(&m);
      vmClose();  // play mode keeps no session: it would hold ~45 KB until the next check
      if (!err) vmLastMode = m;
      break;
    }
    case VM_JOB_INSTALLED:
      err = vmInstalled(vmJobVersion, vmJobOk, vmJobError);
      break;
    default:
      break;
  }
  vmJobErr = err;
  vmJobStackLeft = uxTaskGetStackHighWaterMark(nullptr);
  vmJobSetState(err ? VM_JOB_FAILED : VM_JOB_OK);
  // Wait to be deleted by vmJobPoll(). A task that deletes itself is only freed by the idle task, which barely runs
  // while loop() is busy with the photo stream: its 8 KB stack used to stay taken well after the job.
  for (;;) vTaskSuspend(nullptr);
}

// The job runs at loopTask's priority (1): they share the CPU in turns, so loop() keeps drawing even during a TLS
// handshake (which can't be split up). Lower would starve the job while loop() is busy; higher would starve loop().
static bool vmJobStart(VmJob job) {
  if (vmJobState() == VM_JOB_RUNNING || vmJobHandle) return false;
  vmJobKind = job;
  vmJobSetState(VM_JOB_RUNNING);
  heap_caps_monitor_local_minimum_free_size_start();  // the job's own low point, read in vmJobPoll()
  if (xTaskCreate(vmJobTask, "vm", VM_JOB_STACK, nullptr, 1, &vmJobHandle) != pdPASS) {
    heap_caps_monitor_local_minimum_free_size_stop();
    vmJobHandle = nullptr;
    vmJobErr = VM_E_MEMORY;
    vmJobSetState(VM_JOB_IDLE);  // nothing started: nothing to poll
    return false;
  }
  return true;
}

// Upload the frozen clip: the PUT to a prefetched link (link: taken over, the caller's copy is emptied), or with
// link null (or empty) POST /clips first. trigger "motion" or "model". On success vmLastClipId names the clip, for
// vmJobDone. The clip buffer stops taking photos here, before the job starts; the caller releases it after
// vmJobPoll().
bool vmJobClip(const char *trigger, VmClipTicket *link) {
  if (clipGetState() != CLIP_READY || !clipFrameCount() || vmBusy()) return false;
  strlcpy(vmJobTrigger, trigger, sizeof(vmJobTrigger));
  vmTicketFree(&vmJobLink);
  if (link && link->uploadUrl) {
    vmJobLink = *link;
    link->uploadUrl = nullptr;
  }
  clipMarkSending();
  if (vmJobStart(VM_JOB_CLIP)) return true;
  vmTicketFree(&vmJobLink);
  return false;
}

// POST /clips/<id>/done with {"trigger"}, then GET /status. The answer lands in vmLastDone.
bool vmJobDone(const char *clipId, const char *trigger) {
  if (vmBusy()) return false;
  strlcpy(vmJobClipId, clipId, sizeof(vmJobClipId));
  strlcpy(vmJobTrigger, trigger ? trigger : "", sizeof(vmJobTrigger));
  return vmJobStart(VM_JOB_DONE);
}

// POST /clips {} -> vmTicket and vmTicketAt: the next throw's link, fetched ahead.
bool vmJobTicket() { return vmJobStart(VM_JOB_TICKET); }
bool vmJobStatus() { return vmJobStart(VM_JOB_STATUS); }
bool vmJobMode() { return vmJobStart(VM_JOB_MODE); }
bool vmJobDownload() { return vmJobStart(VM_JOB_DOWNLOAD); }
bool vmJobInstalled(const char *version, bool ok, const char *error) {
  strlcpy(vmJobVersion, version, sizeof(vmJobVersion));
  strlcpy(vmJobError, error ? error : "", sizeof(vmJobError));
  vmJobOk = ok;
  return vmJobStart(VM_JOB_INSTALLED);
}

// RUNNING while busy. OK or FAILED is returned once, then it's IDLE again. err gets the VmErr.
VmJobState vmJobPoll(int *err) {
  VmJobState s = vmJobState();
  if (s == VM_JOB_OK || s == VM_JOB_FAILED) {
    if (err) *err = vmJobErr;
    if (vmJobHandle) {
      vTaskDelete(vmJobHandle);  // from here (not itself), so its stack is freed now
      vmJobHandle = nullptr;
    }
    vmJobLowest = heap_caps_get_minimum_free_size(MALLOC_CAP_DEFAULT);
    heap_caps_monitor_local_minimum_free_size_stop();
    vmJobSetState(VM_JOB_IDLE);
  }
  return s;
}

// The last finished job's lowest free heap, and how much of its stack it never used (both in bytes)
uint32_t vmJobLowestFree() { return vmJobLowest; }
uint32_t vmJobStackSpare() { return vmJobStackLeft; }

bool vmBusy() { return vmJobState() == VM_JOB_RUNNING; }

// Call from loop(): closes a kept-alive session nobody has used for VM_IDLE_CLOSE_MS (it holds ~40 KB).
void vmLoop() {
  if (!vmBusy() && vmTlsHost[0] && millis() - vmTlsUsedAt > VM_IDLE_CLOSE_MS) vmClose();
}
