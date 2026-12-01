import pytest

from conftest import FakeBoxer, FakeHub, FakeRunner, put_clip, put_model, put_session, score
from opencorn_pipeline import models, rounds, settings
from opencorn_pipeline.settings import Settings
from opencorn_pipeline.worker import Worker

LABELLED = {"model": "q + g", "target": "cornhole bean bag",
            "frames": [{"file": "000.jpg", "boxes": [], "source": "none"},
                       {"file": "001.jpg", "boxes": [[1, 1, 9, 9]], "source": "agree"},
                       {"file": "002.jpg", "boxes": None, "source": "unsure"}]}


@pytest.fixture
def world(store, tmp_path):
    """A test set, one older session, two labelled camera clips, a current model v5 and a full round 1."""
    store.put_json(settings.CONFIG_KEY, {"goal": "improve", "labellers": ["q", "g"], "decider": "d"})
    store.put_json(settings.PROGRESS_KEY, {"round": 2, "goal": "improve", "round_size": 25, "collected": 3,
                                           "training": False})
    put_session(store, settings.TEST, "opencorn-night-cycle-01", "20261107-002116")
    put_session(store, settings.SESSIONS, "opencorn-night-cycle-01", "20261107-002116")  # same one: must be skipped
    put_session(store, settings.SESSIONS, "opencorn-day-cycle-01", "20261107-070000")
    put_clip(store, clip_id="20261129-000001-000", boxes=LABELLED)
    put_clip(store, clip_id="20261129-000002-000", boxes=LABELLED)
    put_model(store, "v5", b"five")
    models.set_current(store, FakeHub(), "v5")
    put_round(store, 1, ["boardcam/20261129-000001-000", "boardcam/20261129-000002-000"])
    return store, Settings(work_dir=tmp_path / "work")


def put_round(store, n, clips, goal="improve", status="ready"):
    store.put_json(rounds.round_key(n), {"round": n, "goal": goal, "round_size": len(clips), "clips": clips,
                                         "status": status})


def worker(world, runner, hub=None):
    store, s = world
    return Worker(store, hub or FakeHub(), s, make_boxer=lambda m: FakeBoxer(m), runner=runner)


def test_better_model_becomes_current(world):
    store, _ = world
    hub, runner = FakeHub(), FakeRunner(new=score(34, 19), current=score(31, 17))
    result = worker(world, runner, hub).train_step()
    assert result["version"] == "v6" and result["better"] is True

    report = store.get_json(models.report_key("v6"))
    assert report["parent"] == "v5" and report["round"] == 1 and report["better"]
    assert report["test"] == score(34, 19) and report["current_test"] == score(31, 17)
    assert report["hub"]["tag"] == "v6" and report["sha256"] == hub.tags["v6"]
    for name in (settings.MODEL_FILE, settings.INT8_FILE, settings.KERAS_FILE, "train.json"):
        assert store.exists(f"models/v6/{name}")

    cur = store.get_json(settings.CURRENT_KEY)
    assert cur["version"] == "v6" and cur["history"] == ["v5"] and cur["sha256"] == report["sha256"]
    assert hub.tags["current"] == hub.tags["v6"]

    progress = store.get_json(settings.PROGRESS_KEY)
    assert progress["training"] is False and progress["round"] == 2 and progress["collected"] == 3
    assert progress["last_result"]["version"] == "v6" and progress["last_result"]["better"] is True
    rf = store.get_json(rounds.round_key(1))
    assert rf["status"] == "done" and rf["result"]["version"] == "v6" and rf["training_started_at"]


def test_worse_model_is_published_but_not_current(world):
    store, _ = world
    hub = FakeHub()
    result = worker(world, FakeRunner(new=score(35, 47), current=score(33, 28)), hub).train_step()
    assert result["better"] is False
    assert "v6" in hub.tags and "current" not in hub.tags      # every model gets v<N>; only better moves current
    assert store.get_json(settings.CURRENT_KEY)["version"] == "v5"
    assert store.get_json(settings.PROGRESS_KEY)["last_result"]["better"] is False


def test_fair_test_uses_only_the_test_set_and_training_never_sees_it(world):
    runner = FakeRunner(new=score(1, 0), current=score(1, 0))
    worker(world, runner).train_step()
    [trained] = runner.trained
    assert "opencorn-night-cycle-01/20261107-002116" not in trained["recordings"]
    assert trained["recordings"] == ["cloud-boardcam-cycle-01/20261129-000001-000",
                                     "cloud-boardcam-cycle-01/20261129-000002-000",
                                     "opencorn-day-cycle-01/20261107-070000"]
    assert [t[0] for t in runner.tested] == ["new", "current"]
    assert all(t[1] == 0.70 and t[2] == ["opencorn-night-cycle-01/20261107-002116"] for t in runner.tested)
    args = trained["args"]
    assert args[args.index("--model-name") + 1] == "cloud-boardcam,opencorn-day"


