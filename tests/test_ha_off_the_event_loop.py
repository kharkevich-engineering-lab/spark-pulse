"""HA state work stays off the event loop (#389).

In HA mode the control plane's keypair and the known-hosts store are in the
database, so a coroutine that calls them directly stalls the replica for as
long as the database takes. They are passed to ``asyncio.to_thread``, never
called.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

import spark_pulse

ROOT = Path(spark_pulse.__file__).parent

#: Names that reach the database in HA mode.
BLOCKING = {
    "control_plane_keypair",
    "trust_host_key",
    "trust_host_key_for",
    "trust_alias",
}


def _direct_calls(scope: ast.AST, names: set[str] = BLOCKING) -> list[tuple[int, str]]:
    """Calls to ``names`` made by the scope itself, not by a function nested in it."""
    found: list[tuple[int, str]] = []

    def walk(node: ast.AST) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.Lambda, ast.AsyncFunctionDef)):
                continue  # its own scope: a thread body or its own coroutine
            if isinstance(child, ast.Call):
                func = child.func
                name = func.attr if isinstance(func, ast.Attribute) else None
                if isinstance(func, ast.Name):
                    name = func.id
                if name in names:
                    found.append((child.lineno, name))
            walk(child)

    walk(scope)
    return found


def _wrappers(tree: ast.Module) -> set[str]:
    """Sync functions of this module that call a blocking helper themselves.

    One level only: a coroutine calling ``_trust_on_the_fabric`` is as blocked
    as one calling ``trust_alias``. A wrapper of a wrapper is out of scope.
    """
    return {
        node.name
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and _direct_calls(node)
    }


def test_no_coroutine_calls_the_database_backed_helpers_directly():
    offenders = []
    for path in sorted(ROOT.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        names = BLOCKING | _wrappers(tree)
        for node in ast.walk(tree):
            if isinstance(node, ast.AsyncFunctionDef):
                for line, name in _direct_calls(node, names):
                    offenders.append(f"{path.relative_to(ROOT)}:{line} {name}")
    assert not offenders, "call these through asyncio.to_thread:\n" + "\n".join(
        offenders
    )


def test_the_check_follows_a_local_wrapper():
    tree = ast.parse(
        "def wrap():\n    return trust_alias(1, 2)\n"
        "async def f():\n    return wrap()\n"
    )
    assert _wrappers(tree) == {"wrap"}
    assert _direct_calls(tree.body[1], BLOCKING | _wrappers(tree))


def test_the_check_sees_a_direct_call():
    tree = ast.parse("async def f():\n    return control_plane_keypair(1)\n")
    assert _direct_calls(tree.body[0])  # type: ignore[arg-type]


def test_warm_fills_the_ha_snapshot(monkeypatch):
    from spark_pulse import config_store

    refreshed = []

    class Fake(config_store.DbConfigStore):
        def __init__(self):  # no database
            pass

        def _ensure(self):
            refreshed.append("ensure")

        def _refresh(self):
            refreshed.append("refresh")

    monkeypatch.setattr(config_store, "store", lambda: Fake())
    config_store.warm()
    assert refreshed == ["refresh"]  # which runs _ensure itself


@pytest.mark.asyncio
async def test_open_node_session_reads_the_keypair_in_a_thread(monkeypatch):
    import threading

    from spark_pulse.agent import bootstrap

    seen = {}
    main = threading.get_ident()

    class Pair:
        private_openssh = b"key"

    def keypair(_server):
        seen["thread"] = threading.get_ident()
        return Pair()

    class Connector:
        async def host_key(self, host, port):
            return "hk"

        async def connect(self, *a, **k):
            return "session"

    monkeypatch.setattr(bootstrap, "control_plane_keypair", keypair)
    access = bootstrap.NodeAccess(host="h", username="u")
    got = await bootstrap.open_node_session(None, access, connector=Connector())
    assert got == "session"
    assert seen["thread"] != main
