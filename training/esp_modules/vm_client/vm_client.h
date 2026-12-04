// vm_client: the camera's side of the OpenCorn cloud (training/cloud/CONTRACT.md).
//
// Two tabs plus this header and vm_ca.h:
//   vm_client.ino  TLS + tiny HTTP/1.1, the device API calls, the clip upload, the model download, a background job
//   vm_clip.ino    the clip buffer: the last ~0.25 s of photos before motion and ~0.5 s after, as JPEGs in RAM
//
// The main sketch must #include "vm_client.h" near its top, before any function: Arduino writes the
// prototypes of every tab's functions above the first function, and they use the types below.
//
// Rules this code keeps (CONTRACT.md "Security rules"):
//   - it only calls out; it never listens
//   - the VM is trusted only through OPENCORN_CA_PEM; S3 and the model registry only through PUBLIC_CA_PEM, and
//     only for hosts ending in VM_PUBLIC_SUFFIX
//   - every VM call carries "Authorization: Bearer <device key>"; the key never goes to S3 or the registry
//   - a downloaded model is SHA-256 checked against what the VM said, and its size too, before anything is flashed
//   - one TLS session at a time (each costs ~40-45 KB of heap with this core's 16 KB in + 16 KB out buffers)
#pragma once
#include <Arduino.h>
#include <ArduinoJson.h>
#include <NetworkClientSecure.h>
#include <WiFi.h>
#include <esp_heap_caps.h>
#include <esp_partition.h>
#include <mbedtls/sha256.h>

// ---- settings ----
// The VM's hostname comes from device_secrets.h (gitignored, written by cloud/setup/new_device_key.sh from
// site.env), so this deployment's domain never goes in the repo. Without it the camera never calls the VM.
#ifndef VM_HOST
#define VM_HOST "cam.example.com"
#define VM_HOST_IS_PLACEHOLDER 1
#endif
#define VM_PORT 443
#define VM_API "/api/v1"
// Timeouts, from measurements against the real VM from NZ (2026-11-30): round trip ~0.5 s, a fresh TLS session
// ~1.6 s, /mode and /status ~2.1 s from cold, /clips/<id>/done ~4.4 s (the VM reads clip.bin back from S3), S3 stalls
// of ~3 s now and then, a 60 KB PUT 1.5-2.3 s.
#define VM_MODE_TIMEOUT_MS 8000    // GET /mode at startup, everything included. Any failure = play, so keep it short
#define VM_TIMEOUT_MS 15000        // the other VM calls, everything included: they run in the background job
#define VM_UPLOAD_TIMEOUT_MS 30000 // a clip PUT to S3, start to finish
#define VM_DOWNLOAD_TIMEOUT_MS 120000
#define VM_IDLE_CLOSE_MS 20000    // close a kept-alive session after this long unused (it holds ~40 KB)
#define VM_MAX_BODY 4096          // the biggest JSON answer we take (presigned URLs are ~0.5-1 KB)
#define VM_MAX_LOCATION 2048      // the longest redirect URL we follow
#define VM_REDIRECTS 2            // CONTRACT: at most 2, never with a token
#define VM_PUBLIC_SUFFIX ".hippius.com"  // S3 and registry hosts; anything else is refused
#define VM_UPLOAD_MAX (512UL * 1024)     // the VM's limit for clip.bin
#define VM_SEND_CLIP_SIZE 1       // POST /clips says the size, so the VM signs Content-Length into the S3 link
#define VM_JOB_STACK 8192         // the background job's stack (TLS needs ~6 KB)

// Clip buffer. 15 photos at 640 mode are ~45 KB (JPEG ~2.9 KB; its base64 ~3.9 KB).
#define VM_CLIP_BYTES 49152       // RAM for JPEGs; allocated only by clipBegin() (training mode)
#define VM_CLIP_MAX_FRAMES 24
#define VM_CLIP_PRE_MS 250        // photos kept from before the motion
#define VM_CLIP_POST_MS 500       // and after it (training.ino CLIP_AFTER_MS)
#define VM_CLIP_MIN_ROOM 4608     // a photo is only started with this much room left (bigger ones are dropped)

