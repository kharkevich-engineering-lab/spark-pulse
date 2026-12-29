"""Recipe discovery, parsing and flattening, shared by the real and mock tools.

Real-only on purpose: like ``labels`` this module has no mock twin, so
both ``tools.recipes`` and ``mock.recipes`` can import it without disturbing the
``SIMULATION_MODE`` module switch in ``tools/__init__.py``. It knows nothing
about customization storage — that differs between the two — and nothing about
rendering a launch command for an engine.

Sources, in listing order:

* ``spark_pulse/recipes`` shipped inside the package (ids prefixed
  ``bundled/``),
* ``~/.config/spark-pulse/custom-recipes`` (ids prefixed ``custom-``),
* ``~/.config/spark-pulse/recipes``, where OCI collections install
  (ids prefixed ``oci-``).

Those three are the whole list. The recipe *format* is ``spark-vllm-docker``'s,
which is the one thing the two projects share; the id prefixes are part of
the id, so saved customizations and deployment records resolve by them.

Every payload carries a ``source`` label so the UI can tell them apart.
"""

from __future__ import annotations

import glob
import os
import logging
from pathlib import Path
from typing import Any

from spark_pulse.tools import recipe_schema
from spark_pulse.tools.recipe_schema import LORA_DIR, RecipeV1, RecipeV2

logger = logging.getLogger(__name__)

DEFAULT_CONTAINER = "vllm-node"

#: Recipes shipped inside the package. Ids are prefixed so they never collide
#: with a ``custom-`` or ``oci-`` recipe.
BUNDLED_SOURCE_PREFIX = "bundled"
BUNDLED_RECIPES_DIR = Path(__file__).resolve().parent.parent / "recipes"

#: Id prefix for a recipe installed from an OCI collection. Matches the name
#: the removed ``recipes/oci-*`` symlink used, so ids did not change.
OCI_PREFIX = "oci-"

#: Source labels a payload can carry, in listing order. ``unknown`` is last
#: because it is not a source: it is what an id no prefix claims resolves to.
SOURCE_BUNDLED = "bundled"
SOURCE_CUSTOM = "custom"
SOURCE_OCI = "oci"
SOURCE_UNKNOWN = "unknown"

#: Placeholders that only Spark Pulse ever understood — the recipe format has
#: no such thing. Deprecated in favour of plain
#: ``{tensor_parallel}`` / ``{gpu_memory_utilization}`` / ``{max_model_len}``
#: substitutions; still expanded so existing recipes keep working.
DEPRECATED_PLACEHOLDERS = ("{-tp}", "{--gpu-memory-utilization}", "{--max-model-len}")

#: Keys a listing entry carries. Both listings use this so they stay identical.
SUMMARY_FIELDS = (
    "id",
    "name",
    "model",
    "container",
    "description",
    "solo_only",
    "cluster_only",
    "min_nodes",
    "mods",
    "defaults",
    "params",
    "recipe_version",
    "engine",
    "variant",
    "engines",
    "engine_support",
    "source",
    "serves",
)


# ── Discovery ────────────────────────────────────────────────────────────────


def bundled_recipes_dir() -> Path:
    """Directory holding the recipes shipped inside the package."""
    return BUNDLED_RECIPES_DIR


def iter_bundled_recipe_files() -> list[Path]:
    """Every bundled recipe file, sorted."""
    directory = bundled_recipes_dir()
    if not directory.is_dir():
        return []
    files: list[Path] = []
    for pattern in ("*.yaml", "*.yml"):
        files.extend(directory.rglob(pattern))
    return sorted(set(files))


def _bundled_recipe_id(recipe_file: Path) -> str:
    rel = recipe_file.relative_to(bundled_recipes_dir())
    return f"{BUNDLED_SOURCE_PREFIX}/{rel.with_suffix('').as_posix()}"


