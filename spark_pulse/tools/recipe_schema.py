"""Canonical, versioned recipe schema owned by Spark Pulse.

Two formats coexist:

* **v1** — the upstream ``spark-vllm-docker`` shape: ``name`` / ``container`` /
  ``command``, with everything vLLM-specific baked into the command template.
  v1 stays valid forever and is read exactly as written.
* **v2** — engine-neutral ``params`` plus per-engine overrides under
  ``engines``, so one recipe can target vLLM, SGLang or a future engine.

The JSON Schema files under ``spark_pulse/schemas/`` are the published,
language-neutral contract (consumed by the ``spark-pulse-recipes`` repo). The
pydantic models here are the in-process parser and stay in step with them.

This module deliberately knows nothing about *rendering* a launch command;
it only models and validates data.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, Any, Literal, Union, get_args

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    model_validator,
)

__all__ = [
    "RecipeV1",
    "RecipeV2",
    "RecipeConstraints",
    "RecipeParams",
    "EngineSpec",
    "RecipeDownload",
    "Recipe",
    "RecipeError",
    "RecipeValidationError",
    "parse_recipe",
    "to_v2",
    "validate_recipe_file",
    "validate_recipe_dir",
    "load_schema",
    "schema_registry",
    "detect_version",
    "SUPPORTED_VERSIONS",
    "SERVES",
    "DEFAULT_SERVES",
    "serves_of",
]

SCHEMA_DIR = Path(__file__).resolve().parent.parent / "schemas"

SUPPORTED_VERSIONS = ("1", "2")

#: A Hugging Face repository id, ``owner/name``: what ``downloads[].repo``
#: must be, here and in the published schema.
REPO_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9_.-]+$"

#: Engines a v1 recipe can run on. v1 command templates are vLLM flags.
V1_ENGINES = ["vllm"]

#: What a recipe serves: the kind of endpoint its engine exposes. One value,
#: not a list — a ``vllm serve`` process is started as one runner, so a recipe
#: that wanted both chat and embeddings would be two recipes and two runs
#: anyway. The set is wider than what is served today: ``embedding`` on vLLM,
#: and ``image`` and ``video`` on an engine whose spec claims them
#: (``capabilities.serves``, as vllm-omni and sglang-diffusion do).
#: ``speech`` (text to speech) and ``music`` on an engine that claims them
#: (vllm-omni, ace-step), ``transcription`` (speech to text) on vLLM.
#: ``decision`` is a System 1 model: a state and typed questions in, calibrated
#: probabilities out, over a Jev-shaped ``POST /v1/systemone`` (sglang's clef
#: variant, laya).
Serves = Literal[
    "chat",
    "embedding",
    "image",
    "video",
    "speech",
    "transcription",
    "music",
    "decision",
]
SERVES: tuple[str, ...] = get_args(Serves)

#: Absent means chat, which is what every recipe written before the field
#: existed serves — so none of them needs an edit.
DEFAULT_SERVES = "chat"


def serves_of(source: Any) -> str:
    """What a recipe payload or a deployment record serves.

    A record written before the field existed, a v1 payload and anything
    unrecognisable all read as :data:`DEFAULT_SERVES`, because that is what
    they were started as. Never raises: this is called on the read path, and a
    stored value this build does not know is still reported verbatim rather
    than rewritten into a kind it is not.
    """
    value = source.get("serves") if isinstance(source, dict) else None
    if not value or not isinstance(value, str):
        return DEFAULT_SERVES
    return value


# ── Errors ───────────────────────────────────────────────────────────────────


class RecipeError(BaseModel):
    """A single validation problem, addressed by a dotted field path."""

    path: str
    message: str

    def __str__(self) -> str:  # pragma: no cover - trivial
        return f"{self.path}: {self.message}" if self.path else self.message


class RecipeValidationError(ValueError):
    """Raised when a recipe document does not match its schema version.

    Carries the individual ``errors`` so callers (CLI, importer, API) can
    report a field path per problem instead of one opaque string.
    """

    def __init__(
        self,
        errors: list[RecipeError],
        source: str | None = None,
    ) -> None:
        self.errors = errors
        self.source = source
        where = f" in {source}" if source else ""
        detail = "\n".join(f"  - {e}" for e in errors)
        super().__init__(f"Invalid recipe{where}:\n{detail}")

    def as_dicts(self) -> list[dict[str, str]]:
        """Return the errors as plain dicts, for JSON responses."""
        return [e.model_dump() for e in self.errors]


def _errors_from_pydantic(exc: ValidationError) -> list[RecipeError]:
    out: list[RecipeError] = []
    for err in exc.errors():
        path = ".".join(str(p) for p in err.get("loc", ()))
        out.append(RecipeError(path=path, message=err.get("msg", "invalid value")))
    return out


# ── Models ───────────────────────────────────────────────────────────────────


class RecipeV1(BaseModel):
    """The upstream spark-vllm-docker recipe format.

    ``container`` and ``command`` are required by the published schema but
    default here, so :func:`parse_recipe` can run in lenient mode over
    partially written user recipes without exploding. Strict mode (the
    default) enforces the required set.
    """

    model_config = ConfigDict(extra="allow")

    recipe_version: str = "1"
    name: str
    container: str = "vllm-node"
    command: str = ""
    model: str | None = None
    description: str = ""
    mods: list[str] = Field(default_factory=list)
    build_args: list[str] = Field(default_factory=list)
    defaults: dict[str, Any] = Field(default_factory=dict)
    env: dict[str, Any] = Field(default_factory=dict)
    solo_only: bool = False
    cluster_only: bool = False
    #: v1 is upstream's format, which has no such field, and its ``command``
    #: is a verbatim ``vllm serve`` line nothing here rewrites — so a v1 recipe
    #: serves chat, and one that says otherwise is refused rather than read as
    #: a promise the launch would not keep. Declaring another kind is what v2
    #: is for.
    serves: Literal["chat"] = DEFAULT_SERVES

    @model_validator(mode="before")
    @classmethod
    def _coerce(cls, data: Any) -> Any:
        if isinstance(data, dict):
            data = dict(data)
            if "recipe_version" in data and data["recipe_version"] is not None:
                data["recipe_version"] = str(data["recipe_version"])
            if data.get("serves") is None:
                data.pop("serves", None)
            for key in ("mods", "build_args"):
                value = data.get(key)
                if isinstance(value, str):
                    data[key] = [value]
        return data

    @property
    def engines(self) -> list[str]:
        """Engine names this recipe can run on (always vLLM for v1)."""
        return list(V1_ENGINES)


class RecipeConstraints(BaseModel):
    """Topology constraints enforced at plan time."""

    model_config = ConfigDict(extra="forbid")

    solo_only: bool = False
    cluster_only: bool = False
    min_nodes: int | None = Field(default=None, ge=1)


class RecipeParams(BaseModel):
    """Engine-neutral serving parameters, exposed in the deploy form."""

    model_config = ConfigDict(extra="allow")

    port: int | None = Field(default=None, ge=1, le=65535)
    host: str | None = None
    tensor_parallel: int | None = Field(default=None, ge=1)
    pipeline_parallel: int | None = Field(default=None, ge=1)
    gpu_memory_utilization: float | None = Field(default=None, gt=0, le=1)
    max_model_len: int | None = Field(default=None, ge=1)
    max_num_batched_tokens: int | None = Field(default=None, ge=1)
    max_num_seqs: int | None = Field(default=None, ge=1)

    def as_dict(self) -> dict[str, Any]:
        """Return the set parameters, dropping unset (``None``) ones."""
        return {k: v for k, v in self.model_dump().items() if v is not None}


class EngineSpec(BaseModel):
    """Per-engine overrides inside a v2 recipe."""

    model_config = ConfigDict(extra="allow")

    image: str | None = None
    mods: list[str] = Field(default_factory=list)
    env: dict[str, Any] = Field(default_factory=dict)
    args: str | list[str] | None = None
    command: str | None = None
    #: What a run of this recipe on this engine takes from a node while it
    #: serves, in GiB: the claim the memory budget uses for an engine that maps
    #: no memory fraction, until (and unless) a run of it is seen holding more.
    #: Per engine, because two engines hold very different amounts for the same
    #: model. Not part of what the run *is*: it is left out of the intent.
    memory_gib: float | None = Field(default=None, gt=0)
    #: Per-stage settings for an engine built of stages (vLLM-Omni's speech
    #: and music servers), in stage order: rendered as ``--stage-overrides``.
    #: Each stage's ``gpu_memory_utilization`` is a share of the whole device,
    #: and together they are the run's memory claim when ``memory_gib`` is
    #: not written. Part of what the run is: it changes the command line.
    stages: list[dict[str, Any]] | None = None

    @model_validator(mode="after")
    def _check_stages(self) -> EngineSpec:
        if self.stages is None:
            return self
        if not self.stages:
            raise ValueError("'stages' lists no stage; leave it out instead")
        total = 0.0
        for i, stage in enumerate(self.stages):
            if "gpu_memory_utilization" not in stage:
                continue
            value = stage["gpu_memory_utilization"]
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not 0 < value <= 1
            ):
                raise ValueError(
                    f"stages[{i}].gpu_memory_utilization must be a fraction "
                    f"above 0 and at most 1, not {value!r}"
                )
            total += float(value)
        if total > 1:
            raise ValueError(
                f"the stages' gpu_memory_utilization add up to {total:.2f}: "
                "each is a share of the whole device, so together they cannot "
                "pass 1"
            )
        if "--stage-overrides" in self.args_string():
            raise ValueError(
                "'stages' and a --stage-overrides in 'args' both set the stages; "
                "write them in 'stages' only"
            )
        return self

    @model_validator(mode="before")
    @classmethod
    def _coerce(cls, data: Any) -> Any:
        if isinstance(data, dict):
            data = dict(data)
            if isinstance(data.get("mods"), str):
                data["mods"] = [data["mods"]]
        return data

    def args_string(self) -> str:
        """Return ``args`` as a single string regardless of how it was written."""
        if self.args is None:
            return ""
        if isinstance(self.args, str):
            return self.args
        return " ".join(self.args)


class RecipeDownload(BaseModel):
    """One other repository a run needs on its nodes beside its model."""

    model_config = ConfigDict(extra="forbid")

    #: The repository id, ``owner/name``.
    repo: str = Field(pattern=REPO_ID_PATTERN)
    #: Which of its files, as globs (a download's ``allow_patterns``). Empty
    #: is the whole repository.
    patterns: list[Annotated[str, Field(min_length=1)]] = Field(default_factory=list)


#: A LoRA's name: what a request says and the last part of its path in the
#: container, so nothing a path could be bent with.
LORA_NAME_PATTERN = r"^[a-z0-9][a-z0-9_.-]*$"
#: The file of its repository, as the repository names it: a relative path
#: whose every part starts with a letter, a digit, ``_``, ``(`` or ``[``, so
#: it cannot be absolute and cannot climb. Spaces and brackets are allowed
#: inside a part because repositories do name files so
#: (``[FLUX.2.Klein]FilmStill_Redmond.safetensors``); a ``*`` or a ``?`` is
#: not, and where the name becomes a download pattern its brackets are
#: escaped (:func:`recipe_sources.to_payload`).
LORA_FILE_PATTERN = (
    r"^[A-Za-z0-9_(\[][A-Za-z0-9_.() \[\]-]*(/[A-Za-z0-9_(\[][A-Za-z0-9_.() \[\]-]*)*$"
)
#: A part of a LoRA that is several files: the transformer it is for, as the
#: engine names it (``transformer``, ``transformer_2``).
LORA_PART_PATTERN = r"^[a-z][a-z0-9_]*$"
#: Where a run's LoRAs are found inside its container: ``<dir>/<name>``.
LORA_DIR = "/loras"
#: The name every LoRA's file has in its directory there.
LORA_FILE_NAME = "adapter_model.safetensors"
#: Engines that are told which LoRA to use by a call that changes the server,
#: until the next call. Every other engine takes it in the request it is for.
#: By name, like :data:`engine_metrics.METRICS_BY_ENGINE`: it is a fact about
#: the server's API, which no spec in an index says.
LORA_BY_CALL = frozenset({"sglang-diffusion"})


def lora_use(engine: str, lora: dict[str, Any]) -> dict[str, Any]:
    """How a client of a run on ``engine`` makes it use ``lora``.

    ``request``: fields to add to the body of the request the LoRA is for.
    ``call``: a POST to the run's own port, before the requests it is for,
    and ``off`` the one that ends it. A client follows whichever it is given
    and needs to know no engine.
    """
    path = f"{LORA_DIR}/{lora['name']}"
    scale = lora.get("scale", 1.0)
    off = {"path": "/v1/unmerge_lora_weights", "body": {}}
    if lora.get("files"):
        # One adapter per part, each on its own transformer, in one call.
        parts = sorted(lora["files"])
        return {
            "call": {
                "path": "/v1/set_lora",
                "body": {
                    "lora_nickname": [f"{lora['name']}-{part}" for part in parts],
                    "lora_path": [f"{path}/{part}.safetensors" for part in parts],
                    "target": parts,
                    "strength": [scale] * len(parts),
                },
            },
            "off": off,
        }
    if engine in LORA_BY_CALL:
        return {
            "call": {
                "path": "/v1/set_lora",
                "body": {
                    "lora_nickname": lora["name"],
                    "lora_path": f"{path}/{LORA_FILE_NAME}",
                    "strength": scale,
                },
            },
            "off": off,
        }
    return {"request": {"lora": {"name": lora["name"], "path": path, "scale": scale}}}


class RecipeLora(BaseModel):
    """One LoRA a run of the recipe can apply to a request."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(pattern=LORA_NAME_PATTERN)
    #: The repository id, ``owner/name``, and the file of it that is the LoRA.
    repo: str = Field(pattern=REPO_ID_PATTERN)
    file: str | None = Field(default=None, pattern=LORA_FILE_PATTERN)
    #: In place of ``file``, for a LoRA that is one file per transformer of
    #: the model (Wan 2.2's high- and low-noise pair): the file for each, by
    #: the name the engine gives that transformer. Only an engine that is told
    #: by a call takes one; on any other the plan leaves it out and says so.
    files: dict[
        Annotated[str, StringConstraints(pattern=LORA_PART_PATTERN)],
        Annotated[str, StringConstraints(pattern=LORA_FILE_PATTERN)],
    ] = Field(default_factory=dict)
    #: The engines it is offered on; empty is every engine of the recipe.
    #: A LoRA's file suits an engine or does not, and that is found by trying:
    #: a plan on an engine not named here leaves the LoRA out.
    engines: list[str] = Field(default_factory=list)
    #: What a prompt has to say for the LoRA to act; empty when it needs none.
    trigger: str = ""
    #: The strength its authors made it for.
    scale: float = Field(default=1.0, gt=0)

    @model_validator(mode="after")
    def _one_of_file_and_files(self) -> RecipeLora:
        if bool(self.file) == bool(self.files):
            raise ValueError(
                f"loras: {self.name} needs either 'file' or 'files', and not both"
            )
        return self


