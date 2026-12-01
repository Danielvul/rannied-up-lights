#!/usr/bin/env python3
"""A pretend camera: does what the firmware does, against the real VM, so the whole loop can be tested without
the board. Uses the system Python (standard library only).

    cloud/setup/sim_camera.py add                      make a key for device "simcam" (Keychain item
                                                       opencorn-device-simcam) and print the hash for the portal
    cloud/setup/sim_camera.py mode                     GET /mode, as the camera does when it starts
    cloud/setup/sim_camera.py upload DIR...            each DIR (a recording: NNN.jpg files) becomes one clip:
                                                       POST /clips, PUT clip.bin to S3, POST /clips/<id>/done
    cloud/setup/sim_camera.py follow [--minutes 240]   GET /status every 10 s, like the camera while a model
                                                       trains; installs what it's offered (download from the Hub
                                                       with the pull token, check size, SHA-256 and the file,
                                                       POST /installed) and stops once it has

--device NAME picks another device (default simcam). The VM's name comes from site.env (OPENCORN_HOSTNAME) and
its certificate is checked against opencorn-ca.pem only, as the camera does. The device key is read from the
Keychain and never printed.
"""
import argparse
import hashlib
import json
import os
import secrets
import ssl
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
MAX_CLIP = 512 * 1024


def site(key):
    v = os.environ.get(key)
    if v:
        return v
    f = HERE / "site.env"
    if f.exists():
        for line in f.read_text().splitlines():
            if line.startswith(key + "="):
                return line.split("=", 1)[1].split("#")[0].strip()
    sys.exit(f"{key} isn't set: fill in cloud/setup/site.env")


def keychain_item(device):
    return f"opencorn-device-{device}"


def device_key(device):
    r = subprocess.run(["security", "find-generic-password", "-s", keychain_item(device), "-w"],
                       capture_output=True, text=True)
    if r.returncode or not r.stdout.strip():
        sys.exit(f"no key for {device}: run `sim_camera.py --device {device} add` first")
    return r.stdout.strip()


