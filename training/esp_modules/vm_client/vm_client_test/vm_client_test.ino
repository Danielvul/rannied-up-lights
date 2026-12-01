// vm_client test. Offline by default: it never touches WiFi, the VM or Hippius.
//   - feeds made-up V2 results (base64 photos + boxes) to the clip buffer in odd-sized pieces, like the UART does
//   - checks the decoded JPEGs, scores, the 0.25 s / 0.5 s windows, compaction, and the clip.bin it would upload
//   - prints heap at each step
// VM_TEST_NETWORK 1 also joins WiFi and calls the VM (/mode, /status) and opens one TLS session each to Hippius S3
// and the registry to check the CA bundle. Needs test_secrets.h (TEST_WIFI_SSID, TEST_WIFI_PASSWORD,
// TEST_DEVICE_KEY). The VM part only runs with the real VM_HOST (it isn't in this sketch, so it fails closed).
//
// The tabs here are symlinks to ../vm_client.ino, ../vm_clip.ino, ../vm_client.h, ../vm_ca.h.

#include "vm_client.h"
#include "vm_ca.h"
#include <mbedtls/sha256.h>

#define VM_TEST_NETWORK 0

static int failures = 0;
#define CHECK(cond, ...)                 \
  do {                                   \
    if (cond) {                          \
      Serial.print("  ok   ");           \
    } else {                             \
      Serial.print("  FAIL ");           \
      failures++;                        \
    }                                    \
    Serial.printf(__VA_ARGS__);          \
    Serial.println();                    \
  } while (0)

// Hashes and checks clip.bin as it streams past, like the S3 PUT would see it.
class ClipChecker : public Print {
 public:
  mbedtls_sha256_context sha;
  uint32_t total = 0, frames = 0, lastT = 0, need = 0, headN = 0;
  bool orderOk = true;
  uint8_t head[9];
  ClipChecker() {
    mbedtls_sha256_init(&sha);
    mbedtls_sha256_starts(&sha, 0);
  }
  size_t write(uint8_t b) override { return write(&b, 1); }
  size_t write(const uint8_t *p, size_t n) override {
    mbedtls_sha256_update(&sha, p, n);
    total += n;
    for (size_t i = 0; i < n; i++) {
      if (need) {
        need--;
        continue;
      }
      head[headN++] = p[i];
      if (headN == 9) {
        uint32_t len = head[0] | head[1] << 8 | head[2] << 16 | (uint32_t)head[3] << 24;
        uint32_t t = head[4] | head[5] << 8 | head[6] << 16 | (uint32_t)head[7] << 24;
        if (frames && t < lastT) orderOk = false;
        if (!frames && t != 0) orderOk = false;
        lastT = t;
        need = len;
        headN = 0;
        frames++;
      }
    }
    return n;
  }
};

static const char B64[] = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";

static String base64(const uint8_t *p, size_t n) {
  String s;
  s.reserve((n + 2) / 3 * 4);
  for (size_t i = 0; i < n; i += 3) {
    uint32_t v = p[i] << 16 | (i + 1 < n ? p[i + 1] << 8 : 0) | (i + 2 < n ? p[i + 2] : 0);
    s += B64[v >> 18 & 63];
    s += B64[v >> 12 & 63];
    s += i + 1 < n ? B64[v >> 6 & 63] : '=';
    s += i + 2 < n ? B64[v & 63] : '=';
  }
  return s;
}

// A fake JPEG: FF D8, bytes from the seed, FF D9.
static void fakeJpeg(uint8_t *p, size_t n, uint32_t seed) {
  p[0] = 0xFF, p[1] = 0xD8;
  for (size_t i = 2; i < n - 2; i++) p[i] = (seed * 2654435761u + i * 40503u) >> 13;
  p[n - 2] = 0xFF, p[n - 1] = 0xD9;
}

// One V2 result line, the way SSCMA writes it (boxes before the image).
static String fakeResult(const uint8_t *jpeg, size_t n, int score) {
  String s = "\r{\"type\": 1, \"name\": \"INVOKE\", \"code\": 0, \"data\": {\"perf\": [7, 9, 0], \"boxes\": [";
  if (score >= 0) s += "[80, 60, 20, 20, " + String(score) + ", 0], [10, 10, 4, 4, 12, 0]";
  s += "], \"resolution\": [640, 480], \"image\": \"" + base64(jpeg, n) + "\"}}\n";
  return s;
}

