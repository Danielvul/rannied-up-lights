import pytest
import base64
import hashlib
import json
import time
from types import SimpleNamespace

from conftest import FakeHub, put_model
from opencorn_pipeline import hub as hubmod
from opencorn_pipeline import models, settings


def sha(b):
    return hashlib.sha256(b).hexdigest()


# ---------------------------------------------------------------- OCI backend (hippius_hub)

def fake_registry(method, url, headers, body):
    """Answers like the Hippius registry: a push token, any manifest, tag PUTs, no untagged entries."""
    if "/service/token" in url:
        return 200, {}, b'{"token": "t"}'
    if "/api/v2.0/" in url:
        return 200, {}, b"[]"
    if method == "GET":
        return 200, {"Content-Type": "application/vnd.oci.image.manifest.v1+json"}, b"{}"
    return 201, {}, b""


def test_oci_publish_uploads_one_file_per_tag_and_url_is_blob_by_digest(tmp_path):
    f = tmp_path / "m.tflite"
    f.write_bytes(b"model bytes")
    calls = []
    h = hubmod.OciHub("opencorn/cornhole-bag-point-detector", "secret", "https://registry.hippius.com",
                      upload=lambda **kw: calls.append(kw), http=fake_registry)
    info = h.publish(f, "v7")
    assert calls == [{"path_or_fileobj": str(f), "path_in_repo": "model_vela.tflite",
                      "repo_id": "opencorn/cornhole-bag-point-detector", "revision": "v7", "token": "Basic secret", "endpoint": None}]
    assert info == {"repo": "opencorn/cornhole-bag-point-detector", "tag": "v7", "digest": "sha256:" + sha(b"model bytes"),
                    "url": "https://registry.hippius.com/v2/opencorn/cornhole-bag-point-detector/blobs/sha256:" + sha(b"model bytes")}
    h.move_tag(f, "current", info)
    assert len(calls) == 1                                    # "current" is a second tag, not a second upload


def test_oci_publish_retries(tmp_path, monkeypatch):
    monkeypatch.setattr(hubmod.time, "sleep", lambda _: None)
    f = tmp_path / "m"
    f.write_bytes(b"x")
    tries = []

    def flaky(**kw):
        tries.append(1)
        if len(tries) < 3:
            raise RuntimeError("412 manifest changed")
    hubmod.OciHub("a/b", None, "https://registry.hippius.com", upload=flaky).publish(f, "v1")
    assert len(tries) == 3


def jwt(exp):
    part = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")  # noqa: E731
    return f"{part({'alg': 'RS256'})}.{part({'exp': exp})}.sig"


def test_pull_token_is_anonymous_and_cached():
    urls = []
    tok = jwt(int(time.time()) + 1800)
    h = hubmod.OciHub("opencorn/cornhole-bag-point-detector", "push-secret", "https://registry.hippius.com",
                      fetch=lambda url: urls.append(url) or {"token": tok})
    a, b = h.pull_token(), h.pull_token()
    assert a == b and a["token"] == tok and a["expires_at"] > time.time() + 1700
    assert urls == ["https://registry.hippius.com/service/token?service=harbor-registry"
                    "&scope=repository:opencorn/cornhole-bag-point-detector:pull"]   # fetched once, no credentials passed


def test_install_info(store):
    fetched = []
    h = hubmod.OciHub("opencorn/cornhole-bag-point-detector", None, "https://registry.hippius.com",
                      fetch=lambda url: fetched.append(url) or {"token": "t", "expires_in": 300})
    cur = {"version": "v3", "sha256": "ab", "size": 46976,
           "hub": {"repo": "opencorn/cornhole-bag-point-detector", "tag": "v3", "digest": "sha256:ab", "url": "https://u"}}
    info = hubmod.install_info(cur, h)
    assert info["version"] == "v3" and info["url"] == "https://u" and info["size"] == 46976
    assert info["token"] == "t" and len(fetched) == 1       # the registry wants a pull token, even public
    h.camera_needs_token = False
    assert hubmod.install_info(cur, h)["token"] is None
    assert hubmod.install_info({"version": "v3", "hub": None}, h) is None


# ---------------------------------------------------------------- HF backend (huggingface_hub)

class FakeApi:
    def __init__(self):
        self.tags, self.commits = {}, 0

    def create_repo(self, repo_id, exist_ok):
        pass

    def upload_file(self, **kw):
        self.commits += 1
        return SimpleNamespace(oid=f"c{self.commits}")

    def delete_tag(self, repo_id, tag):
        if tag not in self.tags:
            raise KeyError(tag)
        del self.tags[tag]

    def create_tag(self, repo_id, tag, revision):
        assert tag not in self.tags
        self.tags[tag] = revision


def test_hf_publish_tags_commit_and_moves_current(tmp_path):
    f = tmp_path / "m"
    f.write_bytes(b"x")
    api = FakeApi()
    h = hubmod.HfHub("opencorn/cornhole-bag-point-detector", None, "https://hub.example", api=api)
    v1 = h.publish(f, "v1")
    h.move_tag(f, "current", v1)
    v2 = h.publish(f, "v2")
    h.move_tag(f, "current", v2)
    assert api.tags == {"v1": "c1", "v2": "c2", "current": "c2"}
    assert v2["url"] == "https://hub.example/opencorn/cornhole-bag-point-detector/resolve/c2/model_vela.tflite"
    assert h.pull_token() is None


