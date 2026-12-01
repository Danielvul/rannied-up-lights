#!/usr/bin/env python3
"""The fair test: run one 8-bit FOMO model on the fixed hand-checked test set and count bags found and
false alarms. Prints one line of JSON.

    training/.venv-train/bin/python cloud/pipeline/scripts/fair_test.py \\
        --test-dir /var/lib/opencorn/testset --model model_int8.tflite --threshold 0.70

The Vela file only runs on the V2's NPU, so this runs the same model before Vela (fomo_int8.tflite) on
the CPU. Only frames you labelled by hand count (review.json: ok, boxes or none); anything with only an
AI label is skipped, so the test never depends on the labellers. Scoring is train_fomo.score(): a bag is
found if a cell above the threshold is within 1.5 cells of its centre; a false alarm is an empty frame
with any cell above it.
"""

import argparse
import json
import sys
from pathlib import Path

import numpy as np

TRAINING = Path(__file__).resolve().parents[3]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--test-dir", required=True)
    ap.add_argument("--model", required=True, help="the 8-bit TFLite model (before Vela)")
    ap.add_argument("--threshold", type=float, default=0.7, help="cell score that counts as a dot, 0-1")
    ap.add_argument("--training-dir", default=str(TRAINING))
    args = ap.parse_args()

    sys.path.insert(0, str(Path(args.training_dir) / "train"))
    sys.path.insert(0, args.training_dir)
    import labels  # noqa: PLC0415
    import tensorflow as tf  # noqa: PLC0415
    import train_fomo  # noqa: PLC0415

    ai_label = labels.final

    def hand_only(frame):  # leave out frames nobody checked
        boxes, why = ai_label(frame)
        return (boxes, why) if frame.get("review") else (None, "not checked by hand")

    labels.final = hand_only
    train_fomo.DATASET_DIR = Path(args.test_dir)

    it = tf.lite.Interpreter(model_path=args.model)
    it.allocate_tensors()
    inp, out = it.get_input_details()[0], it.get_output_details()[0]
    size = int(inp["shape"][1])
    clips = labels.summary(args.test_dir)
    if not clips:
        sys.exit(f"no recordings in {args.test_dir}")
    x, _, info = train_fomo.load(clips, size)
    x = train_fomo.as_float(x)  # load() gives uint8 0..255; the model takes 0..1

    preds = []
    i_scale, i_zero = inp["quantization"]
    o_scale, o_zero = out["quantization"]
    for frame in x:
        q = frame[None]
        if inp["dtype"] != np.float32:
            q = np.clip(np.round(q / i_scale + i_zero), -128, 127).astype(inp["dtype"])
        it.set_tensor(inp["index"], q)
        it.invoke()
        p = it.get_tensor(out["index"])[0]
        if out["dtype"] != np.float32:
            p = (p.astype(np.float32) - o_zero) * o_scale
        preds.append(p)
    s = train_fomo.score(np.stack(preds), info, args.threshold, size)
    print(json.dumps({
        "bags_found": s["found"], "bags_total": s["found"] + s["missed"],
        "false_alarms": s["false_alarm"], "frames_total": len(info),
        "empty_frames": s["false_alarm"] + s["correctly_empty"], "centre_error_px": s["centre_error_px"],
        "threshold": args.threshold, "recordings": len(clips),
    }))


if __name__ == "__main__":
    main()
