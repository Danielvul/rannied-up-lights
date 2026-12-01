from conftest import auth, jpeg, train_on, upload
from opencorn_api import clipbin, state


def test_done_unpacks(api, store, clock):
    train_on(store, clock)
    clip_id, r = upload(api, store, frames=3, trigger="model")
    assert r.status_code == 200
    assert r.json() == {"collected": 1, "round_size": 25, "training": False}
    p = f"clips/boardcam/{clip_id}/"
    assert store.get(p + "001.jpg") == jpeg(seed=1)
    meta = store.get_json(p + "meta.json")
    assert meta == {"device": "boardcam", "clip_id": clip_id, "uploaded_at": "2026-11-29T03:00:00Z", "trigger": "model",
                    "frames": [{"file": "000.jpg", "t_ms": 0, "score": 0}, {"file": "001.jpg", "t_ms": 50, "score": 10},
                               {"file": "002.jpg", "t_ms": 100, "score": 20}]}
    assert store.get(p + "clip.bin") is not None  # kept
    rnd = store.get_json(state.ROUND.format(1))
    assert rnd["clips"] == [f"boardcam/{clip_id}"] and rnd["status"] == "collecting"


def test_done_twice_counts_once(api, store, clock):
    train_on(store, clock)
    clip_id, r = upload(api, store)
    r2 = api.post(f"/api/v1/clips/{clip_id}/done", headers=auth())
    assert r2.status_code == 200 and r2.json()["collected"] == 1


def test_done_without_upload(api, store, clock):
    train_on(store, clock)
    clip_id = api.post("/api/v1/clips", json={"trigger": "motion", "frames": 1}, headers=auth()).json()["clip_id"]
    assert api.post(f"/api/v1/clips/{clip_id}/done", headers=auth()).status_code == 404
    assert api.post("/api/v1/clips/../done", headers=auth()).status_code in (400, 404)
    assert api.post("/api/v1/clips/not-an-id/done", headers=auth()).status_code == 400


def test_oversize_rejected(api, store, clock):
    train_on(store, clock)
    clip_id = api.post("/api/v1/clips", json={"trigger": "motion", "frames": 1}, headers=auth()).json()["clip_id"]
    key = f"clips/boardcam/{clip_id}/clip.bin"
    store.put(key, clipbin.pack([(0, 0, jpeg(clipbin.MAX_CLIP_BYTES))]))
    r = api.post(f"/api/v1/clips/{clip_id}/done", headers=auth())
    assert r.status_code == 413 and store.head(key) is None
    assert api.get("/api/v1/mode", headers=auth()).json()["collected"] == 0


def test_bad_clip_rejected(api, store, clock):
    train_on(store, clock)
    clip_id = api.post("/api/v1/clips", json={"trigger": "motion", "frames": 1}, headers=auth()).json()["clip_id"]
    store.put(f"clips/boardcam/{clip_id}/clip.bin", b"not a clip at all")
    r = api.post(f"/api/v1/clips/{clip_id}/done", headers=auth())
    assert r.status_code == 422 and r.json()["error"].startswith("bad clip.bin")
    assert store.get_json(state.PROGRESS) is None


def test_full_round_flags_training(api, store, clock):
    train_on(store, clock, round_improve=3)
    ids = []
    for i in range(3):
        clip_id, r = upload(api, store, seed=i)
        ids.append(clip_id)
    assert r.json() == {"collected": 3, "round_size": 3, "training": True}  # full bar on the clip that fills it
    rnd = store.get_json(state.ROUND.format(1))
    assert rnd["status"] == "ready" and rnd["clips"] == [f"boardcam/{i}" for i in ids] and rnd["closed_at"]
    p = store.get_json(state.PROGRESS)
    assert p["round"] == 2 and p["collected"] == 0 and p["training"] is True
    # the next clip goes into round 2
    clip_id, r = upload(api, store, seed=9)
    assert r.json() == {"collected": 1, "round_size": 3, "training": True}
    assert store.get_json(state.ROUND.format(2))["clips"] == [f"boardcam/{clip_id}"]


def test_bar_never_goes_back(api, store, clock):
    train_on(store, clock)
    upload(api, store, seed=1)
    upload(api, store, seed=2)
    # someone writes a lower number (a stale copy, a bug): the API keeps showing 2, then moves to 3
    store.update_json(state.PROGRESS, lambda p: {**p, "collected": 0})
    assert api.get("/api/v1/mode", headers=auth()).json()["collected"] == 2
    assert api.get("/api/v1/status", headers=auth()).json()["collected"] == 2
    _, r = upload(api, store, seed=3)
    assert r.json()["collected"] == 3
    assert store.get_json(state.PROGRESS)["collected"] == 3


def test_bar_survives_restart_and_round_never_decreases(store, clock):
    cfg = {**state.DEFAULT_CONFIG, "round_improve": 5}
    for i in range(2):
        state.record_clip(store, "boardcam", f"20261129-03000{i}-000", cfg, clock())
    store.put_json(state.PROGRESS, {"round": 1, "collected": 0})  # lowered, and the API restarted (no memory)
    p, _ = state.record_clip(store, "boardcam", "20261129-030009-000", cfg, clock())
    assert p["collected"] == 3
    store.put_json(state.PROGRESS, {**p, "round": 7, "collected": 4})
    p, _ = state.record_clip(store, "boardcam", "20261129-030010-000", cfg, clock(), floor=(7, 4))
    assert p["round"] == 7 and p["collected"] == 4  # round 7's file has 1 clip; the bar stays at 4


def test_smaller_round_size_closes_on_next_clip(store, clock):
    cfg = {**state.DEFAULT_CONFIG, "round_improve": 10}
    for i in range(4):
        state.record_clip(store, "boardcam", f"20261129-03000{i}-000", cfg, clock())
    cfg["round_improve"] = 3  # lowered in the portal mid-round
    p, closed = state.record_clip(store, "boardcam", "20261129-030005-000", cfg, clock())
    assert closed and p["round"] == 2 and p["training"] is True
    assert len(store.get_json(state.ROUND.format(1))["clips"]) == 5


def test_pipeline_fields_kept(api, store, clock):
    train_on(store, clock)
    upload(api, store, seed=1)
    store.update_json(state.PROGRESS, lambda p: {**p, "training": False, "training_started_at": None,
                                                 "last_result": {"round": 1, "version": "v3", "better": True, "at": "x"}})
    upload(api, store, seed=2)
    p = store.get_json(state.PROGRESS)
    assert p["last_result"]["version"] == "v3" and p["collected"] == 2
