#!/usr/bin/env python3
"""Offline issuing tool for the helper's trust chain (#299).

Two root keys (held offline by the owner) sign a certificate for a release key;
the release key signs each helper bundle. Formats are specified in
`helper/src/trust.rs`, which is the verifier on the node. This tool reads and
writes only the files a caller names and never touches the network.

    helper-trust.py gen-root --out root1.key --pub root1.pub
    helper-trust.py gen-release-key --out release.key --pub release.pub
    helper-trust.py issue-cert --root-key root1.key --release-pub release.pub \
        --serial 1 --min-serial-ratchet 1 --out release.cert
    helper-trust.py sign --release-key release.key --target aarch64-unknown-linux-gnu \
        --version 1.2.3 --protocol 1 --binary spark-pulse-helper --out helper.sig
    helper-trust.py verify --roots roots.pub --cert release.cert --sig helper.sig \
        --target aarch64-unknown-linux-gnu --version 1.2.3 --protocol 1 \
        --binary spark-pulse-helper
    helper-trust.py vectors      # regenerate helper/trust/test-roots.pub + vectors

A private key file holds the 32-byte seed as 64 hex digits (written 0600); a
public key file holds the 32-byte public key as 64 hex digits; a roots file is
one public key per line, `#` starting a comment. Exit status of `verify` is 0
when accepted, 1 when refused (the reason is printed).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import struct
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

BUNDLE_TAG = b"spark-pulse-helper-v1"
CERT_TAG = b"spark-pulse-helper-cert-v1"
SCOPE = "helper-release"

REASONS = {
    "no_roots": "no trust roots compiled in",
    "malformed_cert": "the certificate is malformed",
    "untrusted_root": "the certificate is not signed by a trusted root",
    "unsupported_scope": "the certificate is not scoped to helper releases",
    "revoked": "the certificate's serial is below the minimum accepted serial",
    "malformed_signature": "the bundle signature is malformed",
    "bad_signature": "the bundle signature does not match this target, version, protocol and binary",
}

REPO = Path(__file__).resolve().parent.parent


class Refusal(Exception):
    def __init__(self, reason: str):
        super().__init__(REASONS[reason])
        self.reason = reason


@dataclass
class Verified:
    serial: int
    min_serial_ratchet: int


def _put(field: bytes) -> bytes:
    return struct.pack(">I", len(field)) + field


def bundle_message(
    target: str, version: str, protocol: int, binary_sha256: bytes
) -> bytes:
    if len(binary_sha256) != 32:
        raise ValueError("binary_sha256 must be 32 bytes")
    return (
        BUNDLE_TAG
        + _put(target.encode())
        + _put(version.encode())
        + struct.pack(">I", protocol)
        + binary_sha256
    )


def encode_cert(
    serial: int,
    public_key: bytes,
    scope: str,
    issued_unix: int,
    min_serial_ratchet: int,
) -> bytes:
    if len(public_key) != 32:
        raise ValueError("public_key must be 32 bytes")
    return (
        CERT_TAG
        + struct.pack(">Q", serial)
        + public_key
        + _put(scope.encode())
        + struct.pack(">q", issued_unix)
        + struct.pack(">Q", min_serial_ratchet)
    )


def decode_cert(data: bytes):
    """Return (serial, public_key, scope, issued_unix, ratchet), or None."""
    if not data.startswith(CERT_TAG):
        return None
    rest = data[len(CERT_TAG) :]
    try:
        serial = struct.unpack_from(">Q", rest, 0)[0]
        key = rest[8:40]
        (length,) = struct.unpack_from(">I", rest, 40)
        scope = rest[44 : 44 + length]
        pos = 44 + length
        issued = struct.unpack_from(">q", rest, pos)[0]
        ratchet = struct.unpack_from(">Q", rest, pos + 8)[0]
    except struct.error:
        return None
    if len(key) != 32 or len(scope) != length or len(rest) != pos + 16:
        return None
    try:
        return serial, key, scope.decode(), issued, ratchet
    except UnicodeDecodeError:
        return None


# Ed25519's field, group order and curve constant (RFC 8032), for the strict
# checks `ed25519-dalek`'s `verify_strict` makes and OpenSSL does not.
_P = 2**255 - 19
_L = 2**252 + 27742317777372353535851937790883648493
_D = -121665 * pow(121666, _P - 2, _P) % _P
_SQRT_M1 = pow(2, (_P - 1) // 4, _P)


def _decode_point(encoded: bytes):
    """The affine point an encoding names, or ``None`` when it names none. A
    non-canonical ``y`` is reduced, as dalek's decompression does."""
    y = int.from_bytes(encoded, "little")
    sign, y = y >> 255, (y & ((1 << 255) - 1)) % _P
    x2 = (y * y - 1) * pow(_D * y * y + 1, _P - 2, _P) % _P
    x = pow(x2, (_P + 3) // 8, _P)
    if (x * x - x2) % _P:
        x = x * _SQRT_M1 % _P
    if (x * x - x2) % _P:
        return None
    if x & 1 != sign:
        x = (_P - x) % _P
    return x, y


def _add(a, b):
    (x1, y1), (x2, y2) = a, b
    t = _D * x1 * x2 * y1 * y2 % _P
    return (
        (x1 * y2 + x2 * y1) * pow(1 + t, _P - 2, _P) % _P,
        (y1 * y2 + x1 * x2) * pow(1 - t, _P - 2, _P) % _P,
    )


def _small_order(encoded: bytes) -> bool:
    """Whether the encoding names a point of order dividing 8 (or no point at
    all, which is refused the same way)."""
    point = _decode_point(encoded)
    if point is None:
        return True
    for _ in range(3):
        point = _add(point, point)
    return point == (0, 1)


def _check(key: bytes, message: bytes, sig: bytes) -> bool:
    """``verify_strict``: refuse a non-canonical S (S >= L) and a small-order
    public key or R, then verify. `cryptography` exposes no strict mode and
    OpenSSL accepts a small-order key with a trivial signature, so the checks
    are made here and the shared vectors hold both verifiers to them."""
    if len(key) != 32 or len(sig) != 64:
        return False
    if int.from_bytes(sig[32:], "little") >= _L:
        return False
    if _small_order(key) or _small_order(sig[:32]):
        return False
    try:
        Ed25519PublicKey.from_public_bytes(key).verify(sig, message)
    except (InvalidSignature, ValueError):
        return False
    return True


def verify_bundle(
    roots: list[bytes],
    min_serial: int,
    expected_target: str,
    expected_protocol: int,
    binary_sha256: bytes,
    version: str,
    sig: bytes,
    cert: bytes,
) -> Verified:
    """The same checks, in the same order, as `trust::verify_bundle`."""
    if not roots:
        raise Refusal("no_roots")
    if len(cert) <= 64:
        raise Refusal("malformed_cert")
    encoded, root_sig = cert[:-64], cert[-64:]
    parsed = decode_cert(encoded)
    if parsed is None:
        raise Refusal("malformed_cert")
    serial, public_key, scope, _issued, ratchet = parsed
    if not any(_check(root, encoded, root_sig) for root in roots):
        raise Refusal("untrusted_root")
    if scope != SCOPE:
        raise Refusal("unsupported_scope")
    if serial < min_serial:
        raise Refusal("revoked")
    if len(sig) != 64:
        raise Refusal("malformed_signature")
    message = bundle_message(expected_target, version, expected_protocol, binary_sha256)
    if not _check(public_key, message, sig):
        raise Refusal("bad_signature")
    return Verified(serial, ratchet)


def parse_roots(text: str) -> list[bytes]:
    roots = []
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            key = bytes.fromhex(line)
            if len(key) != 32:
                raise ValueError(f"not 32 bytes: {line}")
            roots.append(key)
    return roots


# --- key files ---------------------------------------------------------------


def _public_bytes(private: Ed25519PrivateKey) -> bytes:
    return private.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )


