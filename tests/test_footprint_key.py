"""A footprint is looked up by what a run is, not by where it runs or how it was asked for."""

from __future__ import annotations


import pytest
from fastapi.testclient import TestClient

import spark_pulse.tools  # noqa: F401
from spark_pulse.app import create_app
from spark_pulse.mock import node_registry as mock_registry
from spark_pulse.tools import footprints

RECIPE = "bundled/qwen2.5-0.5b-instruct"
GIB = 1024**3
#: A measurement far above any fraction the run claims, so a node judged by it
#: and a node judged by arithmetic cannot be mistaken for each other.
MEASURED = 60 * GIB
EXPLICIT = {"tensor_parallel": 1, "pipeline_parallel": 1}


@pytest.fixture
def client():
    return TestClient(create_app())


def _address(label):
    return next(n.address for n in mock_registry.list_nodes() if n.label == label)


def _plan(client, **body):
    r = client.post("/api/deployments/plan", json={"recipe_id": RECIPE, **body})
    assert r.status_code == 200, r.text
    return r.json()


def _key(client, **body):
    return _plan(client, **body)["footprint_key"]


def _claims(plan):
    """claim_bytes per node, from the plan's own budget."""
    return {e["label"]: e["claim_bytes"] for e in plan["memory_budget"]}


def _total(client):
    return _plan(client)["memory_budget"][0]["total_bytes"]


class TestTheKey:
    def test_it_does_not_depend_on_where_the_run_is_planned(self, client):
        unnamed = _key(client)
        assert unnamed == _key(client, nodes=[_address("spark-01")])
        assert unnamed == _key(client, nodes=[_address("spark-02")])

    def test_a_default_written_out_is_the_same_run(self, client):
        assert _key(client) == _key(client, params=EXPLICIT)
        assert _key(client, nodes=[_address("spark-02")]) == _key(
            client, nodes=[_address("spark-02")], params=EXPLICIT
        )

    def test_a_port_is_not_what_a_run_is(self, client):
        assert _key(client) == _key(client, params={"port": 8123})

    def test_what_changes_the_memory_changes_the_key(self, client):
        base = _key(client)
        assert base != _key(client, params={"gpu_memory_utilization": 0.3})
        assert base != _key(client, extra_args=["--max-model-len", "2048"])

    def test_the_run_s_identity_is_untouched(self, client):
        """intent_hash still tells where it was asked for, so no run reads as drifted."""
        here = _plan(client, nodes=[_address("spark-01")])["intent_hash"]
        there = _plan(client, nodes=[_address("spark-02")])["intent_hash"]
        assert here != there


class TestOldRowsAreStillFound:
    def test_a_row_filed_under_the_old_hash_is_found_by_the_new_lookup(self):
        footprints.observe("old-hash", 128 * GIB, 30 * GIB, "d1")
        assert footprints.lookup("new-key", 128 * GIB, "old-hash") == 30 * GIB

    def test_the_new_key_wins_when_both_exist(self):
        footprints.observe("old-hash", 128 * GIB, 30 * GIB, "d1")
        footprints.observe("new-key", 128 * GIB, 40 * GIB, "d2")
        assert footprints.lookup("new-key", 128 * GIB, "old-hash") == 40 * GIB

    def test_neither_is_unknown(self):
        assert footprints.lookup("a", 128 * GIB, "b") is None


