"""What the control plane does not ask of a Mac (#519)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from spark_pulse import tools
from spark_pulse.app import create_app
from spark_pulse.routers import fabric as fabric_router
from spark_pulse.tools import agent_update, intent, recipe_fit
from spark_pulse.tools.runtime_errors import NativeRuntimeError

SOLO = {"id": "r", "name": "r"}


@pytest.fixture
def client():
    return TestClient(create_app())


@pytest.fixture
def mac(monkeypatch):
    """A registered peer whose agent says it is a Mac, beside this machine."""
    node = tools.node_registry.add_node(name="mini", address="10.9.0.7")
    real = tools.node_facts.facts_for

    def facts_for(node_id):
        if node_id == node.id:
            return SimpleNamespace(platform="darwin/arm64")
        return real(node_id)

    monkeypatch.setattr(tools.node_facts, "facts_for", facts_for)
    return tools.node_registry.get_node(node.id)


def test_only_a_node_that_said_so_is_a_mac(mac):
    assert tools.node_facts.is_mac(mac.id)
    assert not tools.node_facts.is_mac("nobody")
    assert not tools.node_facts.facts_are_mac(None)
    assert not tools.node_facts.facts_are_mac(SimpleNamespace(platform="linux/arm64"))


def test_a_mac_that_went_offline_is_still_a_mac(monkeypatch):
    """A sleeping Mac must not become capacity again, or be deployed to."""
    from spark_pulse.agent import runtime as agent_runtime

    node = tools.node_registry.add_node(name="mini", address="10.9.0.8")
    entry = SimpleNamespace(summary={"platform": "darwin/arm64"})
    ledger = SimpleNamespace(get=lambda i: entry if i == node.id else None)
    runtime = SimpleNamespace(
        server=SimpleNamespace(ledger=ledger),
        hub=SimpleNamespace(get=lambda _i: None),
        control_node_id="",
    )
    monkeypatch.setattr(agent_runtime, "current", lambda: runtime)
    assert tools.node_facts.facts_for(node.id) is None
    assert tools.node_facts.platform_of(node.id) == "darwin/arm64"
    assert tools.node_facts.is_mac(node.id)
    assert tools.node_facts.without_macs([node]) == []


def test_a_run_named_onto_a_mac_is_refused_with_the_reason(mac):
    with pytest.raises(NativeRuntimeError, match="no backend runs on darwin yet"):
        intent._apply_schedulable([mac.address], SOLO, [])


def test_a_mac_is_no_capacity(mac):
    assert mac.id not in {n.id for n in recipe_fit.fleet() or []}


def test_a_mac_is_left_out_of_the_fabric_plan(mac):
    assert mac.id not in {f.node_id for f in fabric_router._node_fabrics(None)}


def test_a_macs_helper_is_never_pushed_or_pending(mac):
    assert agent_update.update_helper(mac) == {
        "node_id": mac.id,
        "state": None,
        "pushed": False,
    }
    assert agent_update.helper_state_now(mac) is None
    assert agent_update.helper_after_update(mac, {"updated": True}) is None


async def test_the_doctor_finds_nothing_about_a_macs_helper():
    from spark_pulse.agent import doctor

    # Neither the server nor the report is touched: nothing is asked.
    facts = SimpleNamespace(platform="darwin/arm64")
    answer = await doctor._check_helper(
        None, "n", None, None, facts=facts, ssh=False  # type: ignore[arg-type]
    )
    assert answer is None


def test_the_api_says_the_helper_does_not_apply(client, mac):
    helper = client.get(f"/api/nodes/{mac.id}/helper")
    assert helper.status_code == 200
    assert helper.json() == {"units": [], "reason": "", "applicable": False}
    install = client.post(f"/api/nodes/{mac.id}/helper/install", json={})
    assert install.status_code == 409
    assert "Linux only" in install.json()["detail"]
    listed = {n["id"]: n for n in client.get("/api/nodes").json()}
    assert listed[mac.id]["platform"] == "darwin/arm64"
