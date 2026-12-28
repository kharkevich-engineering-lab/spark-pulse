"""What the catalogue says a model serves, and where it takes that from."""

from __future__ import annotations

import json

import pytest

from spark_pulse.tools.models import (
    _config_summary,
    _kind_of_snapshot,
    kind_from_files,
    serves_by_model,
)


@pytest.mark.parametrize(
    ("files", "kind"),
    [
        ({"config.json": {"architectures": ["LlamaForCausalLM"]}}, "chat"),
        (
            {
                "config.json": {"architectures": ["Qwen3ForCausalLM"]},
                "config_sentence_transformers.json": {},
            },
            "embedding",
        ),
        (
            {
                "config.json": {
                    "architectures": ["Gemma3ForConditionalGeneration"],
                    "vision_config": {"hidden_size": 1},
                }
            },
            "chat",
        ),
        (
            {"config.json": {"architectures": ["WhisperForConditionalGeneration"]}},
            "transcription",
        ),
        ({"model_index.json": {"_class_name": "FluxPipeline"}}, "image"),
        ({"model_index.json": {"_class_name": "WanPipeline"}}, "video"),
        # Text to text with no sign of what it is for, and nothing at all.
        ({"config.json": {"architectures": ["T5ForConditionalGeneration"]}}, None),
        ({}, None),
    ],
)
def test_the_kind_is_read_from_the_snapshot(tmp_path, files, kind):
    for name, body in files.items():
        (tmp_path / name).write_text(json.dumps(body))
    assert _kind_of_snapshot(tmp_path, _config_summary(tmp_path)) == kind


def test_a_broken_model_index_is_not_an_error(tmp_path):
    (tmp_path / "model_index.json").write_text("{")
    assert _kind_of_snapshot(tmp_path, None) is None


def test_no_config_is_unknown():
    assert kind_from_files(None) is None


def test_a_recipe_says_what_its_model_serves():
    recipes = [
        {"model": "Org/Embed", "serves": "embedding"},
        {"model": "Org/Chat"},
        {"model": "unknown", "serves": "image"},
    ]
    assert serves_by_model(recipes) == {"org/embed": "embedding", "org/chat": "chat"}
