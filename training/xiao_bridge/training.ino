// Training mode: the camera collects clips for the OpenCorn VM (cloud/CONTRACT.md), which labels them and trains new
// models. askVmForMode() asks the VM once at startup; anything but a clear "train" means play. The network calls run
// in vm_client.ino's background job, one at a time, so the lights and the camera link keep going meanwhile.
//
// The strip is a progress bar: one section per clip in the round (the VM says how many). Motion (or the model seeing
// a bag) captures a clip, the whole strip glimmers while it goes to S3, then that section fills. When the VM's bar
// is full it trains a model in the background while the next round collects. The ring stays plain white
// throughout: it lights the photos.
//
// Per throw the camera only waits for the S3 PUT: the upload link is fetched ahead (POST /clips {}, kept up to 8
// minutes), and once S3 has the clip the bar fills at once and POST /clips/<id>/done (which takes the VM a few
// seconds) is queued in the background. Its answer corrects the bar if the VM counts differently, but never moves
// it back within a round.
//
// A better model comes back through GET /status. It's downloaded to the ESP's flash and checked (vm_client.ino),
// written into the V2 (v2_flasher.ino; the strip fills violet meanwhile), and reported with POST /installed.

#ifndef DEVICE_KEY
#define DEVICE_KEY ""           // no device_secrets.h: the VM is never called, so the camera plays
#endif
#define INSTALL_MODELS 1        // 1 = flash a better model from the VM into the V2. 0 = only show the result
#if LINK_SPI
#undef INSTALL_MODELS
#define INSTALL_MODELS 0        // the flasher checks the new model over the serial link
#endif
#define STATUS_EVERY_MS 10000   // while a model trains, ask the VM how it's going this often (CONTRACT.md)
#define VM_PLAY_CHECK_MS 30000  // in play mode, ask the VM's mode this often (in the background), to start training
#define CLIP_WAIT_MS 20000      // a finished clip waits this long for another VM call (a /done, a link) to end, then
                                // it's dropped
#define LINK_FRESH_MS 480000UL  // a link fetched ahead is used up to 8 minutes old (the VM's links last 10)
#define LINK_RETRY_MS 10000     // a failed link fetch is tried again after this
#define DONE_QUEUE 4            // uploaded clips whose POST /done is still to go
#define DONE_TRIES 3            // each /done is tried this many times (the job itself asks twice on no answer)
#define DONE_RETRY_MS 20000     // ...this far apart
#define REPORT_TRIES 3          // POST /installed attempts, STATUS_EVERY_MS apart
#define REPORT_CAMERA_FAULTS 0  // 1 = also report flashes that failed for the camera's own reasons (I2C, page CRC or
                                // timeout, ISP or back-door errors) as failed. The VM moves its current model back on any
                                // failure, so 0 keeps that for the model's faults: a bad file, or the V2 can't run it
#define ROUND_DEFAULT 5         // clips in a round until the VM says
#define MOTION_PERMILLE 10      // a photo at least 1% bigger or smaller than the empty scene can count as motion
#define MOTION_NOISE_FACTOR 3.0f  // ...but it must also change by this many times the scene's normal wobble (paper
                                  // in the wind). Higher = fewer false clips, but a small bag may be missed
#define CLIP_AFTER_MS 500       // keep recording this long after motion, for the bounce (vm_client.h VM_CLIP_POST_MS)
#define SETTLE_MS 500           // after a clip, let the camera settle before watching again
#define RESULT_MS 3000          // how long the better/worse result shows
#define RESTART_AFTER_MS 3000   // training is over: restart this long after the last sound, to ask the mode again
#define OVER_GRACE_MS 1800000UL // once training is over, a model still training or installing gets 30 min, then the
                                // ESP restarts (and plays) anyway, even with the V2 missing
#define BRIGHTNESS_TRAINING 40
#define STRIP_REVERSED 1        // 1 = LED 0 is on the right, so the bar fills left to right as you look at it

const uint8_t COLOR_BAR_R = 0, COLOR_BAR_G = 90, COLOR_BAR_B = 255;  // blue: the progress bar
const uint8_t COLOR_WAVE_R = 150, COLOR_WAVE_G = 0, COLOR_WAVE_B = 255;  // violet: a model is training, or going in

enum : uint8_t { T_READY, T_CLIP, T_UPLOAD, T_SETTLE };
uint8_t tStep = T_READY;
uint32_t tStepAt = 0, tStatusAt = 0, tResultAt = 0, tDoneAt = 0, tLastDraw = 0;
uint16_t tRound = ROUND_DEFAULT, tCollected = 0;
bool tModelTraining = false, tResultGood = false;
bool tClipSawBag = false;    // the board's model saw a bag in this clip: the glow turns gold
bool tClipByModel = false;   // what started this clip: the board's model ("model") or motion ("motion")
float tEmptySize = 0;   // the usual photo size when nothing's moving
float tWobble = 0;      // how far the size usually strays from that, nothing moving (wind on the paper, noise)
float tMotionPct = 0, tWobblePct = 0, tNeedPct = 0;  // the last motion's numbers, for the log
uint16_t tPhotos = 0;