# ---------------------------------------------------------------- versions, current, rollback

def test_next_version(store):
    assert models.next_version(store) == "v1"
    put_model(store, "v2")
    assert models.next_version(store) == "v3"
    store.put_json(settings.CURRENT_KEY, {"version": "v5"})   # seeded from the Mac, no models/ yet
    assert models.next_version(store) == "v6"


def test_set_current_tags_hub_and_writes_current_model(store):
    hub = FakeHub()
    put_model(store, "v1", b"one")
    put_model(store, "v2", b"two")
    models.set_current(store, hub, "v1")
    cur = models.set_current(store, hub, "v2")
    assert hub.tags == {"v1": sha(b"one"), "v2": sha(b"two"), "current": sha(b"two")}
    assert cur["version"] == "v2" and cur["sha256"] == sha(b"two") and cur["size"] == 3
    assert cur["hub"]["tag"] == "v2" and cur["hub"]["digest"] == "sha256:" + sha(b"two")
    assert cur["history"] == ["v1"]
    assert store.get_json(settings.CURRENT_KEY) == cur
    assert store.get_json(models.report_key("v2"))["hub"]["tag"] == "v2"


def test_publish_pending_finishes_seeded_model(store):
    hub = FakeHub()
    put_model(store, "v5", b"five")
    store.put_json(settings.CURRENT_KEY, {"version": "v5", "sha256": sha(b"five"), "size": 4, "hub": None,
                                          "history": []})
    assert models.publish_pending(store, hub) == ["v5"]
    assert hub.tags == {"v5": sha(b"five"), "current": sha(b"five")}
    assert store.get_json(settings.CURRENT_KEY)["hub"]["url"].endswith(sha(b"five"))
    assert models.publish_pending(store, hub) == []          # nothing left to do


def test_publish_pending_survives_hub_outage(store):
    put_model(store, "v1")
    assert models.publish_pending(store, FakeHub(fail=True)) == []
    assert "hub is down" in store.get_json(models.report_key("v1"))["hub_error"]
    assert models.publish_pending(store, FakeHub()) == ["v1"]
    assert "hub_error" not in store.get_json(models.report_key("v1"))


def pending(frm, to_version=None, reason="device", device=None, error=None):
    """As cloud/api state.request_rollback writes it."""
    return {"status": "pending", "reason": reason, "from_version": frm, "to_version": to_version, "device": device,
            "error": error, "requested_at": "2026-11-29T01:00:00Z", "applied_at": None, "result": None}


def test_rollback_after_failed_install(store):
    hub = FakeHub()
    for v in ("v1", "v2", "v3"):
        put_model(store, v, v.encode())
        models.set_current(store, hub, v)
    assert store.get_json(settings.CURRENT_KEY)["history"] == ["v1", "v2"]
    store.put_json(settings.ROLLBACK_KEY, pending("v3", reason="device", device="boardcam", error="flash failed"))
    req = models.handle_rollback(store, hub)
    assert req["status"] == "done" and req["result"] == "ok" and req["to_version"] == "v2" and req["applied_at"]
    cur = store.get_json(settings.CURRENT_KEY)
    assert cur["version"] == "v2" and cur["history"] == ["v1"]
    assert hub.tags["current"] == sha(b"v2")
    assert store.get_json(models.report_key("v3"))["rolled_back"] is True
    assert models.handle_rollback(store, hub) is None          # handled once only


def test_rollback_to_chosen_version_and_stale_request(store):
    hub = FakeHub()
    for v in ("v1", "v2", "v3"):
        put_model(store, v, v.encode())
        models.set_current(store, hub, v)
    store.put_json(settings.ROLLBACK_KEY, pending("v3", to_version="v1", reason="portal"))
    assert models.handle_rollback(store, hub)["to_version"] == "v1"
    assert store.get_json(settings.CURRENT_KEY)["version"] == "v1"
    assert hub.tags["current"] == sha(b"v1")
    store.put_json(settings.ROLLBACK_KEY, pending("v3", reason="device"))
    req = models.handle_rollback(store, hub)
    assert req["status"] == "done" and req["result"].startswith("stale")
    assert store.get_json(settings.CURRENT_KEY)["version"] == "v1"  # unchanged


def test_rollback_with_nothing_earlier_fails_safely(store):
    hub = FakeHub()
    put_model(store, "v1")
    models.set_current(store, hub, "v1")
    store.put_json(settings.ROLLBACK_KEY, pending("v1"))
    assert models.handle_rollback(store, hub)["status"] == "failed"
    assert store.get_json(settings.CURRENT_KEY)["version"] == "v1"


