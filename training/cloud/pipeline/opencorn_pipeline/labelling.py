"""Label uploaded clips: two cheap private labellers vote on every frame, the decider settles disagreements.

The prompt, reply parsing, image upscaling and the 30 s timeout with retries are autobox.py's own (its
Boxer class and CAMERA_NOTES["opencorn"]); the voting rule is the viewer's. This file only adds the
decider and reads/writes S3. autobox.py itself is unchanged.

boxes.json is written in the dataset format (training/dataset/*/*/boxes.json), so labels.py and
train_fomo.py read it as they read the Mac's recordings:
    source "none"   both labellers saw nothing                        -> trusted, no bag
    source "agree"  both boxed a bag in the same place (first one's box kept) -> trusted
    source "agree"/"none" with "decided_by": they disagreed and the decider answered -> trusted
    source "unsure" they disagreed and the decider failed too          -> left out of training
    source "error"  a labeller failed even after retries               -> left out of training
"""

import argparse
import asyncio
import concurrent.futures as cf
import threading
import traceback
import base64
import json
import os
import re
import time

import cv2
import numpy as np

from . import rounds, settings  # noqa: F401  (settings puts training/ on sys.path)
from .activity import NoActivity, event, iso, now  # noqa: E402
import autobox  # noqa: E402

TARGET = "cornhole bean bag"
CAMERA = "opencorn"          # picks CAMERA_NOTES["opencorn"]: only a bag in the white paper counts
EFFORT = {"glm-5.3-flash-tee": "low"}  # as viewer.Recorder.EFFORT: 2.5 s a reply instead of 11, as accurate
FRAMES_IN_FLIGHT = 16        # as viewer.Recorder.CONCURRENCY
TRIES = 3                    # whole-request attempts per frame, on top of the client's own retries
AGREE_IOU = 0.3              # as the viewer: boxes overlapping this much are "the same place"
CLIPS_AT_ONCE = 3            # clips labelled side by side (each with its own FRAMES_IN_FLIGHT)
GIVE_UP_AFTER = 3            # passes over a clip whose every frame failed before writing it anyway


def prompt():
    return autobox.target_prompt(TARGET, autobox.camera_note(CAMERA))


def make_boxer(model):
    """Claude models (the decider, Fable): FableBoxer. Others: autobox's Boxer on SayGM's OpenAI-compatible API,
    30 s timeout, 6 client retries."""
    if model.startswith("claude-"):
        return FableBoxer(model)
    return autobox.Boxer(argparse.Namespace(model=model, upscale=2, concurrency=64,
                                            reasoning_effort=EFFORT.get(model)))


def to_pixels(bags, w, h):
    """autobox's reply boxes (0-1000 of the image) -> [x1, y1, x2, y2] in the frame's pixels, as Boxer does."""
    boxes = []
    for b in bags:
        x1, x2 = sorted((b["x1"] * w / 1000, b["x2"] * w / 1000))
        y1, y2 = sorted((b["y1"] * h / 1000, b["y2"] * h / 1000))
        x1, y1 = max(0, round(x1)), max(0, round(y1))
        x2, y2 = min(w, round(x2)), min(h, round(y2))
        if x2 - x1 >= 2 and y2 - y1 >= 2:
            boxes.append([x1, y1, x2, y2])
    return boxes


