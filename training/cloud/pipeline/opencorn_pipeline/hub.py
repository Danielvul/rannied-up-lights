"""Publish models to Hippius Hub, and say how a camera downloads one with plain HTTPS GETs.

Two ways to publish, picked by HUB_BACKEND (README "Hippius Hub" says why there are two):

  "oci" (default): the hippius_hub package, `upload_file(..., revision="v7")`, onto registry.hippius.com, with
        a per-project Hub key (role push-delete, made with `hippius-hub registry keys create`). HUB_TOKEN is
        base64("<robot login>:<secret>"); it is sent as HTTP Basic auth. That key works only inside the
        namespace, so the account's console token never goes on the VM. The file becomes one plain OCI blob
        (under 256 MiB nothing is chunked) whose digest is the file's own sha256, so the camera's URL is
            https://registry.hippius.com/v2/<ns>/<repo>/blobs/sha256:<sha256 of the file>
        Even for a public namespace that GET needs a pull token (checked 2026-11-30: 401 without, 200 with).
        The token endpoint hands one out anonymously, so the VM fetches it and gives it to the camera.

  "hf": the huggingface_hub package pointed at https://hub.hippius.com, the Hub's Hugging Face API. It only
        accepts the account's console token (it refused a per-project key, 2026-11-30), so it isn't used.
        Tags are git tags on the commit; the camera's URL is
            https://hub.hippius.com/<ns>/<repo>/resolve/<commit>/model_vela.tflite

Moving tag `current`: "oci" uploads the same file again under it; "hf" re-tags the version's commit.
"""

import base64
import hashlib
import json
import time
import urllib.error
import urllib.parse
import urllib.request

from . import settings

TRIES = 3


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _jwt_exp(token):
    """The 'exp' claim of a JWT, or None."""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        exp = json.loads(base64.urlsafe_b64decode(payload)).get("exp")
        return float(exp) if isinstance(exp, (int, float)) else None
    except (IndexError, ValueError, AttributeError):
        return None


def _retry(fn):
    for attempt in range(TRIES):
        try:
            return fn()
        except Exception:  # noqa: BLE001  (a racing manifest write, a 5xx...)
            if attempt == TRIES - 1:
                raise
            time.sleep(5 * (attempt + 1))


def _http(method, url, headers, body):
    """One HTTPS call (https only): (status, headers, body)."""
    if not url.startswith("https://"):
        raise ValueError("https only")
    req = urllib.request.Request(url, data=body, method=method, headers={"User-Agent": "opencorn-pipeline", **headers})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:  # noqa: S310
            return r.status, dict(r.headers), r.read(1 << 20)
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers or {}), e.read(1 << 16)


