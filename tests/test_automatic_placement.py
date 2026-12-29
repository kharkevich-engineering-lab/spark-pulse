"""A run that names no node goes where it fits (node_choice), once, and says why."""

from __future__ import annotations

import threading
import time

import pytest
from fastapi.testclient import TestClient

import spark_pulse.tools  # noqa: F401
from spark_pulse import tools
from spark_pulse.app import create_app
from spark_pulse.mock import node_registry as mock_registry

RECIPE = "bundled/qwen2.5-0.5b-instruct"
#: Most of a node, so two such runs do not share one.
BIG = {"gpu_memory_utilization": 0.8}


@pytest.fixture(autouse=True)
def clean_registry():
    mock_registry.reset()
    yield
    mock_registry.reset()


@pytest.fixture
def client():
    return TestClient(create_app())


def _plan(client, **body):
    return client.post("/api/deployments/plan", json={"recipe_id": RECIPE, **body})


def _create(client, name, **body):
    return client.post(
        "/api/deployments", json={"recipe_id": RECIPE, "name": name, **body}
    )


def _address(label):
    return next(n.address for n in mock_registry.list_nodes() if n.label == label)


class TestThePreview:
    def test_an_empty_fleet_of_equals_goes_to_the_control_node(self, client):
        placement = _plan(client).json()["placement"]
        assert placement["automatic"] is True
        assert placement["labels"] == ["spark-01"]
        assert placement["reason"].startswith("spark-01:")
        assert {c["label"] for c in placement["candidates"]} == {"spark-01", "spark-02"}

    def test_a_node_named_is_not_placed(self, client):
        body = _plan(client, nodes=[_address("spark-02")]).json()
        assert body.get("placement") is None
        assert body["nodes"] == [_address("spark-02")]

    def test_the_control_node_named_alone_plans_like_the_unnamed_run(self, client):
        unnamed = _plan(client, nodes=[]).json()
        named = _plan(client, nodes=[_address("spark-01")]).json()
        assert named["nodes"] == unnamed["nodes"] == []
        assert named["warnings"] == unnamed["warnings"]
        assert named["readiness_url"] == unnamed["readiness_url"]

    def test_the_run_goes_where_the_room_is(self, client):
        assert _create(client, "first").json()["nodes"] in (None, [])
        placement = _plan(client).json()["placement"]
        assert placement["labels"] == ["spark-02"]
        left = {c["label"]: c["left_bytes"] for c in placement["candidates"]}
        assert left["spark-02"] > left["spark-01"]


class TestAClusterRun:
    def test_an_unnamed_shape_of_two_is_not_spread_for_an_api_caller(self, client):
        # One GPU per node is not assumed: tp=2 may be a machine with two.
        body = _plan(client, params={"tensor_parallel": 2}).json()
        assert body.get("placement") is None

    def test_a_recipe_that_says_it_needs_two_nodes_is_given_two(
        self, client, monkeypatch
    ):
        # Its constraints are the ask: nobody has to name the nodes or a spread.
        from spark_pulse.tools import recipe_fit

        monkeypatch.setattr(recipe_fit, "nodes_needed", lambda recipe: 2)
        placement = client.post(
            "/api/deployments/placement",
            json={"recipe_id": RECIPE, "params": {"tensor_parallel": 2}},
        ).json()
        assert placement["automatic"] is True
        assert placement["labels"] == ["spark-01", "spark-02"]
        assert placement["reason"].endswith("the recipe needs 2 nodes")

    def test_the_form_asks_for_several_nodes_explicitly(self, client):
        placement = client.post(
            "/api/deployments/placement",
            json={"recipe_id": RECIPE, "params": {"tensor_parallel": 2}, "spread": 2},
        ).json()
        assert placement["labels"] == ["spark-01", "spark-02"]
        assert placement["nodes"][0] == _address("spark-01")
        assert placement["spread"] is True
        assert placement["reason"].endswith("the shape spans 2 nodes")

    def test_several_nodes_shown_by_the_form_are_used_as_sent(self, client):
        nodes = [_address("spark-01"), _address("spark-02")]
        response = _create(
            client, "wide", nodes=nodes, automatic=True, params={"tensor_parallel": 2}
        )
        assert response.status_code == 200, response.text
        created = response.json()
        assert created.get("placement") is None
        assert created["nodes"] == nodes


