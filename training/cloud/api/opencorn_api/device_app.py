"""The device API: what the camera calls, on https://<OPENCORN_HOSTNAME>/api/v1. Answers stay small
(the camera has about 50 KB of RAM), always carry Content-Length, and errors are {"error": "..."}."""
import base64
import collections
import concurrent.futures as cf
import contextlib
import queue
import datetime as dt
import json
import logging
import threading
import time
import urllib.request
from typing import Literal, Optional

from botocore.exceptions import BotoCoreError, ClientError
from fastapi import Body, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.exceptions import HTTPException

from . import clipbin, state
from .store import Store

log = logging.getLogger("opencorn.api")

UPLOAD_EXPIRES_S = 600
RATE_PER_MIN = 60
BAD_AUTH_PER_MIN = 20
SEEN_EVERY_S = 30   # /status comes every 10 s while training: write state/seen/<device>.json at most this often
MAX_BODY = 2048


class Err(HTTPException):
    pass


class ClipReq(BaseModel):
    model_config = ConfigDict(extra="ignore")
    trigger: Literal["motion", "model"] = "motion"
    frames: int = Field(default=0, ge=0, le=clipbin.MAX_FRAMES)
    size: Optional[int] = Field(default=None, ge=1, le=clipbin.MAX_CLIP_BYTES)  # optional, see README


class DoneReq(BaseModel):
    """Optional body of POST /clips/<id>/done. A camera that asked for its upload link before the throw (so the link
    is ready) only knows what started the clip afterwards, so it sends the trigger here."""
    model_config = ConfigDict(extra="ignore")
    trigger: Optional[Literal["motion", "model"]] = None


class InstalledReq(BaseModel):
    model_config = ConfigDict(extra="ignore")
    version: str = Field(max_length=40)
    ok: bool
    error: Optional[str] = Field(default=None, max_length=500)


class Cache:
    """A few seconds of caching for state files, so a camera polling every 10 s costs little.

    Hippius S3 takes about a second a read and the camera waits 5 s for an answer, so with `refresh` (an executor)
    a stale entry is still answered at once while a fresh copy loads in the background. Only a key never loaded
    (or dropped) is read while the camera waits."""

    def __init__(self, ttl, refresh=None):
        self.ttl, self.data, self.lock, self.refresh, self.loading = ttl, {}, threading.Lock(), refresh, set()

    def get(self, key, load, ttl=None):
        ttl = self.ttl if ttl is None else ttl
        with self.lock:
            hit = self.data.get(key)
            if hit and time.monotonic() - hit[0] < ttl:
                return hit[1]
            if hit and self.refresh is not None:
                if key not in self.loading:
                    self.loading.add(key)
                    self.refresh.submit(self._reload, key, load)
                return hit[1]
        value = load()
        self.set(key, value)
        return value

    def _reload(self, key, load):
        try:
            self.set(key, load())
        except Exception as e:  # noqa: BLE001  (keep the old copy; the next get tries again)
            log.warning("refresh %s: %s", key, e)
        finally:
            with self.lock:
                self.loading.discard(key)

    def set(self, key, value):
        with self.lock:
            self.data[key] = (time.monotonic(), value)

    def drop(self, key):
        with self.lock:
            self.data.pop(key, None)


class Jobs:
    """S3 writes the camera doesn't need to wait for, done in order on one thread, each tried 3 times.
    With background=False (tests) each runs at once, before the call answers."""

    def __init__(self, background):
        self.background = background
        if background:
            self.q = queue.Queue()
            threading.Thread(target=self._run, daemon=True, name="opencorn-jobs").start()

    def add(self, name, fn):
        if self.background:
            self.q.put((name, fn))
        else:
            fn()

    # waits between tries: Hippius S3 sometimes stalls for a minute or more, and a clip whose /done was already
    # answered must not be lost to that (about 6 minutes in all before giving up)
    BACKOFF_S = (2, 5, 10, 20, 40, 60, 90, 120)

    def _run(self):
        while True:
            name, fn = self.q.get()
            for attempt, wait in enumerate(self.BACKOFF_S + (None,)):
                try:
                    fn()
                    break
                except Exception as e:  # noqa: BLE001
                    log.warning("job %s, try %d: %s", name, attempt + 1, e)
                    if wait is None:
                        log.error("job %s gave up", name)
                    else:
                        time.sleep(wait)
            self.q.task_done()

    def wait(self):
        """Until every job so far is done (tests)."""
        if self.background:
            self.q.join()

    def size(self):
        return self.q.qsize() if self.background else 0


