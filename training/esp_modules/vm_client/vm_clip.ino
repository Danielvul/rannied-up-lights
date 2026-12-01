// The clip buffer: photos from the V2's result stream, kept as JPEGs (decoded from base64 as they arrive).
//
// While watching it keeps only the last VM_CLIP_PRE_MS of photos. clipTrigger() (motion, or the model saw a bag)
// keeps everything from then on for VM_CLIP_POST_MS, then the clip is frozen until clipRelease(). The upload
// streams it straight out of this buffer in clip.bin format (CONTRACT.md):
//   u32 LE jpeg_length, u32 LE t_ms (from the clip's first photo), u8 score, then the JPEG.
//
// Feeding it, two ways:
//   1. Easiest: call clipFeed(up, n) in loop() right after scanHits(up, n). It has its own little parser for
//      "boxes" (to get each photo's score) and "image" (the base64 photo), so scanHits stays as it is.
//   2. Or from inside scanHits: clipImageStart() where it sees "image": and the opening quote,
//      clipImageChar(c) for every base64 character (where it does imageLength++), clipImageEnd() at the closing
//      quote, and clipSetScore(score) when it reads a box.
//
// Memory: VM_CLIP_BYTES (48 KB) + a small frame table, only between clipBegin() and clipEnd().
// Photos are stored one after another; when the end is near, the kept ones are moved back to the start
// (one memmove of <= ~20 KB every couple of seconds, well under a millisecond or two).

static uint8_t *clipArena = nullptr;
static ClipFrame clipFrames[VM_CLIP_MAX_FRAMES];
static uint8_t clipCount = 0;
static volatile ClipState clipState = CLIP_OFF;
static uint32_t clipRecordUntil = 0;
static uint8_t clipScore = 0;          // best score seen since the last photo started
static uint32_t clipDropped = 0;       // photos we couldn't keep (too big, broken, bytes lost, or no room)
static const volatile uint32_t *clipLinkErrors = nullptr;  // the bridge's lost-bytes counter, given by clipWatchErrors

// The photo being decoded
static bool clipImgOn = false;
static uint32_t clipImgStart = 0, clipImgPos = 0;
static uint32_t clipQuad = 0;
static uint8_t clipQuadN = 0;
static bool clipImgBad = false;
static uint8_t clipImgScore = 0;       // this photo's score: the boxes come just before its image
static uint32_t clipImgErrors = 0;     // *clipLinkErrors when it started

bool clipBegin() {
  if (clipArena) return true;
  clipArena = (uint8_t *)malloc(VM_CLIP_BYTES);
  if (!clipArena) return false;
  clipCount = 0;
  clipImgOn = false;
  clipState = CLIP_WATCH;
  return true;
}

void clipEnd() {
  clipState = CLIP_OFF;
  free(clipArena);
  clipArena = nullptr;
  clipCount = 0;
}

ClipState clipGetState() { return clipState; }
uint8_t clipFrameCount() { return clipCount; }
uint32_t clipDroppedCount() { return clipDropped; }

static void clipDropFirst(uint8_t k) {
  if (k > clipCount) k = clipCount;
  memmove(clipFrames, clipFrames + k, (clipCount - k) * sizeof(ClipFrame));
  clipCount -= k;
}

// Where the next photo would start
static uint32_t clipEndPos() {
  return clipCount ? clipFrames[clipCount - 1].off + clipFrames[clipCount - 1].len : 0;
}

// Move the kept photos to the start of the arena. They're always one block, oldest first.
static void clipCompact() {
  if (!clipCount || clipFrames[0].off == 0) return;
  uint32_t from = clipFrames[0].off, n = clipEndPos() - from;
  memmove(clipArena, clipArena + from, n);
  for (uint8_t i = 0; i < clipCount; i++) clipFrames[i].off -= from;
}

// Motion: keep the photos from now on, for VM_CLIP_POST_MS.
void clipTrigger() {
  if (clipState != CLIP_WATCH) return;
  uint32_t now = millis();
  uint8_t old = 0;
  while (old < clipCount && now - clipFrames[old].at > VM_CLIP_PRE_MS) old++;
  clipDropFirst(old);
  clipRecordUntil = now + VM_CLIP_POST_MS;
  clipState = CLIP_RECORD;
}

// Stop recording now (training.ino does this when its T_CLIP time is up). True if there's a clip to send.
// A photo still arriving is left out: the clip's size must not change once it's frozen (POST /clips signs it).
bool clipFreeze() {
  if (clipState == CLIP_RECORD) clipState = CLIP_READY;
  if (clipState != CLIP_WATCH) clipImgOn = false;
  return clipState == CLIP_READY && clipCount > 0;
}

