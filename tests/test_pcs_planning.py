"""What a plan hands a rank's container that depends on the node it lands on:
the fabric device, the open-file limit and the hub cache (#544)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from spark_pulse.agent import agent_pb2 as pb
from spark_pulse.tools.backends.docker import planning, state
from spark_pulse.tools.runtime_errors import NativeRuntimeError


def facts(**kw):
    return pb.NodeFacts(hostname="n", **kw)


class TestTheFabricDevice:
    def test_it_is_passed_where_the_node_has_an_adapter(self):
        warnings: list[str] = []
        got = planning._devices_for(
            ["/dev/infiniband", "/dev/fuse"],
            "a",
            facts(infiniband_interfaces=["ib0"]),
            2,
            False,
            "a",
            warnings,
        )
        assert got == ["/dev/infiniband", "/dev/fuse"] and not warnings

    def test_roce_alone_counts(self):
        got = planning._devices_for(
            ["/dev/infiniband"],
            "a",
            facts(
                roce_links=[
                    pb.RoceLink(hca="rocep1s0f0", netdev="enp1s0f0", is_up=True)
                ]
            ),
            1,
            False,
            "a",
            [],
        )
        assert got == ["/dev/infiniband"]

    def test_a_solo_run_drops_it_where_missing_and_says_so(self):
        warnings: list[str] = []
        got = planning._devices_for(
            ["/dev/infiniband", "/dev/fuse"],
            "desk",
            facts(),
            1,
            False,
            "desk",
            warnings,
        )
        assert got == ["/dev/fuse"]
        assert (
            len(warnings) == 1
            and "/dev/infiniband" in warnings[0]
            and "desk" in warnings[0]
        )

    def test_the_warning_is_not_repeated_for_every_rank(self):
        warnings: list[str] = []
        for _ in range(3):
            planning._devices_for(
                ["/dev/infiniband"], "d", facts(), 1, False, "d", warnings
            )
        assert len(warnings) == 1

    def test_a_run_over_the_fabric_fails_clearly_when_a_node_has_none(self):
        with pytest.raises(NativeRuntimeError) as err:
            planning._devices_for(
                ["/dev/infiniband"], "desk", facts(), 2, False, "desk", []
            )
        assert "no InfiniBand or RoCE adapter" in str(err.value)
        assert "2 nodes" in str(err.value)

    def test_a_node_that_has_not_reported_keeps_the_device(self):
        assert planning._devices_for(
            ["/dev/infiniband"], "a", None, 1, False, "a", []
        ) == ["/dev/infiniband"]
        unreported = pb.NodeFacts()  # no hostname: an agent that said nothing yet
        assert planning._devices_for(
            ["/dev/infiniband"], "a", unreported, 2, False, "a", []
        ) == ["/dev/infiniband"]

    def test_devices_the_operator_listed_are_kept_as_given(self):
        got = planning._devices_for(["/dev/infiniband"], "d", facts(), 2, True, "d", [])
        assert got == ["/dev/infiniband"]


class TestOpenFiles:
    def test_a_rootless_runtime_is_asked_for_no_more_than_it_can_give(self):
        warnings: list[str] = []
        got = planning._nofile_for(
            facts(rootless=True, nofile_hard=524288), 1048576, "desk", warnings
        )
        assert got == 524288
        assert (
            "1048576" in warnings[0]
            and "524288" in warnings[0]
            and "desk" in warnings[0]
        )

    def test_a_limit_that_fits_is_kept(self):
        warnings: list[str] = []
        assert (
            planning._nofile_for(
                facts(rootless=True, nofile_hard=2_000_000), 1048576, "d", warnings
            )
            == 1048576
        )
        assert not warnings

    def test_a_rootful_runtime_is_not_second_guessed(self):
        assert (
            planning._nofile_for(
                facts(rootless=False, nofile_hard=1024), 1048576, "d", []
            )
            == 1048576
        )

    def test_an_unreported_limit_is_unknown_never_zero(self):
        assert planning._nofile_for(facts(rootless=True), 1048576, "d", []) == 1048576
        assert planning._nofile_for(None, 1048576, "d", []) == 1048576


class TestTheHubCache:
    def engine(self, base, block):
        return SimpleNamespace(
            answers_to=(),
            base_env=lambda **kw: dict(base),
            block_env=lambda recipe: dict(block),
        )

    def topology(self):
        node = SimpleNamespace(ip="10.0.0.1", eth_if="eth0", ib_if="", mesh=None)
        return SimpleNamespace(nodes=[node], size=1)

    def test_an_image_profile_pointing_at_roots_home_does_not_win(self):
        env = planning._build_env(
            self.engine({"HF_HOME": "/root/.cache/huggingface"}, {}),
            {},
            self.topology(),
        )
        assert env["HF_HOME"] == state.HF_CACHE_IN_CONTAINER

    def test_a_recipe_that_names_its_own_still_wins(self):
        env = planning._build_env(
            self.engine({"HF_HOME": "/root/x"}, {"HF_HOME": "/models/hf"}),
            {},
            self.topology(),
        )
        assert env["HF_HOME"] == "/models/hf"
