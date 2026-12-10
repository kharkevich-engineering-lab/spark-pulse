"""``engines.<name>.stages``: per-stage settings for an engine built of stages.

vLLM-Omni's speech and music servers are two stages, each taking 0.3 of the
device by default — about 72 GB for a 1.7B voice model on a GB10. The recipe
says less per stage, Spark Pulse renders it as ``--stage-overrides`` and, when
no ``memory_gib`` is written, claims the stages' fractions together. The plan
that claims it is in ``test_tools_native_runtime.py::TestServes``.
"""

from __future__ import annotations

import json
import shlex

import jsonschema
import pytest
from referencing import Registry, Resource

from spark_pulse.engines.base import STAGE_ENGINES, EngineError
from spark_pulse.engines.registry import load_spec_dir
from spark_pulse.engines.solo import SoloEngine
from spark_pulse.engines import VllmEngine
from spark_pulse.tools.recipe_schema import (
    RecipeValidationError,
    load_schema,
    parse_recipe,
    schema_registry,
)

TTS = "Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice"
DOC = {
    "recipe_version": "2",
    "name": "Qwen3-TTS",
    "model": TTS,
    "serves": "speech",
    "engine": "vllm-omni",
}
TWO = [{"gpu_memory_utilization": 0.08}, {"gpu_memory_utilization": 0.08}]


def _doc(block):
    return {**DOC, "engines": {"vllm-omni": block}}


def _omni():
    return SoloEngine(next(s for s in load_spec_dir() if s.engine == "vllm-omni"))


def _payload(block):
    return {
        "id": "tts",
        **DOC,
        "engine_specs": {"vllm-omni": block},
        "params": {"port": 8000},
    }


@pytest.fixture(scope="module")
def validator():
    registry = Registry().with_resources(
        [(uri, Resource.from_contents(s)) for uri, s in schema_registry().items()]
    )
    return jsonschema.Draft7Validator(load_schema("recipe"), registry=registry)


class TestSchema:
    def test_stages_parse_and_validate(self, validator):
        doc = _doc({"stages": TWO})
        assert parse_recipe(doc).engines["vllm-omni"].stages == TWO
        assert list(validator.iter_errors(doc)) == []

    def test_a_stage_may_carry_more_than_its_fraction(self, validator):
        stages = [{"gpu_memory_utilization": 0.35, "max_model_len": 4096}, {}]
        doc = _doc({"stages": stages})
        assert parse_recipe(doc).engines["vllm-omni"].stages == stages
        assert list(validator.iter_errors(doc)) == []

    @pytest.mark.parametrize(
        ("stages", "says"),
        [
            ([], "lists no stage"),
            ([{"gpu_memory_utilization": 0}], "above 0 and at most 1"),
            ([{"gpu_memory_utilization": 1.5}], "above 0 and at most 1"),
            ([{"gpu_memory_utilization": "0.3"}], "above 0 and at most 1"),
            (
                [{"gpu_memory_utilization": 0.6}, {"gpu_memory_utilization": 0.6}],
                "add up to 1.20",
            ),
        ],
    )
    def test_a_stage_list_that_cannot_be_is_refused(self, stages, says):
        with pytest.raises(RecipeValidationError) as exc:
            parse_recipe(_doc({"stages": stages}))
        assert says in str(exc.value)

    def test_only_an_engine_built_of_stages_takes_them(self):
        doc = {**DOC, "engine": "vllm", "engines": {"vllm": {"stages": TWO}}}
        with pytest.raises(RecipeValidationError) as exc:
            parse_recipe(doc)
        assert "vllm takes no per-stage settings" in str(exc.value)
        assert STAGE_ENGINES == {"vllm-omni"}

    def test_stages_and_a_written_override_together_are_refused(self):
        block = {"stages": TWO, "args": "--stage-overrides '{\"0\": {}}'"}
        with pytest.raises(RecipeValidationError) as exc:
            parse_recipe(_doc(block))
        assert "write them in 'stages' only" in str(exc.value)


class TestPayload:
    def test_the_flattened_payload_carries_the_stages(self):
        from spark_pulse.tools.recipe_sources import to_payload

        payload = to_payload(parse_recipe(_doc({"stages": TWO})), "tts", "tts")
        assert payload["engine_specs"]["vllm-omni"]["stages"] == TWO
        bare = to_payload(parse_recipe(_doc({})), "tts", "tts")
        assert "stages" not in bare["engine_specs"]["vllm-omni"]


class TestRender:
    def test_stages_render_as_overrides_keyed_by_index(self):
        command = _omni().render(_payload({"stages": TWO, "args": "--seed 7"})).command
        tail = shlex.split(command)
        i = tail.index("--stage-overrides")
        assert json.loads(tail[i + 1]) == {
            "0": {"gpu_memory_utilization": 0.08},
            "1": {"gpu_memory_utilization": 0.08},
        }
        # After the spec's own arguments, before what the recipe writes.
        assert tail.index("--omni") < i < tail.index("--seed")

    def test_an_empty_stage_keeps_the_servers_settings(self):
        stages = [{}, {"gpu_memory_utilization": 0.25}]
        tail = shlex.split(_omni().render(_payload({"stages": stages})).command)
        overrides = json.loads(tail[tail.index("--stage-overrides") + 1])
        assert overrides == {"1": {"gpu_memory_utilization": 0.25}}

    def test_no_stages_renders_nothing(self):
        assert "--stage-overrides" not in _omni().render(_payload({})).command

    def test_an_engine_that_takes_none_will_not_render_them(self):
        """The parser refuses this; a flattened payload that slipped past it is
        refused again where the flag would be written."""
        vllm = VllmEngine(next(s for s in load_spec_dir() if s.engine == "vllm"))
        engine = SoloEngine(vllm.spec)
        with pytest.raises(EngineError, match="only vllm-omni takes"):
            engine.stage_overrides_arg({"engine_specs": {"vllm": {"stages": TWO}}})


class TestFraction:
    def test_the_stages_together_are_the_claim(self):
        assert _omni().block_stage_fraction(_payload({"stages": TWO})) == pytest.approx(
            0.16
        )

    def test_a_stage_left_at_the_default_makes_it_unknown(self):
        stages = [{"gpu_memory_utilization": 0.08}, {}]
        assert _omni().block_stage_fraction(_payload({"stages": stages})) is None

    def test_no_stages_no_fraction(self):
        assert _omni().block_stage_fraction(_payload({})) is None