// The uploader takes the frozen clip: no new photos until clipRelease().
void clipMarkSending() {
  if (clipState == CLIP_READY) clipState = CLIP_SENDING;
}

// After the upload (or to give up on it): forget the photos and start watching again.
void clipRelease() {
  if (clipState == CLIP_OFF) return;
  clipCount = 0;
  clipImgOn = false;
  clipState = CLIP_WATCH;
}

void clipSetScore(uint8_t score) {
  if (score > clipScore) clipScore = score;
}

// Bytes lost on the link (a full UART buffer, or its FIFO overrunning while ESP flash is erased) leave a JPEG that
// still starts FF D8 but is broken inside. With a counter given, a photo it grew during is dropped.
void clipWatchErrors(const volatile uint32_t *count) { clipLinkErrors = count; }

void clipImageStart() {
  clipImgOn = false;
  clipImgScore = clipScore;  // taken at every photo, kept or not, so a score never lands on a later photo
  clipScore = 0;
  if (!clipArena) return;
  uint32_t now = millis();
  if (clipState == CLIP_RECORD && (int32_t)(now - clipRecordUntil) >= 0) clipState = CLIP_READY;
  if (clipState != CLIP_WATCH && clipState != CLIP_RECORD) return;
  if (clipState == CLIP_WATCH) {  // keep only the last VM_CLIP_PRE_MS
    uint8_t old = 0;
    while (old < clipCount && now - clipFrames[old].at > VM_CLIP_PRE_MS) old++;
    clipDropFirst(old);
  }
  if (clipCount == VM_CLIP_MAX_FRAMES) {
    if (clipState == CLIP_RECORD) {
      clipState = CLIP_READY;  // full: that's the clip
      return;
    }
    clipDropFirst(1);
  }
  if (clipEndPos() + VM_CLIP_MIN_ROOM > VM_CLIP_BYTES) clipCompact();
  while (clipEndPos() + VM_CLIP_MIN_ROOM > VM_CLIP_BYTES) {
    if (clipState == CLIP_RECORD || !clipCount) {
      if (clipState == CLIP_RECORD) clipState = CLIP_READY;
      return;
    }
    clipDropFirst(1);  // watching: older photos make room
    clipCompact();
  }
  clipImgStart = clipImgPos = clipEndPos();
  clipQuad = 0;
  clipQuadN = 0;
  clipImgBad = false;
  clipImgErrors = clipLinkErrors ? *clipLinkErrors : 0;
  clipImgOn = true;
}

static int8_t clipB64(char c) {
  if (c >= 'A' && c <= 'Z') return c - 'A';
  if (c >= 'a' && c <= 'z') return c - 'a' + 26;
  if (c >= '0' && c <= '9') return c - '0' + 52;
  if (c == '+') return 62;
  if (c == '/') return 63;
  return -1;
}

// One base64 character: every 4 make 3 bytes. Padding, backslashes (a JSON "\/") and line breaks are skipped.
void clipImageChar(char c) {
  if (!clipImgOn || clipImgBad) return;
  int8_t v = clipB64(c);
  if (v < 0) {
    if (c != '=' && c != '\\' && c != '\r' && c != '\n') clipImgBad = true;
    return;
  }
  clipQuad = clipQuad << 6 | v;
  if (++clipQuadN < 4) return;
  clipQuadN = 0;
  if (clipImgPos + 3 > VM_CLIP_BYTES) {
    clipImgBad = true;  // ran off the end: drop this one
    return;
  }
  clipArena[clipImgPos++] = clipQuad >> 16;
  clipArena[clipImgPos++] = clipQuad >> 8;
  clipArena[clipImgPos++] = clipQuad;
}

void clipImageEnd() {
  if (!clipImgOn) return;
  clipImgOn = false;
  if (clipState != CLIP_WATCH && clipState != CLIP_RECORD) return;  // frozen meanwhile: not part of the clip
  // Leftover characters after padding: 2 -> 1 byte, 3 -> 2 bytes
  if (!clipImgBad && clipQuadN >= 2 && clipImgPos + 2 <= VM_CLIP_BYTES) {
    uint32_t q = clipQuad << (6 * (4 - clipQuadN));
    clipArena[clipImgPos++] = q >> 16;
    if (clipQuadN == 3) clipArena[clipImgPos++] = q >> 8;
  }
  uint32_t len = clipImgPos - clipImgStart;
  bool jpeg = len > 4 && clipArena[clipImgStart] == 0xFF && clipArena[clipImgStart + 1] == 0xD8;
  bool lost = clipLinkErrors && *clipLinkErrors != clipImgErrors;
  if (clipImgBad || !jpeg || lost || clipCount >= VM_CLIP_MAX_FRAMES) {
    clipDropped++;
    return;
  }
  clipFrames[clipCount++] = {clipImgStart, len, millis(), clipImgScore};
}

