"""A recipe names its LoRAs once (#691).

What is held here: the list is checked by the parser and by the published
schema alike; a recipe says a LoRA once and its repository is among what the
run downloads; every rank's container gets each LoRA made ready before the
engine starts, by argv and never a shell line; and a LoRA that cannot be made
ready fails the start instead of leaving a run that lists a style it lacks.
"""

from __future__ import annotations

import json
import os
import struct
from types import SimpleNamespace

import jsonschema
import pytest

from spark_pulse.tools import intent, recipe_schema
from spark_pulse.tools.backends.docker import lifecycle, lora_adapters, state
from spark_pulse.tools.recipe_schema import RecipeValidationError, parse_recipe
from spark_pulse.tools.recipe_sources import to_payload
from spark_pulse.tools.runtime_errors import NativeRuntimeError

LORAS = [
    {
        "name": "retroanime",
        "repo": "krea/Krea-2-LoRA-retroanime",
        "file": "retroanime.safetensors",
        "trigger": "Purple retro anime style",
        "scale": 0.8,
    },
    {
        "name": "ink",
        "repo": "krea/Krea-2-LoRA-darkbrush",
        "file": "sub/ink.safetensors",
    },
]


def _recipe(**more):
    return {
        "recipe_version": "2",
        "name": "turbo",
        "model": "krea/Krea-2-Turbo",
        "serves": "image",
        "loras": LORAS,
        **more,
    }


@pytest.fixture(scope="module")
def validator():
    schema = json.loads(
        (recipe_schema.SCHEMA_DIR / "recipe-v2.schema.json").read_text()
    )
    return jsonschema.Draft202012Validator(schema)


# ── The recipe ───────────────────────────────────────────────────────────────


def test_the_payload_lists_each_lora_with_where_a_request_finds_it(validator):
    doc = _recipe()
    assert list(validator.iter_errors(doc)) == []
    payload = to_payload(parse_recipe(doc), "turbo", "turbo")
    assert payload["loras"] == [
        {**LORAS[0], "path": "/loras/retroanime"},
        {**LORAS[1], "trigger": "", "scale": 1.0, "path": "/loras/ink"},
    ]


def test_a_lora_is_said_once_and_its_file_is_among_the_downloads():
    payload = to_payload(parse_recipe(_recipe()), "turbo", "turbo")
    assert payload["downloads"] == [
        {"repo": "krea/Krea-2-LoRA-retroanime", "patterns": ["retroanime.safetensors"]},
        {"repo": "krea/Krea-2-LoRA-darkbrush", "patterns": ["sub/ink.safetensors"]},
    ]


def test_two_loras_of_one_repository_are_one_download_of_both_files():
    loras = [
        {"name": "a", "repo": "org/styles", "file": "a.safetensors"},
        {"name": "b", "repo": "org/styles", "file": "b.safetensors"},
    ]
    payload = to_payload(parse_recipe(_recipe(loras=loras)), "turbo", "turbo")
    assert payload["downloads"] == [
        {"repo": "org/styles", "patterns": ["a.safetensors", "b.safetensors"]}
    ]


def test_a_repository_downloads_already_names_keeps_what_the_recipe_wrote():
    doc = _recipe(downloads=[{"repo": "krea/Krea-2-LoRA-retroanime"}])
    payload = to_payload(parse_recipe(doc), "turbo", "turbo")
    # Whole repository, as written: narrowing it to the file would be a guess.
    assert payload["downloads"][0] == {
        "repo": "krea/Krea-2-LoRA-retroanime",
        "patterns": [],
    }
    assert [d["repo"] for d in payload["downloads"]] == [
        "krea/Krea-2-LoRA-retroanime",
        "krea/Krea-2-LoRA-darkbrush",
    ]


def test_a_recipe_without_loras_has_the_payload_it_always_had():
    doc = {k: v for k, v in _recipe().items() if k != "loras"}
    payload = to_payload(parse_recipe(doc), "turbo", "turbo")
    assert "loras" not in payload and "downloads" not in payload


