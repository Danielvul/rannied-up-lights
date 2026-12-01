"""The shared state in S3 and the rules around it: config and mode, devices, rounds and the progress bar,
installs and rollback. Both the device API and the portal use this. Layout: ../../CONTRACT.md."""
import datetime as dt
import hashlib
import hmac
import json
import logging
import re
import secrets
import threading

from . import clipbin

CONFIG = "state/config.json"
PROGRESS = "state/progress.json"
DEVICES = "state/devices.json"
CURRENT = "state/current_model.json"
ROLLBACK = "state/rollback.json"         # intent for the pipeline/hub code: move `current` back
ROUND = "state/rounds/{:04d}.json"       # one per round: its clips, and "ready" when full
INSTALLS = "state/installs/{}.json"      # what each camera last reported from POST /installed
SEEN = "state/seen/{}.json"              # when each camera last called, and what it asked (the API writes it)
EVENTS = "state/events/"                 # one small object per thing that happened: the portal's activity feed
ACTIVITY = "state/activity/{}.json"      # what the labeller and the trainer are doing right now (they write them)

TRAIN_HOURS = 3
DEVICE_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,30}$")
CLIP_RE = re.compile(r"^\d{8}-\d{6}-\d{3}$")
KEY_RE = re.compile(r"^[0-9a-f]{64}$")
SHA_RE = re.compile(r"^[0-9a-f]{64}$")
MODEL_RE = re.compile(r"^[A-Za-z0-9._:/-]{1,80}$")
VERSION_RE = re.compile(r"^[A-Za-z0-9._-]{1,40}$")

DEFAULT_CONFIG = {
    "mode": "play",
    "train_until": None,
    "goal": "improve",
    "round_new": 50,
    "round_improve": 25,
    "labellers": ["qwen3.8-27b-tee", "glm-5.3-flash-tee"],
    "decider": "claude-fable-5-2",
    "better_rule": {"min_bags_found_delta": 0, "max_false_alarm_increase": 2, "score_threshold": 70},
}

_record_lock = threading.Lock()
log = logging.getLogger("opencorn")


def now_utc():
    return dt.datetime.now(dt.timezone.utc)


def iso(t):
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_time(v):
    """ISO 8601 string or epoch seconds -> aware datetime, or None."""
    if v is None or v == "":
        return None
    if isinstance(v, (int, float)):
        return dt.datetime.fromtimestamp(v, dt.timezone.utc)
    try:
        t = dt.datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)


# config and mode

def load_config(store):
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    cfg.update(store.get_json(CONFIG, {}) or {})
    return cfg


def round_size(cfg):
    return int(cfg["round_new"] if cfg.get("goal") == "new" else cfg["round_improve"])


def effective_mode(cfg, now=None):
    """('train', seconds left) while training is on and not expired, else ('play', 0)."""
    now = now or now_utc()
    until = parse_time(cfg.get("train_until"))
    if cfg.get("mode") == "train" and until and until > now:
        return "train", int((until - now).total_seconds())
    return "play", 0


def set_training(store, on, now=None):
    now = now or now_utc()

    def fn(cfg):
        cfg["mode"] = "train" if on else "play"
        cfg["train_until"] = iso(now + dt.timedelta(hours=TRAIN_HOURS)) if on else None
        return cfg
    return store.update_json(CONFIG, fn, default=DEFAULT_CONFIG)


# the activity feed

def event_key(kind, now):
    """state/events/YYYYMMDD/HHMMSS-mmm-<kind>-<random>.json: sorts by time, and never clashes with another
    writer, so the API, the labeller and the trainer can all add events without reading first."""
    return f"{EVENTS}{now:%Y%m%d}/{now:%H%M%S}-{now.microsecond // 1000:03d}-{kind}-{secrets.token_hex(2)}.json"


def event(store, kind, now=None, **fields):
    """Add one event. Best effort: a failed write is logged and never fails the call that made it."""
    now = now or now_utc()
    try:
        store.put_json(event_key(kind, now), {"at": iso(now), "kind": kind, **fields})
    except Exception as e:  # noqa: BLE001
        log.warning("event %s not written: %s", kind, e)


