from conftest import KEY, OTHER_KEY, auth
from opencorn_api import state


def test_no_key(api):
    r = api.get("/api/v1/mode")
    assert r.status_code == 401
    assert r.json() == {"error": "bad device key"}
    assert r.headers["content-length"] == str(len(r.content))


def test_wrong_key(api):
    assert api.get("/api/v1/mode", headers=auth(OTHER_KEY)).status_code == 401
    assert api.get("/api/v1/mode", headers={"Authorization": "Bearer nothex"}).status_code == 401
    assert api.get("/api/v1/mode", headers={"Authorization": KEY}).status_code == 401  # no "Bearer"


def test_good_key(api):
    r = api.get("/api/v1/mode", headers=auth())
    assert r.status_code == 200
    assert r.json()["mode"] == "play"


def test_revoked_key(api, store):
    state.revoke_device(store, "boardcam")
    assert api.get("/api/v1/mode", headers=auth()).status_code == 401


def test_only_hash_stored(store, device):
    devs = store.get_json(state.DEVICES)
    assert KEY not in str(devs)
    assert devs["boardcam"]["key_sha256"] == state.key_sha256(KEY)


def test_match_key_checks_all_entries():
    devs = {"a": {"key_sha256": state.key_sha256(OTHER_KEY)},
            "b": {"key_sha256": state.key_sha256(KEY), "revoked": True},
            "c": {"key_sha256": state.key_sha256(KEY)}}
    assert state.match_key(devs, KEY) == "c"  # b has the same hash but is revoked
    assert state.match_key(devs, "x" * 64) is None
    assert state.match_key(devs, None) is None


def test_rate_limit(api):
    for _ in range(60):
        assert api.get("/api/v1/mode", headers=auth()).status_code == 200
    r = api.get("/api/v1/status", headers=auth())
    assert r.status_code == 429 and "error" in r.json()


def test_bad_key_limit(api):
    codes = [api.get("/api/v1/mode", headers=auth(OTHER_KEY)).status_code for _ in range(25)]
    assert codes[:20] == [401] * 20 and codes[-1] == 429


def test_body_limits(api):
    r = api.post("/api/v1/installed", content=b"x" * 5000, headers={**auth(), "Content-Type": "application/json"})
    assert r.status_code == 413

    def chunks():
        yield b'{"version": "v1", "ok": true}'
    r = api.post("/api/v1/installed", content=chunks(), headers={**auth(), "Content-Type": "application/json"})
    assert r.status_code == 411


def test_errors_are_small_json(api):
    r = api.post("/api/v1/installed", json={"ok": "maybe"}, headers=auth())
    assert r.status_code == 400 and list(r.json()) == ["error"] and len(r.content) < 200
    r = api.get("/api/v1/nothing", headers=auth())
    assert r.status_code == 404 and "error" in r.json()