@pytest.mark.parametrize(
    "loras",
    [
        pytest.param([{"repo": "org/x", "file": "a.safetensors"}], id="no-name"),
        pytest.param([{"name": "a", "file": "a.safetensors"}], id="no-repo"),
        pytest.param([{"name": "a", "repo": "org/x"}], id="no-file"),
        pytest.param(
            [{"name": "A b", "repo": "org/x", "file": "a.safetensors"}],
            id="a-name-that-is-no-path-part",
        ),
        pytest.param(
            [{"name": "a", "repo": "org/x", "file": "../a.safetensors"}],
            id="a-file-that-climbs",
        ),
        pytest.param(
            [{"name": "a", "repo": "org/x", "file": "/etc/passwd"}],
            id="an-absolute-file",
        ),
        pytest.param(
            [{"name": "a", "repo": "org/x", "file": "a.safetensors", "scale": 0}],
            id="no-strength",
        ),
        pytest.param(
            [{"name": "a", "repo": "org/x", "file": "a.safetensors", "url": "x"}],
            id="an-unknown-field",
        ),
        pytest.param(
            [{"name": "a", "repo": "org/x", "file": "a", "files": {"t": "b"}}],
            id="a-file-and-files",
        ),
        pytest.param(
            [{"name": "a", "repo": "org/x", "files": {"T 1": "b"}}],
            id="a-part-that-is-no-file-name",
        ),
        pytest.param(
            [{"name": "a", "repo": "org/x", "files": {"t": "../b"}}],
            id="a-part-whose-file-climbs",
        ),
        pytest.param(["org/x"], id="item-not-a-mapping"),
        pytest.param({"name": "a"}, id="not-a-list"),
    ],
)
def test_a_malformed_list_is_refused_by_the_parser_and_the_schema(loras, validator):
    doc = _recipe(loras=loras)
    assert list(validator.iter_errors(doc))
    with pytest.raises(RecipeValidationError):
        parse_recipe(doc)


def test_a_name_twice_is_refused_because_a_request_picks_by_name():
    twice = [LORAS[0], {**LORAS[1], "name": "retroanime"}]
    with pytest.raises(RecipeValidationError, match="named more than once"):
        parse_recipe(_recipe(loras=twice))


def test_the_published_patterns_are_the_parsers(validator):
    item = validator.schema["properties"]["loras"]["items"]["properties"]
    assert item["name"]["pattern"] == recipe_schema.LORA_NAME_PATTERN
    assert item["file"]["pattern"] == recipe_schema.LORA_FILE_PATTERN
    assert item["repo"]["pattern"] == recipe_schema.REPO_ID_PATTERN


# ── The directory the engine reads ───────────────────────────────────────────


def _lora_file(path, tensors):
    header = json.dumps(tensors).encode()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(struct.pack("<Q", len(header)) + header + b"weights")


def _cache(tmp_path, tensors):
    hub = tmp_path / "hub"
    file = hub / "models--org--style" / "snapshots" / "abc" / "sub" / "x.safetensors"
    _lora_file(file, tensors)
    return hub, file


RANK8 = {
    "__metadata__": {"format": "pt"},
    "transformer.blocks.0.attn.to_q.lora_A.weight": {"shape": [8, 64]},
    "transformer.blocks.0.attn.to_q.lora_B.weight": {"shape": [64, 8]},
    "transformer.blocks.0.ff.up.lora_A.weight": {"shape": [8, 64]},
    "transformer.blocks.0.ff.up.lora_B.weight": {"shape": [64, 8]},
}


def test_a_lora_becomes_a_link_to_its_file_and_a_config_read_from_it(tmp_path, capsys):
    hub, file = _cache(tmp_path, RANK8)
    out = tmp_path / "loras"
    lora_adapters.build(["x=org/style:sub/x.safetensors"], str(hub), str(out))

    assert os.path.realpath(out / "x" / "adapter_model.safetensors") == str(file)
    assert json.loads((out / "x" / "adapter_config.json").read_text()) == {
        "peft_type": "LORA",
        "r": 8,
        "lora_alpha": 8,
        "bias": "none",
        "target_modules": ["to_q", "up"],
    }
    assert "rank 8" in capsys.readouterr().out
    # A second start of the same container finds the link there already.
    lora_adapters.build(["x=org/style:sub/x.safetensors"], str(hub), str(out))
    assert os.path.realpath(out / "x" / "adapter_model.safetensors") == str(file)