// The VM calls in flight (vm_client.ino runs one at a time) and what's still to do
enum : uint8_t { J_NONE, J_CLIP, J_STATUS, J_DOWNLOAD, J_INSTALLED, J_DONE, J_LINK };
uint8_t tJob = J_NONE;
// Uploaded clips waiting for their POST /done, oldest first. Each remembers where it put the bar.
struct PendingDone {
  char clipId[32];
  char trigger[8];
  uint8_t tries;
  uint32_t dueAt;
  uint8_t round;   // tLocalRound when it was counted
  uint16_t pos;    // the bar after it
};
PendingDone tDone[DONE_QUEUE];
uint8_t tDoneCount = 0, tDoneIdx = 0;  // how many; which one the running J_DONE is for
uint8_t tLocalRound = 0;       // goes up each time the bar fills and starts again
uint32_t tLinkTryAt = 0;       // the last failed link fetch
uint32_t tStatusSeen = 0;      // vmStatusCount when vmLastStatus was last looked at
bool tResultKnown = false;     // the first /status this boot says which result is old news
uint16_t tResultRound = 0;
char tResultVersion[32] = "";
char tTriedVersion[32] = "";   // the last model offered this boot: each version is tried once per boot
bool tFlashWanted = false;     // a model is downloaded and checked: flash it at the next quiet moment
uint8_t tReportTries = 0;      // POST /installed still to send
uint32_t tReportAt = 0;
char tReportVersion[32] = "", tReportError[40] = "";
bool tReportOk = false;
uint32_t tModeAt = 0, tModeSecs = 0;  // the VM's training window, from /mode
bool tModeOver = false;        // the window ran out, or the VM said no: restart (and play) once things are quiet
uint32_t tModeOverAt = 0, tRestartAt = 0;
bool tVmUsable = false;        // a device key and the real CA and host: the VM can be asked at all

bool askVmForMode() {
  VmModeInfo m;
  vmHeap("before /mode");
  if (!vmBegin(DEVICE_KEY, VM_HOST)) Serial.println("[vm] no device key (device_secrets.h), so play");
  else if (vmCaIsPlaceholder()) Serial.println("[vm] VM_HOST or the OpenCorn CA is still a placeholder, so play");
  else tVmUsable = true;
  bool train = vmAskMode(&m);  // 8 s at most; any failure = play
  vmClose();                   // free the session's ~45 KB before startLink() takes the V2's receive buffer
  vmHeap("after /mode");
  if (train) {
    if (m.roundSize) tRound = m.roundSize;
    tCollected = min(m.collected, tRound);
    tModeAt = millis();
    tModeSecs = m.expiresInS;
    Serial.printf("Mode from the VM: training, goal %s, %u of %u clips, %lu s left\n", m.goal, tCollected, tRound,
                  (unsigned long)m.expiresInS);
  }
  return train;
}

// Play mode: ask the VM's mode every VM_PLAY_CHECK_MS in the background job, so turning training on in the portal
// takes effect without anyone restarting the camera under the table. Not while a laptop is connected (it may be
// recording), nor without WiFi. The session is closed after each check, so play mode doesn't keep ~45 KB.
// "train" restarts the ESP, which then asks /mode at startup as usual. Any failure: keep playing, ask again later.
void playModeCheck(bool laptop) {
  static uint32_t lastAt = 0, startedAt = 0;
  static bool running = false, first = true, failing = false;
  if (!tVmUsable) return;
  uint32_t now = millis();
  if (running) {
    int err = VM_OK;
    VmJobState s = vmJobPoll(&err);
    if (s == VM_JOB_RUNNING) return;
    running = false;
    lastAt = now;
    bool ok = s == VM_JOB_OK;
    if (first) vmHeap("after the first play-mode check");
    if (ok && vmLastMode.train) {
      Serial.println("[vm] training was turned on in the portal: restarting into training mode");
      bootBeep();
      Serial.flush();
      delay(300);  // the beep, and the log on its way
      ESP.restart();
    }
    if (ok && (first || failing))
      Serial.printf("[vm] play-mode check: play (%lu ms), asking every %u s\n", (unsigned long)(now - startedAt),
                    VM_PLAY_CHECK_MS / 1000);
    if (!ok && !failing) Serial.printf("[vm] play-mode check failed (%d, HTTP %d): still playing, trying again\n", err, vmLastHttp);
    failing = !ok;
    first = false;
    return;
  }
  if (!lastAt) lastAt = now;  // the first check comes one period after startup
  if (now - lastAt < VM_PLAY_CHECK_MS || laptop || WiFi.status() != WL_CONNECTED || vmBusy()) return;
  if (first) vmHeap("before the first play-mode check");
  startedAt = now;
  if (vmJobMode()) running = true;
  else lastAt = now;
}

