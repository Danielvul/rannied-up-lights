import datetime as dt

from fastapi.testclient import TestClient

from conftest import KEY, auth, jpeg
from opencorn_api import device_app, portal_app, state

H = {"X-OpenCorn": "1"}


def test_index(portal):
    r = portal.get("/")
    assert r.status_code == 200 and "<title>OpenCorn</title>" in r.text
    assert "http" not in r.text.split("<body>")[0].replace("http-equiv", "")  # nothing from outside
    assert portal.get("/static/app.js").status_code == 200
    assert portal.get("/static/../portal_app.py").status_code == 404


def test_host_and_header_guard(store):
    evil = TestClient(portal_app.create_app(store), base_url="http://evil.example:8080")
    assert evil.get("/api/overview").status_code == 403
    p = TestClient(portal_app.create_app(store), base_url="http://localhost:8080")
    assert p.post("/api/training", json={"on": True}).status_code == 403  # no X-OpenCorn header
    assert p.post("/api/training", json={"on": True}, headers={**H, "Origin": "http://evil.example"}).status_code == 403
    assert p.post("/api/training", json={"on": True}, headers={**H, "Origin": "http://localhost:8080"}).status_code == 200


def test_training_toggle(portal, store):
    before = dt.datetime.now(dt.timezone.utc)
    j = portal.post("/api/training", json={"on": True}, headers=H).json()
    until = state.parse_time(j["config"]["train_until"])
    assert j["config"]["mode"] == "train" and abs((until - before).total_seconds() - 3 * 3600) < 5
    o = portal.get("/api/overview").json()
    assert o["mode"] == "train" and 10790 < o["expires_in_s"] <= 10800
    portal.post("/api/training", json={"on": False}, headers=H)
    assert portal.get("/api/overview").json()["mode"] == "play"


def test_config(portal, store):
    good = {"goal": "new", "round_new": 40, "round_improve": 20, "labellers": ["a-1", "b-2"], "decider": "c",
            "better_rule": {"min_bags_found_delta": 1, "max_false_alarm_increase": 3, "score_threshold": 60}}
    portal.post("/api/training", json={"on": True}, headers=H)
    assert portal.post("/api/config", json={**good, "labellers": ["a"]}, headers=H).status_code == 400
    assert portal.post("/api/config", json={**good, "decider": "x y"}, headers=H).status_code == 400
    assert portal.post("/api/config", json={**good, "mode": "train"}, headers=H).status_code == 400
    r = portal.post("/api/config", json=good, headers=H)
    assert r.status_code == 200
    cfg = store.get_json(state.CONFIG)
    assert cfg["round_new"] == 40 and cfg["better_rule"]["score_threshold"] == 60 and cfg["mode"] == "train"
    assert portal.get("/api/overview").json()["round_size"] == 40


def test_devices(portal, store):
    r = portal.post("/api/devices", json={"name": "yardcam"}, headers=H)
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    key = r.json()["key"]
    assert len(key) == 64 and key not in str(store.get_json(state.DEVICES))
    assert store.get_json(state.DEVICES)["yardcam"]["key_sha256"] == state.key_sha256(key)
    r = portal.post("/api/devices", json={"name": "boardcam", "sha256": state.key_sha256(KEY)}, headers=H)
    assert r.json() == {"name": "boardcam", "key": None}
    assert portal.post("/api/devices", json={"name": "boardcam"}, headers=H).status_code == 400  # exists
    assert portal.post("/api/devices", json={"name": "Bad Name"}, headers=H).status_code == 400
    assert portal.post("/api/devices", json={"name": "x", "sha256": "123"}, headers=H).status_code == 400
    names = [d["name"] for d in portal.get("/api/devices").json()["devices"]]
    assert names == ["boardcam", "yardcam"]
    api = TestClient(device_app.create_app(store, cache_ttl=0))
    assert api.get("/api/v1/mode", headers=auth(key)).status_code == 200
    assert portal.post("/api/devices/yardcam/revoke", headers=H).status_code == 200
    assert api.get("/api/v1/mode", headers=auth(key)).status_code == 401
    assert portal.post("/api/devices/nope/revoke", headers=H).status_code == 404


def test_clips_and_images(portal, store):
    p = "clips/boardcam/20261129-030000-000/"
    store.put(p + "000.jpg", jpeg(seed=1), "image/jpeg")
    store.put(p + "001.jpg", jpeg(seed=2), "image/jpeg")
    store.put_json(p + "meta.json", {"device": "boardcam", "clip_id": "20261129-030000-000", "uploaded_at": "x",
                                     "trigger": "motion", "frames": [{"file": "000.jpg", "t_ms": 0, "score": 0},
                                                                     {"file": "001.jpg", "t_ms": 50, "score": 80}]})
    store.put_json(p + "boxes.json", {"model": "a + b", "frames": [
        {"file": "000.jpg", "boxes": [], "source": "none"},
        {"file": "001.jpg", "boxes": [[10, 10, 50, 50]], "source": "agree", "votes": {"a": [[10, 10, 50, 50]], "b": [[11, 10, 50, 52]]}}]})
    store.put("clips/boardcam/20261129-040000-000/clip.bin", b"x")  # uploaded, not unpacked yet
    j = portal.get("/api/clips").json()
    assert j["total"] == 2
    newest, done = j["clips"]
    assert newest["unpacked"] is False and newest["thumb"] is None
    assert done["frames"] == 2 and done["frames_with_bags"] == 1 and done["thumb"] == "001.jpg" and done["labelled"]
    c = portal.get("/api/clip/boardcam/20261129-030000-000").json()
    assert c["frames"][1]["boxes"] == [[10, 10, 50, 50]] and c["label_model"] == "a + b"
    r = portal.get("/img/boardcam/20261129-030000-000/001.jpg")
    assert r.status_code == 200 and r.content == jpeg(seed=2) and r.headers["content-type"] == "image/jpeg"
    assert portal.get("/img/boardcam/20261129-030000-000/meta.json").status_code == 400
    assert portal.get("/img/boardcam/20261129-030000-000/009.jpg").status_code == 404
    assert portal.get("/api/clip/boardcam/20261129-040000-000").status_code == 404


def test_models_and_rollback(portal, store):
    for v, better in (("v1", True), ("v2", False), ("v10", True)):
        store.put_json(f"models/{v}/report.json", {"version": v, "better": better, "round": 1,
                                                   "test": {"bags_found": 5, "bags_total": 6, "false_alarms": 1, "frames_total": 90}})
    assert portal.post("/api/rollback", json={}, headers=H).status_code == 409  # nothing current yet
    store.put_json(state.CURRENT, {"version": "v10", "sha256": "a" * 64})
    j = portal.get("/api/models").json()
    assert [m["version"] for m in j["models"]] == ["v10", "v2", "v1"] and j["current"] == "v10"
    assert portal.post("/api/rollback", json={"to_version": "v10"}, headers=H).status_code == 409
    assert portal.post("/api/rollback", json={"to_version": "v9"}, headers=H).status_code == 404
    r = portal.post("/api/rollback", json={"to_version": "v1"}, headers=H)
    assert r.status_code == 200
    rb = store.get_json(state.ROLLBACK)
    assert rb["status"] == "pending" and rb["from_version"] == "v10" and rb["to_version"] == "v1" and rb["reason"] == "portal"