def test_the_revision_main_names_is_the_one_linked(tmp_path):
    hub, old = _cache(tmp_path, RANK8)
    repo = hub / "models--org--style"
    new = repo / "snapshots" / "def" / "sub" / "x.safetensors"
    _lora_file(new, RANK8)
    os.utime(old, (1, 1))
    find = lambda: lora_adapters.locate(str(repo), "sub/x.safetensors")  # noqa: E731
    # No ref: the newest. A ref: what it names, however old.
    assert find() == str(new)
    (repo / "refs").mkdir()
    (repo / "refs" / "main").write_text("abc\n")
    assert find() == str(old)
    # A ref to a revision without the file falls back to one that has it.
    (repo / "refs" / "main").write_text("gone")
    assert find() == str(new)


@pytest.mark.parametrize("content", [b"", b"\xff" * 4, struct.pack("<Q", 4) + b"nope"])
def test_a_file_that_is_not_safetensors_is_named(tmp_path, content):
    hub, file = _cache(tmp_path, RANK8)
    file.write_bytes(content)
    with pytest.raises(SystemExit, match="x.safetensors: not a readable safetensors"):
        lora_adapters.build(
            ["x=org/style:sub/x.safetensors"], str(hub), str(tmp_path / "loras")
        )


@pytest.mark.parametrize(
    ("entry", "tensors", "says"),
    [
        ("x=org/style", RANK8, "is not name=owner/repo:file"),
        ("x=org/other:sub/x.safetensors", RANK8, "is not in the Hugging Face cache"),
        ("x=org/style:sub/x.safetensors", {"a.weight": {"shape": [1]}}, "no lora_A"),
        (
            "x=org/style:sub/x.safetensors",
            {
                "t.a.lora_A.weight": {"shape": [8, 4]},
                "t.b.lora_A.weight": {"shape": [16, 4]},
            },
            "more than one rank",
        ),
    ],
)
def test_what_cannot_be_made_ready_says_why(tmp_path, entry, tensors, says):
    hub, _ = _cache(tmp_path, tensors)
    with pytest.raises(SystemExit, match=says):
        lora_adapters.build([entry], str(hub), str(tmp_path / "loras"))


def test_the_script_runs_alone_with_the_standard_library(tmp_path):
    import subprocess
    import sys

    hub, _ = _cache(tmp_path, RANK8)
    out = tmp_path / "loras"
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            str(lifecycle._LORA_SCRIPT),
            str(hub),
            str(out),
            "x=org/style:sub/x.safetensors",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert (out / "x" / "adapter_config.json").exists()


# ── The start ────────────────────────────────────────────────────────────────


class _Docker:
    def __init__(self, ok=True):
        self.copies, self.execs, self.ok = [], [], ok

    def copy_to_container(self, container, local, remote):
        self.copies.append((container, local, remote))
        return True

    def exec_in_container(self, container, command, user=None):
        self.execs.append((container, command, user))
        return SimpleNamespace(
            ok=self.ok, returncode=0 if self.ok else 1, stdout="", stderr="no lora_A"
        )


def _plan(loras, engine="vllm-omni"):
    return SimpleNamespace(loras=loras, engine=engine)


def test_each_rank_gets_the_loras_made_ready_by_argv_as_root():
    payload = to_payload(parse_recipe(_recipe()), "turbo", "turbo")
    docker = _Docker()
    made = lifecycle._prepare_loras(docker, _plan(payload["loras"]), "rank-0")

    assert made == ["retroanime", "ink"]
    assert docker.copies == [
        ("rank-0", str(lifecycle._LORA_SCRIPT), "/tmp/spark-pulse-lora-adapters.py")
    ]
    assert docker.execs == [
        (
            "rank-0",
            [
                "python3",
                "/tmp/spark-pulse-lora-adapters.py",
                f"{state.HF_CACHE_IN_CONTAINER}/hub",
                "/loras",
                "retroanime=krea/Krea-2-LoRA-retroanime:retroanime.safetensors",
                "ink=krea/Krea-2-LoRA-darkbrush:sub/ink.safetensors",
            ],
            "root",
        )
    ]


def test_a_recipe_without_loras_touches_no_container():
    docker = _Docker()
    assert lifecycle._prepare_loras(docker, _plan([]), "rank-0") == []
    assert docker.copies == [] and docker.execs == []


