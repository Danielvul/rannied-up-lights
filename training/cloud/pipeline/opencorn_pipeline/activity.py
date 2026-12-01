"""What the labeller and the trainer are doing right now, and the activity feed, for the portal's Live tab.

    state/activity/labeller.json   written only by the labelling service
    state/activity/trainer.json    written only by the training service
    state/events/YYYYMMDD/HHMMSS-mmm-<kind>-<random>.json   one small object per event, from any service

One writer per activity file, and events never overwrite each other, so nothing here needs a lock. All of it is
best effort: a failed write is printed and never stops labelling or training.
"""

import datetime as dt
import json
import secrets
import threading
import time

from . import settings

EVENTS = "state/events/"


def now():
    return dt.datetime.now(dt.timezone.utc)


def iso(t):
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def event(store, kind, **fields):
    t = now()
    key = f"{EVENTS}{t:%Y%m%d}/{t:%H%M%S}-{t.microsecond // 1000:03d}-{kind}-{secrets.token_hex(2)}.json"
    try:
        store.put_json(key, {"at": iso(t), "kind": kind, **fields})
    except Exception as e:  # noqa: BLE001
        print(f"event {kind} not written: {e}", flush=True)


class Activity:
    """state/activity/<part>.json. set() merges fields and writes at most every `every` seconds (force=True writes
    now); beat() rewrites it once a minute while idle, so the portal can tell the service is alive."""

    def __init__(self, store, part, every=3.0, clock=time.monotonic):
        self.store, self.key, self.every, self.clock = store, settings.ACTIVITY.format(part), every, clock
        self.data = {"part": part, "state": "starting", "since": iso(now())}
        self.written = None
        self.lock = threading.Lock()     # the labeller updates it from several threads
        self.wlock = threading.Lock()    # one S3 write at a time, newest last
        self.seq = self.wseq = 0

    def set(self, force=False, **fields):
        with self.lock:
            if "state" in fields and fields["state"] != self.data.get("state"):
                fields.setdefault("since", iso(now()))
                force = True
            if "stage" in fields and fields["stage"] != self.data.get("stage"):
                force = True  # a new stage shows at once; progress within a stage waits for the next write
            self.data.update(fields)
            due = force or self.written is None or self.clock() - self.written >= self.every
            snap = self._snapshot() if due else None
        if snap:
            self._write(*snap)

    def replace(self, **fields):
        """Start over with just these fields (keeps the part name and the daily totals)."""
        with self.lock:
            keep = {k: self.data[k] for k in ("part", "today") if k in self.data}
            self.data = {**keep, "since": iso(now()), **fields}
            snap = self._snapshot()
        self._write(*snap)

    def beat(self):
        with self.lock:
            snap = self._snapshot() if self.written is None or self.clock() - self.written >= 60 else None
        if snap:
            self._write(*snap)

    def _snapshot(self):
        """(sequence, copy of the data) to write; call holding self.lock."""
        self.data["updated_at"] = iso(now())
        self.written = self.clock()
        self.seq += 1
        return self.seq, json.loads(json.dumps(self.data))

    def _write(self, seq, data):
        """The slow S3 write, outside self.lock so labelling never waits on it. An older copy that comes after
        a newer one is skipped."""
        with self.wlock:
            if seq < self.wseq:
                return
            self.wseq = seq
            try:
                self.store.put_json(self.key, data)
            except Exception as e:  # noqa: BLE001
                print(f"activity {self.key} not written: {e}", flush=True)


class NoActivity:
    """Stands in when there's nowhere to report (tests, one-off runs)."""

    data = {}

    def set(self, force=False, **fields):
        pass

    def replace(self, **fields):
        pass

    def beat(self):
        pass