def source_of(recipe_id: str) -> str:
    """Label the source a recipe id came from.

    Three sources mint ids, and each claims a prefix: ``bundled/``, ``custom-``
    and ``oci-``. An id claimed by none of them came from somewhere this
    process cannot name — a deployment record written before the managed
    directories existed, or simulation's canned catalogue — and the honest
    answer is ``unknown``, which the recipe card renders as no badge at all.
    It used to answer ``upstream``, which named a checkout that is no longer
    read and a place the recipe had demonstrably not come from.
    """
    if recipe_id.startswith(f"{BUNDLED_SOURCE_PREFIX}/"):
        return SOURCE_BUNDLED
    leaf = recipe_id.rsplit("/", 1)[-1]
    if leaf.startswith("custom-"):
        return SOURCE_CUSTOM
    if leaf.startswith("oci-"):
        return SOURCE_OCI
    return SOURCE_UNKNOWN


def _flat_dir_files(directory: Path, id_prefix: str) -> list[tuple[str, Path]]:
    """``(id, file)`` for the YAML files directly under one directory.

    Flat on purpose: both the custom and the OCI directory are managed by Spark
    Pulse itself and hold one file per recipe, and the ids have to stay what
    the old symlinks minted — ``custom-<stem>``, ``oci-<stem>``.
    """
    if not directory.is_dir():
        return []
    out: list[tuple[str, Path]] = []
    for path in sorted(directory.iterdir()):
        if not path.is_file() or path.suffix.lower() not in {".yaml", ".yml"}:
            continue
        if path.name.startswith("."):
            continue
        out.append((f"{id_prefix}{path.stem}", path))
    return out


def _managed_recipe_dirs() -> list[tuple[str, Path]]:
    """``(id prefix, directory)`` for the recipe stores Spark Pulse owns.

    Imported inside the call so the owning modules stay the single definition
    of where they write, and so a test that redirects one of those directories
    redirects the listing with it.
    """
    from spark_pulse.tools import custom_files, oci_registry

    return [
        (custom_files.CUSTOM_PREFIX, custom_files.custom_recipes_dir()),
        (OCI_PREFIX, oci_registry.RECIPES_DIR),
    ]


def _settle_oci_names() -> None:
    """Rename any OCI recipe still installed under a name that is not a slug.

    Here because this is where ids are *minted*: the stem of the file is the
    id, so the moment a listing reads the directory is the moment a display
    name becomes ``oci-Bonsai-2-27B (ternary, llama.cpp)``. The sweep itself
    lives in ``oci_registry``, which owns that directory and is the module the
    agent-only ratchet excuses for writing to it. Idempotent, and it never
    overwrites, so calling it on every listing costs one directory scan and
    settles an install made by an older build exactly once.
    """
    from spark_pulse.tools import oci_registry

    try:
        oci_registry.normalize_installed_recipe_names()
    except OSError as exc:  # pragma: no cover - a directory we cannot write
        logger.debug("Could not settle OCI recipe names: %s", exc)


def candidate_files() -> list[tuple[str, Path]]:
    """Return ``(recipe_id, file)`` pairs for every known recipe source.

    Ids are unique — the first source to claim one keeps it.
    """
    _settle_oci_names()
    pairs: list[tuple[str, Path]] = []
    for path in iter_bundled_recipe_files():
        pairs.append((_bundled_recipe_id(path), path))
    for prefix, directory in _managed_recipe_dirs():
        pairs.extend(_flat_dir_files(directory, prefix))

    seen: set[str] = set()
    unique: list[tuple[str, Path]] = []
    for recipe_id, path in pairs:
        if recipe_id in seen:
            continue
        seen.add(recipe_id)
        unique.append((recipe_id, path))
    return unique


# ── Schema → API shape ───────────────────────────────────────────────────────


