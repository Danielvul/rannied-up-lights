"""One training round: sync the dataset from S3, train with train_fomo.py, run the fair test on the new and
the current model, store models/<version>/, publish to the Hub, and move `current` if it's better."""

import concurrent.futures as cf
import json
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from . import hub as hubmod
from . import models, rules, settings
from .activity import NoActivity, event, iso, now

PIPELINE = settings.PIPELINE_DIR
KEEP = (".jpg", "meta.json", "boxes.json", "review.json")


# ---------------------------------------------------------------- dataset sync

FETCHERS = 16  # Hippius S3 takes 1-5 s a file, so a dataset of thousands comes down side by side


def _fetch(store, jobs, on_done=None):
    """Download [(key, dest)] side by side, one GET each. on_done(n) after each file (progress)."""
    if not jobs:
        return

    def one(job):
        key, dest = job
        data = store.get_bytes(key)
        if data is None:
            return  # deleted since the listing
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".part")
        tmp.write_bytes(data)
        tmp.replace(dest)  # never a half file under the real name
    with cf.ThreadPoolExecutor(FETCHERS) as ex:
        for i, _ in enumerate(ex.map(one, jobs), 1):
            if on_done:
                on_done(i)


def _wanted(store, prefix, local_root, name_for, skip=(), depth=3, only=None):
    """[(key, dest, size)] for <prefix>...<group>/<clip>/<file>, with the group renamed by name_for."""
    out = []
    for key, size in store.keys(prefix):
        parts = key[len(prefix):].split("/")
        if len(parts) != depth or not parts[-1].endswith(KEEP):
            continue
        if only is not None and key.rsplit("/", 1)[0] not in only:
            continue
        group, clip, name = name_for(parts[-3]), parts[-2], parts[-1]
        if f"{group}/{clip}" in skip:
            continue
        out.append((key, Path(local_root) / group / clip / name, size))
    return out


def _sync(store, wanted, on_done=None):
    """Fetch what's missing: JPEGs once (same size = same file), the small JSON files every time (labels change
    when you review). Returns the "group/clip" ids."""
    jobs = [(k, d) for k, d, size in wanted
            if not (d.name.endswith(".jpg") and d.exists() and d.stat().st_size == size)]
    _fetch(store, jobs, on_done)
    return {f"{d.parent.parent.name}/{d.parent.name}" for _, d, _ in wanted}


def _prune(root, wanted):
    """Delete local files that aren't in `wanted` any more, so nothing stale is ever scored or trained on."""
    keep = {d for _, d, _ in wanted}
    root = Path(root)
    if not root.exists():
        return
    for f in root.rglob("*"):
        if f.is_file() and f not in keep:
            f.unlink()


def cloud_group(device):
    """Local folder for a camera's clips, in the <model>-cycle-NN form train_fomo.py picks by name."""
    safe = "".join(ch for ch in device if ch.isalnum() or ch in "_-") or "camera"
    return f"cloud-{safe}-cycle-01"


def sync_test(store, test_dir, on_done=None):
    """test/<group>/<clip>/ -> test_dir, exactly: what's new is fetched, what's gone is deleted."""
    wanted = _wanted(store, settings.TEST, test_dir, lambda g: g)
    _prune(test_dir, wanted)
    return _sync(store, wanted, on_done)


def sync_dataset(store, dataset_dir, test_ids, on_done=None):
    """Labelled camera clips + older local-format sessions, never anything in the test set."""
    labelled = {k.rsplit("/", 1)[0] for k, _ in store.keys(settings.CLIPS) if k.endswith("/boxes.json")}
    # clips/<device>/<clip>/<file>: only labelled ones (the rest are next round's)
    wanted = _wanted(store, settings.CLIPS, dataset_dir, cloud_group, depth=3, only=labelled)
    wanted += _wanted(store, settings.SESSIONS, dataset_dir, lambda g: g, skip=test_ids)
    ids = _sync(store, wanted, on_done)
    for tid in test_ids:  # in case a test recording was ever copied in before
        shutil.rmtree(Path(dataset_dir) / tid, ignore_errors=True)
    return ids


def model_names(ids):
    """train_fomo's --model-name: every group, without its -cycle-NN."""
    return sorted({i.split("/")[0].rsplit("-cycle-", 1)[0] for i in ids})


# ---------------------------------------------------------------- the two scripts (in the training venv)

@dataclass
class Trained:
    vela: Path
    int8: Path
    keras: Path
    report: dict