class TestEveryAskJudgesTheSameWay:
    def _seed(self, client):
        total = _total(client)
        assert footprints.observe(_key(client), total, MEASURED, "seen")
        # The reads above are shared for a few seconds; the measurement is new.
        from spark_pulse import tools

        tools.deploy_dispatch.forget_placements()
        return total

    @pytest.mark.parametrize("params", [{}, EXPLICIT])
    def test_every_candidate_is_judged_by_the_measurement(self, client, params):
        self._seed(client)
        placement = client.post(
            "/api/deployments/placement", json={"recipe_id": RECIPE, "params": params}
        ).json()
        claims = {c["label"]: c["claim_bytes"] for c in placement["candidates"]}
        assert set(claims) == {"spark-01", "spark-02"}
        assert claims["spark-01"] == claims["spark-02"] >= MEASURED

    @pytest.mark.parametrize("params", [{}, EXPLICIT])
    def test_plan_placement_and_named_plans_give_the_same_claim(self, client, params):
        self._seed(client)
        unnamed = _plan(client, params=params)
        candidates = {
            c["label"]: c["claim_bytes"] for c in unnamed["placement"]["candidates"]
        }
        for label in ("spark-01", "spark-02"):
            named = _plan(client, params=params, nodes=[_address(label)])
            (entry,) = named["memory_budget"]
            assert entry["claim_bytes"] == candidates[label] >= MEASURED

    @pytest.mark.parametrize("params", [{}, EXPLICIT])
    def test_the_preflight_the_gate_and_the_create_judge_by_the_same_figure(
        self, client, params
    ):
        # Seen holding more than a node has: every ask must refuse on it.
        total = _total(client)
        footprints.observe(_key(client), total, total * 2, "seen")
        from spark_pulse import tools

        tools.deploy_dispatch.forget_placements()
        figures = set()
        for label in ("spark-01", "spark-02"):
            report = client.post(
                "/api/preflight/run",
                json={
                    "recipe_id": RECIPE,
                    "params": params,
                    "nodes": [_address(label)],
                },
            ).json()
            assert report["verdict"] == "blocked"
            (memory,) = [c for c in report["checks"] if c["id"] == "memory"]
            figures.add(memory["detail"]["budget"]["claim_bytes"])
        assert figures == {total * 2}
        # Unnamed: nowhere has room, by the same figure, in the placement...
        refused = client.post(
            "/api/deployments/placement", json={"recipe_id": RECIPE, "params": params}
        )
        assert refused.status_code == 400 and "no node has room" in refused.text
        # ...and in the create, which refuses rather than start.
        created = client.post(
            "/api/deployments",
            json={"recipe_id": RECIPE, "name": "x", "params": params},
        )
        assert created.status_code in (400, 409), created.text

    def test_the_rule_does_not_prefer_the_node_where_it_was_never_measured(
        self, client
    ):
        self._seed(client)
        placement = _plan(client)["placement"]
        left = {c["label"]: c["left_bytes"] for c in placement["candidates"]}
        # Same size, same measurement, same room: neither looks smaller.
        assert left["spark-01"] == left["spark-02"]

    def test_a_node_of_another_size_is_judged_by_its_own_size(self, client):
        total = self._seed(client)
        assert footprints.lookup(_key(client), total * 2) is None


class TestTheSamplerAndTheSimulation:
    def test_a_run_s_measurement_is_filed_under_its_footprint_key(self, client):
        created = client.post(
            "/api/deployments",
            json={
                "recipe_id": RECIPE,
                "name": "seen",
                "params": {"gpu_memory_utilization": 0.2},
            },
        ).json()
        from spark_pulse.tools import deployment_records

        record = deployment_records.get(created["id"])
        assert record["footprint_key"] and record["intent_hash"]
        assert record["footprint_key"] != record["intent_hash"]

    def test_a_record_from_before_the_key_is_sampled_under_its_hash(self):
        from spark_pulse.tools import deployment_records

        deployment_records.upsert(
            {
                "id": "old1",
                "status": "running",
                "runtime": "native",
                "ready_at": "2026-01-01T00:00:00+00:00",
                "intent_hash": "legacy-hash",
                "nodes": [],
                "ranks": [{"rank": 0, "node": ""}],
            }
        )
        runs = footprints._running_records()
        assert [r["id"] for r in runs] == ["old1"]
        assert (runs[0].get("footprint_key") or runs[0]["intent_hash"]) == "legacy-hash"

    def test_a_simulated_run_holds_its_fraction_not_a_fixed_83_gib(self, client):
        created = client.post(
            "/api/deployments",
            json={
                "recipe_id": RECIPE,
                "name": "small",
                "params": {"gpu_memory_utilization": 0.2},
            },
        ).json()
        from spark_pulse import tools

        total = _total(client)
        held = tools.node_stats.memory_by_deployment(
            tools.node_service.NodeServices()(
                tools.helper._node_ref(
                    next(n for n in mock_registry.list_nodes() if n.is_control_plane)
                )
            )
        )[1]
        assert 0.15 * total < held[created["id"]] < 0.25 * total


