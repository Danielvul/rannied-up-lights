"""The portal: training on/off and settings, progress, clips and labels, models and rollback, devices.
Listens on 127.0.0.1:8080 only; you reach it with `ssh -L 8080:localhost:8080` (cloud/setup/portal.sh).
Images come from S3 through here, never through public links."""
import concurrent.futures as cf
import re
import secrets
import threading
import time
from pathlib import Path
from typing import List, Literal, Optional

from botocore.exceptions import BotoCoreError, ClientError
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field
from starlette.exceptions import HTTPException

from . import state
from .store import Store

HERE = Path(__file__).parent / "portal"
LOCAL_HOSTS = {"localhost", "127.0.0.1", "[::1]"}
FILE_RE = re.compile(r"^\d{3}\.jpg$")


class Err(HTTPException):
    pass


class TrainingReq(BaseModel):
    on: bool


class BetterRule(BaseModel):
    model_config = ConfigDict(extra="forbid")
    min_bags_found_delta: int = Field(ge=-100, le=100)
    max_false_alarm_increase: int = Field(ge=0, le=1000)
    score_threshold: int = Field(ge=1, le=100)


class ConfigReq(BaseModel):
    model_config = ConfigDict(extra="forbid")
    goal: Literal["new", "improve"]
    round_new: int = Field(ge=1, le=10000)
    round_improve: int = Field(ge=1, le=10000)
    labellers: List[str] = Field(min_length=2, max_length=2)
    decider: str
    better_rule: BetterRule


class RollbackReq(BaseModel):
    to_version: Optional[str] = None


class DeviceReq(BaseModel):
    name: str
    sha256: Optional[str] = None  # from cloud/setup/new_device_key.sh; leave out to make a key here


