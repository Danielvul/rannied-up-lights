from conftest import auth
from opencorn_api import state

CURRENT = {"version": "v2", "sha256": "f" * 64, "size": 123456,
           "hub": {"repo": "opencorn/cornhole-bag-point-detector", "tag": "v2", "digest": "sha256:" + "e" * 64,
                   "url": "https://hub.hippius.com/v2/opencorn/cornhole-bag-point-detector/blobs/sha256:" + "e" * 64}}


def test_status_empty(api):
    r = api.get("/api/v1/status", headers=auth())
    assert r.json() == {"collected": 0, "round_size": 25, "training": False, "result": None, "install": None}


def test_status_offers_current(api, store):
    store.put_json(state.CURRENT, CURRENT)
    store.put_json(state.PROGRESS, {"round": 2, "collected": 4, "training": False,
                                    "last_result": {"round": 1, "version": "v2", "better": True, "at": "2026-11-29T01:00:00Z"}})
    r = api.get("/api/v1/status", headers=auth())
    j = r.json()
    assert j["result"] == {"round": 1, "better": True, "version": "v2"}
    assert j["install"] == {"version": "v2", "sha256": "f" * 64, "size": 123456, "url": CURRENT["hub"]["url"], "token": None}
    assert len(r.content) < 1024 and r.headers["content-length"] == str(len(r.content))


def test_installed_ok_stops_offer(api, store):
    store.put_json(state.CURRENT, CURRENT)
    r = api.post("/api/v1/installed", json={"version": "v2", "ok": True, "error": None}, headers=auth())
    assert r.status_code == 200 and r.json() == {}
    assert api.get("/api/v1/status", headers=auth()).json()["install"] is None
    assert store.get_json(state.ROLLBACK) is None


def test_installed_fail_requests_rollback(api, store):
    store.put_json(state.CURRENT, CURRENT)
    api.post("/api/v1/installed", json={"version": "v2", "ok": False, "error": "sha mismatch"}, headers=auth())
    rb = store.get_json(state.ROLLBACK)
    assert rb["status"] == "pending" and rb["reason"] == "device" and rb["from_version"] == "v2"
    assert rb["device"] == "boardcam" and rb["error"] == "sha mismatch" and rb["to_version"] is None
    assert api.get("/api/v1/status", headers=auth()).json()["install"] is None
    # pipeline applies it, but v2 is somehow current again: never offered to this camera again
    store.put_json(state.ROLLBACK, {**rb, "status": "done"})
    assert api.get("/api/v1/status", headers=auth()).json()["install"] is None
    store.put_json(state.CURRENT, {**CURRENT, "version": "v3"})
    assert api.get("/api/v1/status", headers=auth()).json()["install"]["version"] == "v3"


def test_failed_old_version_no_rollback(api, store):
    store.put_json(state.CURRENT, CURRENT)
    api.post("/api/v1/installed", json={"version": "v1", "ok": False, "error": "x"}, headers=auth())
    assert store.get_json(state.ROLLBACK) is None


def test_installed_bad_version(api):
    r = api.post("/api/v1/installed", json={"version": "../x", "ok": True}, headers=auth())
    assert r.status_code == 400


def test_pull_token_from_token_url(store, clock, device):
    from fastapi.testclient import TestClient
    from opencorn_api import device_app
    calls = []

    def fetch(url):
        calls.append(url)
        return {"token": "tok-123", "expires_in": 300}
    app = device_app.create_app(store, cache_ttl=0, clock=clock, tokens=device_app.PullTokens(fetch))
    c = TestClient(app)
    hub = {**CURRENT["hub"], "token_url": "https://hub.example/service/token?scope=repository:opencorn/cornhole-bag-point-detector:pull"}
    store.put_json(state.CURRENT, {**CURRENT, "hub": hub})
    assert c.get("/api/v1/status", headers=auth()).json()["install"]["token"] == "tok-123"
    assert c.get("/api/v1/status", headers=auth()).json()["install"]["token"] == "tok-123"
    assert len(calls) == 1  # cached
    store.put_json(state.CURRENT, {**CURRENT, "hub": {**hub, "token_url": "http://plain.example/t"}})
    assert c.get("/api/v1/status", headers=auth()).json()["install"] is None  # https only: no token, so no offer


def test_no_offer_while_token_fetch_fails(store, clock, device):
    from fastapi.testclient import TestClient
    from opencorn_api import device_app
    state_ = {"fail": True}

    def fetch(url):
        if state_["fail"]:
            raise OSError("registry down")
        return {"token": "tok-9", "expires_in": 300}
    c = TestClient(device_app.create_app(store, cache_ttl=0, clock=clock, tokens=device_app.PullTokens(fetch)))
    store.put_json(state.CURRENT, {**CURRENT, "hub": {**CURRENT["hub"], "token_url": "https://hub.example/t"}})
    assert c.get("/api/v1/status", headers=auth()).json()["install"] is None  # the registry would refuse it
    state_["fail"] = False
    assert c.get("/api/v1/status", headers=auth()).json()["install"]["token"] == "tok-9"


def test_no_offer_without_hub_url(api, store):
    store.put_json(state.CURRENT, {"version": "v7", "sha256": "a" * 64, "size": 10, "hub": None})
    assert api.get("/api/v1/status", headers=auth()).json()["install"] is None
