"""Who may sign in, when the operator has said.

The identity provider decides who can *authenticate*; with a shared provider
(a corporate or public one) that is more people than should run this control
plane. ``auth_allow`` in settings.json narrows it:

``subjects``  the provider's ``sub`` values
``emails``    addresses, accepted only when the provider marks them verified
``groups``    names found in the group claim (``auth_group_claim``, default
              ``groups``)

A person matching any one entry is let in. Unset (no entries) keeps the
behaviour of every earlier version: anyone the provider authenticates.
"""

from __future__ import annotations

import logging
from typing import Any

from spark_pulse.config import config

logger = logging.getLogger(__name__)


def identity_from(claims: dict[str, Any], userinfo: dict[str, Any]) -> dict[str, Any]:
    """The facts the policy reads, taken from the verified ID token first.

    An address and its ``email_verified`` flag always come from the same
    source, so a flag on one document is never applied to the address of
    another.
    """
    source = claims if claims.get("email") else userinfo
    group_claim = config.auth_group_claim
    groups = claims.get(group_claim)
    if groups is None:
        groups = userinfo.get(group_claim)
    if isinstance(groups, str):
        groups = [groups]
    return {
        "sub": claims.get("sub", ""),
        "email": source.get("email", ""),
        "email_verified": source.get("email_verified") is True
        or str(source.get("email_verified")).lower() == "true",
        "groups": [str(g) for g in groups] if isinstance(groups, list) else [],
    }


def allowed(user: dict[str, Any]) -> bool:
    """Whether ``user`` (a session's identity) may sign in or connect a client."""
    policy = config.auth_allow
    if not policy:
        return True
    if user.get("sub") and str(user["sub"]) in policy.get("subjects", []):
        return True
    email = str(user.get("email") or "").strip().lower()
    if (
        email
        and user.get("email_verified") is True
        and email in {e.lower() for e in policy.get("emails", [])}
    ):
        return True
    groups = user.get("groups")
    if isinstance(groups, list) and set(map(str, groups)) & set(
        policy.get("groups", [])
    ):
        return True
    return False


def log_startup() -> None:
    """Say at start which of the two postures is in force."""
    if not config.auth_enabled:
        return
    if config.auth_allow:
        logger.info(
            "Sign-in is limited by auth_allow (%s)",
            ", ".join(sorted(config.auth_allow)),
        )
    else:
        logger.info(
            "Sign-in is open to every account the identity provider authenticates; "
            "set auth_allow (subjects, emails, groups) in settings.json to limit it."
        )
