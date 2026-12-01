#!/usr/bin/env python3
"""Upload the fixed hand-checked test set to Hippius S3 (test/), from the Mac. You run this, once.

    cd training/cloud/pipeline
    .venv/bin/python tools/build_test_set.py --dry-run          # see what would go up
    .venv/bin/python tools/build_test_set.py                    # upload test/
    .venv/bin/python tools/build_test_set.py --sessions         # also the other opencorn recordings, as training data
    .venv/bin/python tools/build_test_set.py --seed-current opencorn-night+opencorn-day-fomo-20261107-082425 --version v5

The test set is the 22 recordings held back for the v4/v5 comparison (train_fomo.py --test, saved in
train/models/opencorn-night+opencorn-day-fomo-20261107-08*.json): 434 frames, 35 with a bag, every one
checked by hand on the Review page. The VM tests every new model on exactly these, never trains on them,
and never sends them to the AI labellers.

--sessions uploads every other recording of the --groups to sessions/<group>/<clip>/ so the VM trains on
them too. --seed-current uploads an existing local model as models/<version>/ and makes it the current
one (only if there's no current model yet, unless --force), so the first cloud round has a model to beat.
The VM publishes it to the Hub on its next pass.

S3 keys: S3_ACCESS_KEY and S3_SECRET_KEY from the environment, else the Keychain item opencorn-s3
(account = access key id, password = secret), as cloud/setup uses it.
"""

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from opencorn_pipeline import hub as hubmod  # noqa: E402
from opencorn_pipeline import models, settings  # noqa: E402
from opencorn_pipeline.store import Store  # noqa: E402

import labels  # noqa: E402  (training/labels.py, on the path via settings)

TRAINING = settings.TRAINING_DIR
# --test list used for the v4/v5 comparison (both models' report.json "test_recordings")
TEST_V4_V5 = [
    "opencorn-night-cycle-01/20261107-005745", "opencorn-night-cycle-01/20261107-005722",
    "opencorn-night-cycle-01/20261107-005647", "opencorn-night-cycle-01/20261107-005133",
    "opencorn-night-cycle-01/20261107-005114", "opencorn-night-cycle-01/20261107-002230",
    "opencorn-night-cycle-01/20261107-002133", "opencorn-night-cycle-01/20261107-002116",
    "opencorn-night-cycle-01/20261107-002023", "opencorn-night-cycle-01/20261107-002012",
    "opencorn-night-cycle-01/20261107-001925", "opencorn-night-cycle-01/20261107-001911",
    "opencorn-night-cycle-01/20261107-001906", "opencorn-night-cycle-01/20261107-001858",
    "opencorn-night-cycle-01/20261107-000451", "opencorn-night-cycle-01/20261107-000247",
    "opencorn-night-cycle-01/20261106-235822",
    "opencorn-day-cycle-01/20261107-070437", "opencorn-day-cycle-01/20261107-070414",
    "opencorn-day-cycle-01/20261107-070342", "opencorn-day-cycle-01/20261107-064647",
    "opencorn-day-cycle-01/20261107-064552",
]
FILES = (".jpg", "meta.json", "boxes.json", "review.json")


def s3_keys():
    """From the environment, else the Keychain item opencorn-s3 (account = access key id, password = secret),
    as cloud/setup stores it. Nothing is printed."""
    if os.environ.get("S3_ACCESS_KEY") and os.environ.get("S3_SECRET_KEY"):
        return
    secret = subprocess.run(["security", "find-generic-password", "-s", "opencorn-s3", "-w"],
                            capture_output=True, text=True)
    item = subprocess.run(["security", "find-generic-password", "-s", "opencorn-s3"], capture_output=True, text=True)
    account = re.search(r'"acct"<blob>="([^"]*)"', item.stdout)
    if secret.returncode or not secret.stdout.strip() or not account:
        sys.exit("No S3 keys: set S3_ACCESS_KEY and S3_SECRET_KEY, or add the Keychain item opencorn-s3 "
                 "(account = access key id, password = secret).")
    os.environ["S3_ACCESS_KEY"], os.environ["S3_SECRET_KEY"] = account.group(1), secret.stdout.strip()
    os.environ.setdefault("S3_REGION", "decentralized")  # as cloud/setup/provision_vm.sh sets on the VM


def unchecked(dataset, clip_id):
    """Frames in a recording without a hand label."""
    clip = labels.load(dataset, clip_id)
    if clip is None:
        return None
    return [f["file"] for f in clip["frames"] if not f["review"]]


def upload_clip(store, dataset, clip_id, prefix, dry):
    files = sorted(p for p in (Path(dataset) / clip_id).iterdir() if p.name.endswith(FILES))
    if not dry:
        for p in files:
            store.put_file(f"{prefix}{clip_id}/{p.name}", p)
    return len(files)