def _seed(private: Ed25519PrivateKey) -> bytes:
    return private.private_bytes(
        serialization.Encoding.Raw,
        serialization.PrivateFormat.Raw,
        serialization.NoEncryption(),
    )


def load_private(path: str) -> Ed25519PrivateKey:
    return Ed25519PrivateKey.from_private_bytes(
        bytes.fromhex(Path(path).read_text().strip())
    )


def load_public(path: str) -> bytes:
    key = bytes.fromhex(Path(path).read_text().strip())
    if len(key) != 32:
        raise SystemExit(f"{path}: not a 32-byte public key")
    return key


def _write_private(path: str, private: Ed25519PrivateKey) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(_seed(private).hex() + "\n")


def _write_public(path: str, key: bytes) -> None:
    Path(path).write_text(key.hex() + "\n")


def _generate(out: str, pub: str) -> None:
    private = Ed25519PrivateKey.generate()
    _write_private(out, private)
    _write_public(pub, _public_bytes(private))


# --- commands ----------------------------------------------------------------


def _file_sha256(path: str) -> bytes:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.digest()


def issue_cert(
    root: Ed25519PrivateKey,
    release_pub: bytes,
    serial: int,
    min_serial_ratchet: int,
    issued_unix: int,
    scope: str = SCOPE,
) -> bytes:
    encoded = encode_cert(serial, release_pub, scope, issued_unix, min_serial_ratchet)
    return encoded + root.sign(encoded)