class Limiter:
    """Sliding one-minute window per name."""

    def __init__(self, per_min):
        self.per_min, self.hits, self.lock = per_min, collections.defaultdict(collections.deque), threading.Lock()

    def allow(self, name, now=None):
        now = time.monotonic() if now is None else now
        with self.lock:
            q = self.hits[name]
            while q and now - q[0] >= 60:
                q.popleft()
            if len(q) >= self.per_min:
                return False
            q.append(now)
            return True


class PullTokens:
    """Anonymous Hub pull tokens for the camera, from current_model.json's hub.token_url (set by the pipeline
    when the registry wants one). Reused until a minute before they run out. No credentials are sent."""

    def __init__(self, fetch=None):
        self.fetch = fetch or self._get
        self.cache, self.lock = {}, threading.Lock()

    @staticmethod
    def _get(url):
        req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "opencorn-api"})
        with urllib.request.urlopen(req, timeout=5) as r:  # noqa: S310 (https only, checked below)
            return json.loads(r.read(64 * 1024))

    def get(self, url, min_left=60):
        """A token with at least min_left seconds to run (fetched now if the one we have is too old)."""
        if not url or not str(url).startswith("https://"):
            return None
        now = time.time()
        with self.lock:
            hit = self.cache.get(url)
            if hit and hit[1] - min_left > now:
                return hit[0]
        try:
            answer = self.fetch(url)
            token = answer.get("token") or answer.get("access_token")
        except Exception as e:  # noqa: BLE001 (no token: the camera's download fails and it keeps its model)
            log.warning("pull token: %s", e)
            return None
        if not token:
            return None
        exp = _jwt_exp(token) or now + float(answer.get("expires_in") or 300)
        with self.lock:
            self.cache[url] = (token, exp)
        return token


def _jwt_exp(token):
    try:
        part = token.split(".")[1]
        return float(json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))["exp"])
    except Exception:  # noqa: BLE001
        return None


class BodyLimit:
    """Plain ASGI middleware: refuse big or chunked request bodies before anything reads them."""

    def __init__(self, app, limit=MAX_BODY):
        self.app, self.limit = app, limit

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["method"] in ("POST", "PUT", "PATCH"):
            headers = dict(scope["headers"])
            length = headers.get(b"content-length")
            if b"chunked" in headers.get(b"transfer-encoding", b""):
                return await _send_error(send, 411, "send Content-Length, not chunked")
            if length is not None and (not length.isdigit() or int(length) > self.limit):
                return await _send_error(send, 413, "body too big")
        await self.app(scope, receive, send)


async def _send_error(send, code, msg):
    body = ('{"error":"%s"}' % msg).encode()
    await send({"type": "http.response.start", "status": code,
                "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode()),
                            (b"connection", b"close")]})
    await send({"type": "http.response.body", "body": body})


