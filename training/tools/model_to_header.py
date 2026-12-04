#!/usr/bin/env python3
"""Turn a Vela model (.tflite) into a C header for the V2 flasher's write test.

    python3 tools/model_to_header.py <model_vela.tflite> [out.h]

The default output is esp_modules/v2_flasher/write_test/model_data.h (git ignores it: it's ~6x the model's size).
It refuses a file that isn't a Vela model: "TFL3" at bytes 4-7 and Vela's "ethos-u" operator inside.
"""
import hashlib
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_OUT = os.path.join(HERE, "..", "esp_modules", "v2_flasher", "write_test", "model_data.h")
MAX_MODEL = 0xB0000  # v2_flasher.h V2F_MAX_MODEL (704 KB)


def main():
    if len(sys.argv) not in (2, 3):
        sys.exit(__doc__)
    src = sys.argv[1]
    out = sys.argv[2] if len(sys.argv) == 3 else DEFAULT_OUT
    data = open(src, "rb").read()
    if len(data) < 16 or data[4:8] != b"TFL3":
        sys.exit(f"{src}: no TFL3 at bytes 4-7, not a TFLite model")
    if b"ethos-u" not in data:
        sys.exit(f"{src}: no ethos-u operator, not compiled by Vela")
    if len(data) > MAX_MODEL:
        sys.exit(f"{src}: {len(data)} bytes, the flasher takes at most {MAX_MODEL}")
    sha = hashlib.sha256(data).digest()
    name = os.path.basename(src)

    def rows(b):
        return ",\n".join("  " + ", ".join(f"0x{x:02x}" for x in b[i:i + 16]) for i in range(0, len(b), 16))

    with open(out, "w") as f:
        f.write(f"// Made by tools/model_to_header.py from {name}. Not in git (large): make it again from the model.\n")
        f.write("#pragma once\n")
        f.write(f'#define MODEL_NAME "{name}"\n')
        f.write(f"#define MODEL_SIZE {len(data)}\n")
        f.write(f"// SHA-256 {sha.hex()}\n")
        f.write(f"static const uint8_t MODEL_SHA256[32] = {{\n{rows(sha)}\n}};\n")
        f.write(f"static const uint8_t MODEL_DATA[MODEL_SIZE] = {{\n{rows(data)}\n}};\n")
    print(f"{out}: {name}, {len(data)} bytes, SHA-256 {sha.hex()}")


if __name__ == "__main__":
    main()
