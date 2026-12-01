"""models/<version>/ in S3, tag `current` on the Hub, state/current_model.json, and rollbacks.

Versions are "v1", "v2", ... and the same string is the Hub tag. state/current_model.json is
    {version, sha256, size, hub: {repo, tag, digest, url, token_url}, current_tag: "current",
     history: [older currents, newest last], updated_at}
hub.tag is the version's own tag (v<N>); tag `current` on the Hub points at the same file. token_url (not in
CONTRACT.md) is where anyone can GET a short-lived pull token for url; None when url needs none.

Rollback: the device API (a camera reported ok: false) or the portal writes (cloud/api state.py)
    state/rollback.json  {"status": "pending", "reason", "from_version", "to_version" (None = the one
                          before), "device", "error", "requested_at", "applied_at": None, "result": None}
We move `current` back to to_version, or else to the model that was current before from_version, then set
status "done" (or "failed"), applied_at and result. A request whose from_version is no longer current
changes nothing and is marked done with result "stale: ...". While it's pending the API offers no install.
"""

import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from . import hub as hubmod
from . import settings


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def number(version):
    m = re.fullmatch(r"v(\d+)", str(version or ""))
    return int(m.group(1)) if m else None


def versions(store):
    """Every vN under models/, oldest first."""
    found = set()
    for key, _ in store.keys(settings.MODELS):
        parts = key.split("/")
        if len(parts) >= 3 and number(parts[1]) is not None:
            found.add(parts[1])
    return sorted(found, key=number)


def next_version(store):
    current = store.get_json(settings.CURRENT_KEY) or {}
    taken = [number(v) for v in versions(store)] + [number(current.get("version")) or 0]
    return f"v{max(taken, default=0) + 1}"


def report_key(version):
    return f"{settings.MODELS}{version}/report.json"


def model_key(version, name=settings.MODEL_FILE):
    return f"{settings.MODELS}{version}/{name}"


def _download(store, version, tmp):
    path = Path(tmp) / settings.MODEL_FILE
    if not store.get_file(model_key(version), path):
        raise FileNotFoundError(f"{model_key(version)} is missing")
    return path


def set_current(store, hub, version, history=None):
    """Point tag `current` at version (publishing v<N> first if needed) and write state/current_model.json."""
    old = store.get_json(settings.CURRENT_KEY) or {}
    report = store.get_json(report_key(version)) or {}
    if not report.get("hub"):
        report = publish_version(store, hub, version)
    with tempfile.TemporaryDirectory() as tmp:
        path = _download(store, version, tmp)
        hub.move_tag(path, "current", report["hub"])
        sha, size = hubmod.sha256_file(path), path.stat().st_size
    if history is None:
        history = list(old.get("history", []))
        if old.get("version") and old["version"] != version:
            history.append(old["version"])
    info = report["hub"]
    current = {"version": version, "sha256": sha, "size": size,
               "hub": {"repo": info["repo"], "tag": info["tag"], "digest": info["digest"], "url": info["url"],
                       **({"commit": info["commit"]} if info.get("commit") else {}),
                       # where to get a pull token for url (anonymous GET), None if url needs none
                       "token_url": hub.token_url() if getattr(hub, "camera_needs_token", False) else None},
               "current_tag": "current", "history": history[-20:], "updated_at": now()}
    store.put_json(settings.CURRENT_KEY, current)
    return current


def publish_version(store, hub, version):
    """Tag v<N> on the Hub for a model in S3, and record it in its report.json."""
    report = store.get_json(report_key(version)) or {"version": version}
    with tempfile.TemporaryDirectory() as tmp:
        path = _download(store, version, tmp)
        report["hub"] = hub.publish(path, version)
        report.setdefault("sha256", hubmod.sha256_file(path))
        report.setdefault("size", path.stat().st_size)
    report.pop("hub_error", None)
    store.put_json(report_key(version), report)
    return report


def publish_pending(store, hub):
    """Publish any model whose Hub upload hasn't happened (failed earlier, or seeded from the Mac),
    and finish a current_model.json that has no Hub link yet. Returns the versions published."""
    done = []
    for v in versions(store):
        report = store.get_json(report_key(v))
        if report is None or report.get("hub"):
            continue
        if not store.exists(model_key(v)):
            continue
        try:
            publish_version(store, hub, v)
            done.append(v)
        except Exception as e:  # noqa: BLE001  (try again next pass)
            report["hub_error"] = f"{type(e).__name__}: {str(e)[:200]}"
            store.put_json(report_key(v), report)
    current = store.get_json(settings.CURRENT_KEY)
    if current and current.get("version") and not current.get("hub") and store.exists(model_key(current["version"])):
        try:
            set_current(store, hub, current["version"], history=current.get("history", []))
        except Exception as e:  # noqa: BLE001  (try again next pass)
            print(f"could not point current at {current['version']}: {e}", flush=True)
    return done


def handle_rollback(store, hub):
    """Act on a pending state/rollback.json once. Returns the updated request, or None if there's nothing to do."""
    req = store.get_json(settings.ROLLBACK_KEY)
    if not req or req.get("status") != "pending":
        return None

    def close(status, result, **extra):
        req.update(status=status, result=result, applied_at=now(), **extra)
        store.put_json(settings.ROLLBACK_KEY, req)
        return req

    current = store.get_json(settings.CURRENT_KEY) or {}
    frm = req.get("from_version") or current.get("version")
    if not current.get("version") or frm != current["version"]:
        return close("done", f"stale: current is {current.get('version')}, not {frm}")
    history = list(current.get("history", []))
    target = req.get("to_version")
    if not target:
        rolled = {v for v in versions(store) if (store.get_json(report_key(v)) or {}).get("rolled_back")}
        earlier = [v for v in history if v != frm and v not in rolled]
        target = earlier[-1] if earlier else (store.get_json(report_key(frm)) or {}).get("parent")
    if not target or target == frm or not store.exists(model_key(target)):
        return close("failed", f"no earlier model to go back to ({target})")
    if target in history:
        history = history[:len(history) - 1 - history[::-1].index(target)]  # drop it and everything after
    try:
        set_current(store, hub, target, history=history)
    except Exception as e:  # noqa: BLE001  (Hub down: stays pending, tried again next pass)
        print(f"rollback to {target} failed for now: {e}", flush=True)
        return None
    report = store.get_json(report_key(frm))
    if report is not None:
        report.update(rolled_back=True, rolled_back_at=now(), rollback_reason=req.get("reason"))
        store.put_json(report_key(frm), report)
    return close("done", "ok", to_version=target)