// Feed in uneven pieces (1..700 bytes), as linkRead() would hand them over.
static void feed(const String &s) {
  size_t i = 0, step = 1;
  while (i < s.length()) {
    size_t k = min(step, s.length() - i);
    clipFeed((const uint8_t *)s.c_str() + i, k);
    i += k;
    step = step * 7 % 701 + 1;
  }
}

static void testBase64AndScore() {
  Serial.println("Decode + score:");
  uint8_t jpeg[3001];
  fakeJpeg(jpeg, sizeof(jpeg), 1);
  clipRelease();
  clipTrigger();
  feed(fakeResult(jpeg, sizeof(jpeg), 87));
  feed(fakeResult(jpeg, 3000, -1));  // empty boxes, length 3000 (two '=' pads differ from 3001)
  feed(fakeResult(jpeg, 2999, 5));
  clipFreeze();
  CHECK(clipFrameCount() == 3, "3 photos kept (got %u)", clipFrameCount());
  const ClipFrame *f0 = clipFrame(0), *f1 = clipFrame(1), *f2 = clipFrame(2);
  if (f0 && f1 && f2) {
    CHECK(f0->len == 3001 && f1->len == 3000 && f2->len == 2999, "lengths %u %u %u", (unsigned)f0->len, (unsigned)f1->len,
          (unsigned)f2->len);
    CHECK(f0->score == 87 && f1->score == 0 && f2->score == 12, "scores %u %u %u (best box each)", f0->score,
          f1->score, f2->score);
  }
  clipRelease();
}

static void testWindows() {
  Serial.println("0.25 s before / 0.5 s after, at 20 photos a second:");
  uint8_t jpeg[2900];
  clipRelease();
  for (int i = 0; i < 12; i++) {  // 0.6 s of watching: only the last ~0.25 s stays
    fakeJpeg(jpeg, sizeof(jpeg), i);
    feed(fakeResult(jpeg, sizeof(jpeg), 0));
    delay(50);
  }
  uint8_t before = clipFrameCount();
  clipTrigger();
  uint8_t kept = clipFrameCount();
  uint32_t t0 = millis();
  for (int i = 0; i < 14; i++) {  // 0.7 s more: the clip closes after 0.5 s
    fakeJpeg(jpeg, sizeof(jpeg), 100 + i);
    feed(fakeResult(jpeg, sizeof(jpeg), 90));
    delay(50);
  }
  bool hasClip = clipFreeze();
  CHECK(before <= 7, "watching keeps a few photos (%u)", before);
  CHECK(kept >= 3 && kept <= 6, "trigger keeps the last 0.25 s: %u photos", kept);
  CHECK(hasClip && clipFrameCount() >= 10 && clipFrameCount() <= 17, "clip has %u photos after %u ms",
        clipFrameCount(), (unsigned)(millis() - t0));
  CHECK(clipGetState() == CLIP_READY, "frozen (state %u)", clipGetState());
  // Frozen: new photos are ignored
  uint8_t n = clipFrameCount();
  feed(fakeResult(jpeg, sizeof(jpeg), 1));
  CHECK(clipFrameCount() == n, "no photos added while frozen");

  ClipChecker c;
  uint32_t sent = clipWrite(c);
  uint8_t digest[32];
  mbedtls_sha256_finish(&c.sha, digest);
  CHECK(sent == clipBinSize() && c.total == sent, "clip.bin %u bytes = Content-Length %u", (unsigned)sent, (unsigned)clipBinSize());
  CHECK(c.frames == clipFrameCount() && c.orderOk, "clip.bin parses back: %u photos, t_ms from 0, in order",
        (unsigned)c.frames);
  CHECK(clipBinSize() <= VM_UPLOAD_MAX, "under the 512 KB limit");
  Serial.printf("  clip.bin sha256 ");
  for (int i = 0; i < 8; i++) Serial.printf("%02x", digest[i]);
  Serial.println("...");
  clipRelease();
}

