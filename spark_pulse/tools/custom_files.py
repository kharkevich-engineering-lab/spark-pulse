"""Custom recipe and mod management.

Custom recipes and mods are stored in ``~/.config/spark-pulse/custom-recipes/``
and ``~/.config/spark-pulse/custom-mods/``, and are read from there directly:
:mod:`spark_pulse.tools.recipe_sources` lists the recipes as a first-class
source and :mod:`spark_pulse.tools.mods` lists the mods, both under a
``custom-`` id prefix.

Real-only: the router imports this module directly and there is no simulated
behaviour here — only files under the operator's config directory.
"""

from __future__ import annotations

import io
import os
import re
import threading
import shutil
import stat
import tempfile
import zipfile
import zlib
from pathlib import Path

from spark_pulse import library_store

#: Id prefix under which a custom recipe or mod appears in the unified
#: listings. It is the name the old symlinks used, kept so recipe ids,
#: customizations and existing deployment records all keep resolving.
CUSTOM_PREFIX = "custom-"

_CUSTOM_RECIPES_DIR = Path.home() / ".config" / "spark-pulse" / "custom-recipes"
_CUSTOM_MODS_DIR = Path.home() / ".config" / "spark-pulse" / "custom-mods"


def custom_recipes_dir() -> Path:
    """Where custom recipes live. Read through this, never cached by callers."""
    return _CUSTOM_RECIPES_DIR


def custom_mods_dir() -> Path:
    """Where custom mods live. Read through this, never cached by callers."""
    return _CUSTOM_MODS_DIR


def _is_safe_path_part(part: str) -> bool:
    """Allow only plain relative path parts (no traversal, no separators)."""
    return (
        bool(part) and part not in {".", ".."} and "/" not in part and "\\" not in part
    )


def _is_safe_rel_path(rel_path: str) -> bool:
    """Validate a relative path under a mod directory."""
    p = Path(rel_path)
    if p.is_absolute():
        return False
    # ``Path`` normalises "" and "." away to no parts at all, so the check
    # below never saw them and the caller went on to write to the mod
    # directory itself — an IsADirectoryError, i.e. a 500 for what is really
    # a rejected file name.
    if not p.parts:
        return False
    return all(part not in {"", ".", ".."} for part in p.parts)


def _ensure_dirs():
    """Create custom recipes and mods directories if they don't exist."""
    _CUSTOM_RECIPES_DIR.mkdir(parents=True, exist_ok=True)
    _CUSTOM_MODS_DIR.mkdir(parents=True, exist_ok=True)


def discover_custom_recipes() -> list[dict]:
    """Discover custom recipes in the custom-recipes directory.

    Returns list of recipe info dicts:
    [{
        "id": "custom/my-recipe",
        "name": "My Recipe",
        "filename": "my-recipe.yaml",
        "created_at": "2025-01-15T10:30:00",
    }, ...]
    """
    # A directory recipe reads YAML too, and ``import yaml`` inside the file
    # branch made the name local to this whole function: a custom-recipes
    # directory whose first entry is a subdirectory raised UnboundLocalError
    # and took every recipe listing down with it.
    import yaml

    _ensure_dirs()
    recipes = []

    if not _CUSTOM_RECIPES_DIR.is_dir():
        return recipes

    for item in sorted(_CUSTOM_RECIPES_DIR.iterdir()):
        # Skip hidden files and directories
        if item.name.startswith("."):
            continue

        # For YAML files
        if item.suffix in (".yaml", ".yml"):
            try:
                with open(item) as f:
                    data = yaml.safe_load(f) or {}
                name = data.get("name", item.stem)
                recipes.append(
                    {
                        "id": f"custom/{item.stem}",
                        "name": name,
                        "filename": item.name,
                        "filepath": str(item),
                        "created_at": item.stat().st_ctime,
                    }
                )
            except (yaml.YAMLError, OSError):
                recipes.append(
                    {
                        "id": f"custom/{item.stem}",
                        "name": item.stem,
                        "filename": item.name,
                        "filepath": str(item),
                        "created_at": item.stat().st_ctime,
                    }
                )

        # For directories (subdirectory recipes)
        elif item.is_dir():
            # Look for a YAML file in the directory
            yaml_files = list(item.glob("*.yaml")) + list(item.glob("*.yml"))
            if yaml_files:
                yaml_file = yaml_files[0]
                try:
                    with open(yaml_file) as f:
                        data = yaml.safe_load(f) or {}
                    name = data.get("name", item.stem)
                    rel_id = f"custom/{item.name}/{yaml_file.stem}"
                    recipes.append(
                        {
                            "id": rel_id,
                            "name": name,
                            "filename": yaml_file.name,
                            "filepath": str(yaml_file),
                            "created_at": item.stat().st_ctime,
                        }
                    )
                except OSError:
                    pass

    return recipes


