#!/bin/bash
# On the VM, once (and again after an Ubuntu upgrade): the training venv that train_fomo.py and the fair
# test run in. It has to be training/.venv-train, because train_fomo.py finds Vela there. provision_vm.sh's
# rsync leaves it alone (it skips .venv*). About 1.5 GB.
#
#   sudo bash /opt/opencorn/training/cloud/pipeline/setup_train_venv.sh
set -euo pipefail
TRAINING="$(cd "$(dirname "$0")/../.." && pwd)"
VENV="$TRAINING/.venv-train"
[ -x "$VENV/bin/python" ] || python3 -m venv "$VENV"
"$VENV/bin/pip" install -q --upgrade pip
# as train/setup.sh, minus the YOLO/ONNX tools: TensorFlow for training and the 8-bit export, Vela 4.1 to
# match the Ethos-U driver in the V2 firmware
"$VENV/bin/pip" install -q "tensorflow-cpu>=2.16,<2.20" "ethos-u-vela==4.1.0" numpy opencv-python-headless
"$VENV/bin/python" -c "import tensorflow, ethosu.vela, cv2; print('ready: tensorflow', tensorflow.__version__)"
chmod -R a+rX "$VENV"
systemctl restart opencorn-trainer 2>/dev/null || true