class RecipeV2(BaseModel):
    """The structured, multi-engine recipe format."""

    model_config = ConfigDict(extra="allow")

    recipe_version: str = "2"
    name: str
    model: str
    #: Set by ``model: none``, never written.
    own_model: bool = Field(default=False, exclude=True)
    description: str = ""
    engine: str | None = None
    #: The engine variant the recipe pins, written ``engine: sglang/inkling-2-mini``
    #: — the same ``engine/variant`` form the registry and the deploy request
    #: take. Split off at parse time so ``engine`` stays the bare name the
    #: ``engines:`` block is keyed by.
    variant: str | None = None
    serves: Serves = DEFAULT_SERVES
    constraints: RecipeConstraints = Field(default_factory=RecipeConstraints)
    params: RecipeParams = Field(default_factory=RecipeParams)
    engines: dict[str, EngineSpec] = Field(default_factory=dict)
    #: Other repositories a run needs on its nodes beside ``model``: the
    #: control plane downloads them with the model, and the engine finds them
    #: in the Hugging Face cache. Engine-neutral, so it sits at the top level.
    downloads: list[RecipeDownload] = Field(default_factory=list)
    #: The LoRAs a run can apply, one per request. Each is downloaded with the
    #: model and made ready in the run's container at ``LORA_DIR/<name>``.
    loras: list[RecipeLora] = Field(default_factory=list)
    #: The files of ``model`` a run still reads once it has started, as globs
    #: (a download's ``allow_patterns``). Every other file of the model is
    #: DELETED from the run's nodes and the control node after the run has
    #: become ready once. ``None`` — the key left out — keeps everything;
    #: written, it names at least one pattern, because an empty list would
    #: keep nothing.
    keep_after_start: (
        Annotated[list[Annotated[str, Field(min_length=1)]], Field(min_length=1)] | None
    ) = None
    command: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _coerce(cls, data: Any) -> Any:
        if isinstance(data, dict):
            data = dict(data)
            if "recipe_version" in data and data["recipe_version"] is not None:
                data["recipe_version"] = str(data["recipe_version"])
            # ``serves:`` with no value is the YAML of someone who meant the
            # default, not a request for a kind called ``None``.
            if data.get("serves") is None:
                data.pop("serves", None)
            # ``keep_after_start:`` with no value is not "keep everything":
            # the key deletes files, so what it means has to be written out.
            if "keep_after_start" in data and data["keep_after_start"] is None:
                raise ValueError(
                    "keep_after_start: name at least one pattern, or leave the "
                    "key out to keep every file of the model"
                )
            # Written out, so that a model somebody forgot is still an error.
            if data.get("model") == NO_MODEL:
                data["model"] = ""
                data["own_model"] = True
            engine = data.get("engine")
            if isinstance(engine, str) and "/" in engine:
                name, _, variant = engine.partition("/")
                data["engine"] = name.strip() or None
                if variant.strip() and not data.get("variant"):
                    data["variant"] = variant.strip()
        return data

    @model_validator(mode="after")
    def _check_lora_names(self) -> RecipeV2:
        known = set(self.engine_names())
        for lora in self.loras:
            strangers = sorted(set(lora.engines) - known)
            if strangers:
                raise ValueError(
                    f"loras: {lora.name} names {', '.join(strangers)}, which is "
                    "not an engine of this recipe"
                )
        names = [lora.name for lora in self.loras]
        twice = sorted({n for n in names if names.count(n) > 1})
        if twice:
            raise ValueError(
                f"loras: {', '.join(twice)} is named more than once, and a "
                "request picks a LoRA by its name"
            )
        return self

    @model_validator(mode="after")
    def _check_command_pins_engine(self) -> RecipeV2:
        if self.command and not self.engine:
            raise ValueError(
                "a top-level 'command' pins the recipe to one engine, "
                "so 'engine' is required alongside it"
            )
        from spark_pulse.engines.base import STAGE_ENGINES

        for name, spec in self.engines.items():
            if spec.stages is not None and name not in STAGE_ENGINES:
                raise ValueError(
                    f"engines.{name}.stages: {name} takes no per-stage settings "
                    f"(only {', '.join(sorted(STAGE_ENGINES))} does)"
                )
        if self.engine and self.engines and self.engine not in self.engines:
            raise ValueError(
                f"engine '{self.engine}' is not described under 'engines' "
                f"(has: {', '.join(sorted(self.engines))})"
            )
        return self

    def engine_names(self) -> list[str]:
        """Engine names this recipe supports, preferred engine first."""
        names = sorted(self.engines)
        if self.engine and self.engine not in names:
            names.insert(0, self.engine)
        elif self.engine:
            names.remove(self.engine)
            names.insert(0, self.engine)
        return names

    def engine_spec(self, engine: str | None = None) -> EngineSpec | None:
        """Return the spec for ``engine``, or for the recipe's default engine."""
        name = engine or self.engine
        if name is None:
            names = self.engine_names()
            name = names[0] if names else None
        if name is None:
            return None
        return self.engines.get(name)