def discover_custom_mods() -> list[dict]:
    """Discover custom mods in the custom-mods directory.

    Returns list of mod info dicts:
    [{
        "id": "custom/my-mod",
        "name": "My Mod",
        "description": "",
        "has_run_sh": True,
    }, ...]
    """
    _ensure_dirs()
    mods = []

    if not _CUSTOM_MODS_DIR.is_dir():
        return mods

    for item in sorted(_CUSTOM_MODS_DIR.iterdir()):
        if item.name.startswith("."):
            continue
        if not item.is_dir():
            continue

        has_run_sh = (item / "run.sh").exists()

        # Skip mods without run.sh — not a valid mod
        if not has_run_sh:
            continue

        description = ""

        # Try to extract description from run.sh (first comment line, skip shebang)
        run_sh = item / "run.sh"
        if has_run_sh:
            try:
                with open(run_sh) as f:
                    for line in f:
                        line = line.strip()
                        # Skip shebang
                        if line.startswith("#!"):
                            continue
                        if line.startswith("#"):
                            description = line.lstrip("# ").strip()
                            break
            except OSError:
                pass

        mods.append(
            {
                "id": f"custom/{item.name}",
                "name": item.name,
                "description": description,
                "filepath": str(item),
                "has_run_sh": has_run_sh,
            }
        )

    return mods


def get_custom_recipe_content(recipe_id: str) -> dict | None:
    """Get YAML content of a custom recipe.

    recipe_id should be like "custom/my-recipe" or "custom/subdir/recipe".

    Returns {"content": "...", "id": "..."} or None.
    """
    _ensure_dirs()
    # Remove "custom/" prefix
    parts = recipe_id.replace("custom/", "").split("/")

    if not parts or not all(_is_safe_path_part(part) for part in parts):
        return None

    # Single file recipe: custom/my-recipe → custom-recipes/my-recipe.yaml
    if len(parts) == 1:
        for ext in (".yaml", ".yml"):
            fpath = _CUSTOM_RECIPES_DIR / f"{parts[0]}{ext}"
            if fpath.exists():
                with open(fpath) as f:
                    content = f.read()
                return {"content": content, "id": recipe_id}

    # Directory recipe: custom/subdir/recipe → custom-recipes/subdir/recipe.yaml
    elif len(parts) == 2:
        dir_path = _CUSTOM_RECIPES_DIR / parts[0]
        if dir_path.is_dir():
            for ext in (".yaml", ".yml"):
                fpath = dir_path / f"{parts[1]}{ext}"
                if fpath.exists():
                    with open(fpath) as f:
                        content = f.read()
                    return {"content": content, "id": recipe_id}

    return None


@library_store.synced(library_store.CUSTOM_RECIPES)
def save_custom_recipe(
    recipe_id: str, yaml_content: str, *, create: bool = False
) -> bool:
    """Save a custom recipe's YAML content.

    recipe_id: "custom/my-recipe"
    yaml_content: the full YAML string
    create: only write a new recipe; one that exists raises ``FileExistsError``

    Returns True on success.
    """
    _ensure_dirs()
    parts = recipe_id.replace("custom/", "").split("/")

    if not parts or not all(_is_safe_path_part(part) for part in parts):
        raise ValueError("Invalid recipe id")

    if len(parts) == 1:
        fpath = _CUSTOM_RECIPES_DIR / f"{parts[0]}.yaml"
    elif len(parts) == 2:
        fpath = _CUSTOM_RECIPES_DIR / parts[0] / f"{parts[1]}.yaml"
    else:
        raise ValueError("Invalid recipe id")

    # Validate YAML
    import yaml

    try:
        yaml.safe_load(yaml_content)
    except yaml.YAMLError:
        raise ValueError("Invalid YAML content")

    fpath.parent.mkdir(parents=True, exist_ok=True)
    # "x" refuses an existing file in the same step that makes a new one, so
    # two creates of one name cannot both succeed.
    with fpath.open("x" if create else "w", encoding="utf-8") as out:
        out.write(yaml_content)
    return True