def seed_current(store, run, version, force, dry):
    vela = sorted((TRAINING / "train" / "models").glob(f"{run}-*_vela.tflite"))
    work = TRAINING / "train" / "work" / run
    int8, keras = work / "fomo_int8.tflite", work / "fomo.keras"
    missing = [str(p) for p in (int8, keras) if not p.exists()] + ([] if vela else [f"{run}-*_vela.tflite"])
    if missing:
        sys.exit(f"--seed-current: missing {', '.join(missing)}")
    if models.number(version) is None:
        sys.exit("--version must look like v5")
    current = store.get_json(settings.CURRENT_KEY) if store is not None else None
    if current and not force:
        sys.exit(f"There's already a current model ({current.get('version')}): add --force to replace it")
    vela = vela[-1]
    train_report = json.loads(vela.with_suffix(".json").read_text()) if vela.with_suffix(".json").exists() else {}
    report = {"version": version, "parent": None, "created_at": models.now(), "round": None, "goal": "seed",
              "seeded_from": run, "test": None, "better": True, "reason": "seeded from the Mac",
              "sha256": hubmod.sha256_file(vela), "size": vela.stat().st_size, "hub": None}
    print(f"seed {version} from {vela.name} ({report['size']} bytes) as the current model")
    if dry:
        return
    base = f"{settings.MODELS}{version}/"
    store.put_file(base + settings.MODEL_FILE, vela)
    store.put_file(base + settings.INT8_FILE, int8)
    store.put_file(base + settings.KERAS_FILE, keras)
    store.put_json(base + "train.json", train_report)
    store.put_json(models.report_key(version), report)
    store.put_json(settings.CURRENT_KEY, {"version": version, "sha256": report["sha256"], "size": report["size"],
                                          "hub": None, "history": [], "updated_at": models.now()})


def main(argv=None, store=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dataset", default=str(TRAINING / "dataset"))
    ap.add_argument("--from-report", help="take the test list from a train_fomo report's test_recordings")
    ap.add_argument("--allow-unchecked", action="store_true", help="upload even if some frames have no hand label")
    ap.add_argument("--sessions", action="store_true", help="also upload the other recordings to sessions/")
    ap.add_argument("--groups", default="opencorn-night,opencorn-day", help="recording names for --sessions")
    ap.add_argument("--seed-current", metavar="RUN", help="a train/work/<RUN> to upload as the current model")
    ap.add_argument("--version", default="v5", help="version for --seed-current")
    ap.add_argument("--force", action="store_true", help="--seed-current even if there's a current model")
    ap.add_argument("--dry-run", action="store_true", help="show what would be uploaded, upload nothing")
    args = ap.parse_args(argv)

    test = TEST_V4_V5
    if args.from_report:
        test = json.loads(Path(args.from_report).read_text())["test_recordings"]
    problems = []
    for clip_id in test:
        bad = unchecked(args.dataset, clip_id)
        if bad is None:
            problems.append(f"{clip_id}: not found in {args.dataset}")
        elif bad:
            problems.append(f"{clip_id}: {len(bad)} frame(s) not checked by hand")
    if problems and not (args.allow_unchecked and all("not checked" in p for p in problems)):
        sys.exit("Not uploading the test set:\n  " + "\n  ".join(problems))

    if store is None and not args.dry_run:  # a dry run never touches S3
        s3_keys()
        store = Store.from_settings(settings.Settings.from_env())
    if store is not None:
        there = {"/".join(k.split("/")[1:3]) for k, _ in store.keys(settings.TEST) if k.count("/") >= 3}
        extra = sorted(there - set(test))
        if extra:
            print(f"Note: test/ also holds {len(extra)} recording(s) not in this list: {', '.join(extra)}")

    n = sum(upload_clip(store, args.dataset, c, settings.TEST, args.dry_run) for c in test)
    print(f"{'would upload' if args.dry_run else 'uploaded'} {len(test)} test recordings ({n} files) to test/")

    if args.sessions:
        groups = tuple(f"{g}-cycle-" for g in args.groups.split(","))
        others = [c["id"] for c in labels.summary(args.dataset) if c["group"].startswith(groups) and c["id"] not in test]
        n = sum(upload_clip(store, args.dataset, c, settings.SESSIONS, args.dry_run) for c in others)
        print(f"{'would upload' if args.dry_run else 'uploaded'} {len(others)} training recordings ({n} files) to sessions/")

    if args.seed_current:
        seed_current(store, args.seed_current, args.version, args.force, args.dry_run)


if __name__ == "__main__":
    main()