def parse_file(path: Path, recipe_id: str) -> RecipeV1 | RecipeV2 | None:
    """Parse one recipe file leniently; ``None`` when it is unusable."""
    try:
        return recipe_schema.parse_recipe(path, strict=False, source_label=recipe_id)
    except recipe_schema.RecipeValidationError as exc:
        logger.debug("Skipping recipe %s: %s", recipe_id, exc)
        return None
    except OSError as exc:
        logger.debug("Skipping recipe %s: %s", recipe_id, exc)
        return None


def engine_support(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Per-engine ``supported`` / ``reason`` for one flattened recipe payload.

    Asking the engine plugins themselves is the point: the deploy form must
    offer exactly what ``plan()`` will accept, with the same wording when it
    refuses. Engines are not switchable, so importing them here is safe; the
    import is local to keep ``tools`` import order unperturbed.
    """
    from spark_pulse.engines import EngineError, get_registry

    try:
        registry = get_registry()
        specs = registry.list()
    except Exception:  # pragma: no cover - defensive: never break listing
        logger.debug("Engine registry unavailable; reporting no engine support")
        return []

    from spark_pulse.tools.recipe_fit import nodes_needed

    needed = nodes_needed(payload)
    out: list[dict[str, Any]] = []
    for name in sorted({spec.engine for spec in specs}):
        try:
            preferred = (
                payload.get("variant") if payload.get("engine") == name else None
            )
            engine = registry.engine(name, registry.variant_for(name, preferred))
            supported, reason = engine.supports(payload)
            if supported and needed > 1:
                # The size the recipe asks for is part of whether this engine
                # runs it — the same refusal the plan would give, said here
                # so the recipe page does not offer what the plan refuses.
                supported, reason = engine.supports_size(needed)
        except EngineError as exc:
            supported, reason = False, str(exc)
        out.append(
            {
                "engine": name,
                "supported": bool(supported),
                "reason": reason,
                "enabled": bool(registry.enabled(name)),
            }
        )
    return out


def _engine_specs(recipe: RecipeV2) -> dict[str, dict[str, Any]]:
    """Every per-engine block, so a payload keeps args/env/image per engine.

    The flat payload names one engine's image, mods and env at the top level
    (whichever the recipe defaults to); without this the other engines' blocks
    would be lost the moment a recipe left the parser.
    """
    return {
        name: {
            "image": spec.image,
            "mods": list(spec.mods),
            "env": dict(spec.env),
            "args": spec.args_string(),
            "command": spec.command,
            # Only when the recipe says it: a payload without the claim is the
            # payload it always was.
            **({"memory_gib": spec.memory_gib} if spec.memory_gib else {}),
            # The same rule: a recipe without stages serves the payload it did.
            **({"stages": [dict(s) for s in spec.stages]} if spec.stages else {}),
        }
        for name, spec in recipe.engines.items()
    }


def to_payload(
    recipe: RecipeV1 | RecipeV2, recipe_id: str, fallback_name: str
) -> dict[str, Any]:
    """Flatten a parsed recipe into the dict shape the API has always served.

    v1 callers keep ``container`` / ``defaults`` / ``command``; every recipe
    additionally reports ``recipe_version``, ``engine``, ``engines``,
    ``engine_specs``, ``engine_support``, ``source`` and ``params``.
    """
    if isinstance(recipe, RecipeV2):
        spec = recipe.engine_spec()
        params = recipe.params.as_dict()
        payload = {
            "id": recipe_id,
            "name": recipe.name or fallback_name,
            "model": recipe.model or ("" if recipe.own_model else "unknown"),
            # Only what the recipe names. A v2 recipe picks an engine, and the
            # engine its image; filling the v1 default here made every v2
            # recipe — a llama.cpp one included — read "vllm-node", and the
            # plan then warned that the tag belongs to another engine.
            "container": spec.image if spec and spec.image else "",
            "command": recipe.command or (spec.command if spec else None) or "",
            "description": recipe.description,
            "mods": list(spec.mods) if spec else [],
            "defaults": dict(params),
            "params": dict(params),
            "env": dict(spec.env) if spec else {},
            "build_args": [],
            "solo_only": recipe.constraints.solo_only,
            "cluster_only": recipe.constraints.cluster_only,
            "min_nodes": recipe.constraints.min_nodes,
            "recipe_version": "2",
            "engine": recipe.engine,
            "variant": recipe.variant,
            "engines": recipe.engine_names(),
            "engine_specs": _engine_specs(recipe),
            "source": source_of(recipe_id),
            "serves": recipe.serves,
        }
        # The default engine's figure, beside its env and mods: a listing
        # entry drops the engine blocks, and the listing is what judges fit.
        if spec and spec.memory_gib:
            payload["memory_gib"] = spec.memory_gib
        # Only when the recipe names any: a payload without them is the
        # payload it always was, and so is the intent hashed from it.
        downloads: list[dict[str, Any]] = [
            {"repo": d.repo, "patterns": list(d.patterns)} for d in recipe.downloads
        ]
        if recipe.loras:
            # Said once, in ``loras``: where a request finds each, and its
            # file among what the run downloads. A repository ``downloads``
            # already names keeps what the recipe wrote for it.
            payload["loras"] = [
                {
                    "name": lora.name,
                    "repo": lora.repo,
                    # Whichever the recipe wrote, and the other is not there.
                    **({"file": lora.file} if lora.file else {}),
                    **({"files": dict(lora.files)} if lora.files else {}),
                    **({"engines": list(lora.engines)} if lora.engines else {}),
                    "trigger": lora.trigger,
                    "scale": lora.scale,
                    "path": f"{LORA_DIR}/{lora.name}",
                }
                for lora in recipe.loras
            ]
            written = {d["repo"] for d in downloads}
            for lora in recipe.loras:
                if lora.repo in written:
                    continue
                extra = next((d for d in downloads if d["repo"] == lora.repo), None)
                if extra is None:
                    extra = {"repo": lora.repo, "patterns": []}
                    downloads.append(extra)
                # Every file, whichever engine the LoRA is for: `downloads`
                # is the recipe's and names no engine.
                for name in [lora.file] if lora.file else lora.files.values():
                    # A pattern is a glob, and a file may be named with
                    # brackets: escaped, it matches that file and no other.
                    pattern = glob.escape(name)
                    if pattern not in extra["patterns"]:
                        extra["patterns"].append(pattern)
        if downloads:
            payload["downloads"] = downloads
        if recipe.keep_after_start:
            payload["keep_after_start"] = list(recipe.keep_after_start)
        payload["engine_support"] = engine_support(payload)
        return payload

    payload = {
        "id": recipe_id,
        "name": recipe.name or fallback_name,
        "model": recipe.model or "unknown",
        "container": recipe.container or DEFAULT_CONTAINER,
        "command": recipe.command,
        "description": recipe.description,
        "mods": list(recipe.mods),
        "defaults": dict(recipe.defaults),
        "params": dict(recipe.defaults),
        "env": dict(recipe.env),
        "build_args": list(recipe.build_args),
        "solo_only": recipe.solo_only,
        "cluster_only": recipe.cluster_only,
        "min_nodes": None,
        "recipe_version": "1",
        "engine": None,
        "variant": None,
        "engines": recipe.engines,
        "engine_specs": {},
        "source": source_of(recipe_id),
        "serves": recipe.serves,
    }
    payload["engine_support"] = engine_support(payload)
    return payload


def iter_recipe_payloads() -> list[dict[str, Any]]:
    """Parse every recipe from every source into the flat payload shape."""
    payloads: list[dict[str, Any]] = []
    for recipe_id, path in candidate_files():
        parsed = parse_file(path, recipe_id)
        if parsed is None:
            continue
        payloads.append(to_payload(parsed, recipe_id, Path(path).stem))
    return payloads


def legacy_ids(payload: dict[str, Any]) -> list[str]:
    """Ids this recipe answered to before its file was renamed to a slug.

    An OCI recipe's id is its file stem, and installs made before the slug rule
    wrote the collection's *display* name there. Renaming the file settles the
    id, but a deployment record and a saved customization written in the
    meantime still name the old one, and those are somebody's data. Two things
    know the old name: the recipe's own ``name:``, which is what the display
    name was, and the sidecar, where the rename recorded every stem the file
    has had.
    """
    if payload.get("source") != SOURCE_OCI:
        return []

    from spark_pulse.tools import oci_registry

    recipe_id = payload.get("id", "")
    stem = recipe_id[len(OCI_PREFIX) :] if recipe_id.startswith(OCI_PREFIX) else ""
    names: list[str] = [str(payload.get("name", "") or "")]
    if stem:
        try:
            names.extend(oci_registry.former_stems(stem))
        except OSError:  # pragma: no cover - a sidecar we cannot read
            pass

    out: list[str] = []
    for name in names:
        candidate = f"{OCI_PREFIX}{name}" if name else ""
        if candidate and candidate != recipe_id and candidate not in out:
            out.append(candidate)
    return out


def _is_the_same_recipe(
    recipe_id: str, candidate_id: str, parsed: RecipeV1 | RecipeV2
) -> bool:
    """Does ``recipe_id`` name the recipe found at ``candidate_id``?

    The display-name match is older than the slug rule and stays: an id that
    is just a recipe's ``name:`` has always resolved. The two OCI clauses are
    the alias that keeps an id minted before the rule working — ``oci-`` plus
    the display name, which is exactly what those ids were, and ``oci-`` plus
    anything that slugs to the same stem, which covers a name that differed
    only in case or punctuation. Both are confined to the OCI prefix, because
    a bundled recipe's id has never been anything but its path.
    """
    if parsed.name == recipe_id:
        return True
    if not (recipe_id.startswith(OCI_PREFIX) and candidate_id.startswith(OCI_PREFIX)):
        return False

    from spark_pulse.tools.oci_registry import recipe_slug

    wanted = recipe_id[len(OCI_PREFIX) :]
    if parsed.name == wanted:
        return True
    return bool(wanted) and recipe_slug(wanted) == candidate_id[len(OCI_PREFIX) :]


def resolve_recipe(recipe_id: str) -> dict[str, Any] | None:
    """Find and parse one recipe by id or display name, without customization.

    An OCI id from before recipe ids were slugs resolves too — see
    :func:`_is_the_same_recipe`.
    """
    _settle_oci_names()
    candidates: list[tuple[str, Path]] = []
    if recipe_id.startswith(f"{BUNDLED_SOURCE_PREFIX}/"):
        rel = recipe_id[len(BUNDLED_SOURCE_PREFIX) + 1 :]
        base = os.path.normpath(str(bundled_recipes_dir()))
        for suffix in (".yaml", ".yml"):
            full = os.path.normpath(os.path.join(base, f"{rel}{suffix}"))
            # An id names a recipe in the bundled set; one whose path leaves
            # that directory (``bundled/../x``) names nothing.
            if not full.startswith(base.rstrip(os.sep) + os.sep):
                break
            if os.path.isfile(full):
                candidates.append((recipe_id, Path(full)))
                break
    else:
        for prefix, directory in _managed_recipe_dirs():
            if not recipe_id.startswith(prefix):
                continue
            # Matched against the directory's own listing rather than by
            # building a path and asking whether it is a file: on a
            # case-insensitive filesystem the second says yes to
            # ``oci-Gemma4-26B-A4B`` for a file named ``gemma4-26b-a4b.yaml``,
            # and the id would then come back as the one asked for instead of
            # the one the recipe has.
            for candidate_id, path in _flat_dir_files(directory, prefix):
                if candidate_id == recipe_id:
                    candidates.append((candidate_id, path))
                    break

    if not candidates and recipe_id:
        candidates = candidate_files()

    for candidate_id, path in candidates:
        parsed = parse_file(path, candidate_id)
        if parsed is None:
            continue
        if candidate_id != recipe_id and not _is_the_same_recipe(
            recipe_id, candidate_id, parsed
        ):
            continue
        return to_payload(parsed, candidate_id, Path(path).stem)
    return None


def summarize(payload: dict[str, Any], is_customized: bool) -> dict[str, Any]:
    """Reduce a full payload to a listing entry."""
    summary = {field: payload[field] for field in SUMMARY_FIELDS}
    if payload.get("memory_gib"):
        summary["memory_gib"] = payload["memory_gib"]
    # What a run downloads is read off the engine's arguments, which a
    # listing entry does not carry; the listing turns it into sizes and drops it.
    try:
        from spark_pulse.tools import recipe_fit

        summary["download_plan"] = recipe_fit.download_plan(payload)
    except Exception:  # noqa: BLE001 — a size is never worth a broken listing
        summary["download_plan"] = None
    summary["is_customized"] = is_customized
    return summary


def apply_customization(recipe: dict[str, Any], customization: dict | None) -> None:
    """Merge persisted user overrides on top of a parsed recipe, in place."""
    if not customization:
        return

    custom_defaults = customization.get("defaults")
    if isinstance(custom_defaults, dict):
        recipe["defaults"] = {**recipe.get("defaults", {}), **custom_defaults}
        recipe["params"] = dict(recipe["defaults"])

    for field in ("command", "env", "build_args", "container", "model", "mods"):
        if field in customization:
            recipe[field] = customization[field]

    # The top-level env and mods of a v2 payload are a copy of the default
    # engine's block, and an engine reads its block when it has one — so an
    # override written only to the copy never reaches the launch.
    block = (recipe.get("engine_specs") or {}).get(recipe.get("engine"))
    if isinstance(block, dict):
        for field in ("env", "mods"):
            if field in customization:
                block[field] = customization[field]

    # A customization can add a ``command``, which pins the recipe to one
    # engine; the support table has to follow it.
    if "command" in customization:
        recipe["engine_support"] = engine_support(recipe)


# ── Command rendering ────────────────────────────────────────────────────────


def render_command(recipe: dict[str, Any], params: dict[str, Any]) -> str:
    """Substitute placeholders in a recipe's command template.

    The plain ``{port}`` / ``{host}`` / ``{tensor_parallel}`` placeholders are
    upstream's. The bracketed-flag forms in :data:`DEPRECATED_PLACEHOLDERS` were
    only ever a Spark Pulse extension; they are still expanded but warn.
    """
    command = recipe.get("command", "") or ""

    replacements: dict[str, str] = {
        "port": str(params.get("port", 8000)),
        "host": str(params.get("host", "0.0.0.0")),
    }

    tp = params.get("tensor_parallel", params.get("tp"))
    if tp:
        replacements["tensor_parallel"] = str(int(tp))
        replacements["-tp"] = f"--tensor-parallel-size {int(tp)}"

    gpu_mem = params.get("gpu_memory_utilization", params.get("gpu_mem_util"))
    if gpu_mem:
        replacements["gpu_memory_utilization"] = str(gpu_mem)
        replacements["--gpu-memory-utilization"] = str(gpu_mem)

    max_len = params.get("max_model_len")
    if max_len:
        replacements["max_model_len"] = str(max_len)
        replacements["--max-model-len"] = str(max_len)

    used = [p for p in DEPRECATED_PLACEHOLDERS if p in command]
    if used:
        logger.warning(
            "Recipe %r uses deprecated Spark Pulse placeholders %s; "
            "use the plain {tensor_parallel}/{gpu_memory_utilization}/"
            "{max_model_len} forms instead.",
            recipe.get("id", recipe.get("name", "<unknown>")),
            ", ".join(used),
        )

    for key, value in replacements.items():
        command = command.replace("{" + key + "}", value)
        command = command.replace("{" + key.lower() + "}", value)
    return command
