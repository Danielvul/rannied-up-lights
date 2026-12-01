"""The Live tab's inputs from the pipeline: state/activity/*.json and the events in state/events/."""

from conftest import FakeBoxer, FakeHub, FakeRunner, put_clip, score
from test_worker import put_round, world  # noqa: F401  (fixture)
from opencorn_pipeline import labelling, settings
from opencorn_pipeline.activity import Activity
from opencorn_pipeline.worker import Worker


def events(store):
    keys = sorted(k for k, _ in store.keys("state/events/"))
    return [store.get_json(k) for k in keys]


def test_activity_throttles_but_state_changes_write_now(store):
    t = [0.0]
    a = Activity(store, "labeller", every=3, clock=lambda: t[0])
    a.set(state="labelling", frames_done=0)
    a.set(frames_done=5)                       # within 3 s: kept, not written
    assert store.get_json(settings.ACTIVITY.format("labeller"))["frames_done"] == 0
    t[0] = 4
    a.set(frames_done=6)
    assert store.get_json(settings.ACTIVITY.format("labeller"))["frames_done"] == 6
    a.set(state="idle")                        # a new state always writes
    got = store.get_json(settings.ACTIVITY.format("labeller"))
    assert got["state"] == "idle" and got["part"] == "labeller" and got["updated_at"]


def test_labeller_reports_progress_and_events(store):
    put_clip(store, clip_id="20261129-000001-000", n=3)
    act = Activity(store, "labeller", every=0)
    lab = labelling.Labeller(store, {"labellers": ["q", "g"], "decider": "d"},
                             make=lambda m: FakeBoxer(m, default=[[1, 1, 9, 9]]), activity=act)
    assert lab.run() == 1
    a = store.get_json(settings.ACTIVITY.format("labeller"))
    assert a["state"] == "idle" and a["queue"] == [] and a["frames_done"] is None
    assert a["today"]["clips"] == 1 and a["today"]["frames"] == 3
    assert a["recent"][0]["clip_id"] == "20261129-000001-000"
    (e,) = events(store)
    assert e["kind"] == "clip_labelled" and e["device"] == "boardcam" and e["frames"] == 3
    assert e["frames_with_bags"] == 3 and e["agree"] == 3 and e["errors"] == 0


def test_queue_lists_what_is_waiting(store):
    for i in range(3):
        put_clip(store, clip_id=f"20261129-00000{i}-000", n=1)
    act = Activity(store, "labeller", every=0)
    labelling.Labeller(store, {"labellers": ["q", "g"], "decider": "d"}, make=lambda m: FakeBoxer(m),
                       activity=act).run(limit=1)
    a = store.get_json(settings.ACTIVITY.format("labeller"))
    assert a["queue"] == ["boardcam/20261129-000001-000", "boardcam/20261129-000002-000"] and a["queue_size"] == 2


def test_training_reports_stages_and_events(world):  # noqa: F811
    store, s = world
    runner = FakeRunner(new=score(34, 19), current=score(31, 17))
    w = Worker(store, FakeHub(), s, make_boxer=lambda m: FakeBoxer(m), runner=runner)
    seen = []
    orig = w.train_act._write
    w.train_act._write = lambda seq, data: (seen.append(dict(data)), orig(seq, data))
    w.train_step()
    stages = [d.get("stage") for d in seen if d.get("state") == "training"]
    for want in ("fetching the test set and clips", "training", "exporting (8-bit)", "compiling (Vela)",
                 "testing on the fixed test set", "publishing"):
        assert want in stages
    during = next(d for d in seen if d.get("passes_done") == 6)
    assert during["passes"] == 40 and during["test_loss"] == 0.35 and during["history"][-1] == [6, 0.4, 0.35]
    final = store.get_json(settings.ACTIVITY.format("trainer"))
    assert final["state"] == "idle" and final["last"]["version"] == "v6" and final["last"]["better"] is True
    assert [e["kind"] for e in events(store)] == ["training_started", "model_tested", "published", "current_moved"]
    tested = next(e for e in events(store) if e["kind"] == "model_tested")
    assert tested["test"] == score(34, 19) and tested["current"] == "v5" and tested["better"] is True