// Model download: the raw "spiffs" data partition, used without a file system (don't mount SPIFFS/LittleFS).
// First half = the download, second half = v2_flasher's previous good model. Each half is 704 KB with the default
// partition table, 448 KB with huge_app, 64 KB with min_spiffs; a FOMO model is ~47 KB.
#define VM_MODEL_PART_LABEL "spiffs"

// ---- answers ----
enum VmErr : int {
  VM_OK = 0,
  VM_E_CONFIG = -1,    // no device key, or the CA is still the placeholder
  VM_E_CONNECT = -2,   // DNS/TCP/TLS failed (wrong CA shows up here)
  VM_E_TIMEOUT = -3,
  VM_E_HTTP = -4,      // a non-2xx answer: see vmLastHttp
  VM_E_PROTOCOL = -5,  // a broken HTTP answer
  VM_E_JSON = -6,
  VM_E_TOO_BIG = -7,
  VM_E_MEMORY = -8,
  VM_E_REDIRECT = -9,  // too many, or to a host we don't trust
  VM_E_SHA = -10,
  VM_E_SIZE = -11,
  VM_E_FLASH = -12,    // ESP flash partition missing or write failed
  VM_E_BUSY = -13,     // a background job is using the connection
  VM_E_NOT_MODEL = -14,
  VM_E_NO_CLIP = -15,
  VM_E_AUTH = -16,     // the VM itself answered 401: it doesn't know this device key (any more)
  VM_E_CONFLICT = -17, // the VM itself answered 409 (POST /clips: training is off)
};

struct VmModeInfo {
  bool train;
  char goal[12];
  uint16_t roundSize, collected;
  uint32_t expiresInS;
};

struct VmClipTicket {
  char clipId[32];
  char *uploadUrl;  // malloc'd; vmTicketFree()
  uint32_t expiresInS;
};

struct VmDone {
  uint16_t collected, roundSize;
  bool training;
};

struct VmInstall {
  char version[32];
  char sha256[65];  // hex
  uint32_t size;
  char *url;        // malloc'd; vmStatusFree()
  char *token;      // malloc'd or null; the registry's short-lived pull token (Bearer, first host only)
};

struct VmStatus {
  uint16_t collected, roundSize;
  bool training;
  bool hasResult;
  uint16_t resultRound;
  bool resultBetter;
  char resultVersion[32];
  bool hasInstall;
  VmInstall install;
};

struct VmModelFile {  // what vmDownloadModel() left in the partition
  bool ready;
  uint32_t size;
  uint8_t sha256[32];
  char version[32];
};

// Background jobs: run the slow network work while loop() keeps the LEDs and the camera link going.
enum VmJob : uint8_t { VM_JOB_NONE, VM_JOB_CLIP, VM_JOB_STATUS, VM_JOB_DOWNLOAD, VM_JOB_INSTALLED, VM_JOB_MODE, VM_JOB_DONE, VM_JOB_TICKET };
enum VmJobState : uint8_t { VM_JOB_IDLE, VM_JOB_RUNNING, VM_JOB_OK, VM_JOB_FAILED };

// Clip buffer states (vm_clip.ino)
enum ClipState : uint8_t { CLIP_OFF, CLIP_WATCH, CLIP_RECORD, CLIP_READY, CLIP_SENDING };

struct ClipFrame {
  uint32_t off;    // where its JPEG starts in the arena
  uint32_t len;    // JPEG bytes
  uint32_t at;     // millis() when it arrived
  uint8_t score;   // best box score in that result, 0-100 (0 = none)
};


// Internal to vm_client.ino (here so Arduino's generated prototypes can see them)
struct VmResp {
  int status;
  int32_t length;  // -1 = not given
  bool chunked;
  bool close;
  char *location;  // malloc'd on a redirect
};

// Body bytes go to sink(ctx, data, n); it returns false to stop. Handles Content-Length, chunked, or until close.
typedef bool (*VmSink)(void *ctx, const uint8_t *data, size_t n);

struct VmBuf {
  char *p;
  size_t n, max;
};

struct VmDl {
  const esp_partition_t *part;
  uint32_t base, got, limit;
  uint8_t *buf;
  uint32_t bufN;
  mbedtls_sha256_context sha;
  uint8_t head[8];
  uint8_t marker;   // how much of "ethos-u" matched
  bool hasMarker;
  bool flashFailed;
};

