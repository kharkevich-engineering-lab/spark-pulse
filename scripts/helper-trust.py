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
import sys
import time
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
)

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from spark_pulse.agent.helper_trust import (  # noqa: E402,F401
    BUNDLE_TAG,
    CERT_TAG,
    REASONS,
    SCOPE,
    Refusal,
    Verified,
    _L,
    _P,
    _check,
    _small_order,
    bundle_message,
    decode_cert,
    encode_cert,
    parse_roots,
    verify_bundle,
)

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
    if min_serial_ratchet > serial:
        raise ValueError(
            f"min_serial_ratchet {min_serial_ratchet} exceeds serial {serial}: "
            "the certificate would revoke itself"
        )
    encoded = encode_cert(serial, release_pub, scope, issued_unix, min_serial_ratchet)
    return encoded + root.sign(encoded)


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
    except (ValueError, OSError) as exc:
        print(f"refused (unreadable input): {exc}", file=sys.stderr)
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
        case(
            "ratchet-above-serial",
            "invalid_ratchet",
            cert=(lambda body: (body + root_a.sign(body)).hex())(
                encode_cert(5, _public_bytes(release), SCOPE, issued, 6)
            ),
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
        # Roots files: exactly one 64-digit hex key per non-comment line, the
        # same rule in build.rs, trust.rs and helper_trust.py.
        "roots_cases": [
            {
                "name": "two-keys",
                "text": f"{'ab' * 32}\n# c\n{'01' * 32}  # x\n",
                "valid": True,
            },
            {"name": "empty", "text": "# nothing\n", "valid": True},
            {"name": "short", "text": "ab" * 31 + "\n", "valid": False},
            {"name": "long", "text": "ab" * 33 + "\n", "valid": False},
            {"name": "not-hex", "text": "zz" * 32 + "\n", "valid": False},
            {"name": "odd-length", "text": "a" * 63 + "\n", "valid": False},
            {
                "name": "two-on-a-line",
                "text": f"{'ab' * 32} {'cd' * 32}\n",
                "valid": False,
            },
            {"name": "prefixed", "text": "0x" + "ab" * 31 + "\n", "valid": False},
        ],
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
