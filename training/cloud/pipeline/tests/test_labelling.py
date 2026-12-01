import asyncio

import pytest

import autobox
import labels
from conftest import FakeBoxer, put_clip
from opencorn_pipeline import labelling

BAG = [[10, 10, 20, 20]]
NEAR = [[11, 11, 21, 21]]   # same place
ELSEWHERE = [[0, 0, 4, 4]]


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    async def instant(_):
        return None
    monkeypatch.setattr(labelling.asyncio, "sleep", instant)


def run(images, labellers, decider):
    return asyncio.run(labelling.label_images(images, labellers, decider))


def imgs(n):
    import cv2
    import numpy as np
    from conftest import frame
    return [(f"{i:03d}.jpg", cv2.imdecode(np.frombuffer(frame(i), np.uint8), cv2.IMREAD_COLOR)) for i in range(n)]


def test_vote_rule_matches_viewer():
    assert labelling.vote([], []) == ([], "none")
    assert labelling.vote(BAG, NEAR) == (BAG, "agree")        # first labeller's box is kept
    assert labelling.vote(BAG, ELSEWHERE) == (None, "unsure")
    assert labelling.vote(BAG, []) == (None, "unsure")         # one sees a bag, the other doesn't


def test_prompt_is_autobox_opencorn_prompt():
    assert labelling.prompt() == autobox.target_prompt("cornhole bean bag", autobox.CAMERA_NOTES["opencorn"])
    assert "white paper" in labelling.prompt()


def test_agreement_skips_decider_and_disagreement_asks_it():
    # frame 0: both empty. frame 1: both see the bag. frame 2: they disagree, decider sees it.
    # frame 3: they disagree, decider sees nothing.
    a = FakeBoxer("qwen3.8-27b-tee", {1: BAG, 2: BAG, 3: []})
    b = FakeBoxer("glm-5.3-flash-tee", {1: NEAR, 2: [], 3: ELSEWHERE})
    d = FakeBoxer("claude-fable-5-2", {2: NEAR, 3: []})
    out = run(imgs(4), [a, b], d)
    f = out["frames"]
    assert [x["source"] for x in f] == ["none", "agree", "agree", "none"]
    assert f[1]["boxes"] == BAG and "decided_by" not in f[1]
    assert f[2]["boxes"] == NEAR and f[2]["decided_by"] == "claude-fable-5-2"
    assert f[3]["boxes"] == [] and f[3]["decided_by"] == "claude-fable-5-2"
    assert sorted(i for i, _ in d.calls) == [2, 3]            # only the disagreements cost a decider call
    assert f[2]["votes"] == {"qwen": BAG, "glm": [], "claude": NEAR}
    assert all(p == labelling.prompt() for _, p in a.calls + b.calls + d.calls)
    assert out["target"] == "cornhole bean bag" and "decider claude-fable-5-2" in out["model"]


def test_decider_failure_leaves_frame_out():
    a = FakeBoxer("qwen", {0: BAG})
    b = FakeBoxer("glm", {0: []})
    d = FakeBoxer("claude", {0: RuntimeError("stalled")})
    f = run(imgs(1), [a, b], d)["frames"][0]
    assert f["source"] == "unsure" and f["boxes"] is None and "decider" in f["error"]
    assert len(d.calls) == labelling.TRIES                    # retried before giving up


def test_stalled_request_is_retried():
    attempts = iter([TimeoutError("stall"), TimeoutError("stall"), BAG])
    a = FakeBoxer("qwen", {0: lambda: next(attempts)})
    b = FakeBoxer("glm", {0: NEAR})
    f = run(imgs(1), [a, b], None)["frames"][0]
    assert f["source"] == "agree" and len(a.calls) == 3


def test_labeller_error_is_left_out():
    a = FakeBoxer("qwen", {0: RuntimeError("down")})
    b = FakeBoxer("glm", {0: BAG})
    f = run(imgs(1), [a, b], FakeBoxer("claude"))["frames"][0]
    assert f["source"] == "error" and f["boxes"] is None


def test_labels_py_trusts_decided_frames():
    """train_fomo reads labels through labels.final: decided frames must count, unsure/error must not."""
    for frame, expected in [({"source": "agree", "boxes": BAG, "decided_by": "claude"}, BAG),
                            ({"source": "none", "boxes": [], "decided_by": "claude"}, []),
                            ({"source": "unsure", "boxes": None}, None),
                            ({"source": "error", "boxes": None}, None)]:
        assert labels.final(frame)[0] == expected


def boxers(answers):
    made = {}

    def make(model):
        made.setdefault(model, []).append(FakeBoxer(model, answers.get(model, {})))
        return made[model][-1]
    return make, made


def test_labeller_writes_boxes_json_to_s3(store):
    p1 = put_clip(store, clip_id="20261129-000001-000", n=2)
    p2 = put_clip(store, clip_id="20261129-000002-000", n=2, boxes={"frames": []})  # already done
    make, made = boxers({"qwen3.8-27b-tee": {1: BAG}, "glm-5.3-flash-tee": {1: NEAR}})
    config = {"labellers": ["qwen3.8-27b-tee", "glm-5.3-flash-tee"], "decider": "claude-fable-5-2"}
    assert labelling.pending_clips(store) == [p1]
    assert labelling.Labeller(store, config, make=make).run() == 1
    out = store.get_json(p1 + "boxes.json")
    assert [f["file"] for f in out["frames"]] == ["000.jpg", "001.jpg"]
    assert [f["source"] for f in out["frames"]] == ["none", "agree"]
    assert labelling.pending_clips(store) == []
    assert store.get_json(p2 + "boxes.json") == {"frames": []}   # untouched


def test_clip_that_fails_entirely_is_retried_then_written(store):
    p = put_clip(store, n=2)
    down = RuntimeError("saygm down")
    make, _ = boxers({"q": {0: down, 1: down}, "g": {0: down, 1: down}})
    lab = labelling.Labeller(store, {"labellers": ["q", "g"], "decider": None}, make=make)
    assert lab.run() == 0 and lab.run() == 0                   # not written: will retry
    assert not store.exists(p + "boxes.json")
    assert lab.run() == 1                                      # third time: written so the round isn't stuck
    out = store.get_json(p + "boxes.json")
    assert out["gave_up"] and all(f["source"] == "error" for f in out["frames"])
