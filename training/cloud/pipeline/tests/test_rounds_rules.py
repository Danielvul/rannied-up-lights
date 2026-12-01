from conftest import put_clip, score
from opencorn_pipeline import rounds, rules

RULE = {"min_bags_found_delta": 0, "max_false_alarm_increase": 2, "score_threshold": 70}


# ---------------------------------------------------------------- better rule

def test_v4_vs_v5_more_bags_but_many_more_false_alarms_is_worse():
    current = score(33, 28)
    new = score(35, 47)            # two more bags found, 19 more false alarms
    better, reason = rules.is_better(new, current, RULE)
    assert not better and "false alarms" in reason


def test_measured_v4_v5_int8_at_70_is_better():
    # fair_test.py on the 22 held-back recordings at 0.70, run on the Mac:
    # v4 (…080602) 31/35 bags, 17 false alarms; v5 (…082425) 34/35 bags, 19 false alarms (+2 is allowed)
    assert rules.is_better(score(34, 19), score(31, 17), RULE)[0]
    assert not rules.is_better(score(31, 17), score(34, 19), RULE)[0]   # the other way round: fewer bags


def test_rule_edges():
    cur = score(30, 10)
    assert rules.is_better(score(30, 10), cur, RULE)[0]          # same is fine
    assert rules.is_better(score(30, 12), cur, RULE)[0]          # +2 false alarms allowed
    assert not rules.is_better(score(30, 13), cur, RULE)[0]      # +3 is not
    assert not rules.is_better(score(29, 0), cur, RULE)[0]       # one bag fewer is worse, however clean
    assert not rules.is_better(score(30, 10), cur, {**RULE, "min_bags_found_delta": 1})[0]
    assert rules.is_better(score(1, 99), None, RULE)[0]          # nothing to beat yet (and it finds something)
    assert not rules.is_better(score(30, 10, total=36), cur, RULE)[0]  # different test sets don't compare


# ---------------------------------------------------------------- round detection

def put_round(store, n, status="ready", clips=(), goal="improve"):
    store.put_json(rounds.round_key(n), {"round": n, "goal": goal, "round_size": len(clips), "clips": list(clips),
                                         "status": status, "opened_at": "2026-11-29T00:00:00Z"})


def test_ready_round_waits_for_its_clips(store):
    a = put_clip(store, clip_id="20261129-000001-000")
    b = put_clip(store, clip_id="20261129-000002-000", boxes={"frames": []})
    put_round(store, 3, clips=["boardcam/20261129-000001-000", "boardcam/20261129-000002-000"], goal="new")
    [req] = rounds.open_requests(store)
    assert req["round"] == 3 and req["goal"] == "new"
    assert rounds.ready(store, req) == (False, [a])
    store.put_json(a + "boxes.json", {"frames": []})
    assert rounds.ready(store, req) == (True, [])
    assert b in rounds.clip_state(store)


def test_only_ready_or_interrupted_rounds_are_open(store):
    put_round(store, 1, status="done")
    put_round(store, 2, status="failed")
    put_round(store, 3, status="training")     # the worker died mid-way: train it again
    put_round(store, 4, status="ready")
    put_round(store, 5, status="collecting")
    assert [r["round"] for r in rounds.open_requests(store)] == [3, 4]


def test_finish_closes_round(store):
    put_round(store, 1, clips=["boardcam/x"])
    rounds.finish(store, 1, {"version": "v6", "better": True, "reason": "better", "at": "t"})
    rf = store.get_json(rounds.round_key(1))
    assert rf["status"] == "done" and rf["result"]["version"] == "v6" and rf["clips"] == ["boardcam/x"]
    put_round(store, 2)
    rounds.finish(store, 2, {"error": "boom"})
    assert store.get_json(rounds.round_key(2))["status"] == "failed"
    assert rounds.open_requests(store) == []


def test_round_clip_not_unpacked_yet_is_missing(store):
    req = {"round": 1, "clips": ["boardcam/20261129-999999-000"]}
    assert rounds.ready(store, req) == (False, ["clips/boardcam/20261129-999999-000/"])


def test_round_without_clip_list_waits_for_everything(store):
    put_clip(store, clip_id="20261129-000001-000", boxes={"frames": []})
    pending = put_clip(store, clip_id="20261129-000002-000")
    assert rounds.ready(store, {"round": 1}) == (False, [pending])


def test_round_key_matches_device_api():
    assert rounds.round_key(7) == "state/rounds/0007.json"   # cloud/api state.ROUND


def test_a_test_that_finds_nothing_never_promotes():
    from opencorn_pipeline import rules
    zero = {"bags_found": 0, "bags_total": 35, "false_alarms": 0, "frames_total": 434}
    better, reason = rules.is_better(zero, dict(zero), {"min_bags_found_delta": 0, "max_false_alarm_increase": 2})
    assert better is False and "test found no bags" in reason
    better, _ = rules.is_better(zero, None, {})
    assert better is False
