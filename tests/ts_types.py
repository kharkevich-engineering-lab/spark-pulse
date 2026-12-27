"""A reader for the interfaces in ``web/src/lib/types.ts``.

Only the subset that file uses: interfaces (with ``extends``), string-literal
unions, ``T[]``, ``Record<K, V>``, inline object types and the primitives.
``Pick``/``Partial`` and the like read as "anything", which only ever makes
the contract test more lenient, never stricter.
"""

from __future__ import annotations

import re
from pathlib import Path

TYPES_TS = Path(__file__).resolve().parent.parent / "web" / "src" / "lib" / "types.ts"

_TOKEN = re.compile(
    r"""\s*(?:
        (?P<str>"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*')
      | (?P<num>-?\d+(?:\.\d+)?)
      | (?P<id>[A-Za-z_$][A-Za-z0-9_$]*)
      | (?P<punct>=>|\.\.\.|[{}()\[\]<>:;,|&?=.])
    )""",
    re.X,
)


def _strip_comments(src: str) -> str:
    out: list[str] = []
    i, n = 0, len(src)
    while i < n:
        c = src[i]
        if c in "\"'`":
            j = i + 1
            while j < n and src[j] != c:
                j += 2 if src[j] == "\\" else 1
            out.append(src[i : j + 1])
            i = j + 1
        elif src.startswith("//", i):
            while i < n and src[i] != "\n":
                i += 1
        elif src.startswith("/*", i):
            i = src.index("*/", i) + 2
        else:
            out.append(c)
            i += 1
    return "".join(out)


def _tokens(src: str) -> list[tuple[str, str]]:
    toks: list[tuple[str, str]] = []
    pos = 0
    while pos < len(src):
        if not src[pos:].strip():
            break
        m = _TOKEN.match(src, pos)
        if not m:
            toks.append(("junk", src[pos]))
            pos += 1
            continue
        pos = m.end()
        kind = m.lastgroup or "junk"
        toks.append((kind, m.group(kind)))
    return toks


class Parser:
    def __init__(self, toks: list[tuple[str, str]]):
        self.t = toks
        self.i = 0

    def peek(self, k: int = 0):
        return self.t[self.i + k] if self.i + k < len(self.t) else ("eof", "")

    def take(self):
        tok = self.peek()
        self.i += 1
        return tok

    def eat(self, text: str) -> bool:
        if self.peek()[1] == text and self.peek()[0] in ("punct", "id"):
            self.i += 1
            return True
        return False

    def _matching_paren(self) -> int:
        """Index of the ``)`` closing the ``(`` just taken."""
        depth = 1
        j = self.i
        while j < len(self.t):
            text = self.t[j][1]
            if self.t[j][0] == "punct":
                if text == "(":
                    depth += 1
                elif text == ")":
                    depth -= 1
                    if depth == 0:
                        return j
            j += 1
        return len(self.t) - 1

    # ---- types ----------------------------------------------------------
    def type_(self):
        self.eat("|")
        alts = [self.postfix()]
        while self.eat("|"):
            alts.append(self.postfix())
        return alts[0] if len(alts) == 1 else ("union", alts)

    def postfix(self):
        base = self.primary()
        while self.peek()[1] == "[" and self.peek(1)[1] == "]":
            self.i += 2
            base = ("array", base)
        if self.peek()[1] == "&":
            self.i += 1
            self.postfix()
            return ("any",)
        return base

    def primary(self):
        kind, text = self.take()
        if kind == "str":
            return ("lit", text[1:-1])
        if kind == "num":
            return ("lit", float(text))
        if text == "(":
            close = self._matching_paren()
            if self.t[close + 1 : close + 2] == [("punct", "=>")]:
                # A function type, however many parameters it takes: its
                # parameter list is not a type, so it is skipped whole.
                self.i = close + 2
                self.type_()
                return ("any",)
            inner = self.type_()
            self.eat(")")
            return inner
        if text == "{":
            return self.object_body()
        if text == "[":
            while not self.eat("]"):
                self.take()
            return ("any",)
        if kind == "id":
            if text in ("string", "number", "boolean", "null", "undefined"):
                return (text,)
            if text in ("unknown", "any", "never", "object", "void"):
                return ("any",)
            if text == "true" or text == "false":
                return ("boolean",)
            args: list = []
            if self.peek()[1] == "<":
                self.i += 1
                args.append(self.type_())
                while self.eat(","):
                    args.append(self.type_())
                self.eat(">")
            if text == "Array" and args:
                return ("array", args[0])
            if text == "Record" and len(args) == 2:
                return ("record", args[1])
            if text in (
                "Pick",
                "Omit",
                "Partial",
                "Required",
                "Readonly",
                "ReturnType",
            ):
                return ("any",)
            return ("ref", text)
        return ("any",)

    def object_body(self):
        fields: dict[str, tuple[bool, object]] = {}
        while not self.eat("}"):
            kind, name = self.take()
            if kind == "eof":
                break
            if kind == "punct":
                continue
            if kind == "str":
                name = name[1:-1]
            optional = self.eat("?")
            if self.eat(":"):
                fields[name] = (optional, self.type_())
            self.eat(";") or self.eat(",")
        return ("object", fields, [])

    # ---- declarations ---------------------------------------------------
    def declarations(self) -> dict[str, tuple]:
        decls: dict[str, tuple] = {}
        while self.peek()[0] != "eof":
            kind, text = self.take()
            if text == "export" and self.peek()[1] in ("interface", "type"):
                what = self.take()[1]
                name = self.take()[1]
                if what == "interface":
                    parents: list[str] = []
                    if self.eat("extends"):
                        parents.append(self.take()[1])
                        if self.peek()[1] == "<":
                            self._skip_generic()
                        while self.eat(","):
                            parents.append(self.take()[1])
                    if self.eat("{"):
                        _, fields, _ = self.object_body()
                        decls[name] = ("object", fields, parents)
                elif self.eat("="):
                    decls[name] = self.type_()
        return decls

    def _skip_generic(self):
        depth = 0
        while True:
            _, text = self.take()
            if text == "<":
                depth += 1
            elif text == ">":
                depth -= 1
                if depth == 0:
                    return


def load(path: Path = TYPES_TS) -> dict[str, tuple]:
    src = _strip_comments(path.read_text())
    # Function bodies and consts are skipped by the declaration scanner, but
    # their braces must not be mistaken for declarations: only `export
    # interface|type` starts one.
    return Parser(_tokens(src)).declarations()


def fields_of(decls: dict[str, tuple], name: str) -> dict[str, tuple[bool, object]]:
    node = decls.get(name)
    if not node or node[0] != "object":
        return {}
    out: dict[str, tuple[bool, object]] = {}
    for parent in node[2]:
        out.update(fields_of(decls, parent))
    out.update(node[1])
    return out