class OciHub:
    backend = "oci"
    camera_needs_token = True  # the registry wants a (free, anonymous) pull token even for a public repo

    def __init__(self, repo_id, token, registry, upload=None, fetch=None, http=None):
        self.repo_id = repo_id
        self._http = http or _http     # injectable for tests: (method, url, headers, body) -> (status, headers, body)
        if token and not token.startswith(("Basic ", "Bearer ")):
            token = "Basic " + token  # HUB_TOKEN is base64("<robot login>:<secret>")
        self.token = token or None
        self.registry = registry.rstrip("/")
        self._upload = upload          # injectable for tests; else hippius_hub.upload_file
        self._fetch = fetch or _get_json
        self._pull = None              # (token, expires_at)

    def blob_url(self, digest):
        return f"{self.registry}/v2/{self.repo_id}/blobs/{digest}"

    def token_url(self):
        scope = urllib.parse.quote(f"repository:{self.repo_id}:pull", safe=":/")
        return f"{self.registry}/service/token?service=harbor-registry&scope={scope}"

    def publish(self, path, tag):
        """Upload model_vela.tflite as revision `tag`. Returns the hub fields of report.json."""
        upload = self._upload
        if upload is None:
            from hippius_hub import upload_file as upload  # noqa: PLC0415  (only on the VM)
        endpoint = None if self.registry == "https://registry.hippius.com" else self.registry
        _retry(lambda: upload(path_or_fileobj=str(path), path_in_repo=settings.MODEL_FILE,
                              repo_id=self.repo_id, revision=tag, token=self.token, endpoint=endpoint))
        digest = "sha256:" + sha256_file(path)
        return {"repo": self.repo_id, "tag": tag, "digest": digest, "url": self.blob_url(digest)}

    MANIFEST_TYPES = ("application/vnd.oci.image.manifest.v1+json, "
                      "application/vnd.docker.distribution.manifest.v2+json")

    def move_tag(self, path, tag, info):
        """Point another tag (`current`) at an already-published version: the registry gets that version's own
        manifest under the new tag, so both tags name the same entry. Never by uploading the file again: that
        makes a new entry each move and leaves the old one untagged, and the Hub page lists every one of them as
        "current". If the registry refuses, this raises and the caller tries again later (as when the Hub is
        down). Then any untagged entries left from before are deleted, so there is only ever one "current"."""
        out = self._retag(info["tag"], tag, info)
        try:
            gone = self.prune_untagged()
            if gone:
                print(f"deleted {len(gone)} untagged registry entr{'y' if len(gone) == 1 else 'ies'}", flush=True)
        except Exception as e:  # noqa: BLE001  (tidying only: never fails the move)
            print(f"untagged entries not cleaned up: {e}", flush=True)
        return out

    def prune_untagged(self):
        """Delete the repo's untagged entries (Harbor's API; the per-project key may delete). Their files stay
        wherever a tagged entry still uses them. Returns the digests deleted."""
        project, repo = self.repo_id.split("/", 1)
        base = (f"{self.registry}/api/v2.0/projects/{project}/repositories/"
                f"{urllib.parse.quote(repo, safe='')}/artifacts")
        auth = {"Authorization": self.token} if self.token else {}
        entries, page = [], 1
        while True:
            status, _, body = self._http("GET", f"{base}?with_tag=true&page_size=100&page={page}", auth, None)
            if status != 200:
                raise RuntimeError(f"list entries: HTTP {status}")
            batch = json.loads(body)
            entries += batch
            if len(batch) < 100:
                break
            page += 1
        gone = []
        for a in entries:
            if a.get("tags"):
                continue
            status, _, _ = self._http("DELETE", f"{base}/{a['digest']}", auth, None)
            if status not in (200, 202, 204):
                raise RuntimeError(f"delete {a['digest'][:19]}: HTTP {status}")
            gone.append(a["digest"])
        return gone

    def _retag(self, src, tag, info):
        scope = urllib.parse.quote(f"repository:{self.repo_id}:pull,push", safe=":/,")
        status, _, body = self._http("GET", f"{self.registry}/service/token?service=harbor-registry&scope={scope}",
                                     {"Authorization": self.token} if self.token else {}, None)
        if status != 200:
            raise RuntimeError(f"push token: HTTP {status}")
        answer = json.loads(body)
        bearer = {"Authorization": "Bearer " + (answer.get("token") or answer.get("access_token"))}
        url = f"{self.registry}/v2/{self.repo_id}/manifests/"
        status, headers, manifest = self._http("GET", url + src, {**bearer, "Accept": self.MANIFEST_TYPES}, None)
        if status != 200:
            raise RuntimeError(f"manifest of {src}: HTTP {status}")
        ctype = {k.lower(): v for k, v in headers.items()}.get("content-type", "application/vnd.oci.image.manifest.v1+json")
        status, _, _ = self._http("PUT", url + tag, {**bearer, "Content-Type": ctype}, manifest)
        if status not in (200, 201):
            raise RuntimeError(f"tag {tag}: HTTP {status}")
        return {**info, "tag": tag}

    def pull_token(self):
        """{"token", "expires_at"}: a pull token from the registry's token endpoint, reused until a minute
        before it runs out. Not needed while the namespace is public (a plain GET works); kept for the day
        it isn't, but untested then: a private repo's token needs credentials this doesn't send."""
        now = time.time()
        if self._pull and self._pull[1] - 60 > now:
            return {"token": self._pull[0], "expires_at": int(self._pull[1])}
        answer = self._fetch(self.token_url())
        token = answer.get("token") or answer.get("access_token")
        if not token:
            raise RuntimeError("token endpoint gave no token")
        exp = _jwt_exp(token) or (now + float(answer.get("expires_in") or 300))
        self._pull = (token, exp)
        return {"token": token, "expires_at": int(exp)}


class HfHub:
    backend = "hf"
    camera_needs_token = False

    def __init__(self, repo_id, token, endpoint, api=None):
        if not endpoint and api is None:
            raise ValueError("HUB_BACKEND=hf needs HUB_ENDPOINT")
        self.repo_id = repo_id
        self.endpoint = (endpoint or "").rstrip("/")
        if api is None:
            from huggingface_hub import HfApi  # noqa: PLC0415  (only on the VM)
            api = HfApi(endpoint=self.endpoint, token=token)
        self.api = api

    def publish(self, path, tag):
        self.api.create_repo(self.repo_id, exist_ok=True)
        info = _retry(lambda: self.api.upload_file(path_or_fileobj=str(path), path_in_repo=settings.MODEL_FILE,
                                                   repo_id=self.repo_id, commit_message=f"model {tag}"))
        commit = info.oid
        out = {"repo": self.repo_id, "tag": tag, "digest": "sha256:" + sha256_file(path), "commit": commit,
               "url": f"{self.endpoint}/{self.repo_id}/resolve/{commit}/{settings.MODEL_FILE}"}
        self.move_tag(path, tag, out)  # a git tag can't be moved: delete it, then make it on this commit
        return out

    def move_tag(self, path, tag, info):
        """Point another tag (`current`) at the commit a version tag is on. No upload."""
        try:
            self.api.delete_tag(self.repo_id, tag=tag)
        except Exception:  # noqa: BLE001  (not there yet)
            pass
        self.api.create_tag(self.repo_id, tag=tag, revision=info["commit"])
        return {**info, "tag": tag}

    def pull_token(self):
        return None  # public repos resolve without a token


def _get_json(url):
    """Plain anonymous GET (no credentials are ever sent to the token endpoint from here)."""
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "opencorn-pipeline"})
    with urllib.request.urlopen(req, timeout=15) as r:  # noqa: S310  (fixed https URL)
        return json.loads(r.read())


def from_settings(s):
    if s.hub_backend == "hf":
        return HfHub(s.repo_id, s.hub_token, s.hub_endpoint)
    return OciHub(s.repo_id, s.hub_token, s.hub_registry)


def install_info(current, hub):
    """What GET /status's "install" needs, from state/current_model.json:
    {version, sha256, size, url, token}. token is None when the URL needs none (a public namespace)."""
    if not current or not current.get("hub"):
        return None
    tok = hub.pull_token() if hub.camera_needs_token else None
    return {"version": current["version"], "sha256": current["sha256"], "size": current["size"],
            "url": current["hub"]["url"], "token": tok["token"] if tok else None,
            "token_expires_at": tok["expires_at"] if tok else None}