class Guard:
    """Refuse other Host names (DNS rebinding) and any change without our header (cross-site forms)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            h = dict(scope["headers"])
            host = h.get(b"host", b"").decode("latin-1").lower()
            name = host.rsplit(":", 1)[0] if not host.endswith("]") else host
            if name not in LOCAL_HOSTS:
                return await _plain(send, 403, b"use http://localhost:8080 through the SSH tunnel")
            if scope["method"] not in ("GET", "HEAD") and h.get(b"x-opencorn") != b"1":
                return await _plain(send, 403, b"missing X-OpenCorn header")
            origin = h.get(b"origin")
            if origin and origin.decode("latin-1").lower().split("//", 1)[-1] != host:
                return await _plain(send, 403, b"cross-site request")
        await self.app(scope, receive, send)


async def _plain(send, code, body):
    await send({"type": "http.response.start", "status": code,
                "headers": [(b"content-type", b"text/plain"), (b"content-length", str(len(body)).encode())]})
    await send({"type": "http.response.body", "body": body})


def _natural(v):
    return [int(x) if x.isdigit() else x for x in re.split(r"(\d+)", v)]


def create_app(store=None):
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(Guard)
    s = {"store": store}
    pool = cf.ThreadPoolExecutor(16)
    reads = cf.ThreadPoolExecutor(8)  # inner reads (new events), so they never wait behind the reads that wait on them
    cache, lock = {}, threading.Lock()

    def st():
        if s["store"] is None:
            s["store"] = Store()
        return s["store"]

    def cached(key, ttl, load):
        with lock:
            hit = cache.get(key)
            if hit and time.monotonic() - hit[0] < ttl:
                return hit[1]
        v = load()
        with lock:
            cache[key] = (time.monotonic(), v)
        return v

    @app.exception_handler(HTTPException)
    async def http_error(request, exc):
        return JSONResponse({"error": str(exc.detail)}, status_code=exc.status_code)

    @app.exception_handler(RequestValidationError)
    async def bad_request(request, exc):
        e = exc.errors()[0] if exc.errors() else {}
        where = ".".join(str(x) for x in e.get("loc", [])[1:])
        return JSONResponse({"error": f"{where}: {e.get('msg', 'bad request')}"}, status_code=400)

    @app.exception_handler(ClientError)
    @app.exception_handler(BotoCoreError)
    async def storage_error(request, exc):
        return JSONResponse({"error": f"storage: {exc}"[:300]}, status_code=503)

    # pages

    @app.get("/")
    def index():
        return FileResponse(HERE / "index.html", headers={"Cache-Control": "no-store"})

    @app.get("/static/{name}")
    def static(name: str):
        if name not in ("app.js", "style.css"):
            raise Err(404, "not found")
        return FileResponse(HERE / name, headers={"Cache-Control": "no-store"})

    # training and settings

    @app.get("/api/overview")
    def overview():
        store = st()
        cfg = state.load_config(store)
        mode, left = state.effective_mode(cfg)
        prog = store.get_json(state.PROGRESS) or state.new_progress(cfg)
        rounds = []
        for key in sorted(store.list_keys("state/rounds/"))[-6:][::-1]:
            r = store.get_json(key) or {}
            rounds.append({k: r.get(k) for k in ("round", "goal", "round_size", "status", "opened_at", "closed_at")}
                          | {"clips": len(r.get("clips", []))})
        return {"config": cfg, "mode": mode, "expires_in_s": left, "round_size": state.round_size(cfg),
                "progress": prog, "rounds": rounds, "current": store.get_json(state.CURRENT),
                "rollback": store.get_json(state.ROLLBACK)}

    @app.post("/api/training")
    def training(body: TrainingReq):
        cfg = state.set_training(st(), body.on)
        state.event(st(), "training_on" if body.on else "training_off", until=cfg.get("train_until"))
        return {"config": cfg}

    # the Live tab: one call with everything it shows, polled every few seconds

    def report(version):
        return cached("report:" + version, 30, lambda: st().get_json(f"models/{version}/report.json"))

    @app.get("/api/live")
    def live():
        return cached("live", 2, live_now)

    events_seen = {}  # event key -> event: they never change, so each is read once

    def live_now():
        """Everything on the Live tab. Hippius takes about a second a read, so reads go side by side."""
        store = st()
        get = lambda k, d=None: pool.submit(store.get_json, k, d)  # noqa: E731
        f = {"config": pool.submit(state.load_config, store), "progress": get(state.PROGRESS),
             "labeller": get(state.ACTIVITY.format("labeller")), "trainer": get(state.ACTIVITY.format("trainer")),
             "devices": get(state.DEVICES, {}), "current": get(state.CURRENT, {}), "rollback": get(state.ROLLBACK),
             "rounds": pool.submit(lambda: sorted(store.list_keys("state/rounds/"))[-4:][::-1]),
             "versions": pool.submit(lambda: cached("versions", 15, lambda: store.list_prefixes("models/"))),
             "events": pool.submit(lambda: state.recent_events(store, 50, known=events_seen, pool=reads))}
        r = {k: v.result() for k, v in f.items()}
        cfg = r["config"]
        mode, left = state.effective_mode(cfg)
        prog = r["progress"] or state.new_progress(cfg)
        act = {"labeller": r["labeller"], "trainer": r["trainer"]}
        queue = set((act["labeller"] or {}).get("queue", []))
        names = [n for n, d in sorted((r["devices"] or {}).items()) if not d.get("revoked")]
        cur = r["current"] or {}
        versions = sorted(r["versions"], key=_natural)
        g = {"rounds": [get(k, {}) for k in r["rounds"]],
             "seen": [get(state.SEEN.format(n)) for n in names], "inst": [get(state.INSTALLS.format(n), {}) for n in names],
             "cur_report": pool.submit(report, cur["version"]) if cur.get("version") else None,
             "latest": pool.submit(report, versions[-1]) if versions else None}
        rounds = []
        for fut in g["rounds"]:
            rf = fut.result() or {}
            clips = rf.get("clips", [])
            rounds.append({k: rf.get(k) for k in ("round", "goal", "round_size", "status", "opened_at", "closed_at",
                                                  "training_started_at", "finished_at", "result", "error")}
                          | {"clips": len(clips),
                             # unknown until the labeller has reported its queue
                             "labelled": sum(1 for c in clips if c not in queue) if act["labeller"] else None})
        cameras = []
        for n, fs, fi in zip(names, g["seen"], g["inst"]):
            inst = fi.result() or {}
            cameras.append({"name": n, "seen": fs.result(), "model": inst.get("version"), "last_install": inst.get("last")})
        return {"mode": mode, "expires_in_s": left, "config": cfg, "round_size": state.round_size(cfg),
                "progress": prog, "rounds": rounds, "activity": act, "cameras": cameras, "current": cur,
                "current_report": g["cur_report"].result() if g["cur_report"] else None,
                "latest_report": g["latest"].result() if g["latest"] else None, "rollback": r["rollback"],
                "events": r["events"], "now": state.iso(state.now_utc())}

    @app.post("/api/config")
    def set_config(body: ConfigReq):
        for m in body.labellers + [body.decider]:
            if not state.MODEL_RE.match(m):
                raise Err(400, f"bad model name: {m[:40]}")
        new = body.model_dump()

        def fn(cfg):
            cfg.update(new)  # mode and train_until stay as they are
            return cfg
        cfg = st().update_json(state.CONFIG, fn, default=state.DEFAULT_CONFIG)
        state.event(st(), "settings_saved", goal=cfg.get("goal"), round_new=cfg.get("round_new"),
                    round_improve=cfg.get("round_improve"), labellers=cfg.get("labellers"), decider=cfg.get("decider"))
        return {"config": cfg}

    # clips

    def all_clips():
        def load():
            store, out = st(), []
            for d in store.list_prefixes("clips/"):
                if state.DEVICE_RE.match(d):
                    out += [(d, c) for c in store.list_prefixes(f"clips/{d}/") if state.CLIP_RE.match(c)]
            out.sort(key=lambda x: x[1], reverse=True)
            return out
        return cached("clips", 10, load)

    def clip_info(device, clip_id):
        p = state.clip_prefix(device, clip_id)
        meta = cached("meta:" + p, 3600, lambda: st().get_json(p + "meta.json"))
        if meta is None:
            with lock:
                cache.pop("meta:" + p, None)  # not unpacked yet: look again next time
        boxes = cached("boxes:" + p, 30, lambda: st().get_json(p + "boxes.json"))
        return meta, boxes

    def summary(device, clip_id):
        meta, boxes = clip_info(device, clip_id)
        frames = (meta or {}).get("frames", [])
        lab = {f.get("file"): f for f in (boxes or {}).get("frames", [])}
        bags = sum(1 for f in lab.values() if f.get("boxes"))
        unsure = sum(1 for f in lab.values() if f.get("boxes") is None)
        thumb = None
        if frames:
            withbox = [f["file"] for f in frames if (lab.get(f["file"]) or {}).get("boxes")]
            thumb = withbox[0] if withbox else max(frames, key=lambda f: f.get("score", 0))["file"]
        return {"device": device, "clip_id": clip_id, "frames": len(frames), "unpacked": meta is not None,
                "trigger": (meta or {}).get("trigger"), "uploaded_at": (meta or {}).get("uploaded_at"),
                "labelled": boxes is not None, "frames_with_bags": bags, "unsure": unsure, "thumb": thumb,
                "max_score": max((f.get("score", 0) for f in frames), default=0)}

    @app.get("/api/clips")
    def clips(offset: int = 0, limit: int = 40, device: Optional[str] = None):
        limit = max(1, min(limit, 100))
        rows = [c for c in all_clips() if device in (None, "", c[0])]
        page = rows[offset:offset + limit]
        return {"total": len(rows), "offset": offset, "clips": list(pool.map(lambda c: summary(*c), page))}

    @app.get("/api/clip/{device}/{clip_id}")
    def clip(device: str, clip_id: str):
        if not state.DEVICE_RE.match(device) or not state.CLIP_RE.match(clip_id):
            raise Err(400, "bad clip")
        meta, boxes = clip_info(device, clip_id)
        if meta is None:
            raise Err(404, "not unpacked yet")
        lab = {f.get("file"): f for f in (boxes or {}).get("frames", [])}
        frames = []
        for f in meta.get("frames", []):
            b = lab.get(f["file"], {})
            frames.append({**f, "boxes": b.get("boxes"), "source": b.get("source"), "votes": b.get("votes")})
        return {"device": device, "clip_id": clip_id, "meta": {k: v for k, v in meta.items() if k != "frames"},
                "labelled": boxes is not None, "label_model": (boxes or {}).get("model"), "frames": frames}

    @app.get("/img/{device}/{clip_id}/{name}")
    def img(device: str, clip_id: str, name: str):
        if not state.DEVICE_RE.match(device) or not state.CLIP_RE.match(clip_id) or not FILE_RE.match(name):
            raise Err(400, "bad image")
        data = st().get(state.clip_prefix(device, clip_id) + name)
        if data is None:
            raise Err(404, "no such image")
        return Response(data, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})

    # models

    @app.get("/api/models")
    def models():
        store = st()

        def load():
            out = []
            for v in store.list_prefixes("models/"):
                r = store.get_json(f"models/{v}/report.json")
                out.append(r or {"version": v, "missing_report": True})
            return out
        rows = sorted(cached("models", 15, load), key=lambda r: _natural(str(r.get("version", ""))), reverse=True)
        cur = store.get_json(state.CURRENT) or {}
        return {"models": rows, "current": cur.get("version"), "rollback": store.get_json(state.ROLLBACK)}

    @app.post("/api/rollback")
    def rollback(body: RollbackReq):
        store = st()
        cur = store.get_json(state.CURRENT) or {}
        if not cur.get("version"):
            raise Err(409, "no current model to roll back from")
        if body.to_version is not None:
            if not state.VERSION_RE.match(body.to_version):
                raise Err(400, "bad version")
            if body.to_version == cur["version"]:
                raise Err(409, "that one is already current")
            rep = store.get_json(f"models/{body.to_version}/report.json")
            if not rep:
                raise Err(404, "no report.json for that version")
        with lock:
            cache.pop("models", None)
        intent = state.request_rollback(store, "portal", cur["version"], body.to_version)
        state.event(store, "rollback_requested", from_version=cur["version"], to_version=body.to_version)
        return {"rollback": intent}

    # devices

    @app.get("/api/devices")
    def devices():
        store = st()
        devs = store.get_json(state.DEVICES, {}) or {}
        out = []
        for name, d in sorted(devs.items()):
            inst = store.get_json(state.INSTALLS.format(name)) or {}
            out.append({"name": name, "added_at": d.get("added_at"), "revoked": bool(d.get("revoked")),
                        "revoked_at": d.get("revoked_at"), "key_sha256_start": str(d.get("key_sha256", ""))[:12],
                        "model": inst.get("version"), "last_install": inst.get("last"),
                        "seen": store.get_json(state.SEEN.format(name))})
        return {"devices": out}

    @app.post("/api/devices")
    def add_device(body: DeviceReq):
        key = None
        sha = (body.sha256 or "").strip().lower()
        if not sha:
            key = secrets.token_hex(32)
            sha = state.key_sha256(key)
        try:
            state.add_device(st(), body.name, sha)
        except ValueError as e:
            raise Err(400, str(e))
        state.event(st(), "camera_added", device=body.name)
        # the key is shown this once and never stored
        return JSONResponse({"name": body.name, "key": key}, headers={"Cache-Control": "no-store"})

    @app.post("/api/devices/{name}/revoke")
    def revoke(name: str):
        try:
            state.revoke_device(st(), name)
        except KeyError:
            raise Err(404, "no such device")
        state.event(st(), "camera_revoked", device=name)
        return {"ok": True}

    return app


app = create_app()
