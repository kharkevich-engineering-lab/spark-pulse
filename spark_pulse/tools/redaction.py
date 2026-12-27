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

_SECRET_NAME_RE = re.compile(
    r"TOKEN|SECRET|PASSWORD|PASSWD|API_KEY|ACCESS_KEY|CREDENTIAL|BEARER|PRIVATE"
    r"|AUTH(?!OR)|(?:^|_)KEY(?:$|_)",
    re.IGNORECASE,
)

# A command-line flag whose name says its value is a credential:
# ``--api-key X``, ``--hf-token=X``, ``--ngc-key "X"``. Matched on the words of
# the flag, so ``--kv-cache-dtype`` and ``--keep-alive`` are left alone.
_FLAG_RE = re.compile(
    r"""(?P<flag>--?(?:[\w]+-)*(?:api-?key|key|token|secret|password|passwd|credentials?|bearer|auth\w*)(?:-[\w]+)*)
        (?P<sep>=|[ \t]+)
        (?P<value>"[^"\n]*"|'[^'\n]*'|[^\s\\"'-][^\s\\]*)""",
    re.IGNORECASE | re.VERBOSE,
)

# ``export NAME="value"``, the line Engine._script renders per variable.
_EXPORT_RE = re.compile(r"^(export\s+(\w+)=)(.*)$", re.MULTILINE)


def is_secret_env(name: str) -> bool:
    """Whether a variable's name marks its value as a credential."""
    return bool(_SECRET_NAME_RE.search(name))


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
        if m.group("flag").lower().endswith(("-file", "-path", "-dir")):
            return m.group(0)
        return f"{m.group('flag')}{m.group('sep')}{REDACTED}"

    return _FLAG_RE.sub(_one, text)


def _redact_rank(rank: dict[str, Any]) -> dict[str, Any]:
    """One rendered rank (``LaunchScript.to_dict``) with credentials redacted."""
    out = dict(rank)
    if isinstance(out.get("env"), dict):
        out["env"] = redact_env(out["env"])
    if isinstance(out.get("script"), str):
        out["script"] = redact_script(out["script"])
    return out
