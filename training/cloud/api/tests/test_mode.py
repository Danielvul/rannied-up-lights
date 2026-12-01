from conftest import auth
from opencorn_api import state


def test_play_by_default(api):
    j = api.get("/api/v1/mode", headers=auth()).json()
    assert j == {"mode": "play", "goal": "improve", "round_size": 25, "collected": 0, "expires_in_s": 0}


def test_train_then_expires(api, store, clock):
    state.set_training(store, True, now=clock())
    cfg = store.get_json(state.CONFIG)
    assert cfg["mode"] == "train" and cfg["train_until"] == "2026-11-29T06:00:00Z"
    j = api.get("/api/v1/mode", headers=auth()).json()
    assert j["mode"] == "train" and j["expires_in_s"] == 3 * 3600
    clock.step(hours=2, minutes=59)
    assert api.get("/api/v1/mode", headers=auth()).json()["expires_in_s"] == 60
    clock.step(minutes=1)
    j = api.get("/api/v1/mode", headers=auth()).json()
    assert j["mode"] == "play" and j["expires_in_s"] == 0


def test_train_without_until_is_play(store):
    store.put_json(state.CONFIG, {"mode": "train", "train_until": None})
    assert state.effective_mode(state.load_config(store))[0] == "play"
    store.put_json(state.CONFIG, {"mode": "train", "train_until": "garbage"})
    assert state.effective_mode(state.load_config(store))[0] == "play"


def test_off_turns_off(store, clock):
    state.set_training(store, True, now=clock())
    state.set_training(store, False, now=clock())
    cfg = store.get_json(state.CONFIG)
    assert cfg["mode"] == "play" and cfg["train_until"] is None
    assert cfg["round_improve"] == 25  # the rest kept


def test_goal_sets_round_size(api, store):
    store.put_json(state.CONFIG, {"goal": "new"})
    assert api.get("/api/v1/mode", headers=auth()).json()["round_size"] == 50


def test_no_upload_links_in_play(api):
    r = api.post("/api/v1/clips", json={"trigger": "motion", "frames": 10}, headers=auth())
    assert r.status_code == 409 and r.json() == {"error": "training is off"}


def test_no_upload_links_after_expiry(api, store, clock):
    state.set_training(store, True, now=clock())
    clock.step(hours=3, seconds=1)
    assert api.post("/api/v1/clips", json={"trigger": "motion", "frames": 1}, headers=auth()).status_code == 409
