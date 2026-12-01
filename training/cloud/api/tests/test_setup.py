"""The Mac-side setup helpers: certs.py, and new_device_key.sh never printing the key."""
import datetime as dt
import hashlib
import importlib.util
import ipaddress
import os
import re
import subprocess
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec

SETUP = Path(__file__).resolve().parents[2] / "setup"
spec = importlib.util.spec_from_file_location("certs", SETUP / "certs.py")
certs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(certs)


def test_ca_and_server_cert():
    ca_key = certs.new_key()
    ca = certs.ca_cert(ca_key)
    assert ca.extensions.get_extension_for_class(x509.BasicConstraints).value.ca
    key, cert = certs.server_cert(ca_key, ca, "cam.example.com", ["203.0.113.7"])
    assert isinstance(key.curve, ec.SECP256R1)
    ca.public_key().verify(cert.signature, cert.tbs_certificate_bytes, ec.ECDSA(hashes.SHA256()))
    sans = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert sans.get_values_for_type(x509.DNSName) == ["cam.example.com"]
    assert sans.get_values_for_type(x509.IPAddress) == [ipaddress.ip_address("203.0.113.7")]
    days = (cert.not_valid_after_utc - cert.not_valid_before_utc).days
    assert 729 <= days <= 731
    assert not cert.extensions.get_extension_for_class(x509.BasicConstraints).value.ca
    assert certs.same_key(ca, ca_key) and not certs.same_key(ca, certs.new_key())


def test_cli_round_trip(tmp_path):
    py = os.sys.executable
    key_pem = subprocess.run([py, SETUP / "certs.py", "new-key"], capture_output=True, check=True).stdout
    ca = tmp_path / "ca.pem"
    subprocess.run([py, SETUP / "certs.py", "ca-cert", "--out", ca], input=key_pem, check=True, capture_output=True)
    assert subprocess.run([py, SETUP / "certs.py", "check-ca", "--cert", ca], input=key_pem).returncode == 0
    other = subprocess.run([py, SETUP / "certs.py", "new-key"], capture_output=True, check=True).stdout
    assert subprocess.run([py, SETUP / "certs.py", "check-ca", "--cert", ca], input=other).returncode == 1
    out = subprocess.run([py, SETUP / "certs.py", "server", "--ca-cert", ca, "--name", "cam.example.com",
                          "--cert-out", tmp_path / "s.crt", "--key-out", tmp_path / "s.key"],
                         input=key_pem, capture_output=True, check=True)
    assert b"PRIVATE KEY" not in out.stdout + out.stderr
    assert (tmp_path / "s.key").stat().st_mode & 0o777 == 0o600


def test_new_device_key_hides_key(tmp_path):
    out = tmp_path / "device_secrets.h"
    env = {**os.environ, "OPENCORN_DEVICE_SECRETS": str(out)}
    r = subprocess.run(["/bin/bash", SETUP / "new_device_key.sh", "boardcam"], env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    text = out.read_text()
    assert '#define DEVICE_NAME "boardcam"' in text
    key = re.search(r'#define DEVICE_KEY "([0-9a-f]{64})"', text).group(1)
    assert key not in r.stdout + r.stderr
    assert f"boardcam {hashlib.sha256(key.encode()).hexdigest()}" in r.stdout
    assert out.stat().st_mode & 0o777 == 0o600
    again = subprocess.run(["/bin/bash", SETUP / "new_device_key.sh", "boardcam"], env=env, capture_output=True)
    assert again.returncode != 0 and out.read_text() == text  # won't overwrite without --force