class TestAMeasurementFiledUnderTheOldHash:
    """Rows recorded before the key, and serving runs that still file under the
    hash: found by one candidate (the control node's own hash), not the other."""

    def _old_row(self, client):
        total = _total(client)
        # The unnamed run's own hash: what the control node's candidate asks for.
        old = _plan(client)["intent_hash"]
        assert footprints.observe(old, total, MEASURED, "old-run")
        from spark_pulse import tools

        footprints._adopted.clear()
        tools.deploy_dispatch.forget_placements()
        return total, old

    def _claims_everywhere(self, client, params):
        placement = client.post(
            "/api/deployments/placement", json={"recipe_id": RECIPE, "params": params}
        ).json()
        claims = {c["label"]: c["claim_bytes"] for c in placement["candidates"]}
        plan = _plan(client, params=params)
        planned = {
            c["label"]: c["claim_bytes"] for c in plan["placement"]["candidates"]
        }
        named = {
            label: _plan(client, params=params, nodes=[_address(label)])[
                "memory_budget"
            ][0]["claim_bytes"]
            for label in ("spark-01", "spark-02")
        }
        return claims, planned, named

    def test_every_candidate_is_judged_by_the_old_measurement(self, client):
        self._old_row(client)
        claims, planned, named = self._claims_everywhere(client, {})
        assert claims["spark-01"] == claims["spark-02"] >= MEASURED
        assert planned == claims
        assert named == claims

    def test_a_row_no_ask_can_reach_leaves_every_candidate_on_one_basis(self, client):
        # The row is under the hash of the run asked with nothing written out;
        # asked with the defaults written out, no candidate's own hash is it.
        # Nobody finds it, and nobody is judged differently from another.
        self._old_row(client)
        claims, planned, named = self._claims_everywhere(client, EXPLICIT)
        assert claims["spark-01"] == claims["spark-02"]
        assert planned == claims and named == claims

    def test_asking_twice_in_a_row_gives_the_same_answer(self, client):
        self._old_row(client)
        first = self._claims_everywhere(client, {})
        second = self._claims_everywhere(client, {})
        assert first == second

    def test_the_rule_picks_by_equal_claims_not_by_the_unmeasured_node(self, client):
        self._old_row(client)
        placement = client.post(
            "/api/deployments/placement", json={"recipe_id": RECIPE}
        ).json()
        by = {c["label"]: c for c in placement["candidates"]}
        assert (
            by["spark-01"]["claim_source"]
            == by["spark-02"]["claim_source"]
            == "observed"
        )
        assert by["spark-01"]["left_bytes"] == by["spark-02"]["left_bytes"]

    def test_it_is_filed_under_the_key_too_and_the_larger_stays(self, client):
        total, old = self._old_row(client)
        key = _key(client)
        self._claims_everywhere(client, {})
        from spark_pulse.db import session_scope

        with session_scope() as db:
            row = db.get(footprints.FootprintRow, (key, footprints.size_key(total)))
            assert row is not None and row.peak_bytes == MEASURED
        footprints.observe(key, total, MEASURED + GIB, "later")
        assert footprints.lookup(key, total, old) == MEASURED + GIB

    @pytest.mark.parametrize("how", ["standby", "write_fails"])
    def test_a_refused_write_changes_nothing_for_the_asks(
        self, client, how, monkeypatch
    ):
        from spark_pulse.db import session_scope
        from spark_pulse.tools import leadership

        self._old_row(client)
        # Asked for before anything below can adopt the measurement.
        if how == "standby":
            monkeypatch.setattr(leadership, "is_leader", lambda: False)
        else:
            monkeypatch.setattr(
                footprints,
                "_adopt",
                lambda k, g, p, src: footprints._adopted.__setitem__(
                    (k, g), max(footprints._adopted.get((k, g), 0), p)
                ),
            )
        claims, planned, named = self._claims_everywhere(client, {})
        assert claims["spark-01"] == claims["spark-02"] >= MEASURED
        assert planned == claims and named == claims
        assert self._claims_everywhere(client, {}) == (claims, planned, named)
        with session_scope() as db:
            rows = db.query(footprints.FootprintRow).all()
        # Nothing was written for the key, yet every ask found the measurement.
        assert [r.deployment_id for r in rows] == ["old-run"]

    def test_a_candidate_that_only_arithmetic_judged_is_judged_again(self):
        from spark_pulse.tools import node_choice as nc

        size = lambda total: total // GIB  # noqa: E731
        measured = nc.Candidate(
            id="a",
            label="a",
            address="a",
            claim_bytes=60 * GIB,
            claim_source="observed",
            total_bytes=128 * GIB,
            room_bytes=100 * GIB,
            left_bytes=40 * GIB,
        )
        guessed = nc.Candidate(
            id="b",
            label="b",
            address="b",
            claim_bytes=26 * GIB,
            claim_source="fraction",
            total_bytes=128 * GIB,
            room_bytes=70 * GIB,
            left_bytes=44 * GIB,
        )
        other_size = nc.Candidate(
            id="c",
            label="c",
            address="c",
            claim_bytes=26 * GIB,
            claim_source="fraction",
            total_bytes=24 * GIB,
            room_bytes=20 * GIB,
            left_bytes=-6 * GIB,
        )
        out = {
            c.id: c for c in nc.harmonise_claims([measured, guessed, other_size], size)
        }
        assert out["b"].claim_bytes == 60 * GIB and out["b"].claim_source == "observed"
        assert out["b"].left_bytes == 10 * GIB and out["b"].fits
        assert out["c"].claim_bytes == 26 * GIB  # another size: untouched
        # A measurement that does not fit refuses the node it is applied to.
        tight = nc.Candidate(
            id="d",
            label="d",
            address="d",
            claim_bytes=26 * GIB,
            claim_source="fraction",
            total_bytes=128 * GIB,
            room_bytes=50 * GIB,
            left_bytes=24 * GIB,
        )
        (refused,) = [
            c for c in nc.harmonise_claims([measured, tight], size) if c.id == "d"
        ]
        assert (
            refused.left_bytes == -10 * GIB
            and not refused.fits
            and not refused.memory_ok
        )