def cmd_issue_cert(args) -> int:
    cert = issue_cert(
        load_private(args.root_key),
        load_public(args.release_pub),
        args.serial,
        args.min_serial_ratchet,
        args.issued_unix if args.issued_unix is not None else int(time.time()),
    )
    Path(args.out).write_bytes(cert)
    return 0


def cmd_sign(args) -> int:
    message = bundle_message(
        args.target, args.version, args.protocol, _file_sha256(args.binary)
    )
    Path(args.out).write_bytes(load_private(args.release_key).sign(message))
    return 0


def cmd_verify(args) -> int:
    try:
        roots = (
            parse_roots(Path(args.roots).read_text())
            if Path(args.roots).exists()
            else []
        )
        verified = verify_bundle(
            roots,
            args.min_serial,
            args.target,
            args.protocol,
            _file_sha256(args.binary),
            args.version,
            Path(args.sig).read_bytes(),
            Path(args.cert).read_bytes(),
        )
    except Refusal as refusal:
        print(f"refused ({refusal.reason}): {refusal}", file=sys.stderr)
        return 1
    print(
        f"accepted: serial={verified.serial} min_serial_ratchet={verified.min_serial_ratchet}"
    )
    return 0


# --- shared test vectors -------------------------------------------------------


def _test_key(label: str) -> Ed25519PrivateKey:
    """A fixed, public, worthless key: the seed is the hash of its label."""
    return Ed25519PrivateKey.from_private_bytes(
        hashlib.sha256(b"spark-pulse-test-" + label.encode()).digest()
    )


def build_vectors() -> tuple[str, dict]:
    root_a, root_b, stranger = (
        _test_key("root-a"),
        _test_key("root-b"),
        _test_key("stranger"),
    )
    release, other = _test_key("release"), _test_key("other-release")
    roots = [_public_bytes(root_a), _public_bytes(root_b)]
    roots_text = (
        "# TEST ROOTS ONLY. Compiled under cfg(test); a release build must never contain them.\n"
        "# Generated by scripts/helper-trust.py vectors from fixed, public seeds.\n"
        + "".join(key.hex() + "\n" for key in roots)
    )
    binary = b"\x7fELF fake helper binary for test vectors"
    digest = hashlib.sha256(binary).digest()
    target, version, protocol, issued = (
        "aarch64-unknown-linux-gnu",
        "1.2.3",
        1,
        1_800_000_000,
    )

    def case(name, expect, **over):
        c = {
            "name": name,
            "roots": [k.hex() for k in roots],
            "min_serial": 1,
            "target": target,
            "version": version,
            "protocol": protocol,
            "binary_sha256": digest.hex(),
            "sig": release.sign(
                bundle_message(target, version, protocol, digest)
            ).hex(),
            "cert": issue_cert(root_a, _public_bytes(release), 5, 4, issued).hex(),
            "expect": expect,
        }
        c.update(over)
        if expect == "accepted":
            c.setdefault("serial", 5)
            c.setdefault("min_serial_ratchet", 4)
        return c

    def sig_for(t, v, p, d):
        return release.sign(bundle_message(t, v, p, d)).hex()

    good_cert = issue_cert(root_a, _public_bytes(release), 5, 4, issued)
    identity = b"\x01" + bytes(31)  # y = 1: the neutral point, order 1
    flipped = bytearray(good_cert)
    flipped[len(CERT_TAG) + 3] ^= 1  # a serial byte, root signature untouched
    cases = [
        case("accepted", "accepted"),
        case(
            "accepted-second-root",
            "accepted",
            cert=issue_cert(root_b, _public_bytes(release), 5, 4, issued).hex(),
        ),
        case("accepted-serial-equals-min-serial", "accepted", min_serial=5),
        case(
            "wrong-root",
            "untrusted_root",
            cert=issue_cert(stranger, _public_bytes(release), 5, 4, issued).hex(),
        ),
        case("revoked-serial", "revoked", min_serial=6),
        case(
            "tampered-binary",
            "bad_signature",
            binary_sha256=hashlib.sha256(binary + b"!").hexdigest(),
        ),
        case("wrong-target", "bad_signature", target="x86_64-unknown-linux-gnu"),
        case("wrong-version", "bad_signature", version="1.2.4"),
        case("wrong-protocol", "bad_signature", protocol=2),
        case(
            "ambiguous-boundary",
            "bad_signature",
            # Signed as ("x86_64-linux", "1.2.3"); presented shifted by one byte.
            target="x86_64-linu",
            version="x1.2.3",
            sig=sig_for("x86_64-linux", "1.2.3", protocol, digest),
        ),
        case(
            "signature-by-another-key",
            "bad_signature",
            sig=other.sign(bundle_message(target, version, protocol, digest)).hex(),
        ),
        case("tampered-certificate", "untrusted_root", cert=bytes(flipped).hex()),
        case(
            "wrong-scope",
            "unsupported_scope",
            cert=issue_cert(
                root_a, _public_bytes(release), 5, 4, issued, scope="something-else"
            ).hex(),
        ),
        case(
            # The identity point as the release key, with the trivial signature
            # (R = identity, S = 0) that a non-strict verifier accepts for any
            # message.
            "small-order-release-key",
            "bad_signature",
            cert=issue_cert(root_a, identity, 5, 4, issued).hex(),
            sig=(identity + bytes(32)).hex(),
        ),
        case(
            "non-canonical-s",
            "bad_signature",
            sig=(
                lambda good: (
                    good[:32]
                    + (int.from_bytes(good[32:], "little") + _L).to_bytes(32, "little")
                ).hex()
            )(release.sign(bundle_message(target, version, protocol, digest))),
        ),
        case(
            "small-order-root",
            "untrusted_root",
            roots=[identity.hex()],
            cert=(lambda body: (body + identity + bytes(32)).hex())(good_cert[:-64]),
        ),
        case("truncated-certificate", "malformed_cert", cert=good_cert[:50].hex()),
        case(
            "trailing-bytes-in-certificate",
            "malformed_cert",
            cert=(lambda body: (body + root_a.sign(body)).hex())(
                good_cert[:-64] + b"\x00"
            ),
        ),
        case(
            "short-signature",
            "malformed_signature",
            sig=sig_for(target, version, protocol, digest)[:-2],
        ),
        case("no-roots", "no_roots", roots=[]),
    ]
    return roots_text, {
        "description": "Shared by helper/tests/trust.rs and tests/test_helper_trust.py.",
        "cases": cases,
    }


