"""Run everything on the Mac against a fake S3 (moto), no Hippius, no network.

  .venv/bin/python dev_local.py            fake S3 on 127.0.0.1:5005, seeded with a few real clips from
                                           training/dataset; device API on https://127.0.0.1:8443 (a throwaway
                                           CA in a temp folder); portal on http://localhost:8080. Ctrl+C stops.
  .venv/bin/python dev_local.py --smoke    the same, then plays one camera round trip over real HTTPS and exits

Needs `pip install "moto[server]"` on top of requirements-dev.txt.
"""
import datetime as dt
import hashlib
import json
import os
import ssl
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
TRAINING = HERE.parents[1]
S3_PORT, API_PORT, PORTAL_PORT = 5005, 8443, 8080
os.environ.update({"S3_ENDPOINT": f"http://127.0.0.1:{S3_PORT}", "S3_REGION": "us-east-1", "S3_BUCKET": "opencorn",
                   "S3_ACCESS_KEY": "dev", "S3_SECRET_KEY": "dev"})
sys.path.insert(0, str(HERE))

import uvicorn  # noqa: E402
from moto.server import ThreadedMotoServer  # noqa: E402

from opencorn_api import clipbin, state  # noqa: E402
from opencorn_api.store import Store  # noqa: E402

DEV_KEY = "0123456789abcdef" * 4  # dev only


def seed(store):
    store.s3.create_bucket(Bucket="opencorn")
    state.add_device(store, "boardcam", state.key_sha256(DEV_KEY))
    state.add_device(store, "oldcam", "0" * 64)
    state.revoke_device(store, "oldcam")
    clips = sorted(TRAINING.glob("dataset/opencorn-*-cycle-*/*/boxes.json"))[:6]
    refs = []
    for i, bj in enumerate(clips):
        d = bj.parent
        clip_id = f"20261129-0{i}1500-000"
        p = state.clip_prefix("boardcam", clip_id)
        boxes = json.loads(bj.read_text())
        frames = []
        for f in boxes["frames"]:
            store.put(p + f["file"], (d / f["file"]).read_bytes(), "image/jpeg")
            frames.append({"file": f["file"], "t_ms": 43 * len(frames), "score": 80 if f.get("boxes") else 5})
        store.put_json(p + "meta.json", {"device": "boardcam", "clip_id": clip_id, "uploaded_at": "2026-11-29T00:15:00Z",
                                         "trigger": "motion", "frames": frames})
        if i % 3:
            store.put_json(p + "boxes.json", boxes)  # some labelled, some not yet
        refs.append(f"boardcam/{clip_id}")
    store.put_json(state.ROUND.format(1), {"round": 1, "goal": "new", "round_size": 3, "status": "done", "clips": refs[:3],
                                           "opened_at": "2026-11-28T20:00:00Z", "closed_at": "2026-11-28T21:00:00Z"})
    store.put_json(state.ROUND.format(2), {"round": 2, "goal": "improve", "round_size": 25, "status": "collecting",
                                           "clips": refs[3:], "opened_at": "2026-11-28T21:00:00Z"})
    store.put_json(state.PROGRESS, {"round": 2, "goal": "improve", "round_size": 25, "collected": len(refs[3:]),
                                    "training": False, "training_started_at": None,
                                    "last_result": {"round": 1, "version": "v2", "better": True, "at": "2026-11-28T22:10:00Z"}})
    for v, better, found, fa in (("v1", True, 14, 3), ("v2", True, 17, 2), ("v3", False, 16, 6)):
        hub = {"repo": "opencorn/cornhole-bag-point-detector", "tag": v, "digest": "sha256:" + "ab" * 32,
               "url": f"https://hub.example/opencorn/cornhole-bag-point-detector/{v}"}
        store.put_json(f"models/{v}/report.json", {"version": v, "parent": None, "created_at": "2026-11-28T22:00:00Z",
                                                   "round": 1, "better": better, "sha256": hashlib.sha256(v.encode()).hexdigest(),
                                                   "size": 300000, "hub": hub,
                                                   "test": {"bags_found": found, "bags_total": 20, "false_alarms": fa,
                                                            "frames_total": 400}})
    store.put_json(state.CURRENT, {"version": "v2", "sha256": hashlib.sha256(b"v2").hexdigest(), "size": 300000,
                                   "hub": {"repo": "opencorn/cornhole-bag-point-detector", "tag": "current", "digest": "sha256:" + "ab" * 32,
                                           "url": "https://hub.example/opencorn/cornhole-bag-point-detector/v2"}})


