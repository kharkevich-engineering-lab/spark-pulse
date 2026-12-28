"""Credentials kept out of everything that serialises a plan.

Pure string work, split from :mod:`native_runtime` because it is about what a
browser may read, not about how a container runs; every backend serialises a
plan and needs the same rule.
"""

from __future__ import annotations

import re
from typing import Any

#: An environment variable whose *name* says it holds a credential. The
#: container is handed the real value; everything that serialises a plan —
#: the preview, the create response, every MCP tool that calls them — shows
#: this placeholder instead, because a plan is something a browser reads.
REDACTED = "[REDACTED]"

#: The matcher before names such as ``NGC_KEY`` were covered. A run's
#: ``intent_hash`` is taken over the intent redacted with *this* one, so a run
#: recorded before the wider matcher keeps its hash and its footprints.
_LEGACY_SECRET_NAME_RE = re.compile(
    r"TOKEN|SECRET|PASSWORD|PASSWD|API_KEY|ACCESS_KEY|CREDENTIAL", re.IGNORECASE
)

_SECRET_NAME_RE = re.compile(
    r"TOKEN|SECRET|PASSWORD|PASSWD|API_KEY|ACCESS_KEY|CREDENTIAL|BEARER|PRIVATE"
    r"|AUTH(?!OR)|(?:^|_)KEY(?:$|_)",
    re.IGNORECASE,
)

# A command-line flag whose name says its value is a credential:
# ``--api-key X``, ``--hf-token=X``, ``--ngc-key "X"``. Matched on the words of
# the flag, so ``--kv-cache-dtype`` and ``--keep-alive`` are left alone, and
# only at the start of a token, so prose such as "non-auth failure" is too.
# A flag is matched by shape (``--`` and its name) and judged by the words of
# its name, so no pattern has to search the name for a keyword: a name made of
# a long run of dashes and words costs one pass, not one per split.
_SECRET_FLAG_WORDS = frozenset(
    {
        "apikey",
        "key",
        "token",
        "secret",
        "password",
        "passwd",
        "credential",
        "credentials",
        "bearer",
    }
)
_FLAG_RE = re.compile(
    r"""(?<![\w-])(?P<flag>--[\w-]+)
        (?P<sep>=|[ \t]*\\\r?\n[ \t]*|[ \t]+)
        (?P<value>"[^"\n]*"|'[^'\n]*'|[^\s\\"'-][^\s\\]*)""",
    re.IGNORECASE | re.VERBOSE,
)


def _flag_is_secret(flag: str) -> bool:
    """Whether a ``--flag-name`` says its value is a credential: one of its
    dash-separated words is ``key``, ``token``, ``secret``, ``password``…, or
    starts with ``auth``. ``--kv-cache-dtype`` and ``--keep-alive`` are not."""
    words = flag[2:].lower().split("-")
    return any(w in _SECRET_FLAG_WORDS or w.startswith("auth") for w in words)


# ``export NAME="value"``, the line Engine._script renders per variable.
_EXPORT_RE = re.compile(r"^(export\s+(\w+)=)(.*)$", re.MULTILINE)


def is_secret_env(name: str) -> bool:
    """Whether a variable's name marks its value as a credential."""
    return bool(_SECRET_NAME_RE.search(name))


def is_secret_env_legacy(name: str) -> bool:
    """The narrower, pre-existing name rule. For hashing only; never to show."""
    return bool(_LEGACY_SECRET_NAME_RE.search(name))


def redact_env(env: dict[str, str]) -> dict[str, str]:
    """``env`` with every credential's value replaced by :data:`REDACTED`."""
    return {k: (REDACTED if is_secret_env(k) else v) for k, v in env.items()}


def redact_script(script: str) -> str:
    """A launch script with each credential's ``export`` value replaced.

    A recipe's own ``env:`` block is rendered into the script, so a recipe
    that sets ``HF_TOKEN`` there would otherwise ship it in every preview.
    """
    script = _EXPORT_RE.sub(
        lambda m: (
            f'{m.group(1)}"{REDACTED}"' if is_secret_env(m.group(2)) else m.group(0)
        ),
        script,
    )
    return redact_flags(script)


def redact_flags(text: str) -> str:
    """``text`` with the value of every credential-named flag replaced."""

    def _one(m: re.Match) -> str:
        # ``--api-key-file /x`` names where a secret is, not the secret.
        flag = m.group("flag")
        if not _flag_is_secret(flag) or _flag_names_a_file(flag):
            return m.group(0)
        return f"{m.group('flag')}{m.group('sep')}{REDACTED}"

    return _FLAG_RE.sub(_one, text)


# ── Free text: log lines and error messages ─────────────────────────────────
#
# A message is not a command line, so the credential can sit anywhere in it:
# in a URL, a query string, a header, a SQL error. Each pattern keeps the name
# and replaces the value, so the line still says *what* was involved.

# Every pattern below is linear in the length of the text: a keyword or a
# marker is found first, nothing scans the same run of characters from each
# position, and a token shape only starts where a word does. The text is also
# cut to MAX_LINE_CHARS a line before any of them runs.