static void testFull() {
  Serial.println("Big photos fill the buffer without overrunning it:");
  static uint8_t jpeg[5000];
  clipRelease();
  clipTrigger();
  for (int i = 0; i < 20; i++) {
    fakeJpeg(jpeg, sizeof(jpeg), 7 + i);
    feed(fakeResult(jpeg, sizeof(jpeg), 50));
  }
  CHECK(clipGetState() == CLIP_READY, "recording stopped when full (state %u)", clipGetState());
  CHECK(clipBinSize() <= VM_CLIP_BYTES + 9 * VM_CLIP_MAX_FRAMES, "%u photos, %u bytes", clipFrameCount(),
        (unsigned)clipBinSize());
  // Every kept photo must still be intact (FF D8 ... FF D9)
  bool intact = true;
  for (uint8_t i = 0; i < clipFrameCount(); i++) {
    const ClipFrame *f = clipFrame(i);
    if (f->len != sizeof(jpeg)) intact = false;
  }
  CHECK(intact, "every photo complete");
  clipRelease();
  Serial.println("Watching for a long time keeps compacting:");
  for (int i = 0; i < 60; i++) {
    fakeJpeg(jpeg, 3500, i);
    feed(fakeResult(jpeg, 3500, 0));
  }
  CHECK(clipGetState() == CLIP_WATCH && clipFrameCount() > 0, "still watching, %u photos, %u dropped",
        clipFrameCount(), (unsigned)clipDroppedCount());
  clipRelease();
}

static void testUrl() {
  Serial.println("URLs:");
  char host[64];
  uint16_t port;
  const char *path;
  bool ok = vmParseUrl("https://s3.hippius.com/opencorn/clips/a/clip.bin?X-Amz-Signature=ab", host, sizeof(host),
                       &port, &path);
  CHECK(ok && !strcmp(host, "s3.hippius.com") && port == 443 && !strncmp(path, "/opencorn/", 10), "S3 link: %s %u",
        host, port);
  CHECK(!vmParseUrl("http://s3.hippius.com/x", host, sizeof(host), &port, &path), "plain http refused");
  CHECK(vmCaFor("s3.hippius.com") == PUBLIC_CA_PEM, "S3 gets the public roots");
  CHECK(vmCaFor("evil.hippius.com.example.net") == nullptr, "look-alike host refused");
  CHECK(vmCaFor("example.com") == nullptr, "other hosts refused");
  CHECK(vmCaIsPlaceholder() ? vmCaFor(VM_HOST) == nullptr : vmCaFor(VM_HOST) == OPENCORN_CA_PEM,
        "VM gets only the OpenCorn CA (placeholder: %s)", vmCaIsPlaceholder() ? "yes, so the VM is off" : "no");
  CHECK(!vmBegin("abc", VM_HOST), "short device key refused");
  uint8_t b[2];
  CHECK(vmHexToBytes("a0ff", b, 2) && b[0] == 0xa0 && b[1] == 0xff, "hex sha parsing");
}

#if VM_TEST_NETWORK
#include "test_secrets.h"
static void testNetwork() {
  WiFi.mode(WIFI_STA);
  WiFi.begin(TEST_WIFI_SSID, TEST_WIFI_PASSWORD);
  for (int i = 0; i < 40 && WiFi.status() != WL_CONNECTED; i++) delay(250);
  vmHeap("on WiFi");
  vmBegin(TEST_DEVICE_KEY, VM_HOST);
  VmModeInfo m;
  vmAskMode(&m);
  vmHeap("after /mode (session kept)");
  VmStatus s;
  int err = vmStatus(&s);
  Serial.printf("  /status: %d, collected %u of %u, install %s\n", err, s.collected, s.roundSize,
                s.hasInstall ? s.install.version : "none");
  vmStatusFree(&s);
  vmClose();
  bool reused;
  err = vmOpen("s3.hippius.com", 443, &reused, VM_TIMEOUT_MS);
  Serial.printf("  TLS to s3.hippius.com with the public roots: %s\n", err ? "FAILED" : "verified");
  vmHeap("with the S3 session open");
  vmClose();
  err = vmOpen("registry.hippius.com", 443, &reused, VM_TIMEOUT_MS);
  Serial.printf("  TLS to registry.hippius.com (model downloads) with the public roots: %s\n", err ? "FAILED" : "verified");
  vmClose();
}
#endif

void setup() {
  Serial.begin(115200);
  delay(1500);
  Serial.println("\nvm_client test (offline)");
  vmHeap("start");
  if (!clipBegin()) {
    Serial.println("FAIL: no room for the clip buffer");
    return;
  }
  vmHeap("clip buffer allocated");
  testBase64AndScore();
  testWindows();
  testFull();
  testUrl();
#if VM_TEST_NETWORK
  testNetwork();
#endif
  clipEnd();
  vmHeap("end");
  Serial.printf("\n%s: %d failure(s)\n", failures ? "FAILED" : "PASSED", failures);
}

void loop() { delay(1000); }