def cmd_vectors(args) -> int:
    roots_text, doc = build_vectors()
    roots_path = REPO / "helper" / "trust" / "test-roots.pub"
    vectors_path = REPO / "helper" / "tests" / "vectors" / "trust.json"
    roots_path.parent.mkdir(parents=True, exist_ok=True)
    vectors_path.parent.mkdir(parents=True, exist_ok=True)
    roots_path.write_text(roots_text)
    vectors_path.write_text(json.dumps(doc, indent=2) + "\n")
    print(f"wrote {roots_path} and {vectors_path}")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)

    for name in ("gen-root", "gen-release-key"):
        p = sub.add_parser(name)
        p.add_argument("--out", required=True, help="private key file (new, 0600)")
        p.add_argument("--pub", required=True, help="public key file")
        p.set_defaults(func=lambda a: (_generate(a.out, a.pub), 0)[1])

    p = sub.add_parser("issue-cert")
    p.add_argument("--root-key", required=True)
    p.add_argument("--release-pub", required=True)
    p.add_argument("--serial", type=int, required=True)
    p.add_argument("--min-serial-ratchet", type=int, required=True)
    p.add_argument("--issued-unix", type=int)
    p.add_argument("--out", required=True)
    p.set_defaults(func=cmd_issue_cert)

    def bundle_args(p):
        p.add_argument("--target", required=True)
        p.add_argument("--version", required=True)
        p.add_argument("--protocol", type=int, required=True)
        p.add_argument("--binary", required=True)

    p = sub.add_parser("sign")
    p.add_argument("--release-key", required=True)
    bundle_args(p)
    p.add_argument("--out", required=True)
    p.set_defaults(func=cmd_sign)

    p = sub.add_parser("verify")
    p.add_argument("--roots", required=True)
    p.add_argument("--cert", required=True)
    p.add_argument("--sig", required=True)
    p.add_argument("--min-serial", type=int, default=0)
    bundle_args(p)
    p.set_defaults(func=cmd_verify)

    p = sub.add_parser("vectors", help="regenerate the test roots and shared vectors")
    p.set_defaults(func=cmd_vectors)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
