"""What the portal's Live tab is built from: the activity feed, when each camera last called, and the switch from
a "new" round to "improve" rounds."""
from conftest import T0, auth, jpeg, train_on, upload
from opencorn_api import clipbin, state


def kinds(store):
    return [e["kind"] for e in state.recent_events(store, 100, now=T0)][::-1]  # oldest first


def test_mode_notes_the_camera(api, store, clock):
    train_on(store, clock)
    assert api.get("/api/v1/mode", headers=auth()).json()["mode"] == "train"
    seen = store.get_json(state.SEEN.format("boardcam"))
    assert seen["last_call"] == "mode" and seen["mode"] == "train" and seen["last_seen"] == "2026-11-29T03:00:00Z"
    ev = state.recent_events(store, now=T0)[0]
    assert ev["kind"] == "camera_started" and ev["device"] == "boardcam" and ev["mode"] == "train"


def test_upload_events_and_switch_to_improve(api, store, clock):
    train_on(store, clock, goal="new", round_new=2, round_improve=3)
    upload(api, store, frames=3, seed=1)
    clock.step(seconds=1)
    _, r = upload(api, store, frames=4, seed=2)
    assert r.json() == {"collected": 2, "round_size": 2, "training": True}
    k = kinds(store)  # (same instant on the test clock, so the last two can sort either way)
    assert k[:2] == ["clip_uploaded", "clip_uploaded"] and sorted(k[2:]) == ["goal_switched", "round_full"]
    first, second = [e for e in state.recent_events(store, now=T0)[::-1] if e["kind"] == "clip_uploaded"]
    assert (first["collected"], first["round"], first["frames"]) == (1, 1, 3)
    assert (second["collected"], second["round_size"], second["round"]) == (2, 2, 1)
    assert store.get_json(state.CONFIG)["goal"] == "improve"
    assert store.get_json(state.ROUND.format(1))["goal"] == "new"   # the full round still trains as new
    p = store.get_json(state.PROGRESS)
    assert (p["round"], p["collected"], p["goal"], p["round_size"]) == (2, 0, "improve", 3)
    clock.step(seconds=1)
    _, r = upload(api, store, seed=3)
    assert r.json()["round_size"] == 3 and store.get_json(state.ROUND.format(2))["goal"] == "improve"


def test_improve_round_stays_improve(api, store, clock):
    train_on(store, clock, goal="improve", round_improve=1)
    upload(api, store)
    assert "goal_switched" not in kinds(store) and store.get_json(state.CONFIG)["goal"] == "improve"


def test_retried_done_logs_once(api, store, clock):
    train_on(store, clock)
    clip_id, _ = upload(api, store)
    api.post(f"/api/v1/clips/{clip_id}/done", headers=auth())
    assert kinds(store).count("clip_uploaded") == 1


def test_rejected_clip_is_logged(api, store, clock):
    train_on(store, clock)
    clip_id = api.post("/api/v1/clips", json={"trigger": "motion", "frames": 1}, headers=auth()).json()["clip_id"]
    assert api.post(f"/api/v1/clips/{clip_id}/done", headers=auth()).status_code == 404
    assert kinds(store) == ["clip_rejected"]
    assert store.get_json(state.SEEN.format("boardcam"))["last_error"] == "no upload for that clip"


def test_offer_and_install_events(api, store, clock):
    store.put_json(state.CURRENT, {"version": "v5", "sha256": "a" * 64, "size": 100, "hub": {"url": "https://x"}})
    for _ in range(2):
        assert api.get("/api/v1/status", headers=auth()).json()["install"]["version"] == "v5"
    assert kinds(store) == ["install_offered"]  # once, however often it's asked
    assert store.get_json(state.SEEN.format("boardcam"))["install"] == "v5"
    api.post("/api/v1/installed", json={"version": "v5", "ok": True, "error": None}, headers=auth())
    ev = state.recent_events(store, now=T0)[0]
    assert ev["kind"] == "installed" and ev["ok"] is True and ev["version"] == "v5"
    seen = store.get_json(state.SEEN.format("boardcam"))
    assert seen["model"] == "v5" and seen["last_call"] == "installed"


def test_status_writes_seen_sparingly(api, store, clock):
    api.get("/api/v1/status", headers=auth())
    first = store.get_json(state.SEEN.format("boardcam"))["last_seen"]
    clock.step(seconds=10)
    api.get("/api/v1/status", headers=auth())
    assert store.get_json(state.SEEN.format("boardcam"))["last_seen"] == first  # within 30 s: not rewritten


def test_live(portal, api, store, clock, monkeypatch):
    monkeypatch.setattr(state, "now_utc", lambda: T0)  # the feed reads today's folder: the test clock's day
    train_on(store, clock, goal="new", round_new=2)
    api.get("/api/v1/mode", headers=auth())
    upload(api, store)
    store.put_json(state.ACTIVITY.format("labeller"), {"state": "labelling", "queue": []})
    r = portal.get("/api/live")
    assert r.status_code == 200
    o = r.json()
    assert o["config"]["mode"] == "train" and o["progress"]["collected"] == 1  # (the test clock is in the past)
    assert o["rounds"][0]["clips"] == 1 and o["rounds"][0]["labelled"] == 1
    assert o["cameras"][0]["name"] == "boardcam" and o["cameras"][0]["seen"]["last_call"] == "done"
    assert o["activity"]["labeller"]["state"] == "labelling" and o["activity"]["trainer"] is None
    assert [e["kind"] for e in o["events"]] == ["clip_uploaded", "camera_started"]


