import re
from urllib.parse import parse_qs, urlparse

from conftest import auth, train_on


def test_upload_link(api, store, clock):
    train_on(store, clock)
    r = api.post("/api/v1/clips", json={"trigger": "model", "frames": 12}, headers=auth())
    assert r.status_code == 200
    j = r.json()
    assert set(j) == {"clip_id", "upload_url", "expires_in_s"}
    assert re.match(r"^\d{8}-\d{6}-\d{3}$", j["clip_id"]) and j["clip_id"] == "20261129-030000-000"
    u = urlparse(j["upload_url"])
    q = parse_qs(u.query)
    assert u.scheme == "https" and u.netloc == "s3.hippius.com"
    assert u.path == f"/opencorn/clips/boardcam/{j['clip_id']}/clip.bin"  # path style, own device only
    assert q["X-Amz-Expires"] == ["600"] and j["expires_in_s"] == 600
    assert q["X-Amz-Algorithm"] == ["AWS4-HMAC-SHA256"]
    assert q["X-Amz-SignedHeaders"] == ["host"]
    assert "decentralized" in q["X-Amz-Credential"][0]
    assert not any(k.startswith("x-amz-checksum") or k.startswith("x-amz-sdk") for k in q)
    assert len(r.content) < 1024 and r.headers["content-length"] == str(len(r.content))
    assert api.app.state.pending[("boardcam", j["clip_id"])]["trigger"] == "model"


def test_size_is_signed(api, store, clock):
    train_on(store, clock)
    r = api.post("/api/v1/clips", json={"trigger": "motion", "frames": 5, "size": 40000}, headers=auth())
    q = parse_qs(urlparse(r.json()["upload_url"]).query)
    assert q["X-Amz-SignedHeaders"] == ["content-length;host"]


def test_size_over_limit(api, store, clock):
    train_on(store, clock)
    r = api.post("/api/v1/clips", json={"trigger": "motion", "frames": 5, "size": 600 * 1024}, headers=auth())
    assert r.status_code == 400


def test_ids_unique_in_one_millisecond(api, store, clock):
    train_on(store, clock)
    ids = [api.post("/api/v1/clips", json={"trigger": "motion", "frames": 1}, headers=auth()).json()["clip_id"]
           for _ in range(3)]
    assert ids == ["20261129-030000-000", "20261129-030000-001", "20261129-030000-002"]
