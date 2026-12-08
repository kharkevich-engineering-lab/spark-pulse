"""The control plane's half of the peer-serve ticket (#294).

The agent verifies; this mints. The golden ticket below is also in
``agent/src/executor/serve.rs``'s tests, so the two languages cannot drift on
the canonical string without one of them failing.
"""

from __future__ import annotations

import base64
import json
from types import SimpleNamespace

import pytest

from spark_pulse.tools import snapshot_ticket as st

KEY = b"0123456789abcdef0123456789abcdef"
GOLDEN = "v1.eyJkZXN0IjoiZGVzdC1ub2RlIiwic3JjIjoic3JjLW5vZGUiLCJyZXBvX3BhdGgiOiJ-Ly5jYWNoZS9odWdnaW5nZmFjZS9odWIvbW9kZWxzLS1vLS1uIiwicmV2aXNpb24iOiJyZXYwIiwiZmlsZXMiOlsic3ViL3cuYmluIiwiYS5qc29uIl0sImZpbGVzX3NoYTI1NiI6Ijc1MzFhYTNhYjNiMzc4NGUwYTVmZjkwNDcxNTNmZmY4NzJiNjg4ODQ1ZGU3ZDg3NDcwNDBjYTc2NWZkZDRiYTUiLCJleHBpcmVzIjoyMDAwMDAwNjAwLCJub25jZSI6Im5vbmNlLWdvbGRlbiJ9.e10467947df1f04d573fa504489e303d71c3243fd6c614f5dd7c03bbdf6d9bea"


def _mint(**over):
    args = dict(
        dest="dest-node",
        src="src-node",
        repo_path="~/.cache/huggingface/hub/models--o--n",
        revision="rev0",
        files=["sub/w.bin", "a.json"],
        ttl_seconds=600,
        nonce="nonce-golden",
        now=2_000_000_000,
    )
    args.update(over)
    return st.mint(KEY, **args)


def test_the_ticket_is_the_one_the_agent_opens():
    assert _mint() == GOLDEN


def test_a_ticket_opens_with_its_key_and_no_other():
    claims = st.open_ticket(KEY, GOLDEN)
    assert claims["dest"] == "dest-node" and claims["src"] == "src-node"
    assert claims["expires"] == 2_000_000_600
    with pytest.raises(ValueError, match="signature"):
        st.open_ticket(b"another key entirely, 32 bytes!!", GOLDEN)


def test_an_edited_file_list_is_refused():
    head, body, tag = GOLDEN.split(".")
    claims = json.loads(base64.urlsafe_b64decode(body + "=="))
    claims["files"].append("extra.bin")
    forged = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=")
    with pytest.raises(ValueError, match="signature"):
        st.open_ticket(KEY, f"{head}.{forged.decode()}.{tag}")


def _signed(raw: bytes) -> str:
    """A ticket whose MAC is right for ``raw``, whatever ``raw`` says."""
    import hashlib
    import hmac

    tag = hmac.new(KEY, raw, hashlib.sha256).hexdigest()
    body = base64.urlsafe_b64encode(raw).rstrip(b"=").decode()
    return f"v1.{body}.{tag}"


@pytest.mark.parametrize(
    "ticket",
    [
        "v1.e30." + "é" * 64,  # a non-ASCII MAC
        "v1.éé." + "0" * 64,  # a non-ASCII body
        _signed(b"{}"),  # no claims at all
        _signed(b'{"files_sha256":"x"}'),  # no file list
        _signed(b'{"files":[1,2],"files_sha256":"x"}'),  # files that are not names
        _signed(b'{"files":null,"files_sha256":"x"}'),
        _signed(b'{"files":{"a":1},"files_sha256":"x"}'),  # files an object
        _signed(b'{"files":"abc","files_sha256":"x"}'),  # files a string
        _signed(b'{"files":[["a"]],"files_sha256":"x"}'),  # nested lists
        _signed(b"[1]"),  # not an object
        _signed(b"\xff\xfe"),  # not text
    ],
)
def test_a_malformed_ticket_is_a_value_error_and_nothing_else(ticket):
    with pytest.raises(ValueError):
        st.open_ticket(KEY, ticket)


def test_the_file_list_hash_ignores_order():
    assert st.files_hash(["b", "a"]) == st.files_hash(["a", "b"])


@pytest.mark.parametrize("ttl", [0, 901, -5])
def test_a_ticket_lives_at_most_fifteen_minutes(ttl):
    with pytest.raises(ValueError):
        _mint(ttl_seconds=ttl)


@pytest.mark.parametrize(
    "path", ["", "../x", "/abs", "a//b", "a/./b", "line\nbreak", "a/.."]
)
def test_a_path_no_agent_would_serve_is_not_ticketed(path):
    with pytest.raises(ValueError):
        _mint(files=[path])


def test_a_ticket_needs_files():
    with pytest.raises(ValueError):
        _mint(files=[])


def test_each_ticket_has_its_own_nonce():
    a = st.mint(KEY, dest="d", src="s", repo_path="r", revision="v", files=["f"])
    b = st.mint(KEY, dest="d", src="s", repo_path="r", revision="v", files=["f"])
    assert a != b


def test_a_shared_fabric_is_the_only_address_bound():
    source = SimpleNamespace(
        address="192.168.1.20", fabric_addresses=("10.9.9.1", "192.168.177.12")
    )
    dest = SimpleNamespace(address="192.168.1.21", fabric_addresses=("192.168.177.11",))
    chosen = st.serve_addresses(source, dest)
    assert chosen["addresses"] == ["192.168.177.12"]
    assert chosen["via_fabric"] is True


def test_no_shared_fabric_falls_back_to_the_registered_address_and_says_so():
    source = SimpleNamespace(address="192.168.1.20", fabric_addresses=("10.0.0.2",))
    dest = SimpleNamespace(address="192.168.1.21", fabric_addresses=("172.16.0.9",))
    chosen = st.serve_addresses(source, dest)
    assert chosen["addresses"] == ["192.168.1.20"]
    assert chosen["via_fabric"] is False
    assert "registered address" in chosen["reason"]
    bare = SimpleNamespace(address="192.168.1.20", fabric_addresses=())
    assert st.serve_addresses(bare, dest)["addresses"] == ["192.168.1.20"]
    assert "0.0.0.0" not in chosen["addresses"]


def test_a_structural_error_from_the_hash_is_a_malformed_ticket(monkeypatch):
    # Whatever the hash trips on, the caller sees a value error naming a
    # malformed ticket, never an AttributeError.
    def broken(_files):
        raise AttributeError("'int' object has no attribute 'encode'")

    monkeypatch.setattr(st, "files_hash", broken)
    ticket = _signed(b'{"files":["a"],"files_sha256":"x"}')
    with pytest.raises(ValueError, match="malformed ticket"):
        st.open_ticket(KEY, ticket)