def test_rollback_waits_while_hub_is_down(store):
    hub = FakeHub()
    for v in ("v1", "v2"):
        put_model(store, v, v.encode())
        models.set_current(store, hub, v)
    store.put_json(settings.ROLLBACK_KEY, pending("v2"))
    assert models.handle_rollback(store, FakeHub(fail=True)) is None
    assert store.get_json(settings.ROLLBACK_KEY)["status"] == "pending"      # tried again next pass
    assert models.handle_rollback(store, hub)["to_version"] == "v1"


def test_current_model_token_url_only_when_needed(store):
    h = hubmod.OciHub("opencorn/cornhole-bag-point-detector", None, "https://registry.hippius.com",
                      upload=lambda **kw: None, http=fake_registry)
    put_model(store, "v1", b"one")
    cur = models.set_current(store, h, "v1")
    assert cur["hub"]["url"] == "https://registry.hippius.com/v2/opencorn/cornhole-bag-point-detector/blobs/sha256:" + sha(b"one")
    assert cur["hub"]["token_url"] == h.token_url()          # the registry wants a pull token
    h.camera_needs_token = False
    assert models.set_current(store, h, "v1")["hub"]["token_url"] is None


def test_default_backend_is_hippius_registry(monkeypatch):
    from opencorn_pipeline.settings import Settings
    s = Settings.from_env({})
    assert s.hub_backend == "oci" and s.hub_registry == "https://registry.hippius.com"
    assert s.repo_id == "opencorn/cornhole-bag-point-detector"


def test_oci_token_already_a_header_is_kept():
    h = hubmod.OciHub("a/b", "Bearer x", "https://registry.hippius.com")
    assert h.token == "Bearer x"


def test_hf_backend_current_model_and_rollback(store):
    api = FakeApi()
    h = hubmod.HfHub("opencorn/cornhole-bag-point-detector", None, "https://hub.hippius.com", api=api)
    put_model(store, "v1", b"one")
    put_model(store, "v2", b"two")
    models.set_current(store, h, "v1")
    cur = models.set_current(store, h, "v2")
    assert api.commits == 2                                   # moving `current` uploads nothing
    assert api.tags == {"v1": "c1", "v2": "c2", "current": "c2"}
    assert cur["hub"]["commit"] == "c2" and cur["hub"]["token_url"] is None
    assert cur["hub"]["url"] == "https://hub.hippius.com/opencorn/cornhole-bag-point-detector/resolve/c2/model_vela.tflite"
    store.put_json(settings.ROLLBACK_KEY, pending("v2"))
    models.handle_rollback(store, h)
    assert api.tags["current"] == "c1" and api.commits == 2
    assert store.get_json(settings.CURRENT_KEY)["hub"]["url"].endswith("/resolve/c1/model_vela.tflite")


def test_oci_move_tag_retags_the_existing_manifest():
    calls = []
    manifest = b'{"schemaVersion": 2, "layers": []}'
    entries = [{"digest": "sha256:aa", "tags": [{"name": "v5"}]}, {"digest": "sha256:old", "tags": None}]

    def http(method, url, headers, body):
        calls.append((method, url.split("/v2/")[-1] if "/v2/" in url else url.split("?")[0], body))
        if "/service/token" in url:
            assert headers["Authorization"] == "Basic push-secret" and "pull,push" in url
            return 200, {}, b'{"token": "push-tok"}'
        if "/api/v2.0/" in url:
            assert headers["Authorization"] == "Basic push-secret"
            return (200, {}, json.dumps(entries).encode()) if method == "GET" else (200, {}, b"")
        assert headers["Authorization"] == "Bearer push-tok"
        if method == "GET":
            return 200, {"Content-Type": "application/vnd.oci.image.manifest.v1+json"}, manifest
        assert headers["Content-Type"] == "application/vnd.oci.image.manifest.v1+json"
        return 201, {}, b""
    uploads = []
    h = hubmod.OciHub("opencorn/cornhole-bag-point-detector", "push-secret", "https://registry.hippius.com",
                      upload=lambda **kw: uploads.append(kw), http=http)
    info = {"repo": "opencorn/cornhole-bag-point-detector", "tag": "v5", "digest": "sha256:ab", "url": "https://u"}
    got = h.move_tag("/nonexistent", "current", info)
    assert got == {**info, "tag": "current"} and uploads == []  # never uploaded again
    methods = [c[0] for c in calls]
    assert methods == ["GET", "GET", "PUT", "GET", "DELETE"]
    assert calls[1][1].endswith("manifests/v5") and calls[2][1].endswith("manifests/current") and calls[2][2] == manifest
    assert calls[4][1].endswith("artifacts/sha256:old")  # only the untagged entry goes


def test_oci_move_tag_refused_raises_and_never_uploads(tmp_path):
    uploads = []
    h = hubmod.OciHub("opencorn/x", "s", "https://registry.hippius.com", upload=lambda **kw: uploads.append(kw),
                      http=lambda *a: (500, {}, b""))
    with pytest.raises(RuntimeError):
        h.move_tag(tmp_path / "m.tflite", "current", {"repo": "opencorn/x", "tag": "v5", "digest": "sha256:ab",
                                                      "url": "https://u"})
    assert uploads == []