def _spread(client, shape, spread, **body):
    return client.post(
        "/api/deployments/placement",
        json={"recipe_id": RECIPE, "params": shape, "spread": spread, **body},
    )


class TestSeveralNodesOfFour:
    @pytest.fixture(autouse=True)
    def four_sparks(self, monkeypatch):
        monkeypatch.setenv("SPARK_PULSE_SIM_FLEET", "four-sparks")
        mock_registry.reset()

    @pytest.mark.parametrize("width", [2, 3, 4])
    def test_a_free_fleet_gives_as_many_as_asked_the_control_node_first(
        self, client, width
    ):
        placement = _spread(client, {"tensor_parallel": width}, width).json()
        assert placement["labels"] == [f"spark-0{i}" for i in range(1, width + 1)]
        assert {c["label"] for c in placement["candidates"]} == {
            f"spark-0{i}" for i in range(1, 5)
        }
        assert all(c["free_bytes"] for c in placement["candidates"])

    def test_a_node_with_no_room_is_left_out(self, client):
        _create(client, "busy", nodes=[_address("spark-01")], params=BIG)
        placement = _spread(client, {"tensor_parallel": 2, **BIG}, 2).json()
        assert placement["labels"] == ["spark-02", "spark-03"]

    def test_too_few_nodes_with_room_is_a_memory_refusal_with_the_figures(self, client):
        for label in ("spark-01", "spark-02", "spark-03"):
            _create(client, f"busy-{label}", nodes=[_address(label)], params=BIG)
        response = _spread(client, {"tensor_parallel": 2, **BIG}, 2)
        assert response.status_code == 400
        reason = response.json()["detail"]["memory_fit"]["reason"]
        assert "spark-01 is" in reason and "short" in reason

    def test_nodes_with_their_ports_recorded_come_first(self, client):
        mock_registry.update_node(
            next(n.id for n in mock_registry.list_nodes() if n.label == "spark-02"),
            infiniband_interfaces=[],
        )
        for label in ("spark-03", "spark-04"):
            mock_registry.update_node(
                next(n.id for n in mock_registry.list_nodes() if n.label == label),
                infiniband_interfaces=["rocep1s0f1"],
            )
        placement = _spread(client, {"tensor_parallel": 2}, 2).json()
        assert "spark-02" not in placement["labels"]

    @pytest.mark.parametrize(
        ("tensor", "pipeline"), [(2, 1), (4, 1), (2, 2), (1, 3), (1, 4)]
    )
    def test_the_plan_gives_every_rank_its_node(self, client, tensor, pipeline):
        size = tensor * pipeline
        nodes = [n.address for n in mock_registry.list_nodes()][:size]
        body = _plan(
            client,
            nodes=nodes,
            params={"tensor_parallel": tensor, "pipeline_parallel": pipeline},
        ).json()
        commands = [rank["command"] for rank in body["ranks"]]
        assert len(commands) == size
        for rank, command in enumerate(commands):
            assert f"--tensor-parallel-size {tensor} " in command
            assert f"--pipeline-parallel-size {pipeline} " in command
            assert f"--nnodes {size} --node-rank {rank} " in command
            assert ("--headless" in command) is (rank > 0)


class TestOnePlatform:
    def test_a_run_spans_nodes_of_one_platform(self, monkeypatch, client):
        monkeypatch.setenv("SPARK_PULSE_SIM_FLEET", "every-kind")
        mock_registry.reset()
        placement = _spread(client, {"tensor_parallel": 2}, 2).json()
        assert placement["labels"] == ["spark-01", "spark-02"]


class TestTheCreate:
    def test_the_answer_and_the_record_say_which_node_and_why(self, client):
        _create(client, "first")
        created = _create(client, "second").json()
        assert created["nodes"] == [_address("spark-02")]
        assert created["placement"]["nodes"] == ["spark-02"]
        assert created["placement"]["reason"].startswith("spark-02:")
        stored = tools.deployment_records.get(created["id"])
        assert stored["placement"] == created["placement"]

    def test_a_create_names_the_node_the_preview_showed(self, client):
        _create(client, "first")
        shown = _plan(client).json()["placement"]
        created = _create(client, "second", nodes=shown["nodes"]).json()
        assert created["nodes"] == shown["nodes"]
        assert created.get("placement") is None

    def test_two_creates_at_the_same_moment_do_not_pick_the_same_node(self, client):
        results: list = []

        def go(name):
            results.append(_create(client, name).json())

        threads = [threading.Thread(target=go, args=(n,)) for n in ("a", "b")]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        where = sorted(str(r.get("nodes")) for r in results)
        assert len(set(where)) == 2, results