bool startTraining() {
  if (!clipBegin()) {
    Serial.println("Training: no memory for the clip buffer, so play");
    return false;
  }
  clipWatchErrors(&linkErrors);  // a photo that lost bytes on the link is dropped, not uploaded
  vmHeap("clip buffer allocated");
  strip.setBrightness(BRIGHTNESS_TRAINING);
  tStatusAt = millis() - STATUS_EVERY_MS;  // ask /status straight away: is a model training already?
  Serial.printf("Training mode: %u of %u clips in this round\n", tCollected, tRound);
  return true;
}

bool tResultShowing(uint32_t now) {
  return tResultAt && now - tResultAt < RESULT_MS;
}

void trainingMotion(bool byModel) {
  uint32_t now = millis();
  // Not while a model downloads: erasing the ESP's flash stalls the UART and photos come in broken
  if (!v2Seen || tModeOver || tJob == J_DOWNLOAD) return;
  if (tStep == T_READY && !tResultShowing(now) && tCollected < tRound && clipGetState() == CLIP_WATCH) {
    tStep = T_CLIP;
    tStepAt = now;
    tClipSawBag = false;
    tClipByModel = byModel;
    clipTrigger();  // keep the last 0.25 s of photos and the next 0.5 s
    startSong(SND_SENDING);  // a throw that makes no sound wasn't caught
    if (byModel) Serial.println("Training: the model saw a bag, capturing a clip");
    else Serial.printf("Training: motion, size change %.1f%%, normal wobble %.1f%% (needs %.1f%%)\n", tMotionPct,
                       tWobblePct, tNeedPct);
  }
}

// Every photo's size (its base64 length). A bag on the white paper adds detail, so the photo grows.
// Only watched while the bar is just waiting: the strip's own glimmers and flashes light the paper and would look
// like motion. Each time it's armed again, it first relearns the empty scene and its wobble for about a second
// (20 photos).
// Not watched during a model download either (see trainingMotion). scanHits leaves out photos that lost bytes.
void trainingPhoto(uint32_t size) {
  static bool armedBefore = false;
  if (!size) return;  // an empty "image": nothing to compare
  bool armed = tStep == T_READY && !tResultShowing(millis()) && tJob != J_DOWNLOAD;
  if (!armed) {
    armedBefore = false;
    return;
  }
  if (!armedBefore) {
    armedBefore = true;
    tPhotos = 0;
    tEmptySize = 0;
    tWobble = 0;
  }
  float change = fabsf(size - tEmptySize);
  if (++tPhotos < 20 || !tEmptySize) {  // learn the empty scene first: its size and its wobble
    if (tEmptySize) tWobble += (change - tWobble) / 8;
    tEmptySize = tEmptySize ? tEmptySize + (size - tEmptySize) / 8 : size;
    return;
  }
  // Motion is a change bigger than 1% and bigger than MOTION_NOISE_FACTOR times the usual wobble. One photo is
  // enough: a fast bag may only show in one or two, and the clip keeps the 0.25 s before it anyway.
  float need = max(tEmptySize * MOTION_PERMILLE / 1000, MOTION_NOISE_FACTOR * tWobble);
  bool motion = change > need;
  if (!motion) tWobble += (change - tWobble) / 16;  // the wobble only learns from quiet photos
  tEmptySize += (size - tEmptySize) / (motion ? 200 : 16);  // follow slow changes, like a light going on
  if (motion) {
    tMotionPct = change * 100 / tEmptySize;
    tWobblePct = tWobble * 100 / tEmptySize;
    tNeedPct = need * 100 / tEmptySize;
    trainingMotion(false);
  }
}

// The model on the board saw a bag: it starts a clip if none is running, and if this clip is still being captured,
// its glow turns gold. A frame early or late doesn't matter.
void trainingDot(bool dot) {
  if (!dot) return;
  trainingMotion(true);
  if (tStep == T_CLIP) tClipSawBag = true;
}

// No camera: pause everything, like play mode. The ring is already red (watchV2); the bar stays, dimmed and still.
bool trainingPaused(uint32_t now) {
  static uint32_t pausedAt = 0;
  if (!v2Seen) {
    if (!pausedAt) {
      pausedAt = now;
      Serial.println("Training: paused, no camera");
      for (int i = 0; i < LED_COUNT; i++) {
        uint32_t c = strip.getPixelColor(i);
        strip.setPixelColor(i, strip.Color((c >> 16 & 0xff) / 4, (c >> 8 & 0xff) / 4, (c & 0xff) / 4));
      }
      strip.show();
    }
    return true;
  }
  if (pausedAt) {  // camera back: carry on where it left off, with the timers moved on by the pause
    uint32_t paused = now - pausedAt;
    tStepAt += paused;
    tStatusAt += paused;
    pausedAt = 0;
    Serial.println("Training: camera back, carrying on");
  }
  return false;
}