@library_store.synced(library_store.CUSTOM_RECIPES)
def delete_custom_recipe(recipe_id: str) -> bool:
    """Delete a custom recipe.

    Returns True if deleted.
    """
    _ensure_dirs()
    parts = recipe_id.replace("custom/", "").split("/")

    if not parts or not all(_is_safe_path_part(part) for part in parts):
        return False

    if len(parts) == 1:
        for ext in (".yaml", ".yml"):
            fpath = _CUSTOM_RECIPES_DIR / f"{parts[0]}{ext}"
            if fpath.exists():
                fpath.unlink()
                return True

    elif len(parts) == 2:
        dir_path = _CUSTOM_RECIPES_DIR / parts[0]
        if dir_path.is_dir():
            for ext in (".yaml", ".yml"):
                fpath = dir_path / f"{parts[1]}{ext}"
                if fpath.exists():
                    fpath.unlink()
                    return True

    return False


@library_store.synced(library_store.CUSTOM_RECIPES)
def upload_custom_recipe(file_content: bytes, filename: str) -> dict:
    """Upload a custom recipe file.

    Returns {"id": "...", "name": "..."} on success.
    """
    _ensure_dirs()

    stem = Path(filename).stem

    # Check if directory already exists
    dir_path = _CUSTOM_RECIPES_DIR / stem
    if dir_path.exists() and dir_path.is_dir():
        raise ValueError(f"Recipe directory '{stem}' already exists")

    # Save as YAML file
    fpath = _CUSTOM_RECIPES_DIR / f"{stem}.yaml"

    # Validate YAML
    import yaml

    try:
        data = yaml.safe_load(file_content.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("YAML must be a mapping")
    except yaml.YAMLError as e:
        raise ValueError(f"Invalid YAML: {e}")

    fpath.write_bytes(file_content)

    name = data.get("name", stem)
    return {"id": f"custom/{stem}", "name": name}


def get_custom_mod_files(mod_id: str) -> dict | None:
    """Get all files from a custom mod.

    Returns {"files": {"run.sh": "...", "template.jinja": "..."}} or None.
    """
    _ensure_dirs()
    parts = mod_id.replace("custom/", "").split("/")
    if len(parts) != 1 or not _is_safe_path_part(parts[0]):
        return None

    mod_path = _CUSTOM_MODS_DIR / parts[0]
    if not mod_path.is_dir():
        return None

    files = {}
    for item in mod_path.rglob("*"):
        if item.is_file() and not item.name.startswith("."):
            rel = item.relative_to(mod_path)
            try:
                files[str(rel)] = item.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                pass

    return {"files": files, "id": mod_id}


def save_custom_mod(
    mod_id: str, files: dict[str, str], *, on_existing: str = "merge"
) -> bool:
    """Save files for a custom mod.

    files: {"run.sh": "...", "template.jinja": "..."}
    on_existing: what to do with a mod of that name. ``merge`` writes these
    files into it and keeps its others (the editor, which does not hold a
    binary file, saves this way). ``refuse`` raises ``FileExistsError``.
    ``replace`` leaves the mod with these files only.

    Returns True on success.
    """
    _ensure_dirs()
    parts = mod_id.replace("custom/", "").split("/")
    if len(parts) != 1 or not _is_safe_path_part(parts[0]):
        raise ValueError("Invalid mod id")

    for filepath in files:
        if not _is_safe_rel_path(filepath):
            raise ValueError(f"Invalid mod file path: {filepath}")

    # The upload lock first and the library's second, the order an upload takes.
    with _UPLOAD_LOCK:
        _save_mod_files(_CUSTOM_MODS_DIR / parts[0], files, on_existing)
    return True


@library_store.synced(library_store.CUSTOM_MODS)
def _save_mod_files(mod_path: Path, files: dict[str, str], on_existing: str) -> None:
    # Anything but a merge is written beside the mods and moved into place in
    # one step, as an upload is: a replaced mod is never half old and half new.
    staging: Path | None = None
    if on_existing != "merge":
        _recover_mods_dir()
        if on_existing == "refuse" and mod_path.exists():
            raise FileExistsError(f"a mod named {mod_path.name} already exists")
        staging = Path(tempfile.mkdtemp(prefix=".upload-", dir=_CUSTOM_MODS_DIR))
    root = staging or mod_path
    try:
        root.mkdir(parents=True, exist_ok=True)
        # Where a file really lands, links followed: it stays in the mod.
        inside = os.path.realpath(root) + os.sep
        for filepath, content in files.items():
            target = os.path.realpath(os.path.join(inside, filepath))
            if not target.startswith(inside):
                raise ValueError(f"Invalid mod file path: {filepath}")
            os.makedirs(os.path.dirname(target), exist_ok=True)
            Path(target).write_text(content, encoding="utf-8")
        if staging is not None:
            # mkdtemp makes it private; a mod's folder is not.
            staging.chmod(0o755)
            _put_in_place(staging, mod_path)
    finally:
        if staging is not None:
            shutil.rmtree(staging, ignore_errors=True)


@library_store.synced(library_store.CUSTOM_MODS)
def delete_custom_mod(mod_id: str) -> bool:
    """Delete a custom mod directory.

    Returns True if deleted.
    """
    _ensure_dirs()
    parts = mod_id.replace("custom/", "").split("/")
    if len(parts) != 1 or not _is_safe_path_part(parts[0]):
        return False

    mod_path = _CUSTOM_MODS_DIR / parts[0]
    if mod_path.is_dir():
        shutil.rmtree(mod_path)
        return True

    return False


# ── Uploading a mod as a ZIP ─────────────────────────────────────────────────

#: The most a mod's ZIP may weigh as uploaded (the dialog says the same).
MAX_MOD_ZIP_BYTES = 10 * 1024 * 1024
#: The most files a mod may hold.
MAX_MOD_FILES = 500
#: The longest a mod's name, or one part of a path inside it, may be.
MAX_NAME_CHARS = 100
#: What a Mac adds to a ZIP and no mod means.
_ZIP_NOISE = ("__MACOSX", ".DS_Store")
#: One upload at a time: the exists check, the unpacking and the renames are a
#: sequence, and the request runs in a worker thread, not on the event loop.
_UPLOAD_LOCK = threading.Lock()


class ModUploadError(ValueError):
    """An uploaded mod that is refused. ``code`` is what the dialog translates;
    ``str()`` is the same thing in English, for the log and for the API."""

    def __init__(self, code: str, message: str, **params):
        super().__init__(message)
        self.code = code
        self.params = params


def _has_control(text: str) -> bool:
    return any(ord(c) < 32 or ord(c) == 127 for c in text)


def _bad_mod_name(name: str) -> bool:
    """A name a mod cannot have: empty, a separator, a leading dot (a hidden
    folder is never shared with the other replicas), a control character or
    more than :data:`MAX_NAME_CHARS` characters."""
    return (
        not name
        or name.startswith(".")
        or "/" in name
        or "\\" in name
        or _has_control(name)
        or len(name) > MAX_NAME_CHARS
    )


def _unsafe_zip_name(name: str) -> tuple[str, str] | None:
    """The refusal code and why an entry's name cannot be unpacked, or None."""
    if "\\" in name:
        return "unsafe_path", "has a character a path cannot hold"
    if _has_control(name):
        return "bad_path", "has a character a path cannot hold"
    if name.startswith("/") or re.match(r"^[A-Za-z]:", name):
        return "unsafe_path", "is an absolute path"
    parts = name.rstrip("/").split("/")
    if any(part in ("", ".", "..") for part in parts):
        return "unsafe_path", "leaves the mod's directory or is not a plain path"
    if any(len(part) > MAX_NAME_CHARS for part in parts):
        return "bad_path", f"has a name over {MAX_NAME_CHARS} characters"
    return None


def _mod_files_of(zf: zipfile.ZipFile) -> dict[str, zipfile.ZipInfo]:
    """The files an archive holds, by their path in the mod, checked.

    Refuses an encrypted entry, an absolute or ``..`` path, a link or any other
    special file, too many files and too many declared bytes. One top-level
    directory that holds everything is stripped. What the sizes say is only a
    claim: :func:`_unpack` counts what is really read.
    """
    from spark_pulse.tools.launch_script import MAX_MOD_SIZE

    files: dict[str, zipfile.ZipInfo] = {}
    for info in zf.infolist():
        name = info.filename
        unsafe = _unsafe_zip_name(name)
        if unsafe:
            raise ModUploadError(unsafe[0], f"{name!r} {unsafe[1]}", path=name)
        if info.flag_bits & 0x1:
            raise ModUploadError("encrypted", f"{name!r} is encrypted", path=name)
        kind = stat.S_IFMT(info.external_attr >> 16)
        if kind == stat.S_IFLNK:
            raise ModUploadError(
                "link", f"{name!r} is a link, which a mod cannot hold", path=name
            )
        if kind not in (0, stat.S_IFREG, stat.S_IFDIR):
            raise ModUploadError(
                "special_file", f"{name!r} is not a plain file", path=name
            )
        if info.is_dir():
            continue
        parts = name.split("/")
        if parts[0] in _ZIP_NOISE or parts[-1] == ".DS_Store":
            continue
        if any(part.startswith(".") for part in parts):
            raise ModUploadError(
                "hidden_file",
                f"{name!r} is a hidden file: a mod is shared with the other "
                "replicas without its hidden files, so it would not arrive whole",
                path=name,
            )
        files[name] = info

    if len(files) > MAX_MOD_FILES:
        raise ModUploadError(
            "too_many_files",
            f"the ZIP holds {len(files)} files; a mod holds at most {MAX_MOD_FILES}",
            count=len(files),
            limit=MAX_MOD_FILES,
        )
    declared = sum(info.file_size for info in files.values())
    if declared > MAX_MOD_SIZE:
        raise ModUploadError(
            "too_large_unpacked",
            f"the files add up to {declared} bytes unpacked; the most is {MAX_MOD_SIZE}",
            limit_mb=MAX_MOD_SIZE // (1024 * 1024),
        )
    tops = {name.split("/")[0] for name in files}
    strip = len(tops) == 1 and all("/" in name for name in files)
    named: dict[str, zipfile.ZipInfo] = {}
    for name, info in files.items():
        inner = name.split("/", 1)[1] if strip else name
        if inner in named:
            raise ModUploadError(
                "duplicate", f"{inner!r} is in the ZIP twice", path=inner
            )
        named[inner] = info
    # A path that is a file in one entry and a folder in another ("a" and
    # "a/b") cannot be written: refuse it before anything is.
    for inner in named:
        parts = inner.split("/")
        for end in range(1, len(parts)):
            above = "/".join(parts[:end])
            if above in named:
                raise ModUploadError(
                    "path_conflict",
                    f"{above!r} is a file and also a folder in the ZIP",
                    path=above,
                )
    if "run.sh" not in named:
        raise ModUploadError("no_run_sh", "the ZIP has no run.sh at its top")
    return named


def _unpack(zf: zipfile.ZipFile, files: dict[str, zipfile.ZipInfo], into: Path) -> None:
    """Write the files under ``into``, counting the bytes really read."""
    from spark_pulse.tools.launch_script import MAX_MOD_SIZE

    budget = MAX_MOD_SIZE
    for inner, info in files.items():
        target = into / inner
        target.parent.mkdir(parents=True, exist_ok=True)
        with zf.open(info) as src, open(target, "wb") as out:
            while chunk := src.read(64 * 1024):
                budget -= len(chunk)
                if budget < 0:
                    raise ModUploadError(
                        "too_large_unpacked",
                        f"the files unpack to more than {MAX_MOD_SIZE} bytes",
                        limit_mb=MAX_MOD_SIZE // (1024 * 1024),
                    )
                out.write(chunk)


def _recover_mods_dir() -> None:
    """Undo what a crash left in the mods directory.

    A replaced mod is moved to ``.replaced-*/<name>`` before the new one takes
    its place: one whose name is missing was hidden by a crash between the two
    steps and is put back; one whose name exists is the old copy of a finished
    replacement and is removed. An ``.upload-*`` is an unpack that never
    finished. Called with the upload lock held, so none of them is in use.
    """
    for entry in sorted(_CUSTOM_MODS_DIR.iterdir()):
        if entry.name.startswith(".upload-"):
            shutil.rmtree(entry, ignore_errors=True)
        elif entry.name.startswith(".replaced-") and entry.is_dir():
            restored = True
            for held in list(entry.iterdir()):
                if (_CUSTOM_MODS_DIR / held.name).exists():
                    continue  # the new one is in place: this is the old copy
                try:
                    held.rename(_CUSTOM_MODS_DIR / held.name)
                except OSError:
                    restored = False  # kept: the next upload tries again
            if restored:
                shutil.rmtree(entry, ignore_errors=True)


def _save_failed(exc: OSError) -> ModUploadError:
    return ModUploadError(
        "save_failed",
        f"the mod could not be saved: {exc.strerror or exc}",
        reason=exc.strerror or str(exc),
    )


def upload_custom_mod(data: bytes, name: str, replace: bool = False) -> dict:
    """Save an uploaded ZIP as the custom mod ``name``.

    The files are unpacked beside the mods, checked there with
    ``validate_mod_content`` (what a deploy checks again), and moved into place
    in one step, so a refused upload leaves nothing behind and a replaced mod is
    never half old and half new. An existing mod of that name is refused unless
    ``replace``. Files are written without the executable bit, as the editor
    writes them: the launch script runs ``run.sh`` itself. Runs in a worker
    thread; one upload at a time.
    """
    name = (name or "").strip()
    if _bad_mod_name(name):
        raise ModUploadError(
            "bad_name", f"{name!r} is not a name a mod can have", name=name[:60]
        )
    if len(data) > MAX_MOD_ZIP_BYTES:
        raise ModUploadError(
            "zip_too_large",
            f"the ZIP is over {MAX_MOD_ZIP_BYTES // (1024 * 1024)} MB",
            limit_mb=MAX_MOD_ZIP_BYTES // (1024 * 1024),
        )
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise ModUploadError("not_a_zip", "the file is not a ZIP archive") from None
    with zf:
        files = _mod_files_of(zf)
        with _UPLOAD_LOCK:
            return _store_mod(zf, files, name, replace)


@library_store.synced(library_store.CUSTOM_MODS)
def _store_mod(
    zf: zipfile.ZipFile, files: dict[str, zipfile.ZipInfo], name: str, replace: bool
) -> dict:
    from spark_pulse.config import config
    from spark_pulse.tools.launch_script import validate_mod_content

    try:
        _ensure_dirs()
        _recover_mods_dir()
    except OSError as e:
        raise _save_failed(e) from None
    target = _CUSTOM_MODS_DIR / name
    if target.exists() and not replace:
        raise ModUploadError(
            "mod_exists", f"a mod named {name} already exists", name=name
        )
    try:
        staging = Path(tempfile.mkdtemp(prefix=".upload-", dir=_CUSTOM_MODS_DIR))
    except OSError as e:
        raise _save_failed(e) from None
    try:
        try:
            _unpack(zf, files, staging)
        except (zipfile.BadZipFile, zlib.error, NotImplementedError) as e:
            raise ModUploadError(
                "not_a_zip",
                f"the ZIP is damaged or uses something unsupported: {e}",
            ) from None
        except OSError as e:
            raise _save_failed(e) from None
        result = validate_mod_content(staging, network_policy=config.mod_network_policy)
        if result.errors:
            raise ModUploadError(
                "mod_refused",
                "the mod is refused: " + "; ".join(result.errors),
                reasons="; ".join(result.errors),
            )
        _put_in_place(staging, target)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return {
        "id": f"custom/{name}",
        "name": name,
        "saved": True,
        "files": sorted(files),
        "warnings": result.warnings,
    }


def _put_in_place(staging: Path, target: Path) -> None:
    """Move a checked mod to ``target``. The old mod is deleted only once the
    new one is in place; if it cannot be put back it stays where it was moved
    to, and the next upload restores it."""
    retired: Path | None = None
    try:
        if target.exists():
            retired = Path(tempfile.mkdtemp(prefix=".replaced-", dir=target.parent))
            target.rename(retired / target.name)
        staging.rename(target)
    except OSError as e:
        if retired is not None and not target.exists():
            try:
                (retired / target.name).rename(target)
            except OSError:
                pass  # left in .replaced-*, restored by the next upload
            else:
                shutil.rmtree(retired, ignore_errors=True)
        elif retired is not None:
            shutil.rmtree(retired, ignore_errors=True)
        raise _save_failed(e) from None
    if retired is not None:
        shutil.rmtree(retired, ignore_errors=True)
