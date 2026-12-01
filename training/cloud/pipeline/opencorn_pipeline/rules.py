"""Is the new model better than the current one? CONTRACT.md "Training rounds" step 4.

Both are scored on the same fixed test/ set at better_rule.score_threshold:
    bags_found    frames with a bag where the model put a dot within 1.5 grid cells of it
    false_alarms  frames with no bag where the model put a dot anyway
Better = finds at least as many bags (plus min_bags_found_delta) AND adds no more than
max_false_alarm_increase false alarms. Finding one more bag never makes up for a pile of false alarms:
on the board, a false alarm plays the whole win sequence.
"""


def is_better(new, current, rule):
    """(better, reason). current None means there is no model to beat yet."""
    if new.get("bags_total") and not new.get("bags_found") and not (current or {}).get("bags_found"):
        # a model that finds nothing at all on a set with bags in it means the test itself is broken
        return False, (f"the test found no bags with either model ({new['bags_total']} in the set): "
                       "check scripts/fair_test.py before trusting this round")
    if current is None:
        return True, "no current model to compare with"
    need_bags = current["bags_found"] + rule.get("min_bags_found_delta", 0)
    max_false = current["false_alarms"] + rule.get("max_false_alarm_increase", 0)
    found, false = new["bags_found"], new["false_alarms"]
    summary = (f"bags {found} vs {current['bags_found']} (needs {need_bags}+), "
               f"false alarms {false} vs {current['false_alarms']} (allows {max_false} at most)")
    if new.get("frames_total") != current.get("frames_total") or new.get("bags_total") != current.get("bags_total"):
        return False, "not the same test set: " + summary
    if found < need_bags:
        return False, "finds fewer bags: " + summary
    if false > max_false:
        return False, "too many false alarms: " + summary
    return True, "better: " + summary