def recent_events(store, limit=60, now=None, days=2, known=None, pool=None):
    """The newest events, newest first, from today's and yesterday's folders (UTC). Events never change, so
    `known` (a dict, key -> event) keeps the ones already read and only new ones are fetched, `pool` side by side."""
    now = now or now_utc()
    keys = []
    for d in range(days):
        day = now - dt.timedelta(days=d)
        keys += store.list_keys(f"{EVENTS}{day:%Y%m%d}/")
        if len(keys) >= limit:
            break
    keys = sorted(keys, reverse=True)[:limit]
    known = {} if known is None else known
    new = [k for k in keys if k not in known]
    for k, e in zip(new, (pool.map if pool else map)(store.get_json, new)):
        if e:
            known[k] = e  # a failed read is tried again next time
    return [known[k] for k in keys if known.get(k)]


# devices and keys

def key_sha256(key):
    return hashlib.sha256(key.encode()).hexdigest()


def match_key(devices, key):
    """The device name for this key, or None. Compares every entry in constant time; revoked never matches."""
    if not isinstance(key, str) or not KEY_RE.match(key):
        return None
    want = key_sha256(key)
    found = None
    for name, d in (devices or {}).items():
        ok = hmac.compare_digest(want, str(d.get("key_sha256", "")))
        if ok and not d.get("revoked") and found is None:
            found = name
    return found


def add_device(store, name, sha, now=None):
    if not DEVICE_RE.match(name):
        raise ValueError("device names are lower case letters, digits and -, up to 31 long")
    if not SHA_RE.match(sha):
        raise ValueError("the hash must be 64 lower-case hex characters")

    def fn(devs):
        if name in devs and not devs[name].get("revoked"):
            raise ValueError(f"{name} already exists: revoke it first")
        devs[name] = {"key_sha256": sha, "revoked": False, "added_at": iso(now or now_utc())}
        return devs
    return store.update_json(DEVICES, fn, default={})


def revoke_device(store, name, now=None):
    def fn(devs):
        if name not in devs:
            raise KeyError(name)
        devs[name]["revoked"] = True
        devs[name]["revoked_at"] = iso(now or now_utc())
        return devs
    return store.update_json(DEVICES, fn, default={})


# clips, rounds and the bar

def new_progress(cfg):
    return {"round": 1, "goal": cfg.get("goal"), "round_size": round_size(cfg), "collected": 0,
            "training": False, "training_started_at": None, "last_result": None}


def clip_prefix(device, clip_id):
    return f"clips/{device}/{clip_id}/"


def unpack_clip(store, device, clip_id, trigger, data, now=None, pool=None):
    """Write NNN.jpg for each frame, then meta.json last (meta.json present = unpacked). data is clip.bin, or its
    frames already unpacked. pool (an executor) writes the frames side by side: Hippius takes 1-2 s per write."""
    frames = clipbin.unpack(data) if isinstance(data, (bytes, bytearray)) else data
    p = clip_prefix(device, clip_id)
    meta_frames = [{"file": f"{i:03d}.jpg", "t_ms": t_ms, "score": score} for i, (t_ms, score, _) in enumerate(frames)]
    puts = [(p + m["file"], jpeg) for m, (_, _, jpeg) in zip(meta_frames, frames)]
    if pool is None:
        for key, jpeg in puts:
            store.put(key, jpeg, "image/jpeg")
    else:
        list(pool.map(lambda kv: store.put(kv[0], kv[1], "image/jpeg"), puts))
    meta = {"device": device, "clip_id": clip_id, "uploaded_at": iso(now or now_utc()),
            "trigger": trigger, "frames": meta_frames}
    store.put_json(p + "meta.json", meta)
    return meta


def record_clip(store, device, clip_id, cfg, now=None, floor=None):
    """Count a clip in the collecting round. Idempotent. Returns (progress, closed): closed is True when
    this clip filled the round, which is then "ready" for training and the next round starts at 0.
    floor is the caller's (round, collected) high-water mark, so a stale read can't move the bar back."""
    now = now or now_utc()
    ref = f"{device}/{clip_id}"
    size = round_size(cfg)
    with _record_lock:
        prog = store.get_json(PROGRESS) or new_progress(cfg)
        r = int(prog.get("round") or 1)
        if floor and floor[0] > r:
            r = floor[0]
        # already counted (a retried /done)? It will be in this round or the one before
        for n in (r, r - 1):
            if n >= 1 and ref in (store.get_json(ROUND.format(n), {}) or {}).get("clips", []):
                return _bump_progress(store, cfg, r, None, floor), False
        while True:
            closed = {}

            def add(rf, n=r):
                if rf.get("status", "collecting") != "collecting":
                    closed["moved"] = True  # closed under us: this clip goes in the next round
                    return rf
                rf.setdefault("round", n)
                rf.setdefault("opened_at", iso(now))
                rf.setdefault("clips", [])
                if ref not in rf["clips"]:
                    rf["clips"].append(ref)
                rf["goal"], rf["round_size"], rf["status"] = cfg.get("goal"), size, "collecting"
                if len(rf["clips"]) >= size:
                    rf["status"], rf["closed_at"] = "ready", iso(now)
                    closed["now"] = True
                return rf
            rf = store.update_json(ROUND.format(r), add, default={})
            if closed.get("moved"):
                r += 1
                continue
            done = closed.get("now", False)
            return _bump_progress(store, cfg, r, rf, floor, just_closed=done), done