Recipe = Union[RecipeV1, RecipeV2]


# ── Parsing ──────────────────────────────────────────────────────────────────


def detect_version(data: dict[str, Any]) -> str:
    """Return the declared recipe version, defaulting to ``"1"``."""
    raw = data.get("recipe_version")
    if raw is None:
        return "1"
    return str(raw).strip()


def _load_document(
    source: dict[str, Any] | str | Path,
) -> tuple[dict[str, Any], str | None]:
    """Normalise the accepted inputs to ``(mapping, source_label)``."""
    label: str | None = None
    if isinstance(source, str):
        data = _parse_yaml(source, None)
    elif isinstance(source, dict):
        data = source
    elif isinstance(source, Path):
        label = str(source)
        try:
            text = source.read_text(encoding="utf-8")
        except OSError as exc:
            raise RecipeValidationError(
                [RecipeError(path="", message=f"cannot read file: {exc}")], label
            ) from exc
        data = _parse_yaml(text, label)
    else:
        raise TypeError(f"unsupported recipe source type: {type(source).__name__}")

    if data is None:
        raise RecipeValidationError(
            [RecipeError(path="", message="recipe document is empty")], label
        )
    if not isinstance(data, dict):
        raise RecipeValidationError(
            [RecipeError(path="", message="recipe must be a YAML mapping")], label
        )
    return data, label


