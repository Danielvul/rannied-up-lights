"""The VM's background service: label new clips, train full rounds, publish models, handle rollbacks.

    python -m opencorn_pipeline.worker                 # everything, one step after another, forever
    python -m opencorn_pipeline.worker --only label    # just labelling (run as its own service...)
    python -m opencorn_pipeline.worker --only train    # ...and this as another, so labelling never waits
    python -m opencorn_pipeline.worker --once          # one pass, then exit

Secrets come from the environment (systemd: EnvironmentFile=/etc/opencorn/secrets.env).
"""

import argparse
import time
import traceback
from pathlib import Path

from . import hub as hubmod
from . import labelling, models, rounds, settings, trainer
from .activity import Activity, NoActivity, event
from .store import Store


MAX_TRIES = 2  # a round whose training dies part-way (not one that fails cleanly) is tried this often


class Worker:
    def __init__(self, store, hub, s, make_boxer=labelling.make_boxer, runner=None, report=True, background=False):
        self.store, self.hub, self.s = store, hub, s
        self.make_boxer = make_boxer
        self.runner = runner
        # the portal's Live tab: each service writes only its own file
        self.label_act = Activity(store, "labeller", background=background) if report else NoActivity()
        self.train_act = Activity(store, "trainer", background=background) if report else NoActivity()
        self.label_failures = {}  # clip -> passes where every frame failed, kept across passes

    def config(self):
        return settings.merge_config(self.store.get_json(settings.CONFIG_KEY))

    # ------------------------------------------------------------ steps

    def label_step(self, limit=20):
        """Label up to `limit` pending clips. Returns how many were written."""
        return labelling.Labeller(self.store, self.config(), make=self.make_boxer, activity=self.label_act,
                                  failures=self.label_failures).run(limit)

    def state_step(self):
        """Rollbacks first, then any Hub uploads that failed earlier."""
        rb = models.handle_rollback(self.store, self.hub)
        if rb:
            print(f"rollback: {rb.get('result')} {rb.get('from_version')} -> {rb.get('to_version')}", flush=True)
        return rb, models.publish_pending(self.store, self.hub)

    def train_step(self):
        """Train the lowest open round if its clips are all labelled. Returns its result, or None."""
        reqs = rounds.open_requests(self.store)
        if not reqs:
            self.train_act.set(state="idle", round=None, waiting_for=None)
            return None
        req = reqs[0]
        if self.runner is None and not Path(self.s.train_python).exists():
            print(f"round {req['round']}: waiting for the training venv ({self.s.train_python}): "
                  "run cloud/pipeline/setup_train_venv.sh", flush=True)
            self.train_act.set(state="waiting", round=req["round"], waiting_for="the training venv")
            return None
        ok, missing = rounds.ready(self.store, req)
        if not ok:
            print(f"round {req['round']}: waiting for {len(missing)} clip(s) to be labelled", flush=True)
            self.train_act.set(state="waiting", round=req["round"], waiting_for=f"{len(missing)} clip(s) to be labelled",
                               unlabelled=len(missing))
            return None
        tries = int(req.get("tries") or 0)
        if req.get("status") == "training" and tries >= MAX_TRIES:
            # the trainer stopped part-way every time (killed, rebooted): don't loop on it forever
            error = f"gave up after {tries} tries: the trainer stopped part-way each time"
            rounds.finish(self.store, req["round"], {"error": error})
            event(self.store, "training_failed", round=req["round"], error=error)
            self.store.update_json(settings.PROGRESS_KEY, {"training": bool(rounds.open_requests(self.store)),
                                                           "last_result": {"round": req["round"], "version": None,
                                                                           "better": False, "at": models.now(),
                                                                           "error": error}})
            self.train_act.replace(state="idle", last={"round": req["round"], "error": error})
            return {"round": req["round"], "error": error}
        started = models.now()
        rounds.mark(self.store, req["round"], status="training", training_started_at=started, tries=tries + 1)
        self.store.update_json(settings.PROGRESS_KEY, {"training": True, "training_started_at": started})
        result = {"round": req["round"]}
        try:
            report = trainer.train_round(self.store, self.hub, self.s, req, self.config(), runner=self.runner,
                                         activity=self.train_act)
            result.update(version=report["version"], better=report["better"], reason=report["reason"])
        except Exception as e:  # noqa: BLE001  (recorded, not retried: set the round back to "ready" to retry)
            traceback.print_exc()
            result.update(version=None, better=False, error=f"{type(e).__name__}: {str(e)[:300]}")
            event(self.store, "training_failed", round=req["round"], error=result["error"])
        result["at"] = models.now()
        rounds.finish(self.store, req["round"], result)
        last = {k: result.get(k) for k in ("round", "version", "better", "at")}
        if "error" in result:
            last["error"] = result["error"]
        # training stays true while another full round is already waiting
        self.store.update_json(settings.PROGRESS_KEY,
                               {"training": bool(rounds.open_requests(self.store)), "last_result": last})
        self.train_act.replace(state="idle", last=result)
        return result

    # ------------------------------------------------------------ loop

    def run(self, only="all", once=False, sleep=20):
        while True:
            busy = False
            for name in (["state", "train", "label"] if only == "all" else [only]):
                try:
                    if name == "state":
                        self.state_step()
                    elif name == "train":
                        busy |= self.train_step() is not None
                    else:
                        busy |= self.label_step() > 0
                except Exception:  # noqa: BLE001  (S3 or network blip: log it, carry on next pass)
                    traceback.print_exc()
            if only in ("all", "label"):
                self.label_act.beat()  # rewrites the file once a minute, so the portal sees the service is alive
            if only in ("all", "train"):
                self.train_act.beat()
            if once:
                return
            if not busy:
                time.sleep(sleep)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--only", choices=["all", "label", "train", "state"], default="all",
                    help="'train' also handles rollbacks and Hub retries")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--sleep", type=float, default=20, help="seconds between passes when there's nothing to do")
    args = ap.parse_args()
    s = settings.Settings.from_env()
    w = Worker(Store.from_settings(s), hubmod.from_settings(s), s, background=True)
    if args.only == "train":  # the training service owns the model state too
        while True:
            w.run("state", once=True)
            w.run("train", once=True)
            if args.once:
                return
            time.sleep(args.sleep)
    w.run(args.only, once=args.once, sleep=args.sleep)


if __name__ == "__main__":
    main()