class Runner:
    """Runs scripts/fomo_launch.py and scripts/fair_test.py with the training venv's Python."""

    def __init__(self, s):
        self.python = str(s.train_python)
        self.training_dir = str(s.training_dir)
        self.on_line = None  # set by train_round: each line train_fomo prints, as it prints it

    def train(self, dataset_dir, out_dir, start_from, args):
        shutil.rmtree(out_dir, ignore_errors=True)
        cmd = [self.python, str(PIPELINE / "scripts" / "fomo_launch.py"), "--dataset", str(dataset_dir),
               "--out", str(out_dir), "--training-dir", self.training_dir]
        if start_from:
            cmd += ["--start-from", str(start_from)]
        # unbuffered, so its progress reaches the journal and the portal as it happens, not at the end
        proc = subprocess.Popen(cmd + ["--", *args], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                bufsize=1, env={**os.environ, "PYTHONUNBUFFERED": "1", "TF_CPP_MIN_LOG_LEVEL": "2"})
        for line in proc.stdout:
            print(line, end="", flush=True)
            if self.on_line:
                try:
                    self.on_line(line.rstrip())
                except Exception as e:  # noqa: BLE001  (a reporting bug must not stop training)
                    print(f"progress: {e}", flush=True)
        code = proc.wait()
        if code in (-9, 137):
            raise RuntimeError("the training was killed, most likely out of memory (sudo journalctl -k | grep -i oom)")
        if code:
            raise subprocess.CalledProcessError(code, cmd)
        out = Path(out_dir) / "train"
        vela = next((out / "models").glob("*_vela.tflite"))
        run = next((out / "work").iterdir())
        return Trained(vela=vela, int8=run / "fomo_int8.tflite", keras=run / "fomo.keras",
                       report=json.loads(vela.with_suffix(".json").read_text()))

    def test(self, test_dir, int8, threshold):
        done = subprocess.run([self.python, str(PIPELINE / "scripts" / "fair_test.py"), "--test-dir", str(test_dir),
                               "--model", str(int8), "--threshold", str(threshold),
                               "--training-dir", self.training_dir],
                              check=True, capture_output=True, text=True)
        return json.loads(done.stdout.strip().splitlines()[-1])


def train_args(goal, names, config):
    t = config["train"]
    args = ["--model-name", ",".join(names), "--imgsz", str(t.get("imgsz", 160))]
    if goal == "improve":
        args += ["--epochs", str(t["epochs_improve"]), "--min-passes", str(t["min_passes_improve"])]
    else:
        args += ["--epochs", str(t["epochs_new"])]
    return args


# ---------------------------------------------------------------- one round

PASS_RE = re.compile(r"^pass (\d+): train loss ([\d.]+), test loss ([\d.]+)")


class Progress:
    """Turns train_fomo's printout into the trainer's activity: stage, pass N of M, losses, the last lines."""

    def __init__(self, activity, passes):
        self.a, self.passes, self.tail, self.history = activity, passes, [], []

    def __call__(self, line):
        if not line.strip():
            return
        self.tail = (self.tail + [line[:200]])[-14:]
        fields = {"log_tail": self.tail}
        m = PASS_RE.match(line)
        if m:
            n, tl, vl = int(m.group(1)), float(m.group(2)), float(m.group(3))
            self.history = (self.history + [[n, tl, vl]])[-200:]
            fields.update(passes_done=n, train_loss=tl, test_loss=vl, best=line.rstrip().endswith("(best)"),
                          history=self.history)
        elif line.startswith("Target:"):
            fields.update(frames_line=line[:200])
        elif line.startswith("Stopped: no improvement"):
            fields.update(stopped_early=True)
        elif line.startswith("Exporting to 8-bit"):
            fields.update(stage="exporting (8-bit)", stage_started_at=iso(now()))
        elif line.startswith("Compiling for the V2"):
            fields.update(stage="compiling (Vela)", stage_started_at=iso(now()))
        self.a.set(**fields)


