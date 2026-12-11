"""Lease helpers shared by the two-replica topology tests (#291, #444)."""

from __future__ import annotations

from sqlalchemy import select, update

from spark_pulse import db
from spark_pulse.tools.leadership import ControlLease, Leadership


def lease(holder: str, host: str) -> Leadership:
    lead = Leadership(
        holder=holder, url=f"https://{host}.example", ha=True, background_gain=False
    )
    lead.set_agent_port(7443)
    return lead


def expire() -> None:
    with db.session_scope() as session:
        session.execute(update(ControlLease).values(expires_at=0.0))


def stored() -> ControlLease:
    with db.session_scope() as session:
        return session.execute(select(ControlLease)).scalars().one()
