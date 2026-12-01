#!/usr/bin/env python3
"""Run the fair test again for one model and the model it was compared with, and correct its report.

For when the test itself was wrong (a bug, a changed test set). Run it on the VM, as the opencorn user, with the
pipeline's environment:

    cd /opt/opencorn/training/cloud/pipeline
    sudo -u opencorn env $(sudo cat /etc/opencorn/opencorn.env /etc/opencorn/secrets.env | xargs) \\
        /opt/opencorn/venv/bin/python tools/retest.py v6            # prints the new result, changes nothing
    ... tools/retest.py v6 --apply                                   # rewrites report.json; see below

--apply keeps the old numbers in report.json under "retest_of", writes the new test, better and reason, and:
- if the model is current but no longer better: asks for a rollback (state/rollback.json), which the training
  service carries out (current goes back to the model it was compared with, cameras are offered that one);
- if it's better but isn't current: says so (make it current from the portal's Models tab).
"""
import argparse
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from opencorn_pipeline import models, rules, settings, trainer  # noqa: E402
from opencorn_pipeline.activity import event  # noqa: E402
from opencorn_pipeline.store import Store  # noqa: E402


def fix_records(store, version, better, reason):
    """The round's result and progress.last_result (what /status tells the cameras) follow the new verdict."""
    for key, _ in store.keys(settings.ROUNDS):
        rf = store.get_json(key) or {}
        if (rf.get("result") or {}).get("version") == version:
            rf["result"].update(better=better, reason=f"retest: {reason}")
            store.put_json(key, rf)
    prog = store.get_json(settings.PROGRESS_KEY) or {}
    if (prog.get("last_result") or {}).get("version") == version:
        prog["last_result"]["better"] = better
        store.put_json(settings.PROGRESS_KEY, prog)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("version")
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()
    s = settings.Settings.from_env()
    store = Store.from_settings(s)
    report = store.get_json(models.report_key(args.version))
    if not report:
        sys.exit(f"no report.json for {args.version}")
    parent = report.get("parent")
    config = settings.merge_config(store.get_json(settings.CONFIG_KEY))
    rule = config["better_rule"]
    threshold = rule.get("score_threshold", 70) / 100
    runner = trainer.Runner(s)
    test_dir = Path(s.work_dir) / "testset"
    trainer.sync_test(store, test_dir)
    with tempfile.TemporaryDirectory() as tmp:
        def test(version):
            path = Path(tmp) / f"{version}_int8.tflite"
            if not store.get_file(models.model_key(version, settings.INT8_FILE), path):
                sys.exit(f"{version} has no {settings.INT8_FILE}")
            return runner.test(test_dir, path, threshold)
        new = test(args.version)
        cur = test(parent) if parent else None
    better, reason = rules.is_better(new, cur, rule)
    print(json.dumps({"version": args.version, "test": new, "vs": parent, "vs_test": cur, "better": better,
                      "reason": reason}, indent=1))
    print(f"was: better={report.get('better')} ({report.get('reason')})")
    if not args.apply:
        return
    report["retest_of"] = {k: report.get(k) for k in ("test", "current_test", "better", "reason")}
    report.update(test=new, current_test=cur, better=better, reason=reason, retested_at=models.now())
    store.put_json(models.report_key(args.version), report)
    event(store, "model_tested", round=report.get("round"), version=args.version, current=parent, better=better,
          reason=f"retest: {reason}", test=new, current_test=cur)
    fix_records(store, args.version, better, reason)
    current = (store.get_json(settings.CURRENT_KEY) or {}).get("version")
    if current == args.version and not better:
        store.put_json(settings.ROLLBACK_KEY, {
            "status": "pending", "reason": "retest", "from_version": args.version, "to_version": parent,
            "device": None, "error": None, "requested_at": models.now(), "applied_at": None, "result": None})
        print(f"{args.version} is current but not better: rollback to {parent} requested")
    elif better and current != args.version:
        print(f"{args.version} is better but {current} is current: make it current from the portal if you want it")
    else:
        print(f"current stays {current}")


if __name__ == "__main__":
    main()
