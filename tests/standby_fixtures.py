"""A standby built from the real app, proxying into a leader that is too (#285)."""

from __future__ import annotations

import httpx

from spark_pulse.app import create_app
from spark_pulse.leader_proxy import LeaderProxy, ProxySignature


class FakeLease:
    """What the proxy asks of a lease: a role, a holder and a hint."""

    ha = True

    def __init__(
        self,
        *,
        leader: bool = False,
        url: str = "http://leader.example",
        holder: str | None = None,
    ):
        self._leader = leader
        self._url = url
        self.holder = holder or ("leader:2:bb" if leader else "standby:1:aa")
        self.term = 3

    def is_leader(self) -> bool:
        return self._leader

    def leader_hint(self) -> dict:
        return {"leader": self._url, "holder": "leader:2:bb", "term": 3}


def standby_of(leader_app, lease: FakeLease | None = None):
    """``create_app()`` whose proxy dials ``leader_app`` in process.

    The middleware is built on the first request, so its arguments are set
    before then; the standby's own stack is otherwise the production one.
    """
    app = create_app()
    http = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=leader_app),
        base_url="http://leader.example",
    )
    chosen = lease or FakeLease()
    for entry in app.user_middleware:
        if entry.cls is LeaderProxy:
            entry.kwargs.update(client=lambda: http, lease=lambda: chosen)
    # The leader side knows itself as the replica the standby's hint names.
    on_leader = FakeLease(leader=True)
    for entry in leader_app.user_middleware:
        if entry.cls in (LeaderProxy, ProxySignature):
            entry.kwargs.update(lease=lambda: on_leader)
    return app, http