def _parse_yaml(text: str, label: str | None) -> Any:
    try:
        return yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise RecipeValidationError(
            [RecipeError(path="", message=f"invalid YAML: {exc}")], label
        ) from exc


#: ``model: none``: the engine has its model in it (#562).
NO_MODEL = "none"

_V1_REQUIRED = ("name", "container", "command")
_V2_REQUIRED = ("name", "model")


def parse_recipe(
    source: dict[str, Any] | str | Path,
    *,
    strict: bool = True,
    source_label: str | None = None,
) -> Recipe:
    """Parse a recipe document and return the matching versioned model.

    ``source`` may be a mapping, a YAML string, or a :class:`~pathlib.Path`.
    Dispatch is on ``recipe_version`` (absent means ``"1"``).

    With ``strict=True`` (the default) the required-field set of the published
    JSON Schema is enforced. Lenient mode is what recipe *listing* uses, so a
    half-written user recipe still shows up in the UI.

    Raises :class:`RecipeValidationError` with per-field paths.
    """
    data, label = _load_document(source)
    label = source_label or label
    version = detect_version(data)

    if version not in SUPPORTED_VERSIONS:
        raise RecipeValidationError(
            [
                RecipeError(
                    path="recipe_version",
                    message=(
                        f"unsupported recipe version {version!r}; "
                        f"expected one of {', '.join(SUPPORTED_VERSIONS)}"
                    ),
                )
            ],
            label,
        )

    required = _V1_REQUIRED if version == "1" else _V2_REQUIRED
    if strict:
        missing = [
            RecipeError(path=key, message="field required")
            for key in required
            if not data.get(key)
        ]
        if missing:
            raise RecipeValidationError(missing, label)

    model_cls: type[BaseModel] = RecipeV1 if version == "1" else RecipeV2
    payload = dict(data)
    payload["recipe_version"] = version
    if version == "2" and not payload.get("model"):
        payload["model"] = ""
    try:
        return model_cls.model_validate(payload)  # type: ignore[return-value]
    except ValidationError as exc:
        raise RecipeValidationError(_errors_from_pydantic(exc), label) from exc