def _bump_progress(store, cfg, r, rf, floor, just_closed=False):
    """Move the bar forward only: round never decreases, collected never drops within a round."""
    def fn(p):
        p = {**new_progress(cfg), **p}
        old = (int(p.get("round") or 1), int(p.get("collected") or 0))
        if floor and floor > old:
            old = floor
        if rf is None:
            want = old
        elif just_closed:
            want = (r + 1, 0)
        else:
            want = (r, len(rf.get("clips", [])))
        if want[0] == old[0]:
            want = (want[0], max(want[1], old[1]))
        new = max(want, old)
        p["round"], p["collected"] = new
        p["goal"], p["round_size"] = cfg.get("goal"), round_size(cfg)
        if just_closed:
            p["training"] = True  # the pipeline clears it when no round is waiting or training
        return p
    return store.update_json(PROGRESS, fn, default={})


def after_round(store, goal):
    """A "new" round trains a model from scratch; the rounds after it improve on the best model so far.
    Returns the new config when it switched, else None."""
    if goal != "new":
        return None

    def fn(cfg):
        cfg["goal"] = "improve"
        return cfg
    cfg = store.update_json(CONFIG, fn, default=DEFAULT_CONFIG)
    store.update_json(PROGRESS, lambda p: {**p, "goal": "improve", "round_size": round_size(cfg)}, default={})
    return cfg


# installs and rollback

def install_offer(store, device, current=None, inst=None, rollback=None):
    """What GET /status offers this camera: the current model, unless it has it, it failed on it,
    or a rollback is waiting to be applied."""
    current = current if current is not None else store.get_json(CURRENT)
    if not current or not current.get("version"):
        return None
    rollback = rollback if rollback is not None else store.get_json(ROLLBACK)
    if rollback and rollback.get("status") == "pending":
        return None
    inst = inst if inst is not None else (store.get_json(INSTALLS.format(device)) or {})
    v = current["version"]
    if v in inst.get("failed", []) or (inst.get("version") == v and inst.get("ok")):
        return None
    hub = current.get("hub") or {}
    if not (hub.get("url") and current.get("sha256") and current.get("size")):
        return None  # not on the Hub yet (or Hub was down): nothing the camera could check and download
    return {"version": v, "sha256": current.get("sha256"), "size": current.get("size"),
            "url": hub.get("url"), "token": None}


def next_install(inst, version, ok, error, now):
    """A camera's install record after it reports a flash."""
    error = (str(error)[:200] if error else None)
    failed = list(inst.get("failed", []))
    if not ok and version not in failed:
        failed = (failed + [version])[-20:]
    return {"version": version if ok else inst.get("version"), "ok": True if ok else inst.get("ok", False),
            "last": {"version": version, "ok": bool(ok), "error": error, "at": iso(now)}, "failed": failed}


def record_install(store, device, version, ok, error, now=None):
    now = now or now_utc()
    error = (str(error)[:200] if error else None)
    store.update_json(INSTALLS.format(device), lambda inst: next_install(inst, version, ok, error, now), default={})
    if ok:
        return
    current = store.get_json(CURRENT) or {}
    if current.get("version") == version:
        request_rollback(store, reason="device", from_version=version, device=device, error=error, now=now)


def request_rollback(store, reason, from_version, to_version=None, device=None, error=None, now=None):
    """Write the intent; the pipeline/hub code moves tag `current`, rewrites current_model.json,
    then sets status done or failed. to_version None = the previous better model."""
    intent = {"status": "pending", "reason": reason, "from_version": from_version, "to_version": to_version,
              "device": device, "error": error, "requested_at": iso(now or now_utc()),
              "applied_at": None, "result": None}
    store.put_json(ROLLBACK, intent)
    return intent
