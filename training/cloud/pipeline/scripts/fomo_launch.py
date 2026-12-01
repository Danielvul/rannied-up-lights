#!/usr/bin/env python3
"""Run training/train/train_fomo.py unchanged, on the VM's synced dataset, with its output in a work folder,
and optionally starting from an earlier model's weights instead of ImageNet ("improve" rounds).

Runs with the training venv (it needs TensorFlow and Vela):
    training/.venv-train/bin/python cloud/pipeline/scripts/fomo_launch.py \\
        --dataset /var/lib/opencorn/dataset --out /var/lib/opencorn/runs/v7 [--start-from fomo.keras] \\
        -- --model-name cloud-boardcam,opencorn-night --epochs 40

train_fomo.py reads its dataset folder and writes its output next to itself through module-level names
(DATASET_DIR, HERE), so this sets those and calls its main(). Output lands in <out>/train/models/ and
<out>/train/work/<run>/ (fomo.keras, fomo_int8.tflite, vela/).
"""

import argparse
import sys
from pathlib import Path

TRAINING = Path(__file__).resolve().parents[3]  # training/


def main():
    argv = sys.argv[1:]
    rest = argv[argv.index("--") + 1:] if "--" in argv else []
    ours = argv[:argv.index("--")] if "--" in argv else argv
    ap = argparse.ArgumentParser()
    ap.add_argument("--dataset", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--start-from", help="a fomo.keras to keep training instead of starting from ImageNet")
    ap.add_argument("--training-dir", default=str(TRAINING))
    args = ap.parse_args(ours)

    sys.path.insert(0, str(Path(args.training_dir) / "train"))
    sys.path.insert(0, args.training_dir)
    import train_fomo  # noqa: PLC0415

    train_fomo.DATASET_DIR = Path(args.dataset)
    train_fomo.HERE = Path(args.out) / "train"  # work/ and models/ go here; VELA was already fixed at import
    train_fomo.HERE.mkdir(parents=True, exist_ok=True)

    if args.start_from:
        fresh = train_fomo.build

        def warm(size, tf):
            model = tf.keras.models.load_model(args.start_from, compile=False)
            if tuple(model.input_shape[1:3]) != (size, size):
                print(f"{args.start_from} takes {model.input_shape[1:3]}, not {size}: starting from ImageNet")
                return fresh(size, tf)
            print(f"Starting from {args.start_from}")
            return model

        train_fomo.build = warm

    sys.argv = ["train_fomo.py", *rest]
    train_fomo.main()


if __name__ == "__main__":
    main()