class Camera:
    def __init__(self, device):
        self.device, self.key = device, device_key(device)
        self.base = f"https://{site('OPENCORN_HOSTNAME')}/api/v1"
        self.vm_tls = ssl.create_default_context(cafile=str(HERE / "opencorn-ca.pem"))  # our CA only

    def call(self, method, path, body=None, timeout=15):
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(self.base + path, data=data, method=method,
                                     headers={"Authorization": f"Bearer {self.key}", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, context=self.vm_tls, timeout=timeout) as r:
                return json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            raise SystemExit(f"{method} {path}: HTTP {e.code} {e.read()[:200].decode(errors='replace')}")

    def upload(self, folder, trigger="motion"):
        jpgs = sorted(Path(folder).glob("[0-9][0-9][0-9].jpg"))
        frames, size = [], 0
        for i, p in enumerate(jpgs):
            jpeg = p.read_bytes()
            if size + 9 + len(jpeg) > MAX_CLIP:
                break
            frames.append(struct.pack("<IIB", len(jpeg), i * 50, 0) + jpeg)  # clip.bin: len, t_ms, score, JPEG
            size += 9 + len(jpeg)
        clip = b"".join(frames)
        j = self.call("POST", "/clips", {"trigger": trigger, "frames": len(frames), "size": len(clip)})
        put = urllib.request.Request(j["upload_url"], data=clip, method="PUT",
                                     headers={"Content-Type": "application/octet-stream", "Content-Length": str(len(clip))})
        t = time.time()
        for attempt in range(3):  # Hippius S3 now and then stalls for a minute; the link stays valid 10 min
            try:
                with urllib.request.urlopen(put, timeout=30) as r:  # S3: normal public certificates
                    assert r.status == 200, r.status
                break
            except (TimeoutError, OSError) as e:
                print(f"  PUT attempt {attempt + 1}: {type(e).__name__}", flush=True)
                if attempt == 2:
                    raise
        up = time.time() - t
        t = time.time()
        done = self.call("POST", f"/clips/{j['clip_id']}/done", timeout=60)
        print(f"clip {j['clip_id']}: {len(frames)} frames, {len(clip)} bytes from {folder}: PUT {up:.1f} s, "
              f"done {time.time() - t:.1f} s -> bar {done['collected']}/{done['round_size']}, "
              f"training {done['training']}", flush=True)
        return j["clip_id"]

    def install(self, inst):
        """What the camera does with an `install` offer, short of flashing the V2."""
        headers = {"Authorization": f"Bearer {inst['token']}"} if inst.get("token") else {}
        t = time.time()
        try:
            with urllib.request.urlopen(urllib.request.Request(inst["url"], headers=headers), timeout=120) as r:
                data = r.read()
                host = urllib.request.urlparse(r.geturl()).hostname
        except urllib.error.HTTPError as e:
            return False, f"download HTTP {e.code}"
        if not host.endswith(".hippius.com"):
            return False, f"download ended on {host}, which the camera refuses"
        if len(data) != inst["size"]:
            return False, f"size {len(data)}, expected {inst['size']}"
        if hashlib.sha256(data).hexdigest() != inst["sha256"]:
            return False, "sha256 mismatch"
        if data[4:8] != b"TFL3" or b"ethos-u" not in data:
            return False, "not a Vela-compiled TFLite model"
        print(f"downloaded {inst['version']}: {len(data)} bytes in {time.time() - t:.1f} s from {host}, "
              f"SHA-256 and file checks passed", flush=True)
        return True, None


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--device", default="simcam")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("add")
    sub.add_parser("mode")
    up = sub.add_parser("upload")
    up.add_argument("dirs", nargs="+")
    up.add_argument("--trigger", choices=["motion", "model"], default="model")
    fo = sub.add_parser("follow")
    fo.add_argument("--minutes", type=float, default=240)
    args = ap.parse_args()

    if args.cmd == "add":
        key = secrets.token_hex(32)
        cmd = f"add-generic-password -U -s {keychain_item(args.device)} -a {args.device} -w {key}\n"
        subprocess.run(["security", "-i"], input=cmd, text=True, capture_output=True, check=True)  # key never in argv
        print(f"{args.device} {hashlib.sha256(key.encode()).hexdigest()}")
        print("Add it in the portal (Cameras -> Add a camera) with that hash.")
        return

    cam = Camera(args.device)
    if args.cmd == "mode":
        print(json.dumps(cam.call("GET", "/mode")))
    elif args.cmd == "upload":
        m = cam.call("GET", "/mode")
        print(f"mode: {json.dumps(m)}", flush=True)
        if m["mode"] != "train":
            sys.exit("training is off: turn it on in the portal first")
        for d in args.dirs:
            cam.upload(d, args.trigger)
            time.sleep(1)
    elif args.cmd == "follow":
        end, last, tried = time.time() + args.minutes * 60, None, set()
        while time.time() < end:
            try:
                s = cam.call("GET", "/status")
            except (OSError, SystemExit) as e:  # like the camera: a failed poll is tried again 10 s later
                print(time.strftime("%H:%M:%S"), f"/status failed: {e}", flush=True)
                time.sleep(10)
                continue
            inst = s.get("install")
            show = {k: s[k] for k in ("collected", "round_size", "training", "result")} | \
                {"install": inst and {k: inst[k] for k in ("version", "size") if k in inst}}
            if show != last:
                print(time.strftime("%H:%M:%S"), json.dumps(show), flush=True)
                last = show
            if inst and inst["version"] not in tried:
                tried.add(inst["version"])
                ok, err = cam.install(inst)
                cam.call("POST", "/installed", {"version": inst["version"], "ok": ok, "error": err})
                print(f"reported /installed {inst['version']}: ok={ok} {err or ''}", flush=True)
                if ok and not s["training"]:
                    return
            time.sleep(10)
        sys.exit("gave up waiting")


if __name__ == "__main__":
    main()
