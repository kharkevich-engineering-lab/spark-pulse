"""Custom recipe and mod management API.

Endpoints for uploading, editing, and deleting custom recipes and mods stored
in ~/.config/spark-pulse/. They are read straight from there — by
``recipe_sources`` for recipes and ``tools.mods`` for mods — so a saved file is
live immediately, with nothing to sync and nowhere else to look.
"""

import asyncio
from typing import Literal

from fastapi import APIRouter, HTTPException, UploadFile, File, Form

from spark_pulse.tools import recipe_schema
from spark_pulse.tools.custom_files import (
    discover_custom_recipes,
    discover_custom_mods,
    get_custom_recipe_content,
    save_custom_recipe,
    delete_custom_recipe,
    upload_custom_recipe,
    get_custom_mod_files,
    save_custom_mod,
    delete_custom_mod,
    upload_custom_mod,
    ModUploadError,
    MAX_MOD_ZIP_BYTES,
)

router = APIRouter(prefix="/api/custom-files", tags=["custom-files"])


# ── Validation ──────────────────────────────────────────────────────────────


@router.post("/recipes/validate")
def validate_recipe_endpoint(content: dict):
    """Validate a recipe YAML without saving it.

    Content: ``{"content": "name: ...\\nmodel: ..."}``

    Answers through :mod:`spark_pulse.tools.recipe_schema`, which is the same
    parser a deploy uses. It used to check three fields of its own —
    ``name``, ``model`` and ``container`` — and ``container`` is a *v1* field.
    A valid v2 recipe names an ``engine`` and has no container, so the editor
    refused every one of them with "container is required", which is not a
    thing wrong with the recipe.

    Errors come back per field rather than as one sentence, because the point
    of validating before saving is to be told *where* to look.
    """
    yaml_content = content.get("content", "")
    if not yaml_content.strip():
        raise HTTPException(status_code=400, detail="YAML content cannot be empty")

    try:
        recipe = recipe_schema.parse_recipe(yaml_content)
    except recipe_schema.RecipeValidationError as exc:
        raise HTTPException(
            status_code=400,
            detail={
                "message": str(exc),
                "errors": [e.model_dump() for e in exc.errors],
            },
        ) from exc

    return {
        "valid": True,
        "name": recipe.name,
        "recipe_version": recipe_schema.detect_version(
            {"recipe_version": getattr(recipe, "recipe_version", "1")}
        ),
        "model": getattr(recipe, "model", "") or "",
    }


# ── Custom Recipes ────────────────────────────────────────────────────────


@router.get("/recipes/list")
def list_custom_recipes():
    """List all custom recipes."""
    return discover_custom_recipes()


@router.get("/recipes/{recipe_id:path}")
def get_custom_recipe_content_endpoint(recipe_id: str):
    """Get YAML content of a custom recipe.

    recipe_id: "custom/my-recipe" or "custom/subdir/recipe"
    """
    result = get_custom_recipe_content(recipe_id)
    if result is None:
        raise HTTPException(status_code=404, detail="Recipe not found")
    return result


@router.put("/recipes/{recipe_id:path}")
def save_custom_recipe_endpoint(recipe_id: str, content: dict, create: bool = False):
    """Save/update a custom recipe's YAML content.

    Content: {"content": "name: My Recipe\\nmodel: ..."}

    With ``create`` a recipe of that name is refused with 409 (``detail.code``
    is ``recipe_exists``) and left as it is.
    """
    yaml_content = content.get("content", "")
    if not yaml_content.strip():
        raise HTTPException(status_code=400, detail="YAML content cannot be empty")
    try:
        save_custom_recipe(recipe_id, yaml_content, create=create)
        return {"saved": True}
    except FileExistsError:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "recipe_exists",
                "message": f"a recipe named {recipe_id} already exists",
            },
        ) from None
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.delete("/recipes/{recipe_id:path}")
def delete_custom_recipe_endpoint(recipe_id: str):
    """Delete a custom recipe."""
    deleted = delete_custom_recipe(recipe_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Recipe not found")
    return {"deleted": True}


@router.post("/recipes/upload")
async def upload_custom_recipe_endpoint(file: UploadFile = File(...)):
    """Upload a recipe YAML file."""
    filename = file.filename or "recipe.yaml"
    content = await file.read()
    try:
        return upload_custom_recipe(content, filename)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


# ── Custom Mods ───────────────────────────────────────────────────────────


@router.get("/mods/list")
def list_custom_mods():
    """List all custom mods."""
    return discover_custom_mods()


@router.get("/mods/{mod_id:path}")
def get_custom_mod_files_endpoint(mod_id: str):
    """Get all files from a custom mod.

    mod_id: "custom/my-mod"
    """
    result = get_custom_mod_files(mod_id)
    if result is None:
        raise HTTPException(status_code=404, detail="Mod not found")
    return result


@router.put("/mods/{mod_id:path}")
def save_custom_mod_endpoint(
    mod_id: str,
    files: dict,
    on_existing: Literal["merge", "refuse", "replace"] = "merge",
):
    """Save files for a custom mod.

    files: {"run.sh": "...", "template.jinja": "..."}

    ``on_existing`` is what happens to a mod of that name: ``merge`` writes the
    files into it and keeps its others, ``refuse`` answers 409
    (``detail.code`` is ``mod_exists``), ``replace`` leaves it with these files
    only.
    """
    if not files:
        raise HTTPException(status_code=400, detail="Files cannot be empty")
    try:
        save_custom_mod(mod_id, files, on_existing=on_existing)
        return {"saved": True}
    except FileExistsError as e:
        raise HTTPException(
            status_code=409, detail={"code": "mod_exists", "message": str(e)}
        ) from None
    except ModUploadError as e:
        raise _refusal(e) from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.delete("/mods/{mod_id:path}")
def delete_custom_mod_endpoint(mod_id: str):
    """Delete a custom mod."""
    deleted = delete_custom_mod(mod_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Mod not found")
    return {"deleted": True}


@router.post("/mods/upload")
async def upload_custom_mod_endpoint(
    zip_file: UploadFile = File(None),
    name: str = Form(None),
    replace: bool = Form(False),
):
    """Upload a custom mod as a ZIP.

    The archive is unpacked, checked as a deploy checks a mod and saved under
    ``name`` (the ZIP's file name when none is given). A mod of that name is
    refused with 409 unless ``replace`` is true. A refusal answers
    ``{"code", "message", "params"}``: the code is what the dialog translates.
    """
    if zip_file is None:
        raise _refusal(ModUploadError("no_file", "no ZIP was sent"))
    mod_name = name or (zip_file.filename or "").removesuffix(".zip") or ""
    data = await zip_file.read(MAX_MOD_ZIP_BYTES + 1)
    try:
        return await asyncio.to_thread(
            upload_custom_mod, data, mod_name, replace=replace
        )
    except ModUploadError as e:
        raise _refusal(e) from e


def _refusal(e: ModUploadError) -> HTTPException:
    status = {"mod_exists": 409, "save_failed": 500}.get(e.code, 400)
    return HTTPException(
        status_code=status,
        detail={"code": e.code, "message": str(e), "params": e.params},
    )
