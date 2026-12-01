import json
import sys
from pathlib import Path

import pytest

from opencorn_pipeline import settings

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import build_test_set  # noqa: E402


def make_clip(root, clip_id, reviewed=True):
    d = Path(root) / clip_id
    d.mkdir(parents=True)
    for i in range(2):
        (d / f"{i:03d}.jpg").write_bytes(b"jpg")
    (d / "meta.json").write_text("{}")
    (d / "boxes.json").write_text(json.dumps({"target": "cornhole bean bag", "frames": [
        {"file": f"{i:03d}.jpg", "boxes": [], "source": "none"} for i in range(2)]}))
    review = {"frames": {f"{i:03d}.jpg": {"label": "none", "at": 1} for i in range(2 if reviewed else 1)}}
    (d / "review.json").write_text(json.dumps(review))


@pytest.fixture
def dataset(tmp_path):
    make_clip(tmp_path, "opencorn-night-cycle-01/a")
    make_clip(tmp_path, "opencorn-night-cycle-01/b")
    make_clip(tmp_path, "opencorn-day-cycle-01/c")
    make_clip(tmp_path, "OpenGlass-cycle-01/g")
    report = tmp_path / "r.json"
    report.write_text(json.dumps({"test_recordings": ["opencorn-night-cycle-01/a", "opencorn-day-cycle-01/c"]}))
    return tmp_path, report


def test_default_list_is_the_v4_v5_test_set():
    assert len(build_test_set.TEST_V4_V5) == 22
    assert "opencorn-night-cycle-01/20261107-002116" in build_test_set.TEST_V4_V5


def test_uploads_test_set_and_sessions(store, dataset):
    root, report = dataset
    build_test_set.main(["--dataset", str(root), "--from-report", str(report), "--sessions"], store=store)
    test = sorted(k for k, _ in store.keys(settings.TEST))
    assert "test/opencorn-night-cycle-01/a/review.json" in test and len(test) == 2 * 5
    sessions = {"/".join(k.split("/")[1:3]) for k, _ in store.keys(settings.SESSIONS)}
    assert sessions == {"opencorn-night-cycle-01/b"}          # not the test ones, not other projects


def test_refuses_unchecked_frames(store, dataset):
    root, report = dataset
    (root / "opencorn-night-cycle-01/a/review.json").write_text(json.dumps({"frames": {}}))
    with pytest.raises(SystemExit, match="not checked by hand"):
        build_test_set.main(["--dataset", str(root), "--from-report", str(report)], store=store)
    assert list(store.keys(settings.TEST)) == []


def test_dry_run_uploads_nothing(store, dataset):
    root, report = dataset
    build_test_set.main(["--dataset", str(root), "--from-report", str(report), "--dry-run"], store=store)
    assert list(store.keys("")) == []