// The clip's time is up: stop recording and hand it to the background job. If another VM call is still running, the
// frozen clip waits for it (it glimmers on), and is dropped after CLIP_WAIT_MS.
void sendClip(uint32_t now) {
  bool drop = false;
  if (!clipFreeze()) {
    Serial.println("Training: no photos in that clip, dropped");  // none arrived whole: it doesn't count
    drop = true;
  } else if (tJob != J_NONE) {
    if (now - tStepAt < CLIP_AFTER_MS + CLIP_WAIT_MS) return;
    Serial.println("Training: the VM is still busy, clip dropped");
    drop = true;
  } else {
    bool fresh = linkFresh(now);
    Serial.printf("Training: uploading %u photos, %lu bytes (%s)\n", clipFrameCount(), (unsigned long)clipBinSize(),
                  fresh ? "link fetched ahead" : "asking for a link first");
    jobHeapBefore(J_CLIP);
    if (jobStarted(J_CLIP, vmJobClip(tClipByModel ? "model" : "motion", fresh ? &vmTicket : nullptr))) {
      tStep = T_UPLOAD;
    } else {
      Serial.println("Training: couldn't start the upload, clip dropped");
      drop = true;
    }
  }
  if (drop) {
    clipRelease();
    tStep = T_SETTLE;
  }
  tStepAt = now;
}

bool linkFresh(uint32_t now) {
  return vmTicket.uploadUrl && now - vmTicketAt < LINK_FRESH_MS;
}

// An uploaded clip's POST /done goes in the queue. Full: the oldest one not running is given up (the VM still finds
// its clip.bin when it restarts).
void queueDone(const char *clipId, const char *trigger, uint32_t now) {
  if (tDoneCount == DONE_QUEUE) {
    uint8_t drop = tJob == J_DONE && tDoneIdx == 0 ? 1 : 0;
    Serial.printf("Training: too many /done waiting, giving up on %s\n", tDone[drop].clipId);
    removeDone(drop);
  }
  PendingDone &d = tDone[tDoneCount++];
  strlcpy(d.clipId, clipId, sizeof(d.clipId));
  strlcpy(d.trigger, trigger, sizeof(d.trigger));
  d.tries = 0;
  d.dueAt = now;
  d.round = tLocalRound;
  d.pos = tCollected;
}

void removeDone(uint8_t i) {
  if (i >= tDoneCount) return;
  memmove(&tDone[i], &tDone[i + 1], (tDoneCount - i - 1) * sizeof(tDone[0]));
  tDoneCount--;
  if (tJob == J_DONE && tDoneIdx > i) tDoneIdx--;
}

// The upload job ended (the PUT to S3, and POST /clips first if no link was fetched ahead). On success the bar fills
// now, and POST /done is queued.
void clipSent(uint32_t now, bool ok, int err) {
  clipRelease();  // sent or not, the clip buffer watches again
  tStep = T_SETTLE;
  tStepAt = now;
  if (!ok) {  // the clip is dropped; the bar doesn't move
    Serial.printf("Training: upload failed (%d, HTTP %d)\n", err, vmLastHttp);
    if (err == VM_E_CONFLICT) {  // the VM's own 409, not an S3 status
      Serial.println("Training: the VM says training is off");
      modeOver(now);
    }
    return;
  }
  if (tCollected < tRound) tCollected++;  // counted now; the VM's /done answer corrects it if it must
  bool roundDone = tCollected >= tRound;
  queueDone(vmLastClipId, tClipByModel ? "model" : "motion", now);
  tDoneAt = now;
  Serial.printf("Training: clip %u of %u is up%s, the VM confirms it in the background\n", tCollected, tRound,
                roundDone ? ", bar full" : "");
  startSong(roundDone ? SND_ROUND : SND_DONE);
}

