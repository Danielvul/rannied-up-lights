"""Fake S3 (moto), fake labellers, fake Hub and fake training: no network, no money."""

import json
import os
import sys
from pathlib import Path

import boto3
import cv2
import numpy as np
import pytest
from moto import mock_aws

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# never let a test reach a real service
for k in ("SAYGM_API_KEY", "HUB_TOKEN", "S3_ACCESS_KEY", "S3_SECRET_KEY"):
    os.environ.pop(k, None)
os.environ.update(AWS_ACCESS_KEY_ID="testing", AWS_SECRET_ACCESS_KEY="testing", AWS_DEFAULT_REGION="us-east-1")

from opencorn_pipeline import settings, trainer  # noqa: E402
from opencorn_pipeline.store import Store  # noqa: E402


@pytest.fixture
def store():
    with mock_aws():
        client = boto3.client("s3", region_name="us-east-1")
        client.create_bucket(Bucket="opencorn")
        yield Store(client, "opencorn")


def frame(i):
    """A tiny JPEG whose pixels carry its frame number, so fake labellers know which frame they got."""
    img = np.full((24, 24, 3), i * 10, np.uint8)
    return cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 100])[1].tobytes()


def frame_no(img):
    return int(round(float(img.mean()) / 10))


def put_clip(store, device="boardcam", clip_id="20261129-010203-004", n=3, boxes=None):
    prefix = f"clips/{device}/{clip_id}/"
    for i in range(n):
        store.put_bytes(f"{prefix}{i:03d}.jpg", frame(i), "image/jpeg")
    store.put_json(prefix + "meta.json", {"device": device, "clip_id": clip_id, "trigger": "motion",
                                          "frames": [{"file": f"{i:03d}.jpg", "t_ms": i * 50, "score": 0}
                                                     for i in range(n)]})
    if boxes is not None:
        store.put_json(prefix + "boxes.json", boxes)
    return prefix


def put_session(store, root, group, clip, n=2, reviewed=True):
    """A local-format recording under root/ (test/ or sessions/)."""
    base = f"{root}{group}/{clip}/"
    for i in range(n):
        store.put_bytes(f"{base}{i:03d}.jpg", frame(i), "image/jpeg")
    store.put_json(base + "meta.json", {"model_name": group.rsplit("-cycle-", 1)[0], "target": "cornhole bean bag"})
    store.put_json(base + "boxes.json", {"model": "x", "target": "cornhole bean bag",
                                         "frames": [{"file": f"{i:03d}.jpg", "boxes": [], "source": "none"}
                                                    for i in range(n)]})
    if reviewed:
        store.put_json(base + "review.json", {"frames": {f"{i:03d}.jpg": {"label": "none", "at": 1} for i in range(n)}})


class FakeBoxer:
    """Answers per frame number: a list of boxes, or an Exception to raise. Records every call."""

    def __init__(self, model, answers=None, default=()):
        self.model = model
        self.answers = answers or {}
        self.default = list(default)
        self.calls = []

    async def box_frame(self, img, prompt):
        i = frame_no(img)
        self.calls.append((i, prompt))
        a = self.answers.get(i, self.default)
        if callable(a):
            a = a()
        if isinstance(a, Exception):
            raise a
        return [list(b) for b in a]


class FakeHub:
    backend = "fake"

    def __init__(self, fail=False):
        self.repo_id = "opencorn/cornhole-bag-point-detector"
        self.tags = {}       # tag -> sha256 of the file it points at
        self.log = []
        self.fail = fail

    def publish(self, path, tag):
        if self.fail:
            raise RuntimeError("hub is down")
        from opencorn_pipeline.hub import sha256_file
        sha = sha256_file(path)
        self.tags[tag] = sha
        self.log.append(("publish", tag, sha))
        return {"repo": self.repo_id, "tag": tag, "digest": f"sha256:{sha}",
                "url": f"https://registry.example/v2/{self.repo_id}/blobs/sha256:{sha}"}

    def move_tag(self, path, tag, info):
        if self.fail:
            raise RuntimeError("hub is down")
        self.tags[tag] = info["digest"].split(":", 1)[1]
        self.log.append(("move", tag, self.tags[tag]))
        return {**info, "tag": tag}

    def pull_token(self):
        return {"token": "tok", "expires_at": 0}


class FakeRunner:
    """Stands in for train_fomo.py and the fair test. `scores` maps "new"/"current" to a test result."""

    def __init__(self, new, current=None, fail=False):
        self.scores = {"new": new, "current": current}
        self.trained = []
        self.tested = []
        self.fail = fail
        self.on_line = None  # train_round sets it; we feed it what train_fomo would print
        self.lines = ["Target: cornhole bean bag. Train: 3 recordings, 60 frames (20 with the target)",
                      "pass 1: train loss 0.900, test loss 0.800", "pass 6: train loss 0.400, test loss 0.350  (best)",
                      "Stopped: no improvement for 20 passes.", "Exporting to 8-bit TFLite (calibrating...)",
                      "Compiling for the V2's Ethos-U55 with Vela..."]

    def train(self, dataset_dir, out_dir, start_from, args):
        for line in self.lines:
            if self.on_line:
                self.on_line(line)
        if self.fail:
            raise RuntimeError("training crashed")
        self.trained.append({"dataset": Path(dataset_dir), "start_from": start_from, "args": args,
                             "recordings": sorted(str(p.relative_to(dataset_dir)) for p in Path(dataset_dir).glob("*/*"))})
        run = Path(out_dir) / "train"
        (run / "models").mkdir(parents=True, exist_ok=True)
        (run / "work" / "r").mkdir(parents=True, exist_ok=True)
        tag = str(len(self.trained))
        vela = run / "models" / "r-160_vela.tflite"
        vela.write_bytes(b"vela model " + tag.encode())
        (run / "work" / "r" / "fomo_int8.tflite").write_bytes(b"int8 model " + tag.encode())
        (run / "work" / "r" / "fomo.keras").write_bytes(b"keras " + tag.encode())
        report = {"frames": {"found": 1}}
        vela.with_suffix(".json").write_text(json.dumps(report))
        return trainer.Trained(vela=vela, int8=run / "work" / "r" / "fomo_int8.tflite",
                               keras=run / "work" / "r" / "fomo.keras", report=report)

    def test(self, test_dir, int8, threshold):
        which = "current" if Path(int8).name == "current_int8.tflite" else "new"
        self.tested.append((which, threshold, sorted(str(p.relative_to(test_dir)) for p in Path(test_dir).glob("*/*"))))
        return dict(self.scores[which])


def put_model(store, version, payload=None, hub=None, extra=None):
    """A model already in S3, as train_round leaves it."""
    payload = payload or f"vela {version}".encode()
    base = f"{settings.MODELS}{version}/"
    store.put_bytes(base + settings.MODEL_FILE, payload)
    store.put_bytes(base + settings.INT8_FILE, b"int8 " + version.encode())
    store.put_bytes(base + settings.KERAS_FILE, b"keras " + version.encode())
    store.put_json(base + "report.json", {"version": version, "hub": hub, **(extra or {})})


def score(found, false, total=35, frames=434):
    return {"bags_found": found, "bags_total": total, "false_alarms": false, "frames_total": frames}
