"""Fake S3 (moto) on the real client settings: no network, no Hippius."""
import datetime as dt
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.update({"S3_ACCESS_KEY": "test", "S3_SECRET_KEY": "test", "S3_ENDPOINT": "https://s3.hippius.com",
                   "S3_REGION": "decentralized", "MOTO_S3_CUSTOM_ENDPOINTS": "https://s3.hippius.com",
                   "AWS_ACCESS_KEY_ID": "test", "AWS_SECRET_ACCESS_KEY": "test"})

from moto import mock_aws  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from opencorn_api import clipbin, device_app, portal_app, state  # noqa: E402
from opencorn_api.store import Store, make_client  # noqa: E402

KEY = "ab" * 32
OTHER_KEY = "cd" * 32
T0 = dt.datetime(2026, 11, 29, 3, 0, 0, tzinfo=dt.timezone.utc)


class Clock:
    def __init__(self, t=T0):
        self.t = t

    def __call__(self):
        return self.t

    def step(self, **kw):
        self.t += dt.timedelta(**kw)


def jpeg(n=200, seed=0):
    return b"\xff\xd8" + bytes((seed + i) % 251 for i in range(n)) + b"\xff\xd9"


@pytest.fixture
def store():
    with mock_aws():
        c = make_client()
        c.create_bucket(Bucket="opencorn", CreateBucketConfiguration={"LocationConstraint": "decentralized"})
        yield Store(client=c, bucket="opencorn")


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def device(store):
    state.add_device(store, "boardcam", state.key_sha256(KEY))
    return "boardcam"


@pytest.fixture
def api(store, clock, device):
    return TestClient(device_app.create_app(store, cache_ttl=0, clock=clock))


@pytest.fixture
def portal(store):
    return TestClient(portal_app.create_app(store), base_url="http://localhost:8080")


def auth(key=KEY):
    return {"Authorization": f"Bearer {key}"}


def train_on(store, clock, **cfg):
    state.set_training(store, True, now=clock())
    if cfg:
        store.update_json(state.CONFIG, lambda c: {**c, **cfg})


def upload(api, store, frames=3, trigger="motion", seed=0):
    """What the camera does: ask for a link, PUT clip.bin (straight into the fake S3 here), say done."""
    r = api.post("/api/v1/clips", json={"trigger": trigger, "frames": frames}, headers=auth())
    assert r.status_code == 200, r.text
    clip_id = r.json()["clip_id"]
    data = clipbin.pack([(i * 50, 10 * i, jpeg(seed=seed + i)) for i in range(frames)])
    store.put(f"clips/boardcam/{clip_id}/clip.bin", data)
    return clip_id, api.post(f"/api/v1/clips/{clip_id}/done", headers=auth())