// A POST /done answered (vmLastDone), for tDone[i]. The VM's count is the truth, but the bar only moves forward
// within a round: clips counted here but not yet told to the VM are added to its number first.
void doneAnswered(uint32_t now, uint8_t i) {
  const PendingDone &e = tDone[i];
  const VmDone &d = vmLastDone;
  uint16_t size = d.roundSize ? d.roundSize : tRound;
  uint8_t later = 0;  // clips of this round counted here after it, still waiting for their /done
  for (uint8_t k = 0; k < tDoneCount; k++)
    if (k != i && tDone[k].round == tLocalRound) later++;
  Serial.printf("[vm] /done for %s: the VM has %u of %u%s\n", e.clipId, d.collected, size, d.training ? ", training" : "");
  if (e.round == tLocalRound) {
    if (d.collected >= size) {  // the VM's round closed with this clip
      if (tCollected < tRound) {
        Serial.printf("Training: the VM says the round is full (the bar showed %u of %u)\n", tCollected, tRound);
        tCollected = tRound;
        startSong(SND_ROUND);
        if (tStep == T_READY) {  // show it full for a moment; the next round starts at the end of the settle
          tStep = T_SETTLE;
          tStepAt = now;
        }
      }
    } else {
      tRound = size;
      uint16_t target = min((uint16_t)(d.collected + later), tRound);
      if (target > tCollected) {
        Serial.printf("Training: the VM counts more: bar %u -> %u of %u\n", tCollected, target, tRound);
        tCollected = target;
      } else if (target < tCollected) {
        Serial.printf("Training: the VM counts %u of %u, the bar shows %u: keeping the bar\n", target, tRound, tCollected);
      }
    }
  } else if (d.collected != e.pos) {
    Serial.printf("Training: an earlier round's clip: the VM had %u, the bar had shown %u\n", d.collected, e.pos);
  }
  tModelTraining = d.training;
  removeDone(i);
}

// A POST /done failed. It's tried again later, up to DONE_TRIES, unless the VM refused it outright. Given up, the bar
// stays: the VM counts uploaded clips it finds in S3 when it restarts.
void doneFailed(uint32_t now, uint8_t i, int err) {
  PendingDone &e = tDone[i];
  bool refused = err == VM_E_HTTP && vmLastHttp >= 400 && vmLastHttp < 500 && vmLastHttp != 429;
  if (refused || ++e.tries >= DONE_TRIES) {
    Serial.printf("Training: /done for %s failed (%d, HTTP %d), giving up; the bar stays\n", e.clipId, err, vmLastHttp);
    removeDone(i);
  } else {
    Serial.printf("Training: /done for %s failed (%d, HTTP %d), trying again in %u s\n", e.clipId, err, vmLastHttp,
                  DONE_RETRY_MS / 1000);
    e.dueAt = now + DONE_RETRY_MS;
  }
}

// A fresh GET /status arrived (asked on its own, or the one after each upload): training, the result, the bar.
// A model to install is picked up by trainingIdle().
void statusArrived(uint32_t now) {
  if (vmStatusCount == tStatusSeen) return;
  tStatusSeen = vmStatusCount;
  const VmStatus &s = vmLastStatus;
  if (!tResultKnown)
    Serial.printf("Training: VM status: %u of %u clips, %s, last result %s, %s\n", s.collected, s.roundSize,
                  s.training ? "a model is training" : "no model training", s.hasResult ? s.resultVersion : "none",
                  s.hasInstall ? "a model to install" : "nothing to install");
  else if (s.training != tModelTraining) Serial.println(s.training ? "Training: the VM is training a model" : "Training: the VM has finished training");
  tModelTraining = s.training;
  // The bar from /status: not while a clip or a full bar is showing, and not while clips counted here are still
  // waiting for their /done. Only forward: /status may not yet count a clip /done has just confirmed.
  if (s.roundSize && tStep == T_READY && !tDoneCount) {
    tRound = s.roundSize;
    if (s.collected > tCollected) tCollected = min(s.collected, tRound);
  }
  if (s.hasResult) {
    bool isNew = tResultKnown && (s.resultRound != tResultRound || strcmp(s.resultVersion, tResultVersion) != 0);
    tResultRound = s.resultRound;
    strlcpy(tResultVersion, s.resultVersion, sizeof(tResultVersion));
    if (isNew) {
      tResultGood = s.resultBetter;
      tResultAt = now;
      startSong(tResultGood ? SND_GOOD : SND_BAD);
      Serial.printf("Training: model %s (round %u) is %s\n", s.resultVersion, s.resultRound,
                    tResultGood ? "better" : "worse, keeping the old one");
    }
  }
  tResultKnown = true;
}

const char *jobName(uint8_t job) {
  switch (job) {
    case J_CLIP: return "upload";
    case J_STATUS: return "/status";
    case J_DOWNLOAD: return "download";
    case J_INSTALLED: return "/installed";
    case J_DONE: return "/done";
    case J_LINK: return "link";
    default: return "job";
  }
}

// Every TLS job: the heap before it, and after it with its own lowest point, so the board shows the margin.
bool jobStarted(uint8_t job, bool started) {
  if (started) tJob = job;
  return started;
}

void jobHeapBefore(uint8_t job) {
  char tag[32];
  snprintf(tag, sizeof(tag), "before %s", jobName(job));
  vmHeap(tag);
}