def test_a_lora_that_cannot_be_made_ready_fails_the_start():
    payload = to_payload(parse_recipe(_recipe()), "turbo", "turbo")
    with pytest.raises(NativeRuntimeError, match="could not be made ready.*no lora_A"):
        lifecycle._prepare_loras(_Docker(ok=False), _plan(payload["loras"]), "rank-0")


@pytest.mark.parametrize(
    ("rpc_port", "is_head", "made"),
    [
        (None, True, True),
        (None, False, True),
        (50052, True, True),
        (50052, False, False),
    ],
)
def test_a_worker_that_loads_no_model_gets_no_loras(
    monkeypatch, rpc_port, is_head, made
):
    asked = []
    monkeypatch.setattr(
        lifecycle, "_prepare_loras", lambda _d, _p, name: asked.append(name)
    )
    monkeypatch.setattr(lifecycle, "_apply_mods", lambda *_a: [])
    docker = SimpleNamespace(run_container=lambda **_kw: SimpleNamespace(id="c"))
    spec = state.ContainerSpec(name="r", image="i")
    plan = SimpleNamespace(
        artifact=None, deployment_id="d", mods=[], loras=[{}], rpc_port=rpc_port
    )
    rank = SimpleNamespace(container=spec, node="", rank=0, is_head=is_head)
    lifecycle._create_rank(docker, plan, rank, [])
    assert asked == (["r"] if made else [])


@pytest.mark.parametrize(
    ("count", "says"),
    [
        (1, "repository 'krea/Krea-2-LoRA-retroanime', which the recipe names, is"),
        (2, "2 repositories the recipe names are not in the local catalogue"),
    ],
)
def test_loras_that_are_nowhere_yet_are_one_finding(monkeypatch, count, says):
    monkeypatch.setattr(intent.tools.models, "get_model", lambda _repo: None)
    payload = to_payload(parse_recipe(_recipe(loras=LORAS[:count])), "turbo", "turbo")
    warnings: list[str] = []
    found = intent._resolve_downloads(payload, payload["model"], warnings, [])
    assert [f["present"] for f in found] == [False] * count
    (warning,) = warnings
    assert warning.startswith(says)
    assert all(lora["repo"] in warning for lora in LORAS[:count])


def test_an_engine_that_reads_the_file_itself_gets_the_link_and_no_config(tmp_path):
    payload = to_payload(parse_recipe(_recipe()), "turbo", "turbo")
    docker = _Docker()
    lifecycle._prepare_loras(docker, _plan(payload["loras"], "sglang-diffusion"), "r")
    assert docker.execs[0][1][4] == "--link-only"

    # A file in a layout no config describes: kohya's keys, and nothing read.
    hub = tmp_path / "hub"
    snapshot = hub / "models--org--style" / "snapshots" / "abc"
    snapshot.mkdir(parents=True)
    (snapshot / "x.safetensors").write_bytes(b"not opened")
    out = tmp_path / "loras"
    lora_adapters.build(["x=org/style:x.safetensors"], str(hub), str(out), config=False)
    assert (out / "x" / "adapter_model.safetensors").read_bytes() == b"not opened"
    assert not (out / "x" / "adapter_config.json").exists()


def test_a_plan_says_how_each_lora_is_used_on_its_engine():
    lora = {"name": "ink", "scale": 0.8}
    assert recipe_schema.lora_use("vllm-omni", lora) == {
        "request": {"lora": {"name": "ink", "path": "/loras/ink", "scale": 0.8}}
    }
    use = recipe_schema.lora_use("sglang-diffusion", lora)
    assert use["call"] == {
        "path": "/v1/set_lora",
        "body": {
            "lora_nickname": "ink",
            "lora_path": "/loras/ink/adapter_model.safetensors",
            "strength": 0.8,
        },
    }
    assert use["off"]["path"] == "/v1/unmerge_lora_weights"


# ── A LoRA for some engines, and one of several files ────────────────────────

PAIR = {
    "name": "fast",
    "repo": "org/pair",
    "files": {
        "transformer": "v2/high.safetensors",
        "transformer_2": "v2/low.safetensors",
    },
    "engines": ["sglang-diffusion"],
}


