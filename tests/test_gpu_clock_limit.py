"""A GB10's graphics clock limit through the node's helper."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from spark_pulse import tools
from spark_pulse.agent import helper_pb2
from spark_pulse.app import create_app
from spark_pulse.mock import helper_sim, node_registry, profiles


@pytest.fixture
def helper_on(monkeypatch):
    """Every simulated node has its helper running."""
    monkeypatch.setenv("SPARK_PULSE_SIM_PROFILE", "spark-with-helper")
    helper_sim.reset()
    node_registry.reset()
    profiles.reset()
    yield
    helper_sim.reset()
    node_registry.reset()
    profiles.reset()


@pytest.fixture
def client(helper_on):
    with TestClient(create_app()) as c:
        yield c


def _node(client, index=0):
    return client.get("/api/nodes").json()[index]


def _url(client, index=0):
    return f"/api/nodes/{_node(client, index)['id']}/gpu-clock-limit"


def test_a_node_with_a_helper_reports_no_limit_and_the_gpus_maximum(client):
    body = client.get(_url(client)).json()
    assert body["supported"] is True
    assert (body["limit_mhz"], body["max_mhz"], body["persisted"]) == (0, 3003, False)
    assert (body["min_mhz"], body["recommended_mhz"]) == (1400, 2200)


def test_a_limit_is_set_kept_and_taken_away(client):
    url = _url(client)
    set_ = client.post(url, json={"max_mhz": 2200})
    assert set_.status_code == 200
    assert set_.json()["limit_mhz"] == 2200 and set_.json()["persisted"] is True
    assert client.get(url).json()["limit_mhz"] == 2200
    off = client.post(url, json={"max_mhz": 0}).json()
    assert (off["limit_mhz"], off["persisted"]) == (0, False)
    assert client.get(url).json()["limit_mhz"] == 0


def test_a_limit_is_the_nodes_own_and_not_the_fleets(client):
    client.post(_url(client, 0), json={"max_mhz": 2000})
    assert client.get(_url(client, 1)).json()["limit_mhz"] == 0
    assert client.get(_url(client, 0)).json()["limit_mhz"] == 2000


def test_a_figure_outside_the_bounds_is_refused_with_the_bounds(client):
    url = _url(client)
    low = client.post(url, json={"max_mhz": 1000})
    assert low.status_code == 400 and "1400" in low.json()["detail"]
    high = client.post(url, json={"max_mhz": 3004})
    assert high.status_code == 400 and "3003" in high.json()["detail"]
    assert client.post(url, json={"max_mhz": -1}).status_code == 422
    assert client.get(url).json()["limit_mhz"] == 0


def test_the_graphics_clock_the_node_reads_stays_under_its_limit(client):
    node = _node(client)
    service = tools.node_service.service_for(
        tools.node_service.node_for(node["address"])
    )

    def clock() -> int:
        stats = service.get_node_stats([], 0)
        return int(stats.gpus[0].graphics_clock_mhz)

    before = clock()
    assert before > 2200
    client.post(_url(client), json={"max_mhz": 2200})
    assert clock() == 2200
    client.post(_url(client), json={"max_mhz": 0})
    assert clock() == before


def test_a_node_with_no_helper_says_so_and_is_not_an_error(helper_on, monkeypatch):
    monkeypatch.setenv("SPARK_PULSE_SIM_PROFILE", "spark-without-helper")
    with TestClient(create_app()) as client:
        body = client.get(_url(client)).json()
        assert body["supported"] is False and body["reason"] == "no_helper"
        assert client.post(_url(client), json={"max_mhz": 2200}).status_code == 409


def test_a_helper_that_does_not_know_the_action_reads_as_old(client, monkeypatch):
    monkeypatch.delitem(helper_sim._HANDLERS, "GetGpuClockLimit")
    body = client.get(_url(client)).json()
    assert body["supported"] is False and body["reason"] == "helper_old"


def test_a_node_whose_gpu_reports_no_maximum_is_not_given_a_limit(client, monkeypatch):
    address = _node(client)["address"]
    profiles.use(
        address,
        profiles.replace(
            profiles.profile_for(address),
            gpu_graphics_clock_max_mhz=None,
            helper_units={
                "SERVE": "RUNNING",
                "ACTIONS": "RUNNING",
                "CACHES": "RUNNING",
            },
        ),
    )
    assert client.get(_url(client)).json()["max_mhz"] == 0
    assert client.post(_url(client), json={"max_mhz": 2200}).status_code == 409


def test_the_other_platform_answers_that_it_is_not_one(client):
    from spark_pulse.routers import nodes

    class Refusing:
        pass

    def invoke(node, request, **_kw):
        raise tools.helper.HelperRefused(
            "UNSUPPORTED", "GetGpuClockLimit is not an action of this platform"
        )

    import unittest.mock as mock

    with mock.patch.object(tools.helper, "invoke", invoke):
        body = client.get(_url(client)).json()
    assert body["reason"] == "not_linux"
    assert nodes.GPU_CLOCK_MIN_MHZ == 1400


def test_the_requests_are_the_helpers_declared_actions():
    from spark_pulse.agent import helper_registry

    for name in ("SetGpuClockLimit", "GetGpuClockLimit"):
        declared = helper_registry.unit_for(name)
        assert declared == "ACTIONS"
    assert helper_pb2.SetGpuClockLimit(max_mhz=2200).max_mhz == 2200


def test_a_limit_is_applied_and_says_so(client):
    body = client.post(_url(client), json={"max_mhz": 2200}).json()
    assert (body["persisted"], body["active"]) == (True, True)
    assert client.get(_url(client)).json()["active"] is True


def test_a_gpu_that_is_not_a_gb10_is_refused_a_limit_on_the_route(client, monkeypatch):
    url = _url(client)
    monkeypatch.setattr(
        tools.node_stats,
        "for_node",
        lambda node, services=None: {"gpu": [{"name": "RTX 6000"}]},
    )
    refused = client.post(url, json={"max_mhz": 2200})
    assert refused.status_code == 400 and "GB10" in refused.json()["detail"]
    # Taking a limit away is allowed anywhere.
    assert client.post(url, json={"max_mhz": 0}).status_code == 200
    assert client.get(url).json()["limit_mhz"] == 0