def test_training_failure_event(world):  # noqa: F811
    store, s = world
    w = Worker(store, FakeHub(), s, make_boxer=lambda m: FakeBoxer(m), runner=FakeRunner(new=score(1, 1), fail=True))
    w.train_step()
    kinds = [e["kind"] for e in events(store)]
    assert kinds[-1] == "training_failed" and "crashed" in events(store)[-1]["error"]
    assert store.get_json(settings.ACTIVITY.format("trainer"))["last"]["error"]


def test_waiting_for_labels_is_shown(world):  # noqa: F811
    store, s = world
    put_clip(store, clip_id="20261129-000003-000")  # not labelled
    put_round(store, 1, ["boardcam/20261129-000003-000"])
    Worker(store, FakeHub(), s, make_boxer=lambda m: FakeBoxer(m), runner=FakeRunner(new=score(1, 1))).train_step()
    a = store.get_json(settings.ACTIVITY.format("trainer"))
    assert a["state"] == "waiting" and a["waiting_for"] == "1 clip(s) to be labelled"


def test_several_clips_at_once(store):
    for i in range(4):
        put_clip(store, clip_id=f"20261129-00000{i}-000", n=2)
    act = Activity(store, "labeller", every=0)
    lab = labelling.Labeller(store, {"labellers": ["q", "g"], "decider": "d"}, make=lambda m: FakeBoxer(m), activity=act)
    assert lab.run(at_once=3) == 4
    a = store.get_json(settings.ACTIVITY.format("labeller"))
    assert a["state"] == "idle" and a["working"] == [] and a["queue_size"] == 0 and a["today"]["clips"] == 4
    assert len([e for e in events(store) if e["kind"] == "clip_labelled"]) == 4
    for i in range(4):
        assert store.exists(f"clips/boardcam/20261129-00000{i}-000/boxes.json")


def test_round_that_keeps_dying_is_given_up(world):  # noqa: F811
    store, s = world
    from opencorn_pipeline import rounds
    rounds.mark(store, 1, status="training", tries=2)  # the trainer died part-way twice
    runner = FakeRunner(new=score(1, 1))
    r = Worker(store, FakeHub(), s, make_boxer=lambda m: FakeBoxer(m), runner=runner).train_step()
    assert "gave up after 2 tries" in r["error"] and runner.trained == []
    assert store.get_json(rounds.round_key(1))["status"] == "failed"
    assert events(store)[-1]["kind"] == "training_failed"
    assert store.get_json(settings.PROGRESS_KEY)["training"] is False


def test_background_writes_never_block_and_keep_the_newest(store):
    import threading
    gate = threading.Event()
    act = Activity(store, "labeller", every=0, background=True)
    orig = store.put_json
    store.put_json = lambda k, d: (gate.wait(5), orig(k, d))  # a slow S3
    import time
    t = time.monotonic()
    for i in range(20):
        act.set(frames_done=i)
    assert time.monotonic() - t < 1             # set() didn't wait on S3
    gate.set()
    act.flush()
    assert store.get_json(settings.ACTIVITY.format("labeller"))["frames_done"] == 19


def test_retried_clip_stays_in_the_queue(store):
    put_clip(store, clip_id="20261129-000001-000", n=2)

    class Down(FakeBoxer):
        async def box_frame(self, img, prompt):
            raise RuntimeError("SayGM down")
    act = Activity(store, "labeller", every=0)
    lab = labelling.Labeller(store, {"labellers": ["q", "g"], "decider": "d"}, make=lambda m: Down(m), activity=act)
    assert lab.run() == 0
    a = store.get_json(settings.ACTIVITY.format("labeller"))
    assert a["queue"] == ["boardcam/20261129-000001-000"] and a["state"] != "idle"


def test_update_json_retries_when_someone_wrote_in_between(store):
    store.put_json("state/progress.json", {"collected": 1})
    real_get = store.s3.get_object
    calls = {"n": 0}

    def get_then_someone_writes(**kw):
        r = real_get(**kw)
        if calls["n"] == 0:  # the device API writes right after our first read
            calls["n"] += 1
            store.put_json("state/progress.json", {"collected": 2})
        return r
    store.s3.get_object = get_then_someone_writes
    out = store.update_json("state/progress.json", {"training": True})
    assert out == {"collected": 2, "training": True}
    assert store.get_json("state/progress.json") == {"collected": 2, "training": True}