def _two_engines(**extra):
    doc = _recipe(**extra)
    doc["engines"] = {**doc.get("engines", {}), "sglang-diffusion": {}, "vllm-omni": {}}
    return doc


def test_an_engine_the_recipe_does_not_have_is_refused():
    lora = {**LORAS[0], "engines": ["sglang-difusion"]}
    with pytest.raises(RecipeValidationError, match="not an engine of this recipe"):
        parse_recipe(_two_engines(loras=[lora]))


def test_a_lora_of_several_files_downloads_each_and_keeps_its_engines():
    payload = to_payload(parse_recipe(_two_engines(loras=[PAIR])), "w", "w")
    assert payload["loras"] == [
        {**PAIR, "trigger": "", "scale": 1.0, "path": "/loras/fast"}
    ]
    assert payload["downloads"] == [
        {"repo": "org/pair", "patterns": ["v2/high.safetensors", "v2/low.safetensors"]}
    ]


def test_several_files_are_one_call_with_a_target_each():
    use = recipe_schema.lora_use("sglang-diffusion", {**PAIR, "scale": 0.5})
    assert use["call"]["body"] == {
        "lora_nickname": ["fast-transformer", "fast-transformer_2"],
        "lora_path": [
            "/loras/fast/transformer.safetensors",
            "/loras/fast/transformer_2.safetensors",
        ],
        "target": ["transformer", "transformer_2"],
        "strength": [0.5, 0.5],
    }


def test_several_files_are_a_link_each_under_the_loras_name(tmp_path):
    docker = _Docker()
    plan = _plan([{**PAIR, "path": "/loras/fast"}], "sglang-diffusion")
    lifecycle._prepare_loras(docker, plan, "r")
    assert docker.execs[0][1][4:] == [
        "--link-only",
        "fast:transformer=org/pair:v2/high.safetensors",
        "fast:transformer_2=org/pair:v2/low.safetensors",
    ]

    hub = tmp_path / "hub"
    snapshot = hub / "models--org--pair" / "snapshots" / "abc" / "v2"
    snapshot.mkdir(parents=True)
    (snapshot / "high.safetensors").write_bytes(b"h")
    (snapshot / "low.safetensors").write_bytes(b"l")
    out = tmp_path / "loras"
    lora_adapters.build(docker.execs[0][1][5:], str(hub), str(out), config=False)
    assert (out / "fast" / "transformer.safetensors").read_bytes() == b"h"
    assert (out / "fast" / "transformer_2.safetensors").read_bytes() == b"l"


def test_a_file_named_with_spaces_and_brackets_is_found_and_downloaded_alone(tmp_path):
    names = [
        "[FLUX.2.Klein]FilmStill_Redmond.safetensors",
        "styles/dever_arcane_f2k_9b (arcane_visual_style).safetensors",
    ]
    loras = [
        {"name": f"l{i}", "repo": "org/style", "file": name}
        for i, name in enumerate(names)
    ]
    payload = to_payload(parse_recipe(_recipe(loras=loras)), "t", "t")
    patterns = payload["downloads"][0]["patterns"]
    # Each pattern matches its own file and not a neighbour a bracket would.
    from fnmatch import fnmatch

    assert [fnmatch(name, p) for name, p in zip(names, patterns)] == [True, True]
    assert not fnmatch("FFilmStill_Redmond.safetensors", patterns[0])

    hub = tmp_path / "hub"
    snapshot = hub / "models--org--style" / "snapshots" / "abc"
    (snapshot / "styles").mkdir(parents=True)
    for name in names:
        (snapshot / name).write_bytes(name.encode())
    out = tmp_path / "loras"
    entries = [f"l{i}=org/style:{name}" for i, name in enumerate(names)]
    lora_adapters.build(entries, str(hub), str(out), config=False)
    for i, name in enumerate(names):
        assert (
            out / f"l{i}" / "adapter_model.safetensors"
        ).read_bytes() == name.encode()


@pytest.mark.parametrize(
    "name", ["a*.safetensors", "a?.safetensors", " a", ".a", "a/../b"]
)
def test_a_file_name_that_is_a_pattern_or_climbs_is_still_refused(name):
    with pytest.raises(RecipeValidationError):
        parse_recipe(_recipe(loras=[{"name": "a", "repo": "org/x", "file": name}]))