def train_round(store, hub, s, req, config, runner=None, activity=None):
    """Train, test, store and publish one round's model. Returns its report.json."""
    runner = runner or Runner(s)
    act = activity or NoActivity()

    def stage(name, **fields):
        act.set(stage=name, stage_started_at=iso(now()), force=True, **fields)
    work = Path(s.work_dir)
    version = models.next_version(store)
    goal = req.get("goal") or config["goal"]
    current = store.get_json(settings.CURRENT_KEY) or {}
    cur_version = current.get("version")

    act.replace(state="training", round=req["round"], version=version, goal=goal, started_at=iso(now()),
                current=cur_version)
    stage("fetching the test set and clips")
    fetched = lambda n: act.set(files_fetched=n)  # noqa: E731
    test_ids = sync_test(store, work / "testset", fetched)
    if not test_ids:
        raise RuntimeError("the fixed test set (s3 test/) is empty: run tools/build_test_set.py first")
    ids = sync_dataset(store, work / "dataset", test_ids, fetched)
    names = model_names(ids)
    if not names:
        raise RuntimeError("no labelled clips or sessions to train on")

    with tempfile.TemporaryDirectory() as tmp:
        start_from = None
        if goal == "improve" and cur_version:
            keras = Path(tmp) / settings.KERAS_FILE
            if store.get_file(models.model_key(cur_version, settings.KERAS_FILE), keras):
                start_from = keras
        print(f"round {req['round']}: training {version} ({goal}, from {start_from and cur_version or 'ImageNet'}) "
              f"on {len(ids)} recordings: {', '.join(names)}", flush=True)
        args = train_args(goal, names, config)
        passes = int(args[args.index("--epochs") + 1])
        started_from = cur_version if start_from else "ImageNet"
        event(store, "training_started", round=req["round"], version=version, goal=goal, started_from=started_from,
              recordings=len(ids), test_recordings=len(test_ids), passes=passes)
        stage("training", passes=passes, passes_done=0, recordings=len(ids), started_from=started_from)
        runner.on_line = Progress(act, passes)
        try:
            trained = runner.train(work / "dataset", work / "runs" / version, start_from, args)
        finally:
            runner.on_line = None

        stage("testing on the fixed test set")

        rule = config["better_rule"]
        threshold = rule.get("score_threshold", 70) / 100
        new_test = runner.test(work / "testset", trained.int8, threshold)
        cur_test = None
        if cur_version:
            cur_int8 = Path(tmp) / "current_int8.tflite"
            if not store.get_file(models.model_key(cur_version, settings.INT8_FILE), cur_int8):
                raise RuntimeError(f"current model {cur_version} has no {settings.INT8_FILE} to test against")
            cur_test = runner.test(work / "testset", cur_int8, threshold)
    better, reason = rules.is_better(new_test, cur_test, rule)
    print(f"{version}: {reason}", flush=True)
    event(store, "model_tested", round=req["round"], version=version, current=cur_version, better=better,
          reason=reason, test=new_test, current_test=cur_test)
    stage("publishing", better=better, reason=reason, test=new_test, current_test=cur_test)

    base = f"{settings.MODELS}{version}/"
    store.put_file(base + settings.MODEL_FILE, trained.vela)
    store.put_file(base + settings.INT8_FILE, trained.int8)
    store.put_file(base + settings.KERAS_FILE, trained.keras)
    store.put_json(base + "train.json", trained.report)  # train_fomo's own report (its validation split)
    report = {"version": version, "parent": cur_version, "created_at": models.now(), "round": req["round"],
              "goal": goal, "started_from": cur_version if start_from else "imagenet",
              "test": new_test, "current_test": cur_test, "better": better, "reason": reason,
              "sha256": hubmod.sha256_file(trained.vela), "size": trained.vela.stat().st_size, "hub": None,
              "train_recordings": len(ids), "test_recordings": sorted(test_ids)}
    store.put_json(models.report_key(version), report)
    try:
        report = models.publish_version(store, hub, version)
        event(store, "published", version=version, hub=report.get("hub"))
    except Exception as e:  # noqa: BLE001  (the worker retries publish_pending every pass)
        report["hub_error"] = f"{type(e).__name__}: {str(e)[:200]}"
        store.put_json(models.report_key(version), report)
        event(store, "publish_failed", version=version, error=report["hub_error"])
    if better:
        try:
            models.set_current(store, hub, version)
            event(store, "current_moved", version=version, previous=cur_version)
        except Exception as e:  # noqa: BLE001
            # Hub down: record the choice now; publish_pending points `current` once it's back
            prev = current.get("version")
            history = list(current.get("history", [])) + ([prev] if prev else [])
            store.put_json(settings.CURRENT_KEY, {"version": version, "sha256": report["sha256"],
                                                  "size": report["size"], "hub": None, "history": history[-20:],
                                                  "updated_at": models.now(), "hub_error": str(e)[:200]})
    return report
