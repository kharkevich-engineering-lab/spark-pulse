#!/usr/bin/env python3
"""Offline issuing tool for the helper's trust chain (#299, #349).

Two root keys (held offline by the owner) sign a certificate for a release key;
the release key signs each helper bundle. **Every key is a pair (Ed25519 and
ML-DSA-65) and every signature is a pair; both halves must verify.** Formats are
specified in `helper/src/trust.rs`, which is the verifier on the node. This
tool reads and writes only the files a caller names and never touches the
network.

    helper-trust.py gen-root --out root1.key --pub root1.pub
    helper-trust.py gen-release-key --out release.key --pub release.pub
    helper-trust.py issue-cert --root-key root1.key --release-pub release.pub \
        --serial 1 --min-serial-ratchet 1 --out release.cert
    helper-trust.py sign --release-key release.key --target aarch64-unknown-linux-gnu \
        --version 1.2.3 --protocol 1 --binary spark-pulse-helper --out helper.sig
    helper-trust.py verify --roots roots.pub --cert release.cert --sig helper.sig \
        --target aarch64-unknown-linux-gnu --version 1.2.3 --protocol 1 \
        --binary spark-pulse-helper
    helper-trust.py selftest     # the tamper cases, on throwaway keys
    helper-trust.py vectors      # regenerate helper/trust/test-roots.pub + vectors

A private key file holds the two 32-byte seeds (Ed25519, then ML-DSA-65) as 128
hex digits (written 0600); a public key file holds the 1984-byte public key
(32 + 1952) as 3968 hex digits; a roots file is one public key per line, `#`
starting a comment. Exit status of `verify` is 0 when accepted, 1 when refused
(the reason, and which half failed, is printed).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
)
from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA65PrivateKey

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from spark_pulse.agent.helper_trust import (  # noqa: E402,F401
    BUNDLE_CONTEXT,
    CERT_CONTEXT,
    ED_KEY_LEN,
    ED_SIG_LEN,
    KEY_LEN,
    PQ_SIG_LEN,
    REASONS,
    SCOPE,
    MlDsaUnavailable,
    SIG_LEN,
    Refusal,
    Verified,
    _L,
    _P,
    _check_ed25519,
    _check_ml_dsa,
    _small_order,
    bundle_message,
    check_pair,
    decode_cert,
    ed25519_input,
    encode_cert,
    parse_roots,
    verify_bundle,
)

# --- key files ---------------------------------------------------------------


class KeyPair:
    """An Ed25519 key and an ML-DSA-65 key, one identity. Its signature is the
    two component signatures, concatenated, each under the level's context."""

    def __init__(self, ed: Ed25519PrivateKey, pq: MLDSA65PrivateKey):
        self.ed, self.pq = ed, pq

    @classmethod
    def generate(cls) -> "KeyPair":
        return cls(Ed25519PrivateKey.generate(), MLDSA65PrivateKey.generate())

    @classmethod
    def from_seeds(cls, seeds: bytes) -> "KeyPair":
        if len(seeds) != 64:
            raise ValueError("a private key is two 32-byte seeds")
        return cls(
            Ed25519PrivateKey.from_private_bytes(seeds[:32]),
            MLDSA65PrivateKey.from_seed_bytes(seeds[32:]),
        )

    def seeds(self) -> bytes:
        ed = self.ed.private_bytes(
            serialization.Encoding.Raw,
            serialization.PrivateFormat.Raw,
            serialization.NoEncryption(),
        )
        return ed + self.pq.private_bytes_raw()

    def public(self) -> bytes:
        ed = self.ed.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw
        )
        return ed + self.pq.public_key().public_bytes_raw()

    def sign_ed25519(self, context: bytes, message: bytes) -> bytes:
        return self.ed.sign(ed25519_input(context, message))

    def sign_ml_dsa(self, context: bytes, message: bytes) -> bytes:
        return self.pq.sign(message, context=context)

    def sign(self, context: bytes, message: bytes) -> bytes:
        return self.sign_ed25519(context, message) + self.sign_ml_dsa(context, message)


def load_private(path: str) -> KeyPair:
    return KeyPair.from_seeds(bytes.fromhex(Path(path).read_text().strip()))


