"""Every reader of the node registry has thought about rows that are not nodes.

Two kinds of row are in the registry and are no node to ask, count or offer: a
control row left by an earlier run in control-only mode, which is *inert*
(#279), and a node that joined with a token and is *awaiting approval* (#282).
Review after review found one more consumer that offered one of them, so this
is a ratchet in the style of ``test_no_local_operations``: it reads the source,
and every call of ``node_registry.list_nodes()`` / ``list_records()`` outside
the registry's own modules must either go through the one accessor
(``admitted_nodes`` / ``admitted_of``, or ``schedulable_of`` for placement) or
say, in a ``# registry-all: <why>`` comment on the line or just above it, why
seeing every row is right.
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent / "spark_pulse"
READERS = {"list_nodes", "list_records"}
#: The registry itself (and its mock twin) own the row; everything else is a consumer.
OWNERS = {"tools/node_registry.py", "mock/node_registry.py"}
MARKER = "registry-all:"
ACCESSORS = ("admitted_nodes", "admitted_of", "schedulable_of")


def _calls(path: Path):
    source = path.read_text()
    lines = source.splitlines()
    tree = ast.parse(source)
    parents: dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in READERS
        ):
            func = node
            while func in parents and not isinstance(
                func, (ast.FunctionDef, ast.AsyncFunctionDef)
            ):
                func = parents[func]
            body = (
                ast.get_source_segment(source, func)
                if isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef))
                else source
            )
            near = "\n".join(lines[max(0, node.lineno - 4) : node.lineno])
            yield node.lineno, body or "", near


def test_every_registry_reader_handles_or_explains_the_stale_control_row():
    offenders: list[str] = []
    seen = 0
    for path in sorted(ROOT.rglob("*.py")):
        relative = path.relative_to(ROOT).as_posix()
        if relative in OWNERS:
            continue
        for lineno, body, near in _calls(path):
            seen += 1
            handled = any(name in body for name in ACCESSORS)
            if not handled and MARKER not in near:
                offenders.append(f"{relative}:{lineno}")
    assert seen > 5, "the scan found no readers; the ratchet is not looking"
    assert not offenders, (
        "these read the node registry without skipping an inert control row "
        "and an awaiting node (admitted_nodes / admitted_of / schedulable_of) "
        "or saying why they may see every row "
        f"(a '# {MARKER} <why>' comment): {offenders}"
    )