def test_improve_starts_from_current_and_new_from_imagenet(world):
    store, _ = world
    runner = FakeRunner(new=score(1, 0), current=score(1, 0))
    worker(world, runner).train_step()
    assert runner.trained[0]["start_from"] is not None and "--min-passes" in runner.trained[0]["args"]
    assert store.get_json(models.report_key("v6"))["started_from"] == "v5"

    put_round(store, 2, [], goal="new")
    worker(world, runner).train_step()
    assert runner.trained[1]["start_from"] is None
    assert store.get_json(models.report_key("v7"))["started_from"] == "imagenet"


def test_waits_until_round_is_labelled(world):
    store, _ = world
    pending = put_clip(store, clip_id="20261129-000003-000")
    put_round(store, 1, ["boardcam/20261129-000003-000"])
    runner = FakeRunner(new=score(1, 0), current=score(1, 0))
    assert worker(world, runner).train_step() is None and runner.trained == []
    store.put_json(pending + "boxes.json", LABELLED)
    assert worker(world, runner).train_step()["version"] == "v6"


def test_first_model_with_no_current_is_better(store, tmp_path):
    put_session(store, settings.TEST, "opencorn-night-cycle-01", "t1")
    put_clip(store, boxes=LABELLED)
    put_round(store, 1, ["boardcam/20261129-010203-004"], goal="new")
    hub = FakeHub()
    runner = FakeRunner(new=score(5, 3))
    w = Worker(store, hub, Settings(work_dir=tmp_path), runner=runner)
    assert w.train_step()["version"] == "v1"
    assert [t[0] for t in runner.tested] == ["new"]
    assert store.get_json(settings.CURRENT_KEY)["version"] == "v1" and "current" in hub.tags


def test_training_crash_is_recorded_not_retried(world):
    store, _ = world
    w = worker(world, FakeRunner(new=None, fail=True))
    result = w.train_step()
    assert result["version"] is None and "training crashed" in result["error"]
    p = store.get_json(settings.PROGRESS_KEY)
    assert p["training"] is False and "training crashed" in p["last_result"]["error"]
    assert store.get_json(rounds.round_key(1))["status"] == "failed"
    assert w.train_step() is None                               # not retried by itself


def test_no_test_set_is_an_error(store, tmp_path):
    put_clip(store, boxes=LABELLED)
    put_round(store, 1, [])
    w = Worker(store, FakeHub(), Settings(work_dir=tmp_path), runner=FakeRunner(new=score(1, 0)))
    assert "test set" in w.train_step()["error"]


def test_hub_down_keeps_choice_and_publishes_later(world):
    store, _ = world
    w = worker(world, FakeRunner(new=score(34, 19), current=score(31, 17)), hub=FakeHub(fail=True))
    assert w.train_step()["better"] is True
    cur = store.get_json(settings.CURRENT_KEY)
    assert cur["version"] == "v6" and cur["hub"] is None and cur["history"] == ["v5"]
    hub = FakeHub()
    Worker(store, hub, world[1]).state_step()
    cur = store.get_json(settings.CURRENT_KEY)
    assert cur["hub"]["tag"] == "v6" and hub.tags["current"] == hub.tags["v6"] and cur["history"] == ["v5"]


def test_worker_labels_then_trains(store, tmp_path):
    """One pass of the whole loop: label the round's clip, then train it."""
    put_session(store, settings.TEST, "opencorn-night-cycle-01", "t1")
    put_clip(store, n=2)
    put_round(store, 1, ["boardcam/20261129-010203-004"], goal="new")
    runner = FakeRunner(new=score(1, 0))
    w = Worker(store, FakeHub(), Settings(work_dir=tmp_path), make_boxer=lambda m: FakeBoxer(m), runner=runner)
    w.run("all", once=True)    # state, train (waits: not labelled yet), label
    assert runner.trained == []
    w.run("all", once=True)
    assert len(runner.trained) == 1


def test_training_flag_stays_on_while_another_round_waits(world):
    store, _ = world
    put_round(store, 2, [], goal="improve")
    w = worker(world, FakeRunner(new=score(1, 0), current=score(1, 0)))
    w.train_step()
    assert store.get_json(settings.PROGRESS_KEY)["training"] is True
    w.train_step()
    assert store.get_json(settings.PROGRESS_KEY)["training"] is False