def load_public(path: str) -> bytes:
    key = bytes.fromhex(Path(path).read_text().strip())
    if len(key) != KEY_LEN:
        raise SystemExit(f"{path}: not a {KEY_LEN}-byte public key")
    return key


def _write_private(path: str, pair: KeyPair) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(pair.seeds().hex() + "\n")


def _write_public(path: str, key: bytes) -> None:
    Path(path).write_text(key.hex() + "\n")


def _generate(out: str, pub: str) -> None:
    pair = KeyPair.generate()
    _write_private(out, pair)
    _write_public(pub, pair.public())


# --- commands ----------------------------------------------------------------


def _file_sha256(path: str) -> bytes:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.digest()


def issue_cert(
    root: KeyPair,
    release_pub: bytes,
    serial: int,
    min_serial_ratchet: int,
    issued_unix: int,
    scope: str = SCOPE,
) -> bytes:
    if min_serial_ratchet > serial:
        raise ValueError(
            f"min_serial_ratchet {min_serial_ratchet} exceeds serial {serial}: "
            "the certificate would revoke itself"
        )
    encoded = encode_cert(serial, release_pub, scope, issued_unix, min_serial_ratchet)
    return encoded + root.sign(CERT_CONTEXT, encoded)


def cmd_issue_cert(args) -> int:
    try:
        cert = issue_cert(
            load_private(args.root_key),
            load_public(args.release_pub),
            args.serial,
            args.min_serial_ratchet,
            args.issued_unix if args.issued_unix is not None else int(time.time()),
        )
    except ValueError as exc:
        raise SystemExit(f"issue-cert: {exc}") from None
    Path(args.out).write_bytes(cert)
    return 0


def cmd_sign(args) -> int:
    message = bundle_message(
        args.target, args.version, args.protocol, _file_sha256(args.binary)
    )
    Path(args.out).write_bytes(
        load_private(args.release_key).sign(BUNDLE_CONTEXT, message)
    )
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
    except MlDsaUnavailable as exc:
        print(f"cannot verify: {exc}", file=sys.stderr)
        return 1
    except (ValueError, OSError) as exc:
        print(f"refused (unreadable input): {exc}", file=sys.stderr)
        return 1
    print(
        f"accepted: serial={verified.serial} min_serial_ratchet={verified.min_serial_ratchet}"
    )
    return 0


# --- shared test vectors -------------------------------------------------------


def _test_key(label: str) -> KeyPair:
    """A fixed, public, worthless key pair: each seed is the hash of its label
    (`helper/tests/support/mod.rs` derives the same keys)."""
    return KeyPair.from_seeds(
        hashlib.sha256(b"spark-pulse-test-" + label.encode()).digest()
        + hashlib.sha256(b"spark-pulse-test-pq-" + label.encode()).digest()
    )


def _flip(data: bytes, index: int) -> bytes:
    out = bytearray(data)
    out[index] ^= 1
    return bytes(out)


IDENTITY = b"\x01" + bytes(31)  # y = 1: the neutral point, order 1