#: The userinfo of a URL: everything up to the last ``@`` before the next ``/``
#: or space. Judged in code, so a name with no password is left alone.
_URL_USERINFO_RE = re.compile(r"(://)([^/\s]*)@")
_KEYWORD = (
    r"(?:password|passwd|secret|token|api[_-]?key|access[_-]?key|credential"
    r"|signature|authorization)"
)
#: A credential's name followed by its value. ``token`` is a word of its own:
#: ``hf_token``, ``access-token`` and ``TOKEN`` match; ``tokens``, ``max_tokens``
#: and ``tokenizer`` do not, and neither does a keyword inside a longer word.
_NAMED_VALUE_RE = re.compile(
    r"""(?<![A-Za-z0-9])(?P<name>"""
    + _KEYWORD
    + r""")(?![A-Za-z0-9])(?P<tail>(?:[_.-][A-Za-z0-9]{1,16}){0,2})
        (?P<sep>["']?[ \t]{0,8}[:=][ \t]{0,8})
        (?P<value>
            "(?:[^"\\\n]|\\.)*(?:"|$)
          | '(?:[^'\\\n]|\\.)*(?:'|$)
          | (?!\[REDACTED\]|(?:bearer|basic)\s)[^\s"',;&)\]}]+
        )""",
    re.I | re.X | re.M,
)
_BEARER_RE = re.compile(r"\b(bearer|basic)[ \t]{1,8}[A-Za-z0-9._~+/=-]{6,}", re.I)
_TOKEN_SHAPES_RE = re.compile(
    r"(?<![\w-])(?:hf_[A-Za-z0-9]{12,}|sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{16,}"
    r"|AKIA[0-9A-Z]{12,}|eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]+)"
)
# SQLAlchemy appends "[parameters: (...)]" (the bound values) to a database error.
_SQL_PARAMETERS_RE = re.compile(r"\[parameters:[^\n]*", re.I)

#: The longest a line is before it is redacted; the rest is not read.
MAX_LINE_CHARS = 2000


def _cap_lines(text: str) -> str:
    """Each line cut to :data:`MAX_LINE_CHARS`, back to a space so that no half
    of a secret is left at the cut, with a note of what was left out."""
    if len(text) <= MAX_LINE_CHARS and "\n" not in text:
        return text
    out = []
    for line in text.split("\n"):
        if len(line) > MAX_LINE_CHARS:
            cut = line[:MAX_LINE_CHARS]
            space = max(cut.rfind(" "), cut.rfind("\t"))
            kept = cut[:space] if space > 0 else ""
            line = f"{kept} …[{len(line) - len(kept)} more characters]"
        out.append(line)
    return "\n".join(out)


def _userinfo(m: re.Match) -> str:
    user, colon, _password = m.group(2).partition(":")
    return f"{m.group(1)}{user}:{REDACTED}@" if colon else m.group(0)


def _named_value(m: re.Match) -> str:
    """The value replaced; a quoted one wholly, up to its closing quote (or the
    end of the line when it never closes), and the quotes kept."""
    value = m.group("value")
    head = f"{m.group('name')}{m.group('tail')}{m.group('sep')}"
    if value[0] in "\"'":
        closed = len(value) > 1 and value[-1] == value[0]
        return f"{head}{value[0]}{REDACTED}{value[0] if closed else ''}"
    return f"{head}{REDACTED}"


def redact_text(text: str) -> str:
    """``text`` with credentials replaced, wherever in a message they sit.

    Covers a command-line flag's value (:func:`redact_flags`), the password of
    a URL (``user:password@``, ``:password@``), a value named like a credential
    (``?token=…``, ``password: …``, ``api_key=…``), ``Bearer …``/``Basic …``,
    the shape of a Hugging Face, OpenAI, GitHub, AWS or JWT token, and the bound
    values SQLAlchemy appends to an error. A line is cut at
    :data:`MAX_LINE_CHARS` first. It is a net, not a proof: a secret in a free
    sentence with no name and no known shape passes, which is why nothing logs a
    secret on purpose.
    """
    text = redact_flags(_cap_lines(text))
    text = _URL_USERINFO_RE.sub(_userinfo, text)
    text = _SQL_PARAMETERS_RE.sub(f"[parameters: {REDACTED}]", text)
    text = _BEARER_RE.sub(rf"\1 {REDACTED}", text)
    text = _NAMED_VALUE_RE.sub(_named_value, text)
    return _TOKEN_SHAPES_RE.sub(REDACTED, text)


def first_line(text: str, limit: int = 300) -> str:
    """The first non-empty line of ``text``, redacted and cut: all an answer
    that anyone can read should carry of an error."""
    for line in _cap_lines(text).splitlines():
        if line.strip():
            return redact_text(line.strip())[:limit]
    return ""


def failure_line(exc: BaseException, limit: int = 300) -> str:
    """The short, readable reason for a failure that is shown to a person: the
    first line of the exception's text, redacted, or its type when it has no
    text. The whole text belongs in the log (``exc_info``), never in an
    answer."""
    return first_line(str(exc), limit) or type(exc).__name__


def _redact_rank(rank: dict[str, Any]) -> dict[str, Any]:
    """One rendered rank (``LaunchScript.to_dict``) with credentials redacted."""
    out = dict(rank)
    if isinstance(out.get("env"), dict):
        out["env"] = redact_env(out["env"])
    if isinstance(out.get("script"), str):
        out["script"] = redact_script(out["script"])
    return out


def _flag_names_a_file(flag: str) -> bool:
    return flag.lower().endswith(("-file", "-path", "-dir"))


def redact_flag_args(args: list[str]) -> list[str]:
    """``args`` (an argv list) with the value of every credential-named flag
    replaced: ``["--api-key", "X"]`` and ``["--api-key=X"]`` alike."""
    out: list[str] = []
    hide_next = False
    for item in args:
        text = str(item)
        if hide_next:
            hide_next = False
            if not text.startswith("-"):
                out.append(REDACTED)
                continue
        flag, eq, _value = text.partition("=")
        if _flag_is_secret(flag) and not _flag_names_a_file(flag):
            if eq:
                out.append(f"{flag}={REDACTED}")
                continue
            hide_next = True
        out.append(item)
    return out
