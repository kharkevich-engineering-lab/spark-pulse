"""The helper's trust chain, the Python side (#299, #302).

The same format `helper/src/trust.rs` verifies on a node: a root-signed
certificate for a release key, and a release-key signature over a
length-prefixed bundle message. `scripts/helper-trust.py` issues and signs with
it; `build_bundle` verifies the signature it packs with it, and the shared test
vectors hold it to the Rust verifier.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

BUNDLE_TAG = b"spark-pulse-helper-v1"
CERT_TAG = b"spark-pulse-helper-cert-v1"
SCOPE = "helper-release"

REASONS = {
    "no_roots": "no trust roots compiled in",
    "malformed_cert": "the certificate is malformed",
    "untrusted_root": "the certificate is not signed by a trusted root",
    "unsupported_scope": "the certificate is not scoped to helper releases",
    "invalid_ratchet": "the certificate raises the minimum serial above its own serial",
    "revoked": "the certificate's serial is below the minimum accepted serial",
    "malformed_signature": "the bundle signature is malformed",
    "bad_signature": "the bundle signature does not match this target, version, protocol and binary",
}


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
    if ratchet > serial:
        raise Refusal("invalid_ratchet")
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
            if len(line) != 64 or not all(c in "0123456789abcdefABCDEF" for c in line):
                raise ValueError(f"not a 64-digit hex public key: {line}")
            roots.append(bytes.fromhex(line))
    return roots
