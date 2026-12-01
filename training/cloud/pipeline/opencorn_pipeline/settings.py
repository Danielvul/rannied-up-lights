"""Where things are, from the environment (systemd loads /etc/opencorn/secrets.env), plus config.json defaults."""

import copy
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path

PIPELINE_DIR = Path(__file__).resolve().parent.parent           # cloud/pipeline
TRAINING_DIR = Path(os.environ.get("OPENCORN_TRAINING_DIR", PIPELINE_DIR.parent.parent))  # training/
if str(TRAINING_DIR) not in sys.path:
    sys.path.insert(0, str(TRAINING_DIR))  # so autobox.py and labels.py import as they do on the Mac

# S3 keys, as in CONTRACT.md
CONFIG_KEY = "state/config.json"
PROGRESS_KEY = "state/progress.json"
CURRENT_KEY = "state/current_model.json"
ROLLBACK_KEY = "state/rollback.json"
ROUNDS = "state/rounds/"                   # <NNNN>.json, one per round, kept by the device API (rounds.py)
CLIPS = "clips/"
ACTIVITY = "state/activity/{}.json"         # what the labeller / trainer is doing now (activity.py)
SESSIONS = "sessions/"                     # older local-format recordings: sessions/<group>/<clip>/...
TEST = "test/"                             # the fixed hand-checked test set: test/<group>/<clip>/...
MODELS = "models/"

MODEL_FILE = "model_vela.tflite"           # what the camera flashes
INT8_FILE = "model_int8.tflite"            # same model before Vela: what the fair test runs on a CPU
KERAS_FILE = "fomo.keras"                  # weights, for "improve" rounds to start from

DEFAULT_CONFIG = {
    "mode": "play",
    "train_until": None,
    "goal": "improve",
    "round_new": 50,
    "round_improve": 25,
    "labellers": ["qwen3.8-27b-tee", "glm-5.3-flash-tee"],
    "decider": "claude-fable-5-2",
    "better_rule": {"min_bags_found_delta": 0, "max_false_alarm_increase": 2, "score_threshold": 70},
    # Not in CONTRACT.md: optional, the pipeline's own knobs (see README)
    "train": {"epochs_new": 80, "epochs_improve": 40, "min_passes_improve": 10, "imgsz": 160},
}


def merge_config(stored):
    """config.json over the defaults, one level deep for the nested dicts."""
    out = copy.deepcopy(DEFAULT_CONFIG)
    for k, v in (stored or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = {**out[k], **v}
        else:
            out[k] = v
    return out


@dataclass
class Settings:
    s3_endpoint: str = "https://s3.hippius.com"
    s3_bucket: str = "opencorn"
    s3_region: str = "decentralized"  # what cloud/setup sets for Hippius S3
    s3_access_key: str = ""
    s3_secret_key: str = ""
    hub_backend: str = "oci"                         # "oci" (hippius_hub, per-project key) or "hf": see hub.py
    hub_namespace: str = "opencorn"
    hub_repo: str = "cornhole-bag-point-detector"
    hub_registry: str = "https://registry.hippius.com"   # the "oci" backend
    hub_endpoint: str = "https://hub.hippius.com"        # the "hf" backend: the Hub's Hugging Face API
    hub_token: str = field(default="", repr=False)
    work_dir: Path = Path("/var/lib/opencorn/pipeline")  # the API keeps its own files in /var/lib/opencorn
    train_python: Path = TRAINING_DIR / ".venv-train" / "bin" / "python"
    training_dir: Path = TRAINING_DIR

    @property
    def repo_id(self):
        return f"{self.hub_namespace}/{self.hub_repo}"

    @classmethod
    def from_env(cls, env=None):
        e = os.environ if env is None else env
        s = cls()
        s.s3_endpoint = e.get("S3_ENDPOINT", s.s3_endpoint)
        s.s3_bucket = e.get("S3_BUCKET", s.s3_bucket)
        s.s3_region = e.get("S3_REGION", s.s3_region)
        s.s3_access_key = e.get("S3_ACCESS_KEY", "")
        s.s3_secret_key = e.get("S3_SECRET_KEY", "")
        s.hub_backend = e.get("HUB_BACKEND", s.hub_backend)
        s.hub_namespace = e.get("HUB_NAMESPACE", s.hub_namespace)
        s.hub_repo = e.get("HUB_REPO", s.hub_repo)
        s.hub_registry = e.get("HUB_REGISTRY", s.hub_registry).rstrip("/")
        s.hub_endpoint = e.get("HUB_ENDPOINT", s.hub_endpoint).rstrip("/")
        s.hub_token = e.get("HUB_TOKEN", "")
        s.work_dir = Path(e.get("OPENCORN_WORK", s.work_dir))
        s.train_python = Path(e.get("OPENCORN_TRAIN_PYTHON", s.train_python))
        return s