def test_live_counts_unlabelled(portal, api, store, clock):
    train_on(store, clock, round_improve=5)
    clip_id, _ = upload(api, store)
    store.put_json(state.ACTIVITY.format("labeller"), {"queue": [f"boardcam/{clip_id}"]})
    assert portal.get("/api/live").json()["rounds"][0]["labelled"] == 0


def test_portal_actions_are_logged(portal, store, monkeypatch):
    monkeypatch.setattr(state, "now_utc", lambda: T0)  # the portal stamps its events with the real time
    h = {"X-OpenCorn": "1"}
    assert portal.post("/api/training", json={"on": True}, headers=h).status_code == 200
    assert portal.post("/api/devices", json={"name": "simcam"}, headers=h).status_code == 200
    assert sorted(kinds(store)) == ["camera_added", "training_on"]  # same instant on the pinned clock


def test_background_answers_first_then_saves(store, clock, device):
    """The real server: /done answers from the checked clip.bin, the frames reach S3 just after."""
    from fastapi.testclient import TestClient
    from opencorn_api import device_app
    app = device_app.create_app(store, cache_ttl=0, clock=clock, background=True)
    with TestClient(app) as api:
        train_on(store, clock, goal="new", round_new=2)
        clip_id, r = upload(api, store, frames=3)
        assert r.json() == {"collected": 1, "round_size": 2, "training": False}
        _, r = upload(api, store, frames=2, seed=5)
        assert r.json() == {"collected": 2, "round_size": 2, "training": True}   # full bar, before S3 knows
        assert api.post(f"/api/v1/clips/{clip_id}/done", headers=auth()).json()["collected"] == 1  # retry: same answer
        app.state.jobs.wait()
        assert store.get_json(f"clips/boardcam/{clip_id}/meta.json")["frames"][2]["file"] == "002.jpg"
        p = store.get_json(state.PROGRESS)
        assert (p["round"], p["collected"]) == (2, 0)
        assert store.get_json(state.CONFIG)["goal"] == "improve"
        assert kinds(store).count("clip_uploaded") == 2


def test_restart_saves_clips_it_was_cut_short_on(api, store, clock):
    """A clip.bin uploaded and answered, but never unpacked (the API restarted): the next start saves it."""
    train_on(store, clock, round_improve=5)
    clip_id = api.post("/api/v1/clips", json={"trigger": "motion", "frames": 2}, headers=auth()).json()["clip_id"]
    store.put(f"clips/boardcam/{clip_id}/clip.bin", clipbin.pack([(0, 0, jpeg()), (50, 9, jpeg(seed=1))]))
    store.put("clips/boardcam/20200101-000000-000/clip.bin", b"old")     # older than a day: left alone
    from opencorn_api import device_app
    from fastapi.testclient import TestClient
    fresh = device_app.create_app(store, cache_ttl=0, clock=clock)    # the restarted API
    assert fresh.state.recover() == 0                                # a minute old: its /done may be coming
    clock.step(minutes=3)
    assert fresh.state.recover() == 1
    assert store.get_json(f"clips/boardcam/{clip_id}/meta.json")["frames"][1]["score"] == 9
    assert store.get_json(state.PROGRESS)["collected"] == 1
    assert fresh.state.recover() == 0                                # once only
    r = TestClient(fresh).post(f"/api/v1/clips/{clip_id}/done", headers=auth())  # the camera's late /done
    assert r.json()["collected"] == 1 and kinds(store).count("clip_uploaded") == 1



def test_retry_after_round_closed_gets_the_full_bar(api, store, clock):
    train_on(store, clock, goal="improve", round_improve=2)
    upload(api, store)
    clock.step(seconds=1)
    clip_id, r = upload(api, store, seed=4)
    assert r.json()["collected"] == 2
    again = api.post(f"/api/v1/clips/{clip_id}/done", headers=auth()).json()
    assert again == r.json() and kinds(store).count("clip_uploaded") == 2


def test_mode_is_never_stale_after_training_is_turned_on(store, clock, device):
    """The real server's cache answers old copies while it refreshes; /mode must read the switch fresh."""
    from fastapi.testclient import TestClient
    from opencorn_api import device_app
    app = device_app.create_app(store, cache_ttl=60, clock=clock, background=True)
    with TestClient(app) as api:
        assert api.get("/api/v1/mode", headers=auth()).json()["mode"] == "play"   # caches the "play" settings
        train_on(store, clock)                                                    # turned on in the portal
        assert api.get("/api/v1/mode", headers=auth()).json()["mode"] == "train"  # the next camera start sees it


def test_link_fetched_before_the_throw(api, store, clock):
    """The camera asks for its next link early (no size, no trigger yet) and says what started the clip in /done."""
    train_on(store, clock)
    j = api.post("/api/v1/clips", json={}, headers=auth()).json()           # before the throw: nothing known yet
    store.put(f"clips/boardcam/{j['clip_id']}/clip.bin", clipbin.pack([(0, 80, jpeg())]))
    r = api.post(f"/api/v1/clips/{j['clip_id']}/done", json={"trigger": "model"}, headers=auth())
    assert r.status_code == 200 and r.json()["collected"] == 1
    assert store.get_json(f"clips/boardcam/{j['clip_id']}/meta.json")["trigger"] == "model"
    clip2 = api.post("/api/v1/clips", json={"trigger": "motion", "frames": 1}, headers=auth()).json()["clip_id"]
    store.put(f"clips/boardcam/{clip2}/clip.bin", clipbin.pack([(0, 0, jpeg())]))
    assert api.post(f"/api/v1/clips/{clip2}/done", headers=auth()).status_code == 200  # no body: as before
    assert store.get_json(f"clips/boardcam/{clip2}/meta.json")["trigger"] == "motion"
