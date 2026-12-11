"""``redeem_code``'s fallback delete touches only expired rows (#444)."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from sqlalchemy import select

from spark_pulse import db, oauth_store
from spark_pulse.oauth_store import OAuthCode


def _issue() -> str:
    return oauth_store.issue_code(
        client_id="c1",
        redirect_uri="http://127.0.0.1/cb",
        code_challenge="x",
        scope="mcp",
        resource="https://r.example/mcp",
        user={"sub": "alice"},
    )


def _rows() -> int:
    with db.session_scope() as session:
        return len(session.execute(select(OAuthCode)).scalars().all())


def test_an_unexpired_code_that_lost_the_race_is_not_deleted_by_the_fallback():
    code = _issue()
    # The atomic take answers nothing, as it does for the caller that lost.
    with patch.object(oauth_store, "_take", return_value=None):
        assert oauth_store.redeem_code(code) is None
    assert _rows() == 1, "the fallback must not delete a row that is still valid"
    # The winner's redeem still works once, and only once.
    assert oauth_store.redeem_code(code)["user"] == {"sub": "alice"}
    assert oauth_store.redeem_code(code) is None
    assert _rows() == 0


def test_an_unknown_code_deletes_nothing_and_an_expired_one_is_cleared():
    kept = _issue()
    assert oauth_store.redeem_code("nope") is None
    assert _rows() == 1
    with db.session_scope() as session:
        for row in session.execute(select(OAuthCode)).scalars():
            row.expires_at = 1.0
    assert oauth_store.redeem_code(kept) is None
    assert _rows() == 0


@pytest.mark.parametrize("returning", [True, False], ids=["returning", "select"])
def test_a_code_expiring_exactly_now_is_refused_and_cleared(returning):
    """#485: the boundary belongs to expired, for the take and the fallback,
    on both of ``_take``'s paths."""
    code = _issue()
    with db.session_scope() as session:
        row = session.execute(select(OAuthCode)).scalars().one()
        at = row.expires_at
    with (
        patch.object(oauth_store.time, "time", return_value=at),
        patch.object(oauth_store, "_supports_returning", return_value=returning),
    ):
        assert oauth_store.redeem_code(code) is None
    assert _rows() == 0