def create_app(store=None, cache_ttl=5.0, clock=None, tokens=None, background=False):
    """clock() -> aware datetime, so tests can move time. tokens: a PullTokens (tests pass a fake fetch).
    background=True (the real server): slow S3 work after the answer, and cached state refreshed behind the scenes,
    so every call answers well inside the camera's 5 s. False (tests): everything happens before the answer."""
    @contextlib.asynccontextmanager
    async def lifespan(_app):
        if background:  # read the state the calls need before the first camera asks
            threading.Thread(target=warm, daemon=True, name="opencorn-warm").start()
            threading.Thread(target=keep_token, daemon=True, name="opencorn-token").start()
        yield

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.add_middleware(BodyLimit)
    s = {"store": store}
    clock = clock or state.now_utc
    cache = Cache(cache_ttl, refresh=cf.ThreadPoolExecutor(2) if background else None)
    jobs = Jobs(background)
    writers = cf.ThreadPoolExecutor(8)  # a clip's frames go to S3 side by side
    per_device = Limiter(RATE_PER_MIN)
    bad_auth = Limiter(BAD_AUTH_PER_MIN)
    pending = {}            # (device, clip_id) -> {trigger, frames, at}; lost on restart, see README
    last_clip = {}          # device -> last clip_id issued, so two in one millisecond can't clash
    hwm = {"v": (0, 0)}     # (round, collected) we've seen: the bar never goes back, even on a stale read
    tokens = tokens or PullTokens()
    lock = threading.Lock()
    seen_mem = {}           # device -> its state/seen file as last written, plus when (monotonic)
    offered = set()         # (device, version) installs already logged as offered, so the feed says it once
    shown = {"v": (0, 0)}   # (round, collected) as told to cameras: hwm, plus clips answered but still being saved
    accepted = set()        # (device, clip_id) answered by /done in this process (or saved by recover())
    answers = collections.OrderedDict()  # (device, clip_id) -> its /done answer: a retry gets the same one
    inflight = {}           # (device, clip_id) -> Event, while a /done for it is being worked out
    app.state.pending, app.state.cache, app.state.hwm = pending, cache, hwm

    def st():
        if s["store"] is None:
            s["store"] = Store()
        return s["store"]

    def note_progress(p):
        with lock:
            if p:
                v = (int(p.get("round") or 1), int(p.get("collected") or 0))
                if v > hwm["v"]:
                    hwm["v"] = v
            if hwm["v"] > shown["v"]:
                shown["v"] = hwm["v"]
            return hwm["v"]

    def bar(p, cfg):
        """collected for the round being collected now, never below what we've told a camera before."""
        note_progress(p)
        return shown["v"][1]

    def event(kind, **fields):
        at = clock()
        jobs.add(kind, lambda: state.event(st(), kind, at, **fields))

    def device_for(request: Request):
        ip = request.client.host if request.client else "?"
        auth = request.headers.get("authorization", "")
        key = auth[7:].strip().lower() if auth[:7].lower() == "bearer " else ""
        devices = cache.get("devices", lambda: st().get_json(state.DEVICES, {}), ttl=min(cache.ttl, 10))
        name = state.match_key(devices, key)
        if name is None:
            if not bad_auth.allow(ip):
                raise Err(429, "too many tries")
            raise Err(401, "bad device key")
        if not per_device.allow(name):
            raise Err(429, "rate limit: 60 a minute")
        return name

    def config():
        return cache.get("config", lambda: state.load_config(st()))

    def seen(device, call, **fields):
        """Note a camera's call for the portal: when, which call, and what it was told. Best effort."""
        try:
            with lock:
                d = seen_mem.get(device)
                if d is None:
                    d = {"calls": {}, "_at": 0.0}
                    seen_mem[device] = d
                at = state.iso(clock())
                d.update(device=device, last_seen=at, last_call=call, **fields)
                d.setdefault("calls", {})[call] = at
                if call == "status" and not fields.get("install") and time.monotonic() - d["_at"] < SEEN_EVERY_S:
                    return
                d["_at"] = time.monotonic()
                body = {k: v for k, v in d.items() if not k.startswith("_")}
            jobs.add("seen", lambda: st().put_json(state.SEEN.format(device), body))
        except Exception as e:  # noqa: BLE001
            log.warning("seen %s: %s", device, e)

    def seen_load(device):
        """The camera's seen file, read once per process (in the background on the real server)."""
        return st().get_json(state.SEEN.format(device)) or {}

    def progress():
        p = cache.get("progress", lambda: st().get_json(state.PROGRESS), ttl=min(cache.ttl, 2))
        return p or state.new_progress(config())

    @app.exception_handler(HTTPException)
    async def http_error(request, exc):
        return JSONResponse({"error": str(exc.detail)}, status_code=exc.status_code)

    @app.exception_handler(RequestValidationError)
    async def bad_request(request, exc):
        errs = exc.errors()
        where = ".".join(str(x) for x in errs[0].get("loc", [])[1:]) if errs else ""
        return JSONResponse({"error": f"bad request: {where}".rstrip(": ")[:120]}, status_code=400)

    @app.exception_handler(ClientError)
    @app.exception_handler(BotoCoreError)
    async def storage_error(request, exc):
        log.warning("storage error: %s", exc)
        return JSONResponse({"error": "storage unavailable"}, status_code=503)

    @app.exception_handler(Exception)
    async def server_error(request, exc):
        log.exception("unhandled")
        return JSONResponse({"error": "server error"}, status_code=500)

    @app.get("/api/v1/mode")
    def get_mode(request: Request):
        request.state.device = device_for(request)
        # Asked once when a camera starts, so it must never get a stale copy: one old "play" (training was just
        # turned on) would keep the camera playing all session. A fresh read costs ~1 s, well inside its 8 s.
        cache.drop("config")
        cfg = config()
        mode, left = state.effective_mode(cfg, clock())
        p = progress()
        out = {"mode": mode, "goal": cfg.get("goal"), "round_size": state.round_size(cfg),
               "collected": bar(p, cfg), "expires_in_s": left}
        device = request.state.device
        seen(device, "mode", mode=mode, booted_at=state.iso(clock()))
        event("camera_started", device=device, **out)
        return out

    @app.post("/api/v1/clips")
    def new_clip(request: Request, body: ClipReq):
        device = device_for(request)
        cache.drop("config")
        mode, _ = state.effective_mode(config(), clock())
        if mode != "train":
            seen(device, "clips", last_error="asked to upload with training off")
            raise Err(409, "training is off")
        now = clock()
        with lock:
            clip_id = now.strftime("%Y%m%d-%H%M%S-") + f"{now.microsecond // 1000:03d}"
            prev = last_clip.get(device)
            while prev and clip_id <= prev:  # same millisecond: step on by one
                now += dt.timedelta(milliseconds=1)
                clip_id = now.strftime("%Y%m%d-%H%M%S-") + f"{now.microsecond // 1000:03d}"
            last_clip[device] = clip_id
            for k in [k for k, v in pending.items() if time.monotonic() - v["at"] > 2 * UPLOAD_EXPIRES_S]:
                del pending[k]
            pending[(device, clip_id)] = {"trigger": body.trigger, "frames": body.frames, "at": time.monotonic()}
        key = state.clip_prefix(device, clip_id) + "clip.bin"
        url = st().presign_put(key, UPLOAD_EXPIRES_S, content_length=body.size)
        seen(device, "clips", uploading=clip_id)
        return {"clip_id": clip_id, "upload_url": url, "expires_in_s": UPLOAD_EXPIRES_S}

    @app.post("/api/v1/clips/{clip_id}/done")
    def clip_done(request: Request, clip_id: str, body: Optional[DoneReq] = Body(None)):
        """Checks clip.bin and answers with the bar at once; the frames are written to S3 and the clip counted
        right after, in order (about 10 s on Hippius). A clip that can't be read is refused here, so the bar the
        camera is shown only moves for clips that will count."""
        device = device_for(request)
        if not state.CLIP_RE.match(clip_id):
            raise Err(400, "bad clip_id")
        store = st()
        prefix = state.clip_prefix(device, clip_id)
        cfg = config()
        size = state.round_size(cfg)
        p = progress()
        key = (device, clip_id)
        with lock:
            ans, again, busy = answers.get(key), key in accepted, inflight.get(key)
            if not (ans or again or busy):
                inflight[key] = threading.Event()
        if busy:  # the camera gave up on the first /done and asked again while it's still running
            busy.wait(20)
            with lock:
                ans = answers.get(key)
        if ans:  # a retry: exactly the first answer (a full bar if that clip closed the round), no second count
            return ans
        if again or busy:  # counted already (recovered after a restart, or the first try failed): the bar as it is
            return {"collected": bar(p, cfg), "round_size": size, "training": bool(p.get("training"))}
        try:
            return first_done(device, clip_id, key, store, prefix, cfg, size, p, body.trigger if body else None)
        finally:
            with lock:
                inflight.pop(key).set()

    def first_done(device, clip_id, key, store, prefix, cfg, size, p, trigger=None):

        def reject(code, why):
            seen(device, "done", last_error=why)
            event("clip_rejected", device=device, clip_id=clip_id, error=why)
            raise Err(code, why)

        data = store.get(prefix + "clip.bin")
        if data is None:
            reject(404, "no upload for that clip")
        if len(data) > clipbin.MAX_CLIP_BYTES:
            jobs.add("delete", lambda: store.delete(prefix + "clip.bin"))
            reject(413, "clip over 512 KB, deleted")
        try:
            frames = clipbin.unpack(data)
        except clipbin.BadClip as e:
            jobs.add("delete", lambda: store.delete(prefix + "clip.bin"))
            reject(422, f"bad clip.bin: {e}"[:150])

        note_progress(p)
        with lock:
            accepted.add(key)
            r, c = shown["v"]
            c += 1
            closed = c >= size
            shown["v"] = (r + 1, 0) if closed else (r, c)
        info = pending.pop(key, {})
        trigger, at = trigger or info.get("trigger", "motion"), clock()
        jobs.add("clip", lambda: save_clip(device, clip_id, trigger, frames, at))
        seen(device, "done", last_clip=clip_id, last_error=None)
        # the clip that fills the round gets a full bar; the next answer starts the new round's bar at 0
        ans = {"collected": size if closed else c, "round_size": size, "training": closed or bool(p.get("training"))}
        with lock:
            answers[key] = ans
            while len(answers) > 2000:
                answers.popitem(last=False)
        return ans

    def save_clip(device, clip_id, trigger, frames, at):
        """After /done answered: write the frames and meta.json, count the clip, log it."""
        store = st()
        prefix = state.clip_prefix(device, clip_id)
        fresh = store.head(prefix + "meta.json") is None  # not after a restart and a retried /done
        if fresh:
            meta = state.unpack_clip(store, device, clip_id, trigger, frames, at, pool=writers)
        cfg = state.load_config(store)
        p, closed = state.record_clip(store, device, clip_id, cfg, at, floor=hwm["v"])
        cache.drop("progress")
        note_progress(p)
        if not fresh:
            return
        size = state.round_size(cfg)
        rnd = int(p.get("round") or 1) - (1 if closed else 0)
        state.event(store, "clip_uploaded", at, device=device, clip_id=clip_id, frames=len(meta["frames"]),
                    trigger=trigger, round=rnd, collected=size if closed else int(p.get("collected") or 0),
                    round_size=size)
        if closed:
            state.event(store, "round_full", at, round=rnd, goal=cfg.get("goal"), clips=size)
            if state.after_round(store, cfg.get("goal")):
                cache.drop("config")
                cache.drop("progress")
                state.event(store, "goal_switched", at, round=rnd + 1, goal="improve",
                            why="the first round trains a new model; later rounds improve the best one")

    @app.get("/api/v1/status")
    def get_status(request: Request):
        device = device_for(request)
        store = st()
        cfg = config()
        p = progress()
        last = p.get("last_result")
        result = {"round": last.get("round"), "better": bool(last.get("better")), "version": last.get("version")} \
            if last else None
        current = cache.get("current", lambda: store.get_json(state.CURRENT) or {})
        rollback = cache.get("rollback", lambda: store.get_json(state.ROLLBACK) or {})
        inst = cache.get("inst:" + device, lambda: store.get_json(state.INSTALLS.format(device)) or {})
        install = state.install_offer(store, device, current, inst, rollback)
        if install and (current.get("hub") or {}).get("token_url"):
            install["token"] = tokens.get(current["hub"]["token_url"])
            if not install["token"]:
                install = None  # the registry would refuse the download: offer it again once there's a token
        if install:
            if (device, install["version"]) not in offered:
                offered.add((device, install["version"]))
                event("install_offered", device=device, version=install["version"], size=install.get("size"),
                      has_token=bool(install["token"]))
        seen(device, "status", training=bool(p.get("training")), install=install and install["version"])
        return {"collected": bar(p, cfg), "round_size": state.round_size(cfg), "training": bool(p.get("training")),
                "result": result, "install": install}

    @app.post("/api/v1/installed")
    def installed(request: Request, body: InstalledReq):
        device = device_for(request)
        if not state.VERSION_RE.match(body.version):
            raise Err(400, "bad version")
        at = clock()
        inst = cache.get("inst:" + device, lambda: st().get_json(state.INSTALLS.format(device)) or {})
        cache.set("inst:" + device, state.next_install(inst, body.version, body.ok, body.error, at))  # not offered again

        def save():
            state.record_install(st(), device, body.version, body.ok, body.error, at)
            for k in ("rollback", "current"):
                cache.drop(k)
        jobs.add("installed", save)
        seen(device, "installed", **({"model": body.version, "last_error": None} if body.ok else {"last_error": f"install {body.version}: {body.error}"}))
        event("installed", device=device, version=body.version, ok=body.ok,
              error=(str(body.error)[:200] if body.error else None))
        return {}

    def keep_token():
        """Keep a pull token for the current model ready, so /status never waits on the registry for one."""
        while True:
            try:
                cur = cache.get("current", lambda: st().get_json(state.CURRENT) or {})
                tokens.get((cur.get("hub") or {}).get("token_url"), min_left=600)
            except Exception as e:  # noqa: BLE001
                log.warning("token: %s", e)
            time.sleep(60)

    def recover(hours=24, newer_than_s=120):
        """A clip.bin from the last day with no meta.json: its /done was answered but a restart cut the saving
        short (or the camera's /done never arrived; its frames are just as good). Save and count it now. One from
        the last 2 minutes is left to its own /done, which may still be on the way."""
        store = st()
        names = {}
        for k in store.list_keys("clips/"):
            p, n = k.rsplit("/", 1)
            names.setdefault(p, set()).add(n)
        since = (clock() - dt.timedelta(hours=hours)).strftime("%Y%m%d-%H%M%S-000")
        until = (clock() - dt.timedelta(seconds=newer_than_s)).strftime("%Y%m%d-%H%M%S-999")
        found = 0
        for p, ns in sorted(names.items()):
            parts = p.split("/")
            if "clip.bin" not in ns or "meta.json" in ns or len(parts) != 3:
                continue
            _, device, clip_id = parts
            if not (state.DEVICE_RE.match(device) and state.CLIP_RE.match(clip_id)) or not since <= clip_id <= until:
                continue
            with lock:
                if (device, clip_id) in accepted or (device, clip_id) in inflight:
                    continue
                accepted.add((device, clip_id))
            try:
                frames = clipbin.unpack(store.get(p + "/clip.bin") or b"")
            except clipbin.BadClip as e:
                log.warning("recover %s: bad clip.bin (%s), deleted", p, e)
                store.delete(p + "/clip.bin")
                continue
            log.info("recover %s: saving a clip a restart cut short", p)
            jobs.add("recover", lambda d=device, c=clip_id, f=frames: save_clip(d, c, "motion", f, clock()))
            found += 1
        return found

    def warm():
        """Read the state the calls need before the first camera asks, so even the first answer is quick."""
        loads = (("devices", lambda: st().get_json(state.DEVICES, {})), ("config", lambda: state.load_config(st())),
                 ("progress", lambda: st().get_json(state.PROGRESS)), ("current", lambda: st().get_json(state.CURRENT) or {}),
                 ("rollback", lambda: st().get_json(state.ROLLBACK) or {}))
        got = {}
        for k, fn in loads:
            try:
                got[k] = fn()
                cache.set(k, got[k])
            except Exception as e:  # noqa: BLE001
                log.warning("warm %s: %s", k, e)
        for name in (got.get("devices") or {}):
            try:
                old = seen_load(name)  # so the first new note keeps what the file already says
                with lock:
                    d = seen_mem.setdefault(name, {"calls": {}, "_at": 0.0})
                    for k, v in old.items():
                        d.setdefault(k, v)
            except Exception as e:  # noqa: BLE001
                log.warning("warm seen %s: %s", name, e)
        try:
            recover()
        except Exception as e:  # noqa: BLE001
            log.warning("recover: %s", e)

    app.state.jobs, app.state.recover = jobs, recover
    return app


app = create_app(background=True)
