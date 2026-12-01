"""OpenCorn CA and the VM's server certificate (EC P-256). Private keys only ever go through stdin/stdout or
files the caller names; nothing here prints a private key unless asked to with `new-key`.

  certs.py new-key                                    a new P-256 private key PEM on stdout (make_ca.sh stores it)
  certs.py ca-cert --out FILE [--days N]              CA key on stdin -> self-signed CA cert
  certs.py check-ca --cert FILE                       CA key on stdin: exit 0 if the cert belongs to it
  certs.py server --ca-cert FILE --name DNS [--ip IP] --cert-out FILE --key-out FILE [--days N]
                                                      CA key on stdin -> new server key + cert signed by the CA
  certs.py show FILE                                  subject, SANs and dates of a cert
"""
import argparse
import datetime as dt
import ipaddress
import os
import sys

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

CA_NAME = "OpenCorn CA"


def new_key():
    return ec.generate_private_key(ec.SECP256R1())


def key_pem(key):
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption())


def load_key(pem):
    key = serialization.load_pem_private_key(pem, password=None)
    if not isinstance(key, ec.EllipticCurvePrivateKey) or key.curve.name != "secp256r1":
        raise SystemExit("CA key must be EC P-256")
    return key


def ca_cert(key, days=3650, now=None):
    now = now or dt.datetime.now(dt.timezone.utc)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, CA_NAME),
                      x509.NameAttribute(NameOID.ORGANIZATION_NAME, "OpenCorn")])
    pub = key.public_key()
    return (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(pub)
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(minutes=5)).not_valid_after(now + dt.timedelta(days=days))
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
            .add_extension(x509.KeyUsage(digital_signature=True, key_cert_sign=True, crl_sign=True,
                                         content_commitment=False, key_encipherment=False, data_encipherment=False,
                                         key_agreement=False, encipher_only=False, decipher_only=False), critical=True)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(pub), critical=False)
            .sign(key, hashes.SHA256()))


def server_cert(ca_key, ca, name, ips=(), days=730, now=None):
    now = now or dt.datetime.now(dt.timezone.utc)
    key = new_key()
    sans = [x509.DNSName(name)] + [x509.IPAddress(ipaddress.ip_address(i)) for i in ips]
    cert = (x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)]))
            .issuer_name(ca.subject).public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(minutes=5)).not_valid_after(now + dt.timedelta(days=days))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.KeyUsage(digital_signature=True, key_cert_sign=False, crl_sign=False,
                                         content_commitment=False, key_encipherment=False, data_encipherment=False,
                                         key_agreement=False, encipher_only=False, decipher_only=False), critical=True)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .add_extension(x509.SubjectAlternativeName(sans), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
            .sign(ca_key, hashes.SHA256()))
    return key, cert


def cert_pem(cert):
    return cert.public_bytes(serialization.Encoding.PEM)


def same_key(cert, key):
    pub = lambda k: k.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    return pub(cert.public_key()) == pub(key.public_key())


def write_private(path, data):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    os.chmod(path, 0o600)


def describe(cert):
    try:
        sans = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        san = ", ".join(str(v.value) for v in sans)
    except x509.ExtensionNotFound:
        san = "-"
    return (f"subject {cert.subject.rfc4514_string()}\nissuer  {cert.issuer.rfc4514_string()}\n"
            f"SANs    {san}\nvalid   {cert.not_valid_before_utc:%Y-%m-%d} to {cert.not_valid_after_utc:%Y-%m-%d}")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("new-key")
    p = sub.add_parser("ca-cert")
    p.add_argument("--out", required=True)
    p.add_argument("--days", type=int, default=3650)
    p = sub.add_parser("check-ca")
    p.add_argument("--cert", required=True)
    p = sub.add_parser("server")
    p.add_argument("--ca-cert", required=True)
    p.add_argument("--name", required=True)
    p.add_argument("--ip", action="append", default=[])
    p.add_argument("--cert-out", required=True)
    p.add_argument("--key-out", required=True)
    p.add_argument("--days", type=int, default=730)
    p = sub.add_parser("show")
    p.add_argument("file")
    a = ap.parse_args(argv)

    if a.cmd == "new-key":
        sys.stdout.buffer.write(key_pem(new_key()))
        return
    if a.cmd == "show":
        print(describe(x509.load_pem_x509_certificate(open(a.file, "rb").read())))
        return
    ca_key = load_key(sys.stdin.buffer.read())
    if a.cmd == "ca-cert":
        open(a.out, "wb").write(cert_pem(ca_cert(ca_key, a.days)))
        print(f"wrote {a.out}")
    elif a.cmd == "check-ca":
        sys.exit(0 if same_key(x509.load_pem_x509_certificate(open(a.cert, "rb").read()), ca_key) else 1)
    elif a.cmd == "server":
        ca = x509.load_pem_x509_certificate(open(a.ca_cert, "rb").read())
        if not same_key(ca, ca_key):
            raise SystemExit(f"{a.ca_cert} doesn't belong to the CA key in the Keychain")
        key, cert = server_cert(ca_key, ca, a.name, a.ip, a.days)
        write_private(a.key_out, key_pem(key))
        open(a.cert_out, "wb").write(cert_pem(cert))
        print(f"wrote {a.cert_out} and {a.key_out}\n" + describe(cert))


if __name__ == "__main__":
    main()