class TestNothingFits:
    def test_it_says_each_nodes_figure_and_does_not_pick_the_control_node(
        self, client, monkeypatch
    ):
        from spark_pulse.tools import recipe_fit

        recipe_fit._cache.clear()
        monkeypatch.setattr(recipe_fit, "node_capacity", lambda *a, **k: 17 * 2**30)
        monkeypatch.setattr(recipe_fit, "_loaded_weights", lambda *a, **k: 58 * 2**30)
        monkeypatch.setattr(recipe_fit, "_stated_need", lambda recipe: None)
        before = len(tools.deploy_dispatch.list_deployments())
        response = _create(client, "big")
        assert response.status_code == 400
        text = response.json()["detail"]["message"]
        assert "spark-01" in text and "spark-02" in text
        assert len(tools.deploy_dispatch.list_deployments()) == before


class TestAMemoryTheDriverCannotUse:
    #: Zone Normal with 17.6 GB free, one block of 1 MiB and nothing larger.
    BROKEN = (
        "Node 0, zone   Normal  76914 110422 122007  85562  48876  23079  11310"
        "   4580      1      0      0      0      0      0\n"
    )

    def test_a_node_without_unbroken_blocks_is_skipped_and_the_line_says_so(
        self, client
    ):
        import dataclasses

        from spark_pulse.mock import profiles

        control = _address("spark-01")
        profiles.use(
            control, dataclasses.replace(profiles.SPARK, buddyinfo=self.BROKEN)
        )
        try:
            placement = _plan(client).json()["placement"]
        finally:
            profiles.reset()
        assert placement["labels"] == ["spark-02"]
        assert "spark-01 skipped" in placement["reason"]
        broken = {c["label"]: c["broken_memory"] for c in placement["candidates"]}
        assert broken == {"spark-01": True, "spark-02": False}


def _real_dispatch():
    import importlib

    return importlib.import_module("spark_pulse.tools.deploy_dispatch")


class TestANodeThatDoesNotAnswer:
    @pytest.fixture
    def hang(self, monkeypatch):
        """The pre-flight of the peer waits until released."""
        from spark_pulse.mock import preflight as mock_preflight

        release = threading.Event()
        peer = _address("spark-02")
        real = mock_preflight.run

        def run(*args, **kwargs):
            plan = kwargs.get("plan") or {}
            if peer in (plan.get("nodes") or []):
                release.wait(10)
            return real(*args, **kwargs)

        monkeypatch.setattr(mock_preflight, "run", run)
        monkeypatch.setattr(_real_dispatch(), "CANDIDATE_DEADLINE_SECONDS", 0.4)
        yield release
        release.set()

    def test_it_is_unreadable_after_the_deadline_and_the_choice_is_made_without_it(
        self, client, hang
    ):
        started = time.monotonic()
        placement = _plan(client).json()["placement"]
        assert time.monotonic() - started < 5
        assert placement["labels"] == ["spark-01"]
        peer = next(c for c in placement["candidates"] if c["label"] == "spark-02")
        assert peer["readable"] is False
        assert "no answer within" in peer["why_not"]

    def test_a_named_create_does_not_wait_for_a_slow_automatic_one(
        self, client, hang, monkeypatch
    ):
        monkeypatch.setattr(_real_dispatch(), "CANDIDATE_DEADLINE_SECONDS", 6.0)
        slow: list = []
        thread = threading.Thread(
            target=lambda: slow.append(_create(client, "auto").status_code)
        )
        thread.start()
        time.sleep(0.5)
        started = time.monotonic()
        named = _create(client, "named", nodes=[_address("spark-01")])
        assert named.status_code == 200
        assert time.monotonic() - started < 3
        assert thread.is_alive(), "the automatic create is still waiting"
        hang.set()
        thread.join(15)


