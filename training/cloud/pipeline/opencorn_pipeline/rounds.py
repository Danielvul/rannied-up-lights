"""Which training rounds are due, and whether their clips are labelled yet.

The device API (cloud/api, state.py) keeps one file per round:
    state/rounds/<NNNN>.json  {"round", "goal", "round_size", "clips": ["<device>/<clip_id>", ...],
                               "status": "collecting" | "ready", "opened_at", "closed_at"}
and sets status "ready" (and progress.training true) when the bar fills. From there this side moves it on:
    "training"  + training_started_at          while we train (left there if the worker dies: retried)
    "done"      + result {version, better, reason, at}
    "failed"    + error                        not retried; set status back to "ready" to retry
"""

import re

from . import models, settings

OPEN = ("ready", "training")


def round_key(n):
    return f"{settings.ROUNDS}{n:04d}.json"


def open_requests(store):
    """Rounds waiting to be trained, lowest first."""
    reqs = []
    for key, _ in store.keys(settings.ROUNDS):
        m = re.search(r"/(\d+)\.json$", key)
        if not m:
            continue
        rf = store.get_json(key, {}) or {}
        if rf.get("status") in OPEN:
            reqs.append({**rf, "round": int(rf.get("round") or m.group(1))})
    return sorted(reqs, key=lambda r: r["round"])


def mark(store, n, **fields):
    """Update our fields in a round's file."""
    return store.update_json(round_key(n), fields)


def finish(store, n, result):
    """Close a round: done or failed, with its result."""
    if result.get("error"):
        return mark(store, n, status="failed", error=result["error"], finished_at=models.now())
    return mark(store, n, status="done", finished_at=models.now(),
                result={k: result.get(k) for k in ("version", "better", "reason", "at")})


def clip_prefix(c):
    """'boardcam/20261129-...' or 'clips/boardcam/20261129-.../' -> 'clips/boardcam/20261129-.../'."""
    c = c.strip("/")
    if not c.startswith(settings.CLIPS.rstrip("/") + "/"):
        c = settings.CLIPS + c
    return c + "/"


def clip_state(store):
    """{clip prefix: labelled?} for every uploaded clip that has been unpacked (has meta.json)."""
    metas, boxed = set(), set()
    for key, _ in store.keys(settings.CLIPS):
        parts = key.split("/")
        if len(parts) == 4 and parts[3] in ("meta.json", "boxes.json"):
            (metas if parts[3] == "meta.json" else boxed).add("/".join(parts[:3]) + "/")
    return {p: p in boxed for p in metas}


def ready(store, req):
    """(ready, still-unlabelled clips) for one round. A clip not unpacked yet counts as unlabelled."""
    state = clip_state(store)
    if req.get("clips"):
        wanted = [clip_prefix(c) for c in req["clips"]]
        missing = [c for c in wanted if not state.get(c)]
    else:
        missing = [c for c, labelled in state.items() if not labelled]
    return not missing, sorted(missing)