def build_cases(root_a, root_b, stranger, release, other, issued=1_800_000_000):
    """Every accepted and refused shape, signed by the keys given. The vectors
    use fixed keys; `selftest` uses throwaway ones. Each case names the reason
    and, for a signature refusal, which half failed (`component`)."""
    roots = [root_a.public(), root_b.public()]
    binary = b"\x7fELF fake helper binary for test vectors"
    digest = hashlib.sha256(binary).digest()
    target, version, protocol = "aarch64-unknown-linux-gnu", "1.2.3", 1
    message = bundle_message(target, version, protocol, digest)
    good_sig = release.sign(BUNDLE_CONTEXT, message)
    good_cert = issue_cert(root_a, release.public(), 5, 4, issued)
    cert_body = good_cert[:-SIG_LEN]
    ed_half, pq_half = good_sig[:ED_SIG_LEN], good_sig[ED_SIG_LEN:]

    def case(name, expect, component=None, **over):
        c = {
            "name": name,
            "min_serial": 1,
            "target": target,
            "version": version,
            "protocol": protocol,
            "binary_sha256": digest.hex(),
            "sig": good_sig.hex(),
            "cert": good_cert.hex(),
            "expect": expect,
        }
        c.update(over)
        if "roots" in c:
            c["roots"] = [r.hex() for r in c["roots"]]
        for key in ("sig", "cert"):
            if isinstance(c[key], bytes):
                c[key] = c[key].hex()
        if expect == "accepted":
            c.setdefault("serial", 5)
            c.setdefault("min_serial_ratchet", 4)
        if component:
            c["component"] = component
        return c

    def sig_for(t, v, p, d):
        return release.sign(BUNDLE_CONTEXT, bundle_message(t, v, p, d))

    def cert_signed_by(signer, body=cert_body, context=CERT_CONTEXT):
        return body + signer.sign(context, body)

    # The release key with its Ed25519 half replaced by the neutral point, so a
    # non-strict Ed25519 check accepts the trivial signature below.
    weak_release = IDENTITY + release.public()[32:]
    weak_cert = (lambda body: body + root_a.sign(CERT_CONTEXT, body))(
        encode_cert(5, weak_release, SCOPE, issued, 4)
    )
    weak_ed_sig = IDENTITY + bytes(32)
    weak_root = IDENTITY + root_a.public()[32:]
    non_canonical = good_sig[:32] + (
        int.from_bytes(good_sig[32:64], "little") + _L
    ).to_bytes(32, "little")
    other_level_ed = release.sign_ed25519(CERT_CONTEXT, message)
    other_level_pq = release.sign_ml_dsa(CERT_CONTEXT, message)
    ratchet_cert = (lambda body: body + root_a.sign(CERT_CONTEXT, body))(
        encode_cert(5, release.public(), SCOPE, issued, 6)
    )
    trailing_cert = (lambda body: body + root_a.sign(CERT_CONTEXT, body))(
        cert_body + b"\x00"
    )

    return roots, [
        case("accepted", "accepted"),
        case(
            "accepted-second-root",
            "accepted",
            cert=issue_cert(root_b, release.public(), 5, 4, issued),
        ),
        case("accepted-serial-equals-min-serial", "accepted", min_serial=5),
        case(
            "wrong-root",
            "untrusted_root",
            "both",
            cert=issue_cert(stranger, release.public(), 5, 4, issued),
        ),
        case("revoked-serial", "revoked", min_serial=6),
        case(
            "tampered-binary",
            "bad_signature",
            "both",
            binary_sha256=hashlib.sha256(binary + b"!").hexdigest(),
        ),
        case(
            "wrong-target", "bad_signature", "both", target="x86_64-unknown-linux-gnu"
        ),
        case("wrong-version", "bad_signature", "both", version="1.2.4"),
        case("wrong-protocol", "bad_signature", "both", protocol=2),
        case(
            "ambiguous-boundary",
            "bad_signature",
            "both",
            # Signed as ("x86_64-linux", "1.2.3"); presented shifted by one byte.
            target="x86_64-linu",
            version="x1.2.3",
            sig=sig_for("x86_64-linux", "1.2.3", protocol, digest),
        ),
        case(
            "signature-by-another-key",
            "bad_signature",
            "both",
            sig=other.sign(BUNDLE_CONTEXT, message),
        ),
        case(
            "tampered-certificate",
            "untrusted_root",
            "both",
            cert=_flip(good_cert, 3),  # a serial byte, root signature untouched
        ),
        case(
            "wrong-scope",
            "unsupported_scope",
            cert=issue_cert(
                root_a, release.public(), 5, 4, issued, scope="something-else"
            ),
        ),
        # --- the halves of a pair (#349): both must verify, never one alone
        case(
            "only-the-ed25519-half-signed",
            "bad_signature",
            "ml-dsa-65",
            sig=ed_half + bytes(PQ_SIG_LEN),
        ),
        case(
            "only-the-ml-dsa-half-signed",
            "bad_signature",
            "ed25519",
            sig=bytes(ED_SIG_LEN) + pq_half,
        ),
        case(
            "ed25519-half-tampered",
            "bad_signature",
            "ed25519",
            sig=_flip(good_sig, 5),
        ),
        case(
            "ml-dsa-half-tampered",
            "bad_signature",
            "ml-dsa-65",
            sig=_flip(good_sig, ED_SIG_LEN + 100),
        ),
        case(
            "root-only-the-ed25519-half-signed",
            "untrusted_root",
            "ml-dsa-65",
            cert=cert_body
            + root_a.sign_ed25519(CERT_CONTEXT, cert_body)
            + bytes(PQ_SIG_LEN),
        ),
        case(
            "root-only-the-ml-dsa-half-signed",
            "untrusted_root",
            "ed25519",
            cert=cert_body
            + bytes(ED_SIG_LEN)
            + root_a.sign_ml_dsa(CERT_CONTEXT, cert_body),
        ),
        # --- components lifted from one level into another
        case(
            "bundle-signature-made-under-the-certificate-context",
            "bad_signature",
            "both",
            sig=release.sign(CERT_CONTEXT, message),
        ),
        case(
            "certificate-signed-under-the-bundle-context",
            "untrusted_root",
            "both",
            cert=cert_signed_by(root_a, context=BUNDLE_CONTEXT),
        ),
        case(
            "ed25519-half-from-the-other-level",
            "bad_signature",
            "ed25519",
            sig=other_level_ed + pq_half,
        ),
        case(
            "ml-dsa-half-from-the-other-level",
            "bad_signature",
            "ml-dsa-65",
            sig=ed_half + other_level_pq,
        ),
        # --- lengths are fixed and checked first
        case(
            "truncated-ml-dsa-signature",
            "malformed_signature",
            sig=good_sig[:-1],
        ),
        case(
            "ml-dsa-signature-cut-in-half",
            "malformed_signature",
            sig=good_sig[: ED_SIG_LEN + PQ_SIG_LEN // 2],
        ),
        case("ed25519-signature-alone", "malformed_signature", sig=ed_half),
        case(
            "extra-byte-after-the-signature",
            "malformed_signature",
            sig=good_sig + b"\x00",
        ),
        case("empty-signature", "malformed_signature", sig=b""),
        case(
            "truncated-root-signature",
            "malformed_cert",
            cert=good_cert[:-1],
        ),
        # --- Ed25519's strict checks still hold in the pair
        case(
            # The neutral point as the release key's Ed25519 half, with the
            # trivial signature (R = identity, S = 0) that a non-strict
            # verifier accepts for any message; the ML-DSA half is genuine.
            "small-order-release-key",
            "bad_signature",
            "ed25519",
            cert=weak_cert,
            sig=weak_ed_sig + pq_half,
        ),
        case(
            "non-canonical-s",
            "bad_signature",
            "ed25519",
            sig=non_canonical + pq_half,
        ),
        case(
            "small-order-root",
            "untrusted_root",
            "ed25519",
            roots=[weak_root],
            cert=cert_body + weak_ed_sig + root_a.sign_ml_dsa(CERT_CONTEXT, cert_body),
        ),
        case("ratchet-above-serial", "invalid_ratchet", cert=ratchet_cert),
        case("truncated-certificate", "malformed_cert", cert=good_cert[:50]),
        case("trailing-bytes-in-certificate", "malformed_cert", cert=trailing_cert),
        case("no-roots", "no_roots", roots=[]),
    ]


def build_vectors() -> tuple[str, dict]:
    keys = [
        _test_key(label)
        for label in ("root-a", "root-b", "stranger", "release", "other-release")
    ]
    roots, cases = build_cases(*keys)
    roots_text = (
        "# TEST ROOTS ONLY. Compiled under cfg(test); a release build must never contain them.\n"
        "# Generated by scripts/helper-trust.py vectors from fixed, public seeds.\n"
        + "".join(key.hex() + "\n" for key in roots)
    )
    return roots_text, {
        "description": "Shared by helper/tests/trust.rs and tests/test_helper_trust.py. "
        "Signed by pyca (ML-DSA signing there is randomised, so regenerating "
        "changes every signature).",
        "roots": [r.hex() for r in roots],
        "cases": cases,
        # Roots files: exactly one KEY_LEN * 2 hex-digit key per non-comment
        # line, the same rule in build.rs, trust.rs and helper_trust.py.
        "roots_cases": [
            {
                "name": "two-keys",
                "text": f"{roots[0].hex()}\n# c\n{roots[1].hex()}  # x\n",
                "valid": True,
            },
            {"name": "empty", "text": "# nothing\n", "valid": True},
            {"name": "short", "text": "ab" * (KEY_LEN - 1) + "\n", "valid": False},
            {"name": "long", "text": "ab" * (KEY_LEN + 1) + "\n", "valid": False},
            {"name": "not-hex", "text": "zz" * KEY_LEN + "\n", "valid": False},
            {
                "name": "odd-length",
                "text": "a" * (KEY_LEN * 2 - 1) + "\n",
                "valid": False,
            },
            {
                "name": "small-order-ed25519-half",
                "text": (IDENTITY + roots[0][32:]).hex() + "\n",
                "valid": False,
            },
            {
                "name": "ed25519-key-alone",
                "text": "ab" * 32 + "\n",
                "valid": False,
            },
            {
                "name": "two-on-a-line",
                "text": f"{'ab' * KEY_LEN} {'cd' * KEY_LEN}\n",
                "valid": False,
            },
            {
                "name": "prefixed",
                "text": "0x" + "ab" * (KEY_LEN - 1) + "\n",
                "valid": False,
            },
        ],
    }


def cmd_vectors(args) -> int:
    roots_text, doc = build_vectors()
    roots_path = REPO / "helper" / "trust" / "test-roots.pub"
    vectors_path = REPO / "helper" / "tests" / "vectors" / "trust.json"
    roots_path.parent.mkdir(parents=True, exist_ok=True)
    vectors_path.parent.mkdir(parents=True, exist_ok=True)
    roots_path.write_text(roots_text)
    vectors_path.write_text(json.dumps(doc, indent=1) + "\n")
    print(f"wrote {roots_path} and {vectors_path}")
    return 0


def run_case(roots: list[bytes], case: dict) -> str | None:
    """Verify one case; return what is wrong with the outcome, or ``None``."""
    args = (
        [bytes.fromhex(r) for r in case.get("roots", [r.hex() for r in roots])],
        case["min_serial"],
        case["target"],
        case["protocol"],
        bytes.fromhex(case["binary_sha256"]),
        case["version"],
        bytes.fromhex(case["sig"]),
        bytes.fromhex(case["cert"]),
    )
    try:
        verified = verify_bundle(*args)
    except Refusal as refusal:
        if refusal.reason != case["expect"]:
            return f"refused as {refusal.reason}, expected {case['expect']}"
        if refusal.component != case.get("component"):
            return f"failed component {refusal.component}, expected {case.get('component')}"
        return None
    if case["expect"] != "accepted":
        return f"accepted, expected {case['expect']}"
    if (verified.serial, verified.min_serial_ratchet) != (5, 4):
        return "accepted with the wrong serial or ratchet"
    return None


def cmd_selftest(args) -> int:
    """The tamper cases, signed by throwaway keys: both halves are required,
    each level has its own context, and lengths are fixed."""
    keys = [KeyPair.generate() for _ in range(5)]
    roots, cases = build_cases(*keys)
    failures = [(c["name"], run_case(roots, c)) for c in cases]
    bad = [(name, why) for name, why in failures if why]
    for name, why in bad:
        print(f"FAIL {name}: {why}", file=sys.stderr)
    # A roots file must be accepted, and each root in it must verify what its
    # own key signs: the one check that a real root cannot have (its private
    # half is offline), so the test roots are held to it here.
    text = "".join(r.hex() + "\n" for r in roots)
    if parse_roots(text) != roots:
        print("FAIL roots file: not read back as written", file=sys.stderr)
        bad.append(("roots file", "not read back"))
    for key, public in zip(keys[:2], roots):
        sig = key.sign(CERT_CONTEXT, b"selftest")
        if check_pair(public, CERT_CONTEXT, b"selftest", sig) is not None:
            print(
                "FAIL a root does not verify its own key's signature", file=sys.stderr
            )
            bad.append(("root", "does not verify"))
    print(f"selftest: {len(cases) - len(bad)}/{len(cases)} cases behaved")
    return 1 if bad else 0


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

    p = sub.add_parser("selftest", help="run the tamper cases on throwaway keys")
    p.set_defaults(func=cmd_selftest)

    p = sub.add_parser("vectors", help="regenerate the test roots and shared vectors")
    p.set_defaults(func=cmd_vectors)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
