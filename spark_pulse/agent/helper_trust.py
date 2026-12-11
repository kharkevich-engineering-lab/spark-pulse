"""The helper's trust chain, the Python side (#299, #302, #349).

The same format `helper/src/trust.rs` verifies on a node: a root-signed
certificate for a release key, and a release-key signature over a
length-prefixed bundle message. Every key is a pair (Ed25519 and ML-DSA-65) and
every signature is a pair, and both halves must verify; each half signs under a
context naming the level. `scripts/helper-trust.py` issues and signs with it;
`build_bundle` verifies the signature it packs with it, and the shared test
vectors hold it to the Rust verifier.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

# The context each level's component signatures are made under. ML-DSA takes
# it natively; Ed25519 signs `context || 0x00 || message`.
BUNDLE_CONTEXT = b"spark-pulse-helper/bundle/v2"
CERT_CONTEXT = b"spark-pulse-helper/root-cert/v2"
SCOPE = "helper-release"

ED_KEY_LEN = 32
PQ_KEY_LEN = 1952
KEY_LEN = ED_KEY_LEN + PQ_KEY_LEN
ED_SIG_LEN = 64
PQ_SIG_LEN = 3309
SIG_LEN = ED_SIG_LEN + PQ_SIG_LEN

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


COMPONENTS = {
    "ed25519": "ed25519",
    "ml-dsa-65": "ml-dsa-65",
    "both": "ed25519 and ml-dsa-65",
}


class MlDsaUnavailable(RuntimeError):
    """This ``cryptography`` build cannot do ML-DSA: an environment problem, not
    a verdict on a signature, so it is never reported as a refusal."""


class Refusal(Exception):
    def __init__(self, reason: str, component: str | None = None):
        text = REASONS[reason]
        if component:
            text += f" ({COMPONENTS[component]} did not verify)"
        super().__init__(text)
        self.reason = reason
        self.component = component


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
        _put(target.encode())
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
    if len(public_key) != KEY_LEN:
        raise ValueError(f"public_key must be {KEY_LEN} bytes")
    return (
        struct.pack(">Q", serial)
        + public_key
        + _put(scope.encode())
        + struct.pack(">q", issued_unix)
        + struct.pack(">Q", min_serial_ratchet)
    )


def decode_cert(data: bytes):
    """Return (serial, public_key, scope, issued_unix, ratchet), or None."""
    try:
        serial = struct.unpack_from(">Q", data, 0)[0]
        key = data[8 : 8 + KEY_LEN]
        (length,) = struct.unpack_from(">I", data, 8 + KEY_LEN)
        start = 12 + KEY_LEN
        scope = data[start : start + length]
        pos = start + length
        issued = struct.unpack_from(">q", data, pos)[0]
        ratchet = struct.unpack_from(">Q", data, pos + 8)[0]
    except struct.error:
        return None
    if len(key) != KEY_LEN or len(scope) != length or len(data) != pos + 16:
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


def ed25519_input(context: bytes, message: bytes) -> bytes:
    return context + b"\x00" + message


def _check_ed25519(key: bytes, message: bytes, sig: bytes) -> bool:
    """``verify_strict``: refuse a non-canonical S (S >= L) and a small-order
    public key or R, then verify. `cryptography` exposes no strict mode and
    OpenSSL accepts a small-order key with a trivial signature, so the checks
    are made here and the shared vectors hold both verifiers to them."""
    if len(key) != ED_KEY_LEN or len(sig) != ED_SIG_LEN:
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


def _check_ml_dsa(key: bytes, context: bytes, message: bytes, sig: bytes) -> bool:
    if len(key) != PQ_KEY_LEN or len(sig) != PQ_SIG_LEN:
        return False
    # Imported here, so the module (and the control plane) loads on a
    # `cryptography` build without ML-DSA; only verifying with it needs one.
    try:
        from cryptography.exceptions import UnsupportedAlgorithm
        from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA65PublicKey

        MLDSA65PublicKey.from_public_bytes(key).verify(sig, message, context=context)
    except (ImportError, UnsupportedAlgorithm):
        raise MlDsaUnavailable(
            "this cryptography build has no ML-DSA; it needs OpenSSL >= 3.5 "
            "(cryptography >= 49)"
        ) from None
    except (InvalidSignature, ValueError):
        return False
    return True


def check_pair(key: bytes, context: bytes, message: bytes, sig: bytes) -> str | None:
    """Verify both halves of a composite signature; both are always evaluated.
    Returns ``None`` when both verify, else which half failed: ``ed25519``,
    ``ml-dsa-65`` or ``both``. The lengths are fixed and checked first."""
    if len(key) != KEY_LEN or len(sig) != SIG_LEN:
        return "both"
    ed_ok = _check_ed25519(
        key[:ED_KEY_LEN], ed25519_input(context, message), sig[:ED_SIG_LEN]
    )
    pq_ok = _check_ml_dsa(key[ED_KEY_LEN:], context, message, sig[ED_SIG_LEN:])
    if ed_ok and pq_ok:
        return None
    if ed_ok:
        return "ml-dsa-65"
    return "ed25519" if pq_ok else "both"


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
    if len(cert) <= SIG_LEN:
        raise Refusal("malformed_cert")
    encoded, root_sig = cert[:-SIG_LEN], cert[-SIG_LEN:]
    parsed = decode_cert(encoded)
    if parsed is None:
        raise Refusal("malformed_cert")
    serial, public_key, scope, _issued, ratchet = parsed
    failures = [check_pair(root, CERT_CONTEXT, encoded, root_sig) for root in roots]
    if None not in failures:
        # 1-of-N: the root that came closest names the failing half.
        closest = next((f for f in failures if f != "both"), "both")
        raise Refusal("untrusted_root", closest)
    if ratchet > serial:
        raise Refusal("invalid_ratchet")
    if scope != SCOPE:
        raise Refusal("unsupported_scope")
    if serial < min_serial:
        raise Refusal("revoked")
    if len(sig) != SIG_LEN:
        raise Refusal("malformed_signature")
    message = bundle_message(expected_target, version, expected_protocol, binary_sha256)
    failed = check_pair(public_key, BUNDLE_CONTEXT, message, sig)
    if failed:
        raise Refusal("bad_signature", failed)
    return Verified(serial, ratchet)


def parse_roots(text: str) -> list[bytes]:
    roots = []
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            if len(line) != KEY_LEN * 2 or not all(
                c in "0123456789abcdefABCDEF" for c in line
            ):
                raise ValueError(
                    f"not a {KEY_LEN * 2}-digit hex public key: {line[:16]}..."
                )
            key = bytes.fromhex(line)
            # The same rule as trust.rs and build.rs: the Ed25519 half must be
            # a usable point, or the root could never verify anything.
            if _small_order(key[:ED_KEY_LEN]):
                raise ValueError("the Ed25519 half of a root is not a valid public key")
            roots.append(key)
    return roots