class FableBoxer:
    """Claude models on SayGM answer only on the Messages API (POST /v1/messages, x-api-key), not on the
    OpenAI-compatible endpoint autobox uses. Same picture (2x upscale, JPEG 92), prompt + JSON_HINT and reply
    parsing as autobox.Boxer, and as the Fable check that matched the hand labels (271/272 bags found)."""

    def __init__(self, model, upscale=2, concurrency=16, client=None):
        self.model = model
        self.upscale = upscale
        self.sem = asyncio.Semaphore(concurrency)
        if client is None:
            import anthropic  # noqa: PLC0415  (only where the decider runs)
            base = os.environ.get("SAYGM_BASE_URL", autobox.DEFAULT_BASE_URL).rstrip("/")
            base = base[:-3] if base.endswith("/v1") else base  # the SDK adds /v1/messages itself
            client = anthropic.AsyncAnthropic(api_key=autobox.saygm_key(), base_url=base,
                                              max_retries=6, timeout=120)  # Fable is slower than the labellers
        self.client = client

    async def box_frame(self, frame, prompt, retry_parse=True):
        h, w = frame.shape[:2]
        big = cv2.resize(frame, (w * self.upscale, h * self.upscale), interpolation=cv2.INTER_CUBIC)
        jpeg = base64.b64encode(cv2.imencode(".jpg", big, [cv2.IMWRITE_JPEG_QUALITY, 92])[1]).decode()
        async with self.sem:
            reply = await self.client.messages.create(
                model=self.model, max_tokens=4096,
                messages=[{"role": "user", "content": [
                    {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": jpeg}},
                    {"type": "text", "text": prompt + autobox.JSON_HINT}]}])
        if reply.stop_reason == "max_tokens":
            raise RuntimeError("reply was cut off")
        text = "".join(b.text for b in reply.content if b.type == "text")
        try:
            bags = autobox.parse_bags(text)
        except (ValueError, KeyError, AttributeError) as e:
            if retry_parse:
                return await self.box_frame(frame, prompt, retry_parse=False)
            raise ValueError(f"unreadable reply: {e}")
        return to_pixels(bags, w, h)


def short(model):
    """Vote key, as the viewer writes them: "qwen", "glm", "claude"..."""
    m = re.match(r"[a-z]+", model.lower())
    return m.group(0) if m else model


def vote(a, b):
    """The viewer's rule for two labellers' boxes: (boxes, verdict)."""
    if not a and not b:
        return [], "none"
    if a and b and max(autobox.iou(x, y) for x in a for y in b) > AGREE_IOU:
        return a, "agree"
    return None, "unsure"


async def ask(boxer, img, text, tries=TRIES):
    """One model's boxes for one frame; retries the whole request on a stall, a bad reply or a 5xx."""
    for attempt in range(tries):
        try:
            return await boxer.box_frame(img, text)
        except Exception:  # noqa: BLE001  (openai errors, timeouts, unreadable replies)
            if attempt == tries - 1:
                raise
            await asyncio.sleep(2 * (attempt + 1))


async def label_frame(img, labellers, decider, text):
    """One frame's boxes.json entry (without "file")."""
    t = time.time()
    votes = await asyncio.gather(*(ask(b, img, text) for b in labellers), return_exceptions=True)
    names = [short(b.model) for b in labellers]
    entry = {"motion": None,
             "votes": {n: (None if isinstance(v, Exception) else v) for n, v in zip(names, votes)}}
    errs = [f"{n}: {type(v).__name__}: {str(v)[:100]}" for n, v in zip(names, votes) if isinstance(v, Exception)]
    if errs:
        entry.update(boxes=None, source="error", error="; ".join(errs))
    else:
        boxes, verdict = vote(*votes)
        if verdict == "unsure" and decider is not None:
            try:
                d = await ask(decider, img, text)
                entry["votes"][short(decider.model)] = d
                boxes, verdict = d, ("agree" if d else "none")
                entry["decided_by"] = decider.model
            except Exception as e:  # noqa: BLE001
                entry["error"] = f"decider: {type(e).__name__}: {str(e)[:100]}"
        entry.update(boxes=boxes, source=verdict)
    entry["latency"] = round(time.time() - t, 1)
    return entry


async def label_images(images, labellers, decider, text=None, on_frame=None):
    """images: [(file name, BGR image)]. Returns the boxes.json dict. on_frame(entry) after each frame."""
    text = text or prompt()
    sem = asyncio.Semaphore(FRAMES_IN_FLIGHT)

    async def one(img):
        async with sem:
            entry = await label_frame(img, labellers, decider, text)
        if on_frame:
            on_frame(entry)
        return entry

    entries = await asyncio.gather(*(one(img) for _, img in images))
    model = " + ".join(b.model for b in labellers)
    if decider is not None:
        model += f" (decider {decider.model})"
    return {"model": model, "target": TARGET,
            "frames": [{"file": name, **e} for (name, _), e in zip(images, entries)]}


# ---------------------------------------------------------------- S3

def pending_clips(store):
    """Clip prefixes (clips/<device>/<clip_id>/) that have meta.json but no boxes.json yet."""
    return sorted(p for p, labelled in rounds.clip_state(store).items() if not labelled)


def clip_frames(store, prefix):
    """[(file, BGR image)] in frame order. Uses meta.json's list, else every NNN.jpg."""
    meta = store.get_json(prefix + "meta.json", {}) or {}
    files = [f["file"] for f in meta.get("frames", []) if isinstance(f, dict) and f.get("file")]
    if not files:
        files = sorted(k.rsplit("/", 1)[1] for k, _ in store.keys(prefix) if re.search(r"/\d{3}\.jpg$", k))
    out = []
    for name in files:
        raw = store.get_bytes(prefix + name)
        img = cv2.imdecode(np.frombuffer(raw, np.uint8), cv2.IMREAD_COLOR) if raw else None
        if img is not None:
            out.append((name, img))
    return out


class Labeller:
    """Labels pending clips with the models in config.json, and counts clips that failed outright."""

    def __init__(self, store, config, make=make_boxer, activity=None, failures=None):
        self.store = store
        self.labeller_models = list(config["labellers"])
        self.decider_model = config.get("decider")
        self.make = make
        self.failures = {} if failures is None else failures
        self.activity = activity or NoActivity()
        self.lock = threading.Lock()
        self.working = {}  # clip ref -> {frames_done, frames_total, decided}: the clips being labelled now

    def show(self, **fields):
        """The labeller's activity: the first clip being worked on in clip/frames_*, all of them in `working`."""
        with self.lock:
            working = [{"clip": c, **w} for c, w in self.working.items()]
            first = working[0] if working else {}
            self.activity.set(working=working, clip=first.get("clip"), frames_total=first.get("frames_total"),
                              frames_done=first.get("frames_done"), decided=first.get("decided"), **fields)

    def label_clip(self, prefix):
        """Label one clip and write its boxes.json. Returns the dict, or None if it'll be retried."""
        images = clip_frames(self.store, prefix)
        if not images:
            return None  # frames not unpacked yet
        done, me = [], ref(prefix)
        with self.lock:
            self.working[me] = {"frames_total": len(images), "frames_done": 0, "decided": 0, "started_at": iso(now())}
        self.show(state="labelling", force=True)

        def on_frame(entry):
            done.append(entry)
            with self.lock:
                self.working[me].update(frames_done=len(done), decided=sum(1 for e in done if e.get("decided_by")))
            self.show()
        async def run():
            # fresh clients per clip, as the viewer does: an async client belongs to the event loop it was made
            # in, so they're made and closed inside this one
            labellers = [self.make(m) for m in self.labeller_models]
            decider = self.make(self.decider_model) if self.decider_model else None
            try:
                return await label_images(images, labellers, decider, on_frame=on_frame)
            finally:
                for b in labellers + [decider]:
                    close = getattr(getattr(b, "client", None), "close", None)
                    if close:
                        try:
                            await close()
                        except Exception:  # noqa: BLE001
                            pass
        try:
            out = asyncio.run(run())
        finally:
            with self.lock:
                self.working.pop(me, None)
        failed = sum(1 for f in out["frames"] if f["source"] == "error")
        if failed == len(out["frames"]):
            self.failures[prefix] = self.failures.get(prefix, 0) + 1
            if self.failures[prefix] < GIVE_UP_AFTER:
                return None  # SayGM is probably down: try the whole clip again next pass
            out["gave_up"] = True  # write it anyway, so a round isn't held up forever
        self.store.put_json(prefix + "boxes.json", out)
        self.failures.pop(prefix, None)
        return out

    def run(self, limit=None, at_once=CLIPS_AT_ONCE):
        """Label pending clips, oldest first, `at_once` side by side (one slow reply holds up only its own clip).
        Returns how many were written."""
        pending = pending_clips(self.store)
        todo = pending[:limit]
        left = list(pending)  # still to finish: the queue the portal shows (a clip leaves it once labelled)
        self.show(queue=[ref(p) for p in left[:500]], queue_size=len(left))

        def one(prefix):
            t = time.time()
            try:
                out = self.label_clip(prefix)
            except Exception:  # noqa: BLE001  (one clip's crash mustn't stop the others; it's tried next pass)
                traceback.print_exc()
                return 0
            if out is None:
                return 0  # not unpacked yet, or tried again next pass: still waiting, so it stays in the queue
            with self.lock:
                left.remove(prefix)
            self.show(queue=[ref(p) for p in left[:500]], queue_size=len(left))
            counts = {}
            for f in out["frames"]:
                counts[f["source"]] = counts.get(f["source"], 0) + 1
            print(f"labelled {prefix}: {json.dumps(counts)}", flush=True)
            self.report(prefix, out, counts, time.time() - t)
            return 1

        with cf.ThreadPoolExecutor(max(1, at_once)) as ex:
            done = sum(ex.map(one, todo))
        if not left:
            self.show(state="idle", force=True)
        return done

    def report(self, prefix, out, counts, secs):
        """The feed entry and the running totals for one labelled clip."""
        device, clip_id = ref(prefix).split("/")
        decided = sum(1 for f in out["frames"] if f.get("decided_by"))
        bags = sum(1 for f in out["frames"] if f.get("boxes"))
        row = {"device": device, "clip_id": clip_id, "frames": len(out["frames"]), "frames_with_bags": bags,
               "agree": counts.get("agree", 0), "none": counts.get("none", 0), "unsure": counts.get("unsure", 0),
               "errors": counts.get("error", 0), "decided": decided, "secs": round(secs, 1),
               "gave_up": bool(out.get("gave_up"))}
        event(self.store, "clip_labelled", **row)
        day = now().strftime("%Y-%m-%d")
        today = self.activity.data.get("today") or {}
        if today.get("day") != day:
            today = {"day": day, "clips": 0, "frames": 0, "decided": 0, "errors": 0}
        for k, v in (("clips", 1), ("frames", row["frames"]), ("decided", decided), ("errors", row["errors"])):
            today[k] += v
        with self.lock:
            recent = ([{**row, "at": iso(now())}] + list(self.activity.data.get("recent") or []))[:10]
            self.activity.set(today=today, recent=recent, last_clip_at=iso(now()), force=True)


def ref(prefix):
    """'clips/boardcam/20261129-.../' -> 'boardcam/20261129-...', the form the round files use."""
    return prefix.strip("/").split("/", 1)[1]