def seed_live(store):
    """What the labeller, the trainer and the API write while a round runs, so the Live tab has something to show."""
    now = state.now_utc()
    t = lambda **kw: state.iso(now - dt.timedelta(**kw))  # noqa: E731
    store.put_json(state.SEEN.format("boardcam"), {"device": "boardcam", "last_seen": t(seconds=8), "last_call": "done",
                                                   "mode": "train", "calls": {"mode": t(minutes=40), "done": t(seconds=8)},
                                                   "last_clip": "20261129-051500-000"})
    store.put_json(state.ACTIVITY.format("labeller"), {
        "part": "labeller", "state": "labelling", "since": t(seconds=20), "updated_at": t(seconds=2),
        "clip": "boardcam/20261129-041500-000", "frames_total": 22, "frames_done": 13, "decided": 2,
        "queue": ["boardcam/20261129-041500-000", "boardcam/20261129-051500-000"], "queue_size": 2,
        "today": {"day": now.strftime("%Y-%m-%d"), "clips": 3, "frames": 66, "decided": 9, "errors": 0}})
    hist = [[n, round(0.9 * 0.97 ** n, 3), round(0.8 * 0.975 ** n + 0.02, 3)] for n in range(1, 47, 5)]
    store.put_json(state.ACTIVITY.format("trainer"), {
        "part": "trainer", "state": "training", "since": t(minutes=12), "updated_at": t(seconds=5), "round": 1,
        "version": "v4", "goal": "new", "started_at": t(minutes=12), "current": "v2", "stage": "training",
        "stage_started_at": t(minutes=11), "passes": 80, "passes_done": 46, "train_loss": hist[-1][1],
        "test_loss": hist[-1][2], "recordings": 131, "started_from": "ImageNet", "history": hist,
        "log_tail": [f"pass {n}: train loss {a:.3f}, test loss {b:.3f}" for n, a, b in hist[-6:]]})
    feed = [("camera_started", 40, {"device": "boardcam", "mode": "train"}),
            ("clip_uploaded", 30, {"device": "boardcam", "clip_id": "20261129-001500-000", "frames": 22, "trigger": "motion",
                                   "round": 1, "collected": 3, "round_size": 3}),
            ("round_full", 30, {"round": 1, "goal": "new", "clips": 3}),
            ("goal_switched", 30, {"round": 2, "goal": "improve"}),
            ("clip_labelled", 14, {"device": "boardcam", "clip_id": "20261129-001500-000", "frames": 22,
                                   "frames_with_bags": 6, "decided": 3, "errors": 0, "secs": 41.2}),
            ("training_started", 12, {"round": 1, "version": "v4", "goal": "new", "started_from": "ImageNet",
                                      "recordings": 131, "passes": 80}),
            ("clip_uploaded", 0.2, {"device": "boardcam", "clip_id": "20261129-051500-000", "frames": 21,
                                    "trigger": "model", "round": 2, "collected": 3, "round_size": 25})]
    for kind, mins, fields in feed:
        at = now - dt.timedelta(minutes=mins)
        store.put_json(state.event_key(kind, at), {"at": state.iso(at), "kind": kind, **fields})


def tls_files(tmp):
    sys.path.insert(0, str(HERE.parent / "setup"))
    import certs
    ca_key = certs.new_key()
    ca = certs.ca_cert(ca_key)
    key, cert = certs.server_cert(ca_key, ca, "localhost", ["127.0.0.1"])
    paths = [Path(tmp) / n for n in ("ca.pem", "server.crt", "server.key")]
    paths[0].write_bytes(certs.cert_pem(ca))
    paths[1].write_bytes(certs.cert_pem(cert))
    certs.write_private(paths[2], certs.key_pem(key))
    return paths


def serve(app, port, **kw):
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning",
                                           server_header=False, date_header=False, **kw))
    threading.Thread(target=server.run, daemon=True).start()
    while not server.started:
        time.sleep(0.05)
    return server


def smoke(ca_pem):
    ctx = ssl.create_default_context(cafile=str(ca_pem))

    def call(method, path, body=None):
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(f"https://127.0.0.1:{API_PORT}/api/v1{path}", data=data, method=method,
                                     headers={"Authorization": f"Bearer {DEV_KEY}", "Content-Type": "application/json"})
        with urllib.request.urlopen(req, context=ctx, timeout=5) as r:
            raw = r.read()
            assert r.headers["Content-Length"] == str(len(raw)) and "chunked" not in str(r.headers.get("Transfer-Encoding"))
            print(f"{method} {path} -> {r.status} {len(raw)} bytes {raw.decode()[:160]}")
            return json.loads(raw)

    state.set_training(Store(), True)
    call("GET", "/mode")
    jpg = sorted(TRAINING.glob("dataset/opencorn-*-cycle-*/*/000.jpg"))[0].read_bytes()
    clip = clipbin.pack([(0, 10, jpg), (43, 90, jpg)])
    j = call("POST", "/clips", {"trigger": "model", "frames": 2, "size": len(clip)})
    put = urllib.request.Request(j["upload_url"], data=clip, method="PUT", headers={"Content-Length": str(len(clip)), "Content-Type": "application/octet-stream"})
    with urllib.request.urlopen(put, timeout=5) as r:
        print(f"PUT clip.bin -> {r.status}")
    call("POST", f"/clips/{j['clip_id']}/done")
    call("GET", "/status")
    call("POST", "/installed", {"version": "v2", "ok": True, "error": None})
    call("GET", "/status")
    print("smoke test ok")


def main():
    s3 = ThreadedMotoServer(ip_address="127.0.0.1", port=S3_PORT, verbose=False)
    s3.start()
    seed(Store())
    if "--smoke" not in sys.argv:
        seed_live(Store())
    from opencorn_api import device_app, portal_app
    tmp = tempfile.mkdtemp()
    ca_pem, crt, key = tls_files(tmp)
    serve(device_app.create_app(), API_PORT, ssl_certfile=str(crt), ssl_keyfile=str(key))
    serve(portal_app.create_app(), PORTAL_PORT)
    print(f"fake S3 http://127.0.0.1:{S3_PORT}  API https://127.0.0.1:{API_PORT} (CA {ca_pem})  "
          f"portal http://localhost:{PORTAL_PORT}")
    if "--smoke" in sys.argv:
        smoke(ca_pem)
        return
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        s3.stop()


if __name__ == "__main__":
    main()