// A background job ended: see what it brought.
void trainingJobDone(uint32_t now) {
  if (tJob == J_NONE) return;
  int err = VM_OK;
  VmJobState s = vmJobPoll(&err);
  if (s == VM_JOB_RUNNING) return;
  Serial.printf("[vm] heap after %s: free %u, biggest block %u, lowest during it %lu, job stack spare %lu\n",
                jobName(tJob), (unsigned)ESP.getFreeHeap(), (unsigned)ESP.getMaxAllocHeap(),
                (unsigned long)vmJobLowestFree(), (unsigned long)vmJobStackSpare());
  uint8_t job = tJob;
  tJob = J_NONE;
  bool ok = s == VM_JOB_OK;
  if (s == VM_JOB_IDLE) {  // shouldn't happen: the job's answer was taken elsewhere
    ok = false;
    err = VM_E_BUSY;
  }
  switch (job) {
    case J_CLIP:
      clipSent(now, ok, err);
      break;
    case J_STATUS:
      if (!ok) Serial.printf("Training: /status failed (%d, HTTP %d)\n", err, vmLastHttp);
      break;
    case J_DONE:
      if (ok) doneAnswered(now, tDoneIdx);
      else doneFailed(now, tDoneIdx, err);
      break;
    case J_LINK:
      if (ok) {
        Serial.printf("Training: next upload link ready (%s)\n", vmTicket.clipId);
      } else {
        tLinkTryAt = now;
        Serial.printf("Training: couldn't fetch the next upload link (%d, HTTP %d); the next clip asks for one\n", err,
                      vmLastHttp);
        if (err == VM_E_CONFLICT) {
          Serial.println("Training: the VM says training is off");
          modeOver(now);
        }
      }
      break;
    case J_DOWNLOAD:
      if (ok && vmModel.ready) {
        tFlashWanted = true;
        Serial.printf("Training: model %s downloaded and checked, %lu bytes\n", vmModel.version, (unsigned long)vmModel.size);
      } else {
        Serial.printf("Training: model download failed (%d, HTTP %d), keeping the old one\n", err, vmLastHttp);
      }
      vmStatusFree(&vmLastStatus);  // the offer's link and pull token (~1 KB) aren't needed any more
      break;
    case J_INSTALLED:
      if (ok) tReportTries = 0;
      Serial.printf("Training: telling the VM about model %s: %s\n", tReportVersion,
                    ok ? "done" : tReportTries ? "failed, trying again" : "failed, giving up");
      break;
    default:
      break;
  }
  if (!ok && err == VM_E_AUTH) {  // the VM's own 401 (a registry 401 is a plain HTTP error)
    Serial.println("Training: the VM doesn't know this camera's key any more");
    modeOver(now);
    tModelTraining = false;
  }
  statusArrived(now);
}

#if INSTALL_MODELS
// The strip while a model goes into the V2: violet, filling up through the backup, the write and the check.
void flashProgress(const char *phase, uint32_t done, uint32_t total) {
  int part = !strcmp(phase, "backup") ? 0 : !strcmp(phase, "write") ? 1 : 2;
  int lit = (part + (total ? (float)done / total : 1.0f)) / 3 * LED_COUNT;
  for (int i = 0; i < LED_COUNT; i++) {
    int k = STRIP_REVERSED ? LED_COUNT - 1 - i : i;  // fills the same way as the bar
    strip.setPixelColor(i, k < lit ? strip.Color(COLOR_WAVE_R, COLOR_WAVE_G, COLOR_WAVE_B) : strip.Color(6, 0, 10));
  }
  strip.show();
}