class TestWhatIsShownAndWhatIsDecided:
    def test_automatic_with_a_node_shown_is_decided_again_and_says_so(self, client):
        shown = [_address("spark-02")]
        created = _create(client, "auto", nodes=shown, automatic=True).json()
        assert created["placement"]["nodes"] == ["spark-01"]
        reason = created["placement"]["reason"]
        assert "the form showed spark-02, chosen again at create" in reason

    def test_automatic_keeps_the_node_shown_when_it_is_still_the_answer(self, client):
        shown = [_address("spark-01")]
        created = _create(client, "auto", nodes=shown, automatic=True).json()
        assert created["placement"]["nodes"] == ["spark-01"]
        assert "chosen again" not in created["placement"]["reason"]

    def test_a_node_the_operator_ticked_is_never_changed(self, client):
        peer = [_address("spark-02")]
        created = _create(client, "manual", nodes=peer).json()
        assert created["nodes"] == peer
        assert created.get("placement") is None

    def test_a_second_create_is_moved_by_the_first_ones_claim(self):
        dispatch = _real_dispatch()
        first = dispatch.resolve_placement(RECIPE)
        second = dispatch.resolve_placement(RECIPE)
        assert first["nodes"] == second["nodes"]
        with dispatch.claimed(first) as one:
            with dispatch.claimed(second) as two:
                assert one["nodes"] != two["nodes"]
                assert "chosen again at create" in two["reason"]

    def test_the_lock_is_not_held_while_a_run_is_created(self):
        dispatch = _real_dispatch()
        placement = dispatch.resolve_placement(RECIPE)
        with dispatch.claimed(placement):
            assert dispatch._placing.acquire(blocking=False)
            dispatch._placing.release()


class TestOneReadForManyAsks:
    def test_identical_asks_a_moment_apart_share_one_read_and_a_create_takes_none(
        self, monkeypatch
    ):
        dispatch = _real_dispatch()
        reads = []
        real = dispatch._candidate_for

        def counted(record, ask, deadline=None):
            reads.append(record.label)
            return real(record, ask, deadline)

        monkeypatch.setattr(dispatch, "_candidate_for", counted)
        for _ in range(3):
            dispatch.resolve_placement(RECIPE, cached=True)
        assert len(reads) == 2  # one per node, once
        dispatch.resolve_placement(RECIPE)  # a create's read is its own
        assert len(reads) == 4


class TestPlanPreflightAndCreateAgree:
    """One body, three questions: the same node and the same answer."""

    def _ask_all(self, client, **body):
        plan = _plan(client, **body).json()
        report = client.post(
            "/api/preflight/run", json={"recipe_id": RECIPE, **body}
        ).json()
        return plan, report

    @pytest.mark.parametrize("busy", [False, True])
    def test_an_unnamed_run_is_checked_where_it_would_be_planned(self, client, busy):
        if busy:
            # With the control node taken, the room is on the peer.
            assert _create(client, "first").status_code == 200
        plan, report = self._ask_all(client)

        label = plan["placement"]["labels"][0]
        assert [n["label"] for n in report["nodes"]] == [label]
        assert label == ("spark-02" if busy else "spark-01")

        created = _create(client, "second", params={})
        assert created.status_code == 200, created.text
        assert created.json()["placement"]["nodes"] == [label]

    @pytest.mark.parametrize("label", ["spark-01", "spark-02"])
    def test_a_named_node_is_planned_and_checked_as_that_node(self, client, label):
        plan, report = self._ask_all(client, nodes=[_address(label)])
        assert plan.get("placement") is None
        assert [n["label"] for n in report["nodes"]] == [label]

    def test_the_page_naming_the_shown_node_gets_what_the_unnamed_call_gets(
        self, client
    ):
        assert _create(client, "first").status_code == 200
        unnamed_plan, unnamed_report = self._ask_all(client)
        shown = unnamed_plan["placement"]["nodes"]
        named_plan, named_report = self._ask_all(client, nodes=shown)
        assert named_report["verdict"] == unnamed_report["verdict"]
        assert named_report["counts"] == unnamed_report["counts"]
        assert named_plan["launch_command"] == unnamed_plan["launch_command"]


class TestTheSimulatedNode:
    def test_what_a_run_holds_is_not_free(self, client):
        def free():
            plan = _plan(client, nodes=[_address("spark-02")]).json()
            return plan["memory_budget"][0]["free_bytes"]

        before = free()
        created = _create(client, "holder", nodes=[_address("spark-02")])
        assert created.status_code == 200, created.text
        for _ in range(100):
            if free() < before:
                break
            time.sleep(0.05)
        assert free() < before