// ---- calls (vm_client.ino) ----
// All block for at most their timeout. In loop(), prefer the vmJob* versions below.
bool vmBegin(const char *deviceKey, const char *host);   // key: 64 hex chars. host: VM_HOST
bool vmCaIsPlaceholder();                                // true until vm_ca.h has the real OpenCorn CA
bool vmAskMode(VmModeInfo *out);                         // GET /mode, 8 s; any failure = false (play). out may be null
int vmStartClip(const char *trigger, uint16_t frames, VmClipTicket *t);  // POST /clips for a frozen clip
int vmNewTicket(VmClipTicket *t);                        // POST /clips {}: a link fetched ahead (no size signed)
int vmUploadClip(const VmClipTicket *t);                 // PUT clip.bin from the clip buffer
int vmClipDone(const char *clipId, const char *trigger, VmDone *out);  // POST /clips/<id>/done {"trigger"}
int vmStatus(VmStatus *s);                               // GET /status; then vmStatusFree()
int vmInstalled(const char *version, bool ok, const char *error);  // POST /installed
int vmDownloadModel(const VmInstall *in, VmModelFile *out);        // registry -> partition slot, SHA checked
void vmTicketFree(VmClipTicket *t);
void vmStatusFree(VmStatus *s);
const esp_partition_t *vmModelPartition();
uint32_t vmSlotBytes(const esp_partition_t *part);       // half the partition, whole 4 KB sectors
void vmClose();
void vmLoop();                                           // closes an idle session
void vmHeap(const char *tag);                            // prints free heap
extern int vmLastHttp;                                   // the last HTTP status from any host (VM, S3, registry)
extern VmModelFile vmModel;                              // the last good download
extern VmDone vmLastDone;
extern VmStatus vmLastStatus;
extern VmModeInfo vmLastMode;
extern VmClipTicket vmTicket;                            // the prefetched link (vmJobTicket); uploadUrl null = none
extern uint32_t vmTicketAt;                              // millis() when it came (links last 600 s)
extern char vmLastClipId[32];                            // the clip the last clip job put on S3                            // the last GET /mode answer from vmJobMode()
extern uint32_t vmStatusCount;                           // goes up by one each time vmStatus() succeeds

// Background jobs (one at a time; each runs in its own short-lived task with an 8 KB stack)
// vmJobClip marks the frozen clip as sending; the caller calls clipRelease() once vmJobPoll() says it's over.
bool vmJobClip(const char *trigger, VmClipTicket *link);  // the frozen clip's PUT (to link, or POST /clips first)
bool vmJobDone(const char *clipId, const char *trigger);  // POST /clips/<id>/done, then GET /status
bool vmJobTicket();                     // POST /clips {} -> vmTicket: the next throw's link
bool vmJobStatus();                     // GET /status -> vmLastStatus
bool vmJobDownload();                   // vmLastStatus.install -> vmModel
bool vmJobInstalled(const char *version, bool ok, const char *error);
bool vmJobMode();                       // GET /mode -> vmLastMode, then closes the session (play mode's check)
VmJobState vmJobPoll(int *err);         // RUNNING, or OK/FAILED once, then IDLE (and the job's task is freed)
uint32_t vmJobLowestFree();             // after vmJobPoll: the lowest free heap while that job ran
uint32_t vmJobStackSpare();             // after vmJobPoll: the job's stack it never used
bool vmBusy();

// ---- clip buffer (vm_clip.ino) ----
bool clipBegin();                       // allocates VM_CLIP_BYTES; state WATCH
void clipEnd();
void clipFeed(const uint8_t *data, size_t n);  // the raw V2 result stream (option 1)
void clipImageStart();                  // option 2, from inside scanHits()
void clipImageChar(char c);
void clipImageEnd();
void clipSetScore(uint8_t score);
void clipWatchErrors(const volatile uint32_t *count);  // a link-loss counter: a photo it grew during is dropped
void clipTrigger();                     // motion: keep the last 0.25 s and the next 0.5 s
bool clipFreeze();                      // stop recording; true if there's a clip to send
void clipMarkSending();
void clipRelease();                     // drop it and watch again
ClipState clipGetState();
uint8_t clipFrameCount();
uint32_t clipDroppedCount();
uint32_t clipBinSize();
uint32_t clipWrite(Print &out);
const ClipFrame *clipFrame(uint8_t i);