// Writes the downloaded model into the V2 (v2_flasher.ino): the write with its page checks, a reset and a test run.
// If that fails, the previous good model kept on the ESP (if any) is written back the same way. The V2's flash is
// never read (it reads all zeros over I2C on this board). It blocks for under a minute from loop(): the V2 can't
// run its model meanwhile anyway, and the flasher uses the V2's serial link itself.
void installModel() {
  static const char stop[] = "AT+BREAK\r\n";
  tFlashWanted = false;
  Serial.printf("Training: flashing model %s into the V2\n", vmModel.version);
  vmHeap("before flashing");
  linkWrite((const uint8_t *)stop, sizeof(stop) - 1);  // stop the photos, so the link is quiet while it works
  delay(300);
  linkReset();
  V2fPart src = {vmModelPartition(), 0};  // vm_client's download: the first half of "spiffs"
  V2fResult res;
  uint32_t t0 = millis();
  int err = v2fFlashModel(v2fReadPart, &src, vmModel.size, vmModel.sha256, v2Serial(), flashProgress, &res);
  Serial.printf("Training: flashing %s took %lu s: %s (test run code %d, previous model stored %d, put back %d, "
                "it runs %d, kept for next time %d)\n", vmModel.version, (unsigned long)(millis() - t0) / 1000,
                v2fErrName(err), res.invokeCode, res.hadPrevious, res.rolledBack, res.rollbackConfirmed, res.kept);
  // The model's fault only if it went in and the V2 couldn't run it, while the V2 itself is fine: it answered the
  // test run with a real error code, or the previous model ran again after being put back. I2C, page CRC or
  // timeout and ISP errors are the camera's. A file failing its checks here was already checked at download, so
  // that's this ESP's flash, not the model.
  bool v2Fine = res.rollbackConfirmed || (err == V2F_E_INVOKE && res.invokeCode != 0 && res.invokeCode != -1);
  bool modelFault = (err == V2F_E_NO_BOOT || err == V2F_E_INVOKE) && v2Fine;
  if (err == V2F_OK || modelFault || REPORT_CAMERA_FAULTS) {
    strlcpy(tReportVersion, vmModel.version, sizeof(tReportVersion));
    strlcpy(tReportError, err ? v2fErrName(err) : "", sizeof(tReportError));
    tReportOk = err == V2F_OK;
    tReportTries = REPORT_TRIES;
    tReportAt = millis() - STATUS_EVERY_MS;  // report straight away
  } else {
    Serial.println("Training: the camera's fault, not the model's, so the VM isn't told (it would drop the model)");
  }
  vmModel.ready = false;
  linkReset();             // drop whatever the V2 said meanwhile
  lastFromV2 = millis();   // the flasher has just heard from it: watchV2 mustn't restart it now
  startGame(true);         // clears startGame's "running", so the model is started again with photos
  tPhotos = 0;             // and the motion watch relearns the empty scene
  tEmptySize = 0;
  startSong(err ? SND_BAD : SND_DONE);
  vmHeap("after flashing");
}
#endif

// Between clips, with no VM call running: flash a downloaded model, report an install, fetch an offered model, or
// ask how the training is going. One thing at a time.
void trainingIdle(uint32_t now) {
  if (tJob != J_NONE) return;
  for (uint8_t i = 0; i < tDoneCount; i++) {  // 1. uploaded clips' /done, oldest first
    if ((int32_t)(now - tDone[i].dueAt) < 0) continue;
    jobHeapBefore(J_DONE);
    if (jobStarted(J_DONE, vmJobDone(tDone[i].clipId, tDone[i].trigger))) tDoneIdx = i;
    return;
  }
  // 2. the next throw's upload link, fetched ahead
  if (!linkFresh(now) && !tModeOver && (!tLinkTryAt || now - tLinkTryAt >= LINK_RETRY_MS)) {
    jobHeapBefore(J_LINK);
    if (!jobStarted(J_LINK, vmJobTicket())) tLinkTryAt = now;
    return;
  }
  if (tFlashWanted) {
#if INSTALL_MODELS
    if (!tResultShowing(now)) installModel();
#endif
    return;
  }
  if (tReportTries) {
    if (now - tReportAt < STATUS_EVERY_MS) return;
    tReportAt = now;
    tReportTries--;
    jobHeapBefore(J_INSTALLED);
    jobStarted(J_INSTALLED, vmJobInstalled(tReportVersion, tReportOk, tReportError));
    return;
  }
  const VmStatus &s = vmLastStatus;
  if (s.hasInstall && strcmp(s.install.version, tTriedVersion) != 0) {
    if (!INSTALL_MODELS) {
      strlcpy(tTriedVersion, s.install.version, sizeof(tTriedVersion));
      Serial.printf("Training: the VM offers model %s; not installing it (INSTALL_MODELS 0)\n", s.install.version);
    } else if (jobHeapBefore(J_DOWNLOAD), jobStarted(J_DOWNLOAD, vmJobDownload())) {
      strlcpy(tTriedVersion, s.install.version, sizeof(tTriedVersion));  // only once it has really started
      tJob = J_DOWNLOAD;
      Serial.printf("Training: downloading model %s, %lu bytes\n", s.install.version, (unsigned long)s.install.size);
    }
    return;
  }
  if (tModeOver && !tModelTraining && !tDoneCount && !tRestartAt) {  // a model still training finishes first
    Serial.println("Training: over, restarting to ask the VM again (it will say play)");
    tRestartAt = now;
  }
  if ((tModelTraining || !tResultKnown) && now - tStatusAt >= STATUS_EVERY_MS) {
    tStatusAt = now;
    jobHeapBefore(J_STATUS);
    jobStarted(J_STATUS, vmJobStatus());
  }
}

void modeOver(uint32_t now) {
  if (tModeOver) return;
  tModeOver = true;
  tModeOverAt = now;
}

// Runs every pass, even while paused: training can't outlast the VM's window by more than OVER_GRACE_MS.
void trainingEnding(uint32_t now) {
  if (tModeSecs && !tModeOver && (now - tModeAt) / 1000 > tModeSecs) {
    Serial.println("Training: the VM's training time is up");
    modeOver(now);
  }
  if (tModeOver && !tRestartAt && now - tModeOverAt > OVER_GRACE_MS) {
    Serial.println("Training: over for 30 minutes, restarting to play");
    tRestartAt = now;
  }
  if (tRestartAt && now - tRestartAt > RESTART_AFTER_MS) ESP.restart();
}