// Option 1: give it the raw result stream. Finds "boxes": [[x, y, w, h, score, class], ...] and "image": "...".
// Base64 never contains a quote, so the photo ends at the next quote (as in scanHits).
// A boxes list only holds digits, commas, spaces, '-', '.' and brackets. Anything else means bytes were lost (a
// ']' among them, so the depth would never get back to 0): it stops there and that character is read as a key.
void clipFeed(const uint8_t *data, size_t n) {
  static const char boxesKey[] = "\"boxes\":";
  static const char imageKey[] = "\"image\":";
  static uint8_t bMatch = 0, iMatch = 0;
  static uint8_t mode = 0;  // 0 looking for keys, 1 inside boxes, 2 waiting for the image quote, 3 in the image
  static uint8_t depth = 0, field = 0;
  static uint16_t number = 0;
  static bool inNumber = false;
  for (size_t i = 0; i < n; i++) {
    char c = data[i];
    if (mode == 1 && !(isdigit((unsigned char)c) || c == ',' || c == ' ' || c == '-' || c == '.' || c == '[' || c == ']'))
      mode = 0, depth = 0;
    switch (mode) {
      case 0:
        bMatch = c == boxesKey[bMatch] ? bMatch + 1 : c == boxesKey[0];
        iMatch = c == imageKey[iMatch] ? iMatch + 1 : c == imageKey[0];
        if (bMatch == sizeof(boxesKey) - 1) {
          mode = 1, depth = 0, bMatch = iMatch = 0;
        } else if (iMatch == sizeof(imageKey) - 1) {
          mode = 2, bMatch = iMatch = 0;
        }
        break;
      case 1:  // the 5th number of each inner list is the score
        if (c == '[') {
          depth++;
          field = 0, number = 0, inNumber = false;
        } else if (c == ']' || c == ',') {
          if (depth == 2 && field == 4 && inNumber) clipSetScore(number > 100 ? 100 : number);
          if (c == ',') {
            field++;
            inNumber = false, number = 0;
          } else if (depth == 0 || --depth == 0) {
            mode = 0;
          }
        } else if (c >= '0' && c <= '9' && depth == 2 && field == 4) {
          if (!inNumber) inNumber = true, number = 0;
          if (number < 1000) number = number * 10 + (c - '0');
        } else if (c == '.' && depth == 2 && field == 4) {
          field = 99;  // ignore the fraction; the whole part is kept below
          if (inNumber) clipSetScore(number > 100 ? 100 : number);
          inNumber = false;
        } else if (c != ' ' && c != '-' && depth == 0) {
          mode = 0;  // not a list after all
        }
        break;
      case 2:
        if (c == '"') {
          clipImageStart();
          mode = 3;
        } else if (c != ' ') {
          mode = 0;
        }
        break;
      case 3:
        if (c == '"') {
          clipImageEnd();
          mode = 0;
        } else {
          clipImageChar(c);
        }
        break;
    }
  }
}

// clip.bin size, for Content-Length
uint32_t clipBinSize() {
  uint32_t n = 0;
  for (uint8_t i = 0; i < clipCount; i++) n += 9 + clipFrames[i].len;
  return n;
}

static void clipPutU32(uint8_t *p, uint32_t v) {
  p[0] = v, p[1] = v >> 8, p[2] = v >> 16, p[3] = v >> 24;
}

// Write clip.bin to any Print (the TLS client, or a hash in the test). Returns the bytes written.
// Each photo goes out as a 9-byte header and then its JPEG straight from the arena: no copy.
uint32_t clipWrite(Print &out) {
  uint32_t sent = 0;
  if (!clipCount) return 0;
  uint32_t t0 = clipFrames[0].at;
  for (uint8_t i = 0; i < clipCount; i++) {
    const ClipFrame &f = clipFrames[i];
    uint8_t head[9];
    clipPutU32(head, f.len);
    clipPutU32(head + 4, f.at - t0);
    head[8] = f.score;
    if (out.write(head, 9) != 9) return sent;
    sent += 9;
    const uint8_t *p = clipArena + f.off;
    for (uint32_t left = f.len; left;) {  // 1.4 KB pieces: a TCP segment's worth
      size_t k = left > 1400 ? 1400 : left;
      size_t w = out.write(p, k);
      if (w != k) return sent + w;
      p += k, left -= k, sent += k;
    }
  }
  return sent;
}

const ClipFrame *clipFrame(uint8_t i) { return i < clipCount ? &clipFrames[i] : nullptr; }