def to_v2(recipe: RecipeV1) -> RecipeV2:
    """Convert a v1 recipe into the equivalent v2 recipe.

    The v1 command template is vLLM-specific, so it becomes
    ``engines.vllm.command`` and the recipe is pinned to ``engine: vllm``.
    ``defaults`` become engine-neutral ``params`` (unknown keys are carried
    through), and the ``*_only`` flags become ``constraints``.
    """
    spec = EngineSpec(
        image=recipe.container or None,
        mods=list(recipe.mods),
        env=dict(recipe.env),
        command=recipe.command or None,
    )
    return RecipeV2(
        recipe_version="2",
        name=recipe.name,
        model=recipe.model or "",
        description=recipe.description,
        engine="vllm",
        constraints=RecipeConstraints(
            solo_only=recipe.solo_only,
            cluster_only=recipe.cluster_only,
        ),
        params=RecipeParams.model_validate(dict(recipe.defaults)),
        engines={"vllm": spec},
    )


# ── File / directory validation ──────────────────────────────────────────────


def validate_recipe_file(path: str | Path) -> dict[str, Any]:
    """Validate one recipe file.

    Returns ``{"path", "ok", "recipe_version", "name", "errors"}``; never
    raises for a bad recipe, so callers can report every file in a batch.
    """
    p = Path(path)
    result: dict[str, Any] = {
        "path": str(p),
        "ok": False,
        "recipe_version": None,
        "name": None,
        "errors": [],
    }
    try:
        recipe = parse_recipe(p, strict=True)
    except RecipeValidationError as exc:
        result["errors"] = exc.as_dicts()
        return result
    result["ok"] = True
    result["recipe_version"] = recipe.recipe_version
    result["name"] = recipe.name
    return result