void trainingStep() {
  uint32_t now = millis();
  trainingEnding(now);
  if (trainingPaused(now)) return;
  trainingJobDone(now);
  switch (tStep) {
    case T_CLIP:
      if (now - tStepAt >= CLIP_AFTER_MS) sendClip(now);
      break;
    case T_SETTLE:
      if (now - tStepAt >= SETTLE_MS) {
        tStep = T_READY;
        if (tCollected >= tRound) {  // bar full: the VM trains a model, and the next round starts empty
          tCollected = 0;
          tLocalRound++;
          Serial.println("Training: bar full, next round");
        }
      }
      break;
    default:  // T_UPLOAD waits for the job (trainingJobDone)
      break;
  }
  if (tStep == T_READY) trainingIdle(now);
  if (now - tLastDraw >= WIN_UPDATE) {  // a steady cadence: the next frame is due one period after the last was due
    tLastDraw = now - tLastDraw >= 2 * WIN_UPDATE ? now : tLastDraw + WIN_UPDATE;
    trainingDraw(now);
  }
}

// Mixes a colour toward the glow colour: amount 0 leaves it, 1 is pure glow. White on blue reads pale blue.
uint32_t towardGlow(float r, float g, float b, float amount, float gr, float gg, float gb) {
  return strip.Color(r + (gr - r) * amount, g + (gg - g) * amount, b + (gb - b) * amount);
}

void trainingDraw(uint32_t now) {
  bool glimmer = tStep == T_CLIP || tStep == T_UPLOAD;
  float pulse = 0.25f + 0.75f * (0.5f + 0.5f * sinf(now * 0.006f));
  for (int i = 0; i < LED_COUNT; i++) {
    int k = STRIP_REVERSED ? LED_COUNT - 1 - i : i;  // position along the strip as you look at it, from the left
    int section = k * tRound / LED_COUNT;
    float r, g, b;
    if (section < tCollected) {  // done
      r = COLOR_BAR_R, g = COLOR_BAR_G, b = COLOR_BAR_B;
    } else if (section == tCollected && tCollected < tRound) {  // waiting for this one
      r = COLOR_BAR_R * pulse, g = COLOR_BAR_G * pulse, b = COLOR_BAR_B * pulse;
    } else {  // empty
      r = 0, g = 2, b = 8;
    }
    if (tModelTraining && section > tCollected) {  // a slow violet wave behind the bar
      float w = 0.5f + 0.5f * sinf(k * 0.12f - now * 0.002f);
      w = w * w * w * 0.4f;
      r += COLOR_WAVE_R * w, g += COLOR_WAVE_G * w, b += COLOR_WAVE_B * w;
    }
    float white = 0;
    if (glimmer) {  // one smooth wave running the whole length, the way the bar fills
      float s = 0.5f + 0.5f * sinf(k * 0.35f - now * 0.012f);
      white = 0.1f + 0.5f * s * s * s * s;
    }
    if (now - tDoneAt < 250) white = max(white, 0.6f * (1 - (now - tDoneAt) / 250.0f));  // quick flash: clip is up
    r = min(r, 255.0f), g = min(g, 255.0f), b = min(b, 255.0f);
    if (glimmer && tClipSawBag) {  // gold: the model saw a bag
      // Mixed half and half, blue and gold come out greyish white. So the whole strip is at least half gold, the wave
      // pushes harder, and the blue fades out faster than gold comes in: at the peaks gold replaces the bar.
      // Filled LED (0, 90, 255): trough (128, 115, 64), half way (161, 122, 35), peak (255, 140, 0).
      float a = min(1.0f, max(0.5f, white * 1.8f));
      strip.setPixelColor(i, strip.Color(r + (COLOR_GOLD_R - r) * a, g + (COLOR_GOLD_G - g) * a, b * (1 - a) * (1 - a)));
    } else {  // white: motion
      strip.setPixelColor(i, towardGlow(r, g, b, white, 255, 255, 255));
    }
  }

  if (tResultShowing(now)) {
    float t = (now - tResultAt) / (float)RESULT_MS;
    if (tResultGood) {  // green sparkle
      for (int i = 0; i < LED_COUNT; i++) strip.setPixelColor(i, strip.Color(0, 60 * (1 - t), 10 * (1 - t)));
      for (int k = 0; k < 8; k++) strip.setPixelColor(random(LED_COUNT), random(3) ? strip.Color(0, 255, 40) : strip.Color(180, 255, 180));
    } else {  // red glow, breathing
      float f = (0.5f + 0.5f * sinf(now * 0.006f)) * (1 - t);
      strip.fill(strip.Color(255 * f, 0, 0));
    }
  }
  strip.show();
}