def validate_recipe_dir(path: str | Path) -> list[dict[str, Any]]:
    """Validate every ``*.yaml`` / ``*.yml`` file under a directory tree."""
    root = Path(path)
    files: list[Path] = []
    for pattern in ("*.yaml", "*.yml"):
        files.extend(root.rglob(pattern))
    return [validate_recipe_file(f) for f in sorted(set(files))]


# ── Published JSON Schemas ───────────────────────────────────────────────────

_SCHEMA_FILES = {
    "recipe": "recipe.schema.json",
    "1": "recipe-v1.schema.json",
    "2": "recipe-v2.schema.json",
}


def load_schema(name: str = "recipe") -> dict[str, Any]:
    """Load a published JSON Schema by name (``"recipe"``, ``"1"`` or ``"2"``)."""
    filename = _SCHEMA_FILES.get(str(name))
    if filename is None:
        raise KeyError(f"unknown recipe schema {name!r}")
    return json.loads((SCHEMA_DIR / filename).read_text(encoding="utf-8"))


def schema_registry() -> dict[str, dict[str, Any]]:
    """Return every published schema keyed by its ``$id``.

    Useful for wiring a ``jsonschema`` resolver, since the combined schema
    refers to the per-version files by ``$id``.
    """
    out: dict[str, dict[str, Any]] = {}
    for name in _SCHEMA_FILES:
        schema = load_schema(name)
        out[schema["$id"]] = schema
    return out
