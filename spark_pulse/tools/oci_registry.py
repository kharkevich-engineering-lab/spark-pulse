"""OCI registry tools — browse, pull, install recipe collections from OCI registries.

Uses the `oras` Python SDK for all OCI operations (tag listing, pulling, layout management).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import yaml

from spark_pulse.tools import leadership
from spark_pulse import cluster, library_store
from spark_pulse.config import config
from spark_pulse.tools.atomic_json import write_text_atomic

from spark_pulse.tools.redaction import failure_line

logger = logging.getLogger(__name__)

# ── Paths ────────────────────────────────────────────────────────────────────

REGISTRIES_CONFIG = Path.home() / ".config" / "spark-pulse" / "registries.yaml"
#: The default registry list shipped inside the package, one directory up from
#: this module. Used verbatim when the user has never written their own config.
BUNDLED_REGISTRIES_CONFIG = Path(__file__).resolve().parent.parent / "registries.yaml"
OCI_CACHE_DIR = Path.home() / ".cache" / "spark-pulse" / "oci"

#: Beside the pulled recipe files: ``{pulled filename: path in the repository}``,
#: from each recipe's ``path`` annotation, for collections that publish it.
LAYOUT_PATHS_FILE = ".paths.json"
#: The digest of the index a layout was pulled from (see :func:`index_digest`).
LAYOUT_INDEX_DIGEST_FILE = ".index-digest"


def index_digest(manifests: list[dict]) -> str:
    """The identity of what a collection tag points at: a digest over the
    digests of the recipe manifests its index lists.

    A recipe manifest is content-addressed, so this changes exactly when the
    collection's contents do, including when a tag is pushed again with the
    same name. It is recorded when a collection is installed, so an update
    that would change it can say so.
    """
    digests = sorted(str(m.get("digest", "")) for m in manifests or [])
    return "sha256:" + hashlib.sha256(json.dumps(digests).encode()).hexdigest()


OCI_META_CACHE_DIR = OCI_CACHE_DIR / "meta_cache"
#: Where an installed OCI recipe lands. ``recipe_sources`` lists this directory
#: directly, under ``oci-<stem>`` ids.
RECIPES_DIR = Path.home() / ".config" / "spark-pulse" / "recipes"
AUTO_UPDATE_LOG = Path.home() / ".local" / "share" / "spark-pulse" / "auto-update.log"

# In HA mode these files are rows in the shared database (#314); the paths are
# read per call so a moved directory is followed.
library_store.register(
    library_store.REGISTRIES,
    lambda: REGISTRIES_CONFIG.parent,
    only=lambda: {REGISTRIES_CONFIG.name},
    sealed=True,
)
library_store.register(
    library_store.OCI_RECIPES,
    lambda: RECIPES_DIR,
    prepare=lambda: normalize_installed_recipe_names(sync=False),
)

# OCI media types we recognise
OCI_INDEX_MEDIA = "application/vnd.oci.image.index.v1+json"
OCI_MANIFEST_MEDIA = "application/vnd.oci.image.manifest.v1+json"
RECIPE_INDEX_ARTIFACT = "application/vnd.delivery-station.recipe.index.v1+json"

# ── Cache settings ───────────────────────────────────────────────────────────

_DEFAULT_CACHE_TTL = 300  # 5 minutes

# Background updater state
_background_thread: threading.Thread | None = None
_background_stop = threading.Event()


def _cache_ttl() -> int:
    """Return the cache TTL in seconds from config, with fallback."""
    try:
        return int(
            os.environ.get(
                "OCI_CACHE_TTL_SECONDS",
                str(config.oci_cache_ttl_seconds),
            )
        )
    except Exception:
        return _DEFAULT_CACHE_TTL


def _cache_key(registry_name: str, version: str) -> str:
    """Generate a cache key from registry name and version."""
    return f"{registry_name}:{version}"


def _cache_path(key: str) -> Path:
    """Get the cache file path for a given key."""
    OCI_META_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    safe_key = key.replace(":", "_").replace("/", "_")
    return OCI_META_CACHE_DIR / f"{safe_key}.json"


def _read_cache(key: str) -> dict | None:
    """Read cached data if it exists and is not expired.

    Returns the cached data dict or None if cache miss/expired.
    """
    cache_file = _cache_path(key)
    if not cache_file.exists():
        return None

    try:
        with open(cache_file) as f:
            data = json.load(f)

        # Check TTL
        cached_at = data.get("_cached_at", 0)
        ttl = _cache_ttl()
        if time.time() - cached_at > ttl:
            cache_file.unlink(missing_ok=True)
            return None

        return data.get("data")
    except Exception as exc:
        logger.debug("Cache read failed for %s: %s", key, exc)
        return None


def _write_cache(key: str, data: dict) -> None:
    """Write data to the cache with current timestamp."""
    try:
        cache_file = _cache_path(key)
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        write_text_atomic(
            cache_file,
            json.dumps({"_cached_at": time.time(), "data": data}, indent=2),
        )
    except Exception as exc:
        logger.debug("Cache write failed for %s: %s", key, exc)


def _clear_cache(key: str | None = None) -> None:
    """Clear cache. If key is None, clear all cache."""
    if not OCI_META_CACHE_DIR.exists():
        return
    if key:
        _cache_path(key).unlink(missing_ok=True)
    else:
        for f in OCI_META_CACHE_DIR.glob("*.json"):
            f.unlink(missing_ok=True)


# ── Background updater ───────────────────────────────────────────────────────


def _background_update_loop() -> None:
    """Background thread loop that periodically checks for updates."""
    logger.info("OCI background updater started")
    while not _background_stop.wait(timeout=_background_check_interval()):
        try:
            logger.info("OCI background update check started")
            if config.oci_auto_update_enabled:
                result = run_auto_update()
                if result.get("skipped"):
                    # Turned off since the line above read it.
                    logger.debug("OCI auto-update skipped: %s", result.get("reason"))
                elif not result.get("success"):
                    logger.warning(
                        "OCI auto-update failed: %s", result.get("error", "unknown")
                    )
                elif result.get("failed"):
                    logger.warning(
                        "OCI auto-update could not update: %s",
                        ", ".join(result["failed"]),
                    )
                leadership.loop_pass("oci-updater")
                continue
            updates = check_updates()
            if updates:
                logger.info(
                    "OCI background update check found %d update(s)", len(updates)
                )
                for upd in updates:
                    logger.info(
                        "  %s: %s -> %s",
                        upd.collection,
                        upd.current_version,
                        upd.latest_version,
                    )
            else:
                logger.debug("OCI background update check: no updates available")
            leadership.loop_pass("oci-updater")
        except Exception as exc:
            leadership.loop_failed("oci-updater", exc)
            logger.warning("OCI background update check failed: %s", exc)


def _background_check_interval() -> int:
    """Return the background check interval from config."""
    try:
        return int(
            os.environ.get(
                "OCI_BACKGROUND_CHECK_INTERVAL_SECONDS",
                str(config.oci_background_check_interval_seconds),
            )
        )
    except Exception:
        return 900  # 15 minutes default


def start_background_updater() -> None:
    """Start the background update checker thread."""
    global _background_thread
    if _background_thread and _background_thread.is_alive():
        return

    _background_stop.clear()
    _background_thread = threading.Thread(
        target=_background_update_loop,
        name="oci-bg-updater",
        daemon=True,
    )
    _background_thread.start()
    logger.info(
        "OCI background updater started (interval: %d s)",
        _background_check_interval(),
    )


def stop_background_updater() -> None:
    """Stop the background update checker thread."""
    global _background_thread
    _background_stop.set()
    if _background_thread:
        _background_thread.join(timeout=10)
        _background_thread = None
    logger.info("OCI background updater stopped")


def clear_oci_cache(key: str | None = None) -> dict:
    """Clear OCI meta cache. If key is None, clear all cache.

    Returns a summary dict with cleared count.
    """
    if not OCI_META_CACHE_DIR.exists():
        return {"cleared": 0}

    if key:
        cache_file = _cache_path(key)
        if cache_file.exists():
            cache_file.unlink()
            return {"cleared": 1}
        return {"cleared": 0}
    else:
        count = sum(1 for f in OCI_META_CACHE_DIR.glob("*.json"))
        for f in OCI_META_CACHE_DIR.glob("*.json"):
            f.unlink(missing_ok=True)
        return {"cleared": count}


# ── Registry config ──────────────────────────────────────────────────────────


def _load_registries() -> list[dict]:
    """Load registries from registries.yaml. Returns empty list on missing/invalid file.

    Falls back to bundled spark_pulse/registries.yaml if user config doesn't exist.
    """
    user_config = REGISTRIES_CONFIG
    bundled_config = BUNDLED_REGISTRIES_CONFIG

    # Use user config if it exists, otherwise fall back to bundled default
    config_path = user_config if user_config.exists() else bundled_config

    if not config_path.exists():
        return []

    regs = _read_registries_file(config_path)
    if regs is not None:
        return regs

    # An unusable file yields no registries, and says so loudly.
    #
    # Falling back to the bundled defaults was the other candidate and is the
    # wrong one: an operator who configured only their own private registry
    # would then find a corrupted file had silently substituted the public
    # default, and recipes would start being pulled from somewhere they did
    # not choose. Doing nothing is the safe failure for a source list. What
    # was actually wrong here is that the failure was *silent* — and that the
    # torn write which caused it is no longer possible, because the write is
    # atomic now.
    logger.error(
        "%s exists but holds no usable registry list, so no registries are "
        "configured. Inspect or remove the file; a backup of a working list "
        "is the only way back to one.",
        config_path,
    )
    return []


def _read_registries_file(path: Path) -> list[dict] | None:
    """The registry list in ``path``, or None when the file is unusable.

    None means "this file did not tell us anything", and is deliberately
    distinct from ``[]``, which means "this file says there are none".
    """
    try:
        with open(path) as f:
            data = yaml.safe_load(f)
    except Exception as exc:
        logger.warning("Failed to load registries config %s: %s", path, exc)
        return None
    if not isinstance(data, dict) or not isinstance(data.get("registries"), list):
        return None
    return data["registries"]


def _save_registries(registries: list[dict]) -> None:
    """Persist registries list to registries.yaml, atomically.

    A plain ``open(path, "w")`` truncates before it writes, so a crash, a full
    disk or a power loss between those two moments leaves the operator's
    registry list empty or half-written — and YAML makes that worse rather
    than better, because a torn file usually still parses into a plausible
    wrong value instead of failing loudly.
    """
    write_text_atomic(
        REGISTRIES_CONFIG,
        yaml.dump({"registries": registries}, default_flow_style=False),
        mode=0o600,
        private_dir=True,
    )


def list_registries() -> list[dict]:
    """Return all configured registries with a connectivity probe."""
    regs = _load_registries()
    for r in regs:
        r["connected"] = test_registry_connection(r["name"])
    return regs


@library_store.synced(library_store.REGISTRIES)
def add_registry(registry: dict) -> dict:
    """Add a new registry. Returns the full registry dict."""
    regs = _load_registries()
    # Deduplicate by name
    regs = [r for r in regs if r["name"] != registry["name"]]
    regs.append(
        {
            "name": registry["name"],
            "url": registry["url"],
            "enabled": registry.get("enabled", True),
            "default": registry.get("default", False),
            "auth": registry.get("auth", {}),
        }
    )
    _save_registries(regs)
    return regs[-1]


@library_store.synced(library_store.REGISTRIES)
def remove_registry(name: str) -> bool:
    """Remove a registry by name. Returns True if found and removed."""
    regs = _load_registries()
    before = len(regs)
    regs = [r for r in regs if r["name"] != name]
    if len(regs) < before:
        _save_registries(regs)
        return True
    return False


@library_store.synced(library_store.REGISTRIES)
def update_registry(name: str, updates: dict) -> dict | None:
    """Update fields of an existing registry. Returns updated dict or None.

    ``auth`` is merged into the existing auth dict rather than replacing it
    wholesale: the browser never receives a stored secret back (see
    ``routers/oci.py``), so an edit that only changes the URL or the username
    must not be able to see, and therefore cannot resend, the token or
    password already on file. A partial ``auth`` update (e.g. just a new
    ``token``, or just a changed ``username``) keeps whatever it does not
    mention.
    """
    regs = _load_registries()
    for i, r in enumerate(regs):
        if r["name"] == name:
            auth_update = updates.pop("auth", None)
            regs[i].update(updates)
            if auth_update is not None:
                merged_auth = dict(regs[i].get("auth") or {})
                # A masked secret is what the router *returns*; it is never a
                # value to store. A client that reads a registry and writes it
                # back verbatim must keep the real credential, not replace it
                # with bullets — so masked values are dropped from the update.
                merged_auth.update(
                    {
                        k: v
                        for k, v in auth_update.items()
                        if not (k in _SECRET_AUTH_KEYS and _is_masked_secret(v))
                    }
                )
                regs[i]["auth"] = merged_auth
            _save_registries(regs)
            return regs[i]
    return None


#: Auth keys that hold a credential. Kept here, beside the merge that must
#: refuse a masked one, and mirrored by the router's masking of responses.
_SECRET_AUTH_KEYS = ("token", "password")
_MASK_CHAR = "•"


def _is_masked_secret(value: object) -> bool:
    """Whether ``value`` is the masked marker a response carries, not a secret."""
    return isinstance(value, str) and value.startswith(_MASK_CHAR)


def get_registry(name: str) -> dict | None:
    """Get a single registry by name."""
    for r in _load_registries():
        if r["name"] == name:
            return r
    return None


def get_default_registry() -> dict | None:
    """Return the default registry, or the first enabled one."""
    regs = _load_registries()
    for r in regs:
        if r.get("default"):
            return r
    for r in regs:
        if r.get("enabled", True):
            return r
    return regs[0] if regs else None


def test_registry_connection(name: str) -> bool:
    """Test connectivity to a registry using oras Python SDK."""
    reg = get_registry(name)
    if not reg:
        return False
    url = reg.get("url", "")
    if not url:
        return False
    try:
        _oras_list_tags(url, auth=reg.get("auth"))
        return True  # If we can list tags (even empty), registry is reachable
    except Exception as exc:
        logger.debug("Registry %s connection test failed: %s", name, exc)
        return False


# ── Auth helpers ─────────────────────────────────────────────────────────────


def _auth_headers(auth: dict | None) -> dict[str, str]:
    """Build Basic auth header from auth config."""
    if not auth:
        return {}
    if auth.get("type") == "token" and auth.get("token"):
        return {"Authorization": f"Bearer {auth['token']}"}
    if auth.get("type") == "username_password":
        import base64

        username = auth.get("username", "")
        password = auth.get("password", "")
        if auth.get("password_env"):
            password = os.environ.get(auth["password_env"], password)
        creds = base64.b64encode(f"{username}:{password}".encode()).decode()
        return {"Authorization": f"Basic {creds}"}
    return {}


# ── ORAS Python SDK wrapper ─────────────────────────────────────────────────


def _oras_client(auth: dict | None = None):
    """Create an oras client with optional auth."""
    import oras.client

    headers = _auth_headers(auth)
    client = oras.client.OrasClient()
    if headers.get("Authorization"):
        # Set auth header for token auth
        client.session.headers.update(headers)
    return client


def _oras_list_tags(url: str, auth: dict | None = None) -> list[str]:
    """List tags from an OCI registry using oras Python SDK."""
    client = _oras_client(auth)
    tags = client.get_tags(url)
    return tags or []


def _safe_layer_filename(raw: str, layer_digest: str) -> str:
    """Reduce a registry-supplied layer title to a name safe to join to a dir.

    Layer annotations come from a remote registry, so they can carry path
    separators (``../../.ssh/authorized_keys``) or be absolute. Anything that is
    not a plain file name is discarded in favour of a digest-derived name.
    """
    candidate = Path(raw.strip()).name if raw else ""
    if candidate in {"", ".", ".."} or "/" in candidate or "\\" in candidate:
        candidate = ""
    if not candidate:
        candidate = f"recipe-{(layer_digest or 'unknown')[:12]}.yaml"
    return candidate


def _oras_pull_to_layout(
    url: str, tag: str, layout_dir: Path, auth: dict | None = None
) -> None:
    """Pull recipe YAML files from an OCI index artifact.

    The artifact structure is:
      index (tagged) → manifests[] → recipe manifests → layers[] → YAML files

    The oras SDK's pull() only works for flat artifacts with direct layers,
    so we manually traverse the index and download each recipe's YAML layer.
    """
    layout_dir.mkdir(parents=True, exist_ok=True)
    client = _oras_client(auth)

    # Fetch the index manifest
    index = client.get_manifest(f"{url}:{tag}")
    write_text_atomic(
        layout_dir / LAYOUT_INDEX_DIGEST_FILE,
        index_digest(index.get("manifests", [])),
    )
    # The file each recipe has in the collection's repository, by the name it
    # is pulled under. The layer is titled for the recipe's display name, so
    # without this a recipe could not be asked for by its file name.
    paths: dict[str, str] = {}

    # Process each recipe manifest in the index
    for recipe_ref in index.get("manifests", []):
        recipe_digest = recipe_ref.get("digest", "")
        if not recipe_digest:
            continue

        # Fetch the recipe manifest by digest
        recipe_url = f"{url}@{recipe_digest}"
        try:
            recipe_manifest = client.get_manifest(recipe_url)
        except Exception as exc:
            logger.warning(
                "Failed to fetch recipe manifest %s: %s", recipe_digest[:16], exc
            )
            continue

        # Download each layer (YAML file) from the recipe manifest
        for layer in recipe_manifest.get("layers", []):
            layer_digest = layer.get("digest", "")
            layer_size = layer.get("size", 0)
            layer_annotations = layer.get("annotations", {})

            # Determine filename from annotations
            filename = layer_annotations.get("org.opencontainers.image.title", "")
            if not filename:
                # Use the recipe name annotation or digest
                recipe_name = layer_annotations.get("name", "")
                if recipe_name:
                    filename = f"{recipe_name}.yaml"
            # Annotations are registry-controlled: never let one escape layout_dir
            filename = _safe_layer_filename(filename, layer_digest)
            source_path = str(
                layer_annotations.get("path")
                or (recipe_ref.get("annotations") or {}).get("path")
                or ""
            )
            if source_path:
                paths[filename] = source_path

            # Download the layer content
            layer_path = layout_dir / filename
            try:
                client.download_blob(recipe_url, layer_digest, str(layer_path))
                logger.info("Pulled %s (%d bytes)", filename, layer_size)
            except Exception as exc:
                logger.warning(
                    "Failed to download layer %s: %s", layer_digest[:16], exc
                )

    # Rewritten (or removed) on every pull, so a file never keeps a path an
    # older pull gave it; a collection that publishes no paths leaves none.
    paths_file = layout_dir / LAYOUT_PATHS_FILE
    if paths:
        write_text_atomic(paths_file, json.dumps(paths, sort_keys=True))
    else:
        paths_file.unlink(missing_ok=True)


def _oras_fetch_manifest(url: str, tag: str, auth: dict | None = None) -> dict:
    """Fetch and parse an OCI manifest using oras Python SDK."""
    client = _oras_client(auth)
    return client.get_manifest(f"{url}:{tag}")


def _fetch_oci_index(url: str, tag: str, auth: dict | None = None) -> dict:
    """Fetch and parse an OCI index manifest using oras Python SDK."""
    return _oras_fetch_manifest(url, tag, auth=auth)


def _pull_oci_to_layout(
    url: str, tag: str, layout_dir: Path, auth: dict | None = None
) -> None:
    """Pull an OCI image to a local OCI layout directory using oras Python SDK."""
    layout_dir.mkdir(parents=True, exist_ok=True)
    _oras_pull_to_layout(url, tag, layout_dir, auth=auth)


def _extract_recipes_from_layout(layout_dir: Path, extract_dir: Path) -> list[dict]:
    """Extract recipe YAML files from an OCI layout directory.

    The oras Python SDK extracts layer files directly to layout_dir (flat structure),
    so we scan for YAML files there. Returns list of dicts with 'filename', 'content',
    'digest', 'size'.
    """
    extract_dir.mkdir(parents=True, exist_ok=True)
    extracted = []

    # Scan for YAML/YML files directly in layout_dir (flat structure from oras SDK)
    yaml_files = sorted(layout_dir.glob("*.yaml")) + sorted(layout_dir.glob("*.yml"))
    try:
        paths = json.loads((layout_dir / LAYOUT_PATHS_FILE).read_text())
        if not isinstance(paths, dict):
            paths = {}
    except (OSError, ValueError):
        paths = {}

    for yaml_path in yaml_files:
        try:
            content = yaml_path.read_text()
            digest = hashlib.sha256(content.encode()).hexdigest()
            size = len(content.encode())
            extracted.append(
                {
                    "filename": yaml_path.name,
                    "content": content,
                    "digest": f"sha256:{digest}",
                    "size": size,
                    "path": str(paths.get(yaml_path.name) or ""),
                }
            )
        except Exception as exc:
            logger.warning("Failed to read recipe %s: %s", yaml_path.name, exc)

    return extracted


# ── High-level operations ────────────────────────────────────────────────────


@dataclass
class CollectionInfo:
    name: str
    version: str
    description: str
    vendor: str
    license: str
    recipe_count: int
    digest: str
    registry: str
    display_version: str = ""  # Human-readable version from annotations


def list_collections(
    registry_name: str | None = None, version: str | None = None
) -> list[CollectionInfo]:
    """List all available recipe collections from one or more registries.

    Uses file-based cache to avoid repeated network calls. Cache TTL is
    configurable via config.oci_cache_ttl_seconds (default 5 minutes).
    """
    results = []
    registries = _load_registries()

    if registry_name:
        regs = [r for r in registries if r["name"] == registry_name]
        if not regs:
            raise ValueError(f"Registry '{registry_name}' not found")
        registries = regs

    for reg in registries:
        if not reg.get("enabled", True):
            continue
        url = reg.get("url", "")
        if not url:
            continue

        try:
            tags = _oras_list_tags(url, auth=reg.get("auth"))
            # Filter tags by version if specified
            if version:
                tags = [t for t in tags if t == version]
            elif version == "":
                tags = []  # Explicit empty version = no results

            for tag in tags:
                try:
                    cache_key = _cache_key(reg["name"], tag)
                    cached = _read_cache(cache_key)

                    if cached:
                        logger.debug("Cache hit for %s", cache_key)
                        annotations = cached.get("annotations", {})
                        index = cached.get("index", {})
                        display_ver = annotations.get("version", tag)
                        results.append(
                            CollectionInfo(
                                name=annotations.get("name", "unknown"),
                                version=tag,
                                description=annotations.get("description", ""),
                                vendor=annotations.get("vendor", ""),
                                license=annotations.get("license", ""),
                                recipe_count=len(index.get("manifests", [])),
                                digest=index.get("digest", tag),
                                registry=reg["name"],
                                display_version=display_ver,
                            )
                        )
                    else:
                        index = _fetch_oci_index(url, tag, auth=reg.get("auth"))
                        annotations = index.get("annotations", {})
                        # Prefer annotation version (e.g., "1.0.0") over raw tag (e.g., sha256:...)
                        display_ver = annotations.get("version", tag)
                        results.append(
                            CollectionInfo(
                                name=annotations.get("name", "unknown"),
                                version=tag,
                                description=annotations.get("description", ""),
                                vendor=annotations.get("vendor", ""),
                                license=annotations.get("license", ""),
                                recipe_count=len(index.get("manifests", [])),
                                digest=index.get("digest", tag),
                                registry=reg["name"],
                                display_version=display_ver,
                            )
                        )
                        # Write to cache
                        _write_cache(
                            cache_key, {"annotations": annotations, "index": index}
                        )
                except Exception as exc:
                    logger.debug("Failed to parse index %s:%s: %s", url, tag, exc)
                    continue
        except Exception as exc:
            logger.warning("Failed to list tags for registry %s: %s", reg["name"], exc)

    # Deduplicate by (name, registry), keeping only the latest version
    groups: dict[tuple[str, str], list[CollectionInfo]] = {}
    for col in results:
        key = (col.name, col.registry)
        groups.setdefault(key, []).append(col)

    def _version_key(v: str) -> tuple:
        """Convert version string to sortable tuple."""
        try:
            parts = v.split(".")
            return tuple(int(p) for p in parts)
        except ValueError:
            return (0,)

    deduplicated = []
    for key, cols in groups.items():
        latest = max(
            cols,
            key=lambda c: (
                _version_key(c.version) if c.version != "latest" else (0, 0, 0)
            ),
        )
        deduplicated.append(latest)

    return deduplicated


@dataclass
class CollectionRecipe:
    """Individual recipe info from a collection."""

    name: str
    description: str
    model: str
    container: str
    recipe_version: str
    solo_only: bool = False
    cluster_only: bool = False
    #: What the recipe serves (``recipe_schema.SERVES``). Chat when the
    #: collection does not say, which is every collection published before
    #: the field existed.
    serves: str = "chat"


def _annotation_flag(value: object) -> bool:
    """A boolean out of an OCI annotation, which is always a string.

    ``bool("false")`` is ``True``, which is how a collection publishing
    ``solo_only: "false"`` came to have every recipe read as solo-only.
    """
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes")
    return bool(value)


def _extract_recipe_from_layer(
    registry_url: str,
    entry: dict,
    tag: str,
    auth: dict | None = None,
) -> dict:
    """Extract recipe metadata from a layer blob when annotations are missing.

    Fetches the individual recipe manifest, gets the layer digest,
    downloads the YAML content, and parses it for metadata.
    """
    import oras.client

    client = oras.client.OrasClient()
    if auth:
        headers = _auth_headers(auth)
        if headers.get("Authorization"):
            client.session.headers.update(headers)

    # Get the digest for this recipe manifest
    digest = entry.get("digest", "")
    if not digest:
        raise ValueError("No digest found in manifest entry")

    # Fetch the individual recipe manifest
    manifest = client.get_manifest(f"{registry_url}@{digest}")

    # Get the layer containing the YAML
    layers = manifest.get("layers", [])
    if not layers:
        raise ValueError("No layers found in recipe manifest")

    layer = layers[0]
    layer_digest = layer.get("digest", "")
    if not layer_digest:
        raise ValueError("No layer digest found")

    # Download the layer blob using oras client
    try:
        response = client.get_blob(registry_url, layer_digest)
        response.raise_for_status()
        yaml_content = response.text
    except Exception as exc:
        logger.debug("Failed to fetch layer blob %s: %s", layer_digest, exc)
        raise

    # Parse YAML to extract metadata
    try:
        recipe_data = yaml.safe_load(yaml_content) or {}
    except yaml.YAMLError as exc:
        logger.debug("Failed to parse recipe YAML: %s", exc)
        raise

    # Extract fields from YAML
    name = recipe_data.get("name", digest.split(":")[-1])
    description = recipe_data.get("description", "")
    model = recipe_data.get("model", "")
    container = recipe_data.get("container", "")
    solo_only = bool(recipe_data.get("solo_only", False))
    cluster_only = bool(recipe_data.get("cluster_only", False))
    serves = str(recipe_data.get("serves") or "chat")

    return {
        "name": name,
        "description": description,
        "model": model,
        "container": container,
        "recipe_version": tag,
        "solo_only": solo_only,
        "cluster_only": cluster_only,
        "serves": serves,
    }


def list_collection_recipes(
    collection_name: str,
    registry_name: str | None = None,
    version: str | None = None,
) -> list[CollectionRecipe]:
    """List individual recipes in a collection.

    Pulls the OCI index and extracts recipe metadata from annotations.
    """
    results: list[CollectionRecipe] = []
    registries = _load_registries()

    if registry_name:
        regs = [r for r in registries if r["name"] == registry_name]
        if not regs:
            raise ValueError(f"Registry '{registry_name}' not found")
        registries = regs

    for reg in registries:
        if not reg.get("enabled", True):
            continue
        url = reg.get("url", "")
        if not url:
            continue

        try:
            tags = _oras_list_tags(url, auth=reg.get("auth"))
            if version:
                tags = [t for t in tags if t == version]
            elif version == "":
                tags = []

            for tag in tags:
                try:
                    index = _fetch_oci_index(url, tag, auth=reg.get("auth"))
                    annotations = index.get("annotations", {})
                    if annotations.get("name") != collection_name:
                        continue

                    # Extract recipe info from manifest entries
                    for entry in index.get("manifests", []):
                        layer_annotations = entry.get("annotations", {})

                        # If annotations are missing or minimal, try to extract from YAML layer
                        recipe_name = layer_annotations.get("name")
                        if not recipe_name:
                            recipe_name = entry.get("digest", "unknown")

                        # Check if we have meaningful annotations
                        has_annotations = any(
                            k in layer_annotations
                            for k in [
                                "name",
                                "model",
                                "container",
                                "description",
                                "org.opencontainers.image.description",
                                "recipe_version",
                            ]
                        )

                        if has_annotations:
                            # Use annotations directly
                            results.append(
                                CollectionRecipe(
                                    name=recipe_name,
                                    description=layer_annotations.get(
                                        "org.opencontainers.image.description", ""
                                    ),
                                    model=layer_annotations.get("model", ""),
                                    container=layer_annotations.get("container", ""),
                                    recipe_version=layer_annotations.get(
                                        "recipe_version", tag
                                    ),
                                    solo_only=_annotation_flag(
                                        layer_annotations.get("solo_only", False)
                                    ),
                                    cluster_only=_annotation_flag(
                                        layer_annotations.get("cluster_only", False)
                                    ),
                                    serves=str(
                                        layer_annotations.get("serves") or "chat"
                                    ),
                                )
                            )
                        else:
                            # Annotations missing — fetch layer YAML to extract metadata
                            try:
                                recipe_info = _extract_recipe_from_layer(
                                    url, entry, tag, auth=reg.get("auth")
                                )
                                results.append(CollectionRecipe(**recipe_info))
                            except Exception as exc:
                                logger.debug(
                                    "Failed to extract recipe from layer for %s:%s: %s",
                                    collection_name,
                                    tag,
                                    exc,
                                )
                                # Fallback: use digest as name, empty other fields
                                results.append(
                                    CollectionRecipe(
                                        name=recipe_name,
                                        description="",
                                        model="",
                                        container="",
                                        recipe_version=tag,
                                        solo_only=False,
                                        cluster_only=False,
                                    )
                                )
                except Exception as exc:
                    logger.debug(
                        "Failed to parse index for %s:%s: %s", collection_name, tag, exc
                    )
                    continue
        except Exception as exc:
            logger.warning("Failed to list tags for registry %s: %s", reg["name"], exc)

    return results


def _attach_index_digest(recipes: list[dict], layout_dir: Path) -> list[dict]:
    """Stamp each pulled recipe with the digest of the collection it came from."""
    try:
        digest = (layout_dir / LAYOUT_INDEX_DIGEST_FILE).read_text().strip()
    except OSError:
        digest = ""
    for recipe in recipes:
        recipe["collection_digest"] = digest
    return recipes


def _fetch_collection(
    name: str,
    version: str,
    registry_name: str | None,
    dry_run: bool = False,
) -> tuple[dict, list[dict]] | None:
    """Find a collection in its registry and pull it: ``(registry, recipes)``,
    or ``None`` for a dry run. The network part of an install; no lock."""
    # Find the registry
    if registry_name:
        reg = get_registry(registry_name)
        if not reg:
            raise ValueError(f"Registry '{registry_name}' not found")
    else:
        reg = get_default_registry()
        if not reg:
            raise ValueError("No registries configured")

    url = reg["url"]
    auth = reg.get("auth")

    # Verify collection exists
    collections = list_collections(registry_name=reg["name"])
    matching = [c for c in collections if c.name == name and c.version == version]
    if not matching:
        raise ValueError(
            f"Collection '{name}:{version}' not found in registry '{reg['name']}'"
        )

    if dry_run:
        logger.info("DRY RUN: Would install %s:%s from %s", name, version, reg["name"])
        return None

    # Pull to OCI layout
    cache_dir = OCI_CACHE_DIR / reg["name"] / name / version
    extract_dir = cache_dir / "extracted"

    try:
        _pull_oci_to_layout(url, version, cache_dir, auth=auth)
    except Exception as exc:
        raise RuntimeError(f"Failed to pull OCI image: {exc}")

    # Extract recipes
    recipes = _attach_index_digest(
        _extract_recipes_from_layout(cache_dir, extract_dir), cache_dir
    )
    if not recipes:
        raise RuntimeError("No recipe files found in collection")
    return reg, recipes


def install_collection(
    name: str,
    version: str,
    registry_name: str | None = None,
    dry_run: bool = False,
) -> list[str]:
    """Install a recipe collection from an OCI registry.

    Returns list of installed recipe filenames.
    """
    fetched = _fetch_collection(name, version, registry_name, dry_run)
    if fetched is None:
        return []
    reg, recipes = fetched
    # The pull above is the network part and holds no lock; the writes do.
    with library_store.syncing(library_store.OCI_RECIPES):
        installed = _write_collection(reg, name, version, recipes)

    logger.info("Installed %d recipes from %s:%s", len(installed), name, version)
    return installed


def _write_collection(
    reg: dict, name: str, version: str, recipes: list[dict]
) -> list[str]:
    """Write a pulled collection's recipes. Runs inside the kind's lock."""
    RECIPES_DIR.mkdir(parents=True, exist_ok=True)
    # Before writing anything: a recipe already installed under a name from
    # before the slug rule is renamed to the name this install would give it,
    # so the install updates that file rather than leaving a second copy of
    # the same recipe under two ids.
    normalize_installed_recipe_names()
    installed = []

    for recipe in recipes:
        filename = _installed_filename(recipe["filename"])
        dest = RECIPES_DIR / filename

        # Check for local modifications
        if dest.exists():
            try:
                with open(dest) as f:
                    existing = f.read()
                if existing != recipe["content"]:
                    logger.warning(
                        "Local modifications detected for %s — overwriting", filename
                    )
            except OSError:
                pass

        write_text_atomic(dest, recipe["content"])

        # Create metadata sidecar
        _write_recipe_meta(
            filename,
            reg["name"],
            name,
            version,
            recipe["digest"],
            display_name=_declared_name(recipe["content"]),
            collection_digest=recipe.get("collection_digest", ""),
        )
        installed.append(filename)

    return installed


def _layout_names(recipe: dict) -> list[str]:
    """Every name a pulled recipe answers to, slugged: the file it was pulled
    as (titled for its display name), the ``name:`` it declares, and — when
    the collection publishes it — its file in the repository, both as the
    bare file stem and as the artifact name (directories joined by ``-``)."""
    names = [
        recipe_slug(recipe["filename"]),
        recipe_slug(_declared_name(recipe["content"])),
    ]
    path = str(recipe.get("path") or "")
    if path:
        names.append(recipe_slug(path.rsplit("/", 1)[-1]))
        names.append(recipe_slug(path.replace("/", "-")))
    return [n for n in names if n]


def _find_in_layout(recipes: list[dict], recipe_name: str) -> dict | None:
    """The pulled recipe a name refers to, or ``None`` when none does.

    A recipe is asked for by the name a collection listing shows (its display
    name, the stem it is pulled under), by the ``name:`` the file declares, or
    by its file in the collection's repository (``clef-flash.yaml``), which
    is what the repository and its README call it; all are compared slugged.
    A name that fits two different recipes is not guessed at: ``ValueError``
    names the candidates, the same as a name that fits none names the near
    ones, so the caller can pick.
    """
    wanted = recipe_slug(recipe_name)
    if not wanted:
        return None
    # The pulled filename first: it is what a listing hands back, and it is
    # unique within a pull.
    for r in recipes:
        if recipe_slug(r["filename"]) == wanted:
            return r
    matches = [r for r in recipes if wanted in _layout_names(r)]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise ValueError(
            f"'{recipe_name}' matches {len(matches)} recipes in the collection: "
            + ", ".join(sorted(_recipe_stem(r["filename"]) for r in matches))
            + "; ask for one by its listed name"
        )
    return None


def _near_names(recipes: list[dict], recipe_name: str, limit: int = 5) -> list[str]:
    """Listed names of the recipes whose names contain the one asked for."""
    wanted = recipe_slug(recipe_name)
    if not wanted:
        return []
    near = [
        _recipe_stem(r["filename"])
        for r in recipes
        if any(wanted in n or n in wanted for n in _layout_names(r))
    ]
    return sorted(near)[:limit]


def _fetch_recipe(
    collection_name: str,
    recipe_name: str,
    version: str,
    registry_name: str | None,
) -> tuple[dict, dict]:
    """Pull a collection and find one recipe in it: ``(registry, recipe)``.
    The network part of an install; it holds no lock."""
    # Find the registry
    if registry_name:
        reg = get_registry(registry_name)
        if not reg:
            raise ValueError(f"Registry '{registry_name}' not found")
    else:
        reg = get_default_registry()
        if not reg:
            raise ValueError("No registries configured")

    url = reg["url"]
    auth = reg.get("auth")

    # Pull to OCI layout
    cache_dir = OCI_CACHE_DIR / reg["name"] / collection_name / version
    extract_dir = cache_dir / "extracted"

    try:
        _pull_oci_to_layout(url, version, cache_dir, auth=auth)
    except Exception as exc:
        raise RuntimeError(f"Failed to pull OCI image: {exc}")

    # Extract recipes and find the target
    recipes = _attach_index_digest(
        _extract_recipes_from_layout(cache_dir, extract_dir), cache_dir
    )
    target = _find_in_layout(recipes, recipe_name)

    if not target:
        near = _near_names(recipes, recipe_name)
        hint = f"; did you mean: {', '.join(near)}" if near else ""
        raise ValueError(
            f"Recipe '{recipe_name}' not found in collection "
            f"'{collection_name}' {version}{hint}"
        )
    return reg, target


def install_oci_recipe(
    collection_name: str,
    recipe_name: str,
    version: str,
    registry_name: str | None = None,
    overwrite: bool = False,
) -> dict:
    """Install a single recipe from a collection.

    Returns dict with 'success', 'recipe', 'action' (installed/updated/skipped).
    """
    if not version:
        # No version used to be pulled as the tag "", which the registry
        # refused in words about references. The newest one is what a caller
        # who named none means.
        version = _latest_collection(collection_name, registry_name).version
    reg, target = _fetch_recipe(collection_name, recipe_name, version, registry_name)
    with library_store.syncing(library_store.OCI_RECIPES):
        return _write_recipe(
            reg, target, collection_name, recipe_name, version, overwrite
        )


def _write_recipe(
    reg: dict,
    target: dict,
    collection_name: str,
    recipe_name: str,
    version: str,
    overwrite: bool,
) -> dict:
    """Write one pulled recipe. Runs inside the kind's lock, so what is on
    disk is read here, after the fetch, and not before it."""
    # Check if already installed. The sweep first, for the same reason the
    # collection install runs it: update the file this recipe is already in.
    RECIPES_DIR.mkdir(parents=True, exist_ok=True)
    normalize_installed_recipe_names()
    filename = _installed_filename(target["filename"])
    dest = RECIPES_DIR / filename
    action = "installed"

    if dest.exists() and not overwrite:
        try:
            with open(dest) as f:
                existing = f.read()
            if existing == target["content"]:
                return {
                    "success": True,
                    "recipe": recipe_name,
                    "recipe_id": installed_recipe_id(filename),
                    "action": "up_to_date",
                }
            else:
                action = "updated"
                logger.info(
                    "Local modifications detected for %s — overwriting",
                    filename,
                )
        except OSError:
            action = "updated"

    # Install/update the recipe
    write_text_atomic(dest, target["content"])

    # Update metadata
    _write_recipe_meta(
        filename,
        reg["name"],
        collection_name,
        version,
        target["digest"],
        display_name=_declared_name(target["content"]) or _recipe_stem(recipe_name),
        collection_digest=target.get("collection_digest", ""),
    )

    logger.info(
        "%s recipe %s from %s:%s",
        action.capitalize(),
        recipe_name,
        collection_name,
        version,
    )
    # ``recipe`` is what the caller asked for; ``recipe_id`` is what it is now
    # called everywhere else — the id a deploy, a customization and an MCP tool
    # name it by. They differ whenever a collection's display name is not a
    # slug, which is the whole of this.
    return {
        "success": True,
        "recipe": recipe_name,
        "recipe_id": installed_recipe_id(filename),
        "action": action,
    }


def update_oci_recipe(
    recipe_name: str,
    collection_name: str,
    version: str | None = None,
    registry_name: str | None = None,
) -> dict:
    """Update an existing OCI-installed recipe to the latest version.

    Returns dict with 'success', 'recipe', 'action' (updated/skipped).
    """
    # The defaults come from the sidecar, so read it from the current rows:
    # pull the kind first, then fetch with no lock held.
    with library_store.pulling(library_store.OCI_RECIPES):
        meta = get_oci_meta(recipe_name)
    if not meta:
        raise ValueError(f"Recipe '{recipe_name}' is not an OCI-installed recipe")

    # Use existing metadata if version not specified
    defaulted = version is None or registry_name is None
    if version is None:
        version = meta.version
    if registry_name is None:
        registry_name = meta.source

    reg, target = _fetch_recipe(collection_name, recipe_name, version, registry_name)
    with library_store.syncing(library_store.OCI_RECIPES):
        # What the fetch was decided from may have changed while it ran: the
        # recipe uninstalled, or moved to another version or registry.
        now = get_oci_meta(recipe_name)
        if not now:
            raise ValueError(f"Recipe '{recipe_name}' is not an OCI-installed recipe")
        if defaulted and (now.version, now.source) != (meta.version, meta.source):
            raise ValueError(
                f"Recipe '{recipe_name}' changed while it was being fetched; "
                "update it again"
            )
        return _write_recipe(
            reg, target, collection_name, recipe_name, version, overwrite=True
        )


@library_store.synced(library_store.OCI_RECIPES)
def uninstall_oci_recipe(recipe_name: str) -> dict:
    """Uninstall an OCI-installed recipe.

    Removes the recipe YAML file and its .meta file.
    Returns dict with 'success', 'recipe', 'action' (uninstalled/not_found).
    """
    meta = get_oci_meta(recipe_name)
    if not meta:
        return {"success": False, "recipe": recipe_name, "action": "not_found"}

    recipe_file = _recipe_path(meta.name)
    meta_file = _meta_path(meta.name)

    # Remove files
    removed = []
    if recipe_file.exists():
        recipe_file.unlink()
        removed.append(str(recipe_file))
    if meta_file.exists():
        meta_file.unlink()
        removed.append(str(meta_file))

    logger.info(
        "Uninstalled OCI recipe %s (removed %d file(s))", recipe_name, len(removed)
    )
    return {
        "success": True,
        "recipe": recipe_name,
        "action": "uninstalled",
        "removed": removed,
    }


@dataclass
class UpdateInfo:
    collection: str
    current_version: str
    latest_version: str
    current_digest: str
    latest_digest: str
    local_changes: bool
    added_recipes: list[str] = field(default_factory=list)
    modified_recipes: list[str] = field(default_factory=list)


def check_updates(
    collection: str | None = None,
    registry: str | None = None,
) -> list[UpdateInfo]:
    """Check for available updates for installed OCI recipes.

    Returns list of UpdateInfo objects describing available updates.
    """
    updates = []
    oci_recipes = list_oci_recipes()

    # Group by (collection, registry)
    groups: dict[tuple[str, str], list[RecipeMeta]] = {}
    for meta in oci_recipes:
        key = (meta.collection, meta.source)
        groups.setdefault(key, []).append(meta)

    for (coll_name, reg_name), metas in groups.items():
        if collection and coll_name != collection:
            continue
        if registry and reg_name != registry:
            continue

        # Get latest version from registry
        try:
            collections = list_collections(registry_name=reg_name)
            latest = [c for c in collections if c.name == coll_name]
            if not latest:
                continue
            # Sort by version string (simple comparison)
            latest.sort(key=lambda c: c.version, reverse=True)
            latest_info = latest[0]
        except Exception as exc:
            logger.warning("Failed to check registry for %s: %s", coll_name, exc)
            continue

        current_version = metas[0].version if metas else ""
        if current_version == latest_info.version:
            continue  # Already up to date

        # Check for local modifications
        has_local_changes = any(m.local_changes for m in metas)

        # We'd need to know what recipes are in the latest version
        # For now, just report version difference
        updates.append(
            UpdateInfo(
                collection=coll_name,
                current_version=current_version,
                latest_version=latest_info.version,
                current_digest=metas[0].digest if metas else "",
                latest_digest=latest_info.digest,
                local_changes=has_local_changes,
            )
        )

    return updates


@dataclass
class RecipeMeta:
    name: str
    source: str  # registry name
    collection: str
    version: str
    digest: str
    installed_at: str
    updated_at: str
    local_changes: bool
    #: The digest of the collection this was installed from; empty for an
    #: install from before it was recorded.
    collection_digest: str = ""
    #: The recipe's own ``name:`` — what a collection listing calls it, and
    #: what an id minted before the slug rule was made of. Recorded so a
    #: display name still finds the file it was installed as.
    display_name: str = ""
    #: Every stem this recipe has been on disk under, oldest first. Written by
    #: :func:`normalize_installed_recipe_names` when it renames one.
    previous_names: list[str] = field(default_factory=list)


# ── Recipe ids are slugs ─────────────────────────────────────────────────────

#: Everything a recipe file's stem — and so its ``oci-`` id — may carry.
#:
#: A collection names its recipes for people: ``Bonsai-2-27B (ternary,
#: llama.cpp)``. Installing that verbatim made the recipe id
#: ``oci-Bonsai-2-27B (ternary, llama.cpp)``, which then travelled in a URL
#: (``/api/recipes/customize/{id}``), in every deployment record that deployed
#: it, and through the MCP tools. The other two sources have never had this
#: problem because they are named by their file stem — ``bundled/qwen3.8-27b``,
#: ``custom-my-recipe`` — and this is that same rule, written down.
#:
#: The dot survives because recipe names carry version numbers and
#: ``qwen3.8-27b`` is a stem this project has always used: re-spelling it would
#: churn an id that was never the problem.
_SLUG_DISALLOWED = re.compile(r"[^a-z0-9._-]+")
_SLUG_RUNS = re.compile(r"-{2,}")


def recipe_slug(recipe_name: str) -> str:
    """The file stem an install writes, and so the id the recipe answers to.

    Lowercase; every run of anything outside ``a-z0-9._-`` becomes one dash.
    Idempotent — ``recipe_slug(recipe_slug(x)) == recipe_slug(x)`` — which is
    what lets the rename sweep below be run on every listing.
    """
    stem = _recipe_stem(recipe_name).lower()
    slug = _SLUG_RUNS.sub("-", _SLUG_DISALLOWED.sub("-", stem)).strip("-.")
    return slug


def _installed_filename(recipe_filename: str) -> str:
    """The name an install writes ``recipe_filename`` under, extension kept.

    A collection may ship ``.yml`` and that extension is preserved on disk, so
    only the stem is rewritten.
    """
    suffix = ".yml" if str(recipe_filename).endswith(".yml") else ".yaml"
    slug = recipe_slug(recipe_filename)
    return f"{slug or _recipe_stem(recipe_filename)}{suffix}"


def installed_recipe_id(recipe_filename: str) -> str:
    """The recipe id an installed file answers to.

    One definition, imported from the module that owns the prefix, so the id
    the OCI code reports and the id the listing mints cannot drift apart.
    """
    from spark_pulse.tools.recipe_sources import OCI_PREFIX

    return f"{OCI_PREFIX}{_recipe_stem(recipe_filename)}"


def _sidecar_stems() -> list[tuple[str, dict]]:
    """``(stem, raw sidecar)`` for every metadata file, cheaply.

    Read directly rather than through :func:`_read_recipe_meta`, which resolves
    a name through *this* — the scan is the fallback in that resolution, so it
    must not re-enter it.
    """
    if not RECIPES_DIR.is_dir():
        return []
    out: list[tuple[str, dict]] = []
    for meta_file in sorted(RECIPES_DIR.glob("*.meta")):
        try:
            with open(meta_file) as handle:
                data = yaml.safe_load(handle) or {}
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        out.append((_recipe_stem(meta_file.stem), data))
    return out


def _blocked_by(source: Path, target: Path) -> bool:
    """Is a *different* file already sitting at ``target``?

    Not just ``target.exists()``: on a case-insensitive filesystem that
    answers yes for the same file under another spelling, which is the very
    rename being asked for.
    """
    if not target.exists():
        return False
    try:
        return not source.samefile(target)
    except OSError:  # pragma: no cover - a path we cannot stat
        return True


def _installed_stems() -> dict[str, str]:
    """``{stem: suffix}`` for every recipe file in the directory.

    The directory is *listed* rather than probed with ``exists()`` because a
    case-insensitive filesystem answers yes to ``Gemma4-26B-A4B.yaml`` when
    what is there is ``gemma4-26b-a4b.yaml`` — and then the stem that came back
    would be the one asked for rather than the one on disk, which is the id.
    macOS is that filesystem; the Sparks are not. A rule that holds on one of
    them is not a rule.
    """
    if not RECIPES_DIR.is_dir():
        return {}
    out: dict[str, str] = {}
    for path in sorted(RECIPES_DIR.iterdir()):
        if not path.is_file() or path.name.startswith("."):
            continue
        if path.suffix.lower() not in {".yaml", ".yml"}:
            continue
        out.setdefault(path.stem, path.suffix)
    return out


def _installed_stem(recipe_name: str) -> str:
    """The stem the named recipe actually has on disk.

    Four answers, in order, and the order is the point. The literal name wins
    when a file is there under it — a recipe installed before the slug rule
    that nothing has listed since is still that file. Then the slug, which is
    what every install writes. Then the sidecars, because a collection's
    display name and its artifact's file name are two different strings and
    only the sidecar knows they are one recipe (the Uninstall button in the
    browse drawer sends the first; the file is named the second). Failing all
    of that, the slug: a caller asking where a recipe *would* go gets the name
    it would be given.
    """
    stem = _recipe_stem(recipe_name)
    on_disk = _installed_stems()
    for candidate in (stem, recipe_slug(stem)):
        if candidate and candidate in on_disk:
            return candidate

    wanted = recipe_slug(stem)
    if wanted:
        for sidecar_stem, data in _sidecar_stems():
            names = [data.get("display_name", "")]
            names.extend(data.get("previous_names") or [])
            if any(name and recipe_slug(name) == wanted for name in names):
                return sidecar_stem
    return wanted or stem


def former_stems(recipe_name: str) -> list[str]:
    """Every stem the named recipe has been known by, newest name aside.

    The sidecar is the record: its ``display_name`` is what a collection calls
    the recipe and what an id minted before the slug rule was made of, and
    ``previous_names`` is what the rename sweep found on disk. An id built from
    either one is an id somebody's deployment record or customization may still
    be holding.
    """
    stem = _installed_stem(recipe_name)
    meta_file = RECIPES_DIR / f"{stem}.yaml.meta"
    if not meta_file.exists():
        return []
    try:
        with open(meta_file) as handle:
            data = yaml.safe_load(handle) or {}
    except Exception:
        return []
    if not isinstance(data, dict):
        return []
    out: list[str] = []
    for name in [data.get("display_name", ""), *(data.get("previous_names") or [])]:
        name = str(name or "").strip()
        if name and name != stem and name not in out:
            out.append(name)
    return out


def _rename_pending() -> bool:
    """Whether the sweep has anything to do: a stem that is not a slug and whose
    slug is free. Read-only, so a listing that finds nothing takes no lock."""
    if not RECIPES_DIR.is_dir():
        return False
    on_disk = _installed_stems()
    return any(
        (slug := recipe_slug(stem)) and slug != stem and slug not in on_disk
        for stem in on_disk
    )


def _rows_rename_pending() -> bool:
    """Whether the shared rows hold a recipe stem that is not a slug (HA)."""
    try:
        paths = library_store.row_paths(library_store.OCI_RECIPES)
    except Exception as exc:  # noqa: BLE001 - a database that is down has no work
        logger.warning("could not read the shared recipe rows: %s", exc)
        return False
    stems: set[str] = set()
    for name in paths:
        if "/" in name or name.startswith("."):
            continue
        stem, dot, suffix = name.rpartition(".")
        if dot and suffix.lower() in {"yaml", "yml"}:
            stems.add(stem)
    # The sweep's own collision rule: a stem whose slug is taken is left alone.
    return any(
        (slug := recipe_slug(stem)) and slug != stem and slug not in stems
        for stem in stems
    )


def normalize_installed_recipe_names(*, sync: bool = True) -> list[tuple[str, str]]:
    """Rename any installed recipe whose stem is not a slug. Idempotent.

    The one compatibility path this change keeps, and it is kept because the
    files are somebody's: a recipe installed before the slug rule sits in
    ``~/.config/spark-pulse/recipes`` under the name it was given, and the
    deployment records that deployed it name it that way too. Renaming it once,
    the first time anything lists the directory, is what makes *one* id true
    rather than two; :func:`spark_pulse.tools.recipe_sources.resolve_recipe`
    and :func:`spark_pulse.tools.custom_recipes.get_customized_recipe` are what
    keep the old one resolving afterwards.

    Nothing is ever overwritten: a stem whose slug is already taken by another
    file is left exactly where it is, because two recipes are not one recipe.

    Returns the ``(old id, new id)`` pairs it renamed, for the log and the
    tests; the sweep is otherwise silent and safe to call on every listing.

    A sweep that renames something runs inside the library store's lock, so the
    renamed files and sidecars are pushed to the shared rows; one that changes
    nothing takes no lock and pushes nothing. ``sync=False`` is for the
    one-time import, which is itself what puts the files into the rows.
    """
    if not RECIPES_DIR.is_dir():
        return []
    if not sync:
        return _sweep_names()
    if library_store.frame_blocks(library_store.OCI_RECIPES):
        # Inside another kind's frame that sorts after this one: taking it now
        # would break the lock order. The next listing does the sweep.
        logger.debug("recipe name sweep deferred: another kind's frame is open")
        return []
    if not cluster.ha_mode():
        return _sweep_names() if _rename_pending() else []
    # In HA the rows may hold a stem this replica's files do not, so the rows
    # are read too; the lock and the pull are taken only when either side has
    # a rename pending, and what is renamed is decided inside it.
    if not _rename_pending() and not _rows_rename_pending():
        return []
    with library_store.syncing(library_store.OCI_RECIPES):
        return _sweep_names()


def _sweep_names() -> list[tuple[str, str]]:
    on_disk = _installed_stems()
    renamed: list[tuple[str, str]] = []
    for stem, suffix in sorted(on_disk.items()):
        slug = recipe_slug(stem)
        if not slug or slug == stem:
            continue
        if slug in on_disk:
            logger.warning(
                "Not renaming %s%s to %s%s: a different recipe is already there",
                stem,
                suffix,
                slug,
                suffix,
            )
            continue
        path = RECIPES_DIR / f"{stem}{suffix}"
        target = RECIPES_DIR / f"{slug}{suffix}"
        try:
            path.rename(target)
        except OSError as exc:
            logger.warning("Could not rename %s to %s: %s", path.name, target.name, exc)
            continue
        on_disk[slug] = suffix

        old_meta = RECIPES_DIR / f"{stem}.yaml.meta"
        new_meta = RECIPES_DIR / f"{slug}.yaml.meta"
        if old_meta.exists() and not _blocked_by(old_meta, new_meta):
            try:
                old_meta.rename(new_meta)
            except OSError as exc:
                logger.warning("Could not rename %s: %s", old_meta.name, exc)
        _record_previous_name(new_meta, stem)
        logger.info("Renamed OCI recipe %s to %s", path.name, target.name)
        renamed.append((installed_recipe_id(stem), installed_recipe_id(slug)))
    return renamed


def _record_previous_name(meta_path: Path, stem: str) -> None:
    """Append ``stem`` to a sidecar's ``previous_names``, if there is a sidecar.

    A recipe with no sidecar — one an operator dropped into the directory by
    hand — keeps resolving through its own ``name:``, which is the other half
    of the alias and needs nothing written down.
    """
    if not meta_path.exists():
        return
    try:
        with open(meta_path) as handle:
            data = yaml.safe_load(handle) or {}
        if not isinstance(data, dict):
            return
        previous = [str(n) for n in (data.get("previous_names") or [])]
        if stem in previous:
            return
        previous.append(stem)
        data["previous_names"] = previous
        write_text_atomic(meta_path, yaml.dump(data, default_flow_style=False))
    except Exception as exc:  # pragma: no cover - a sidecar we cannot rewrite
        logger.debug("Could not record the previous name of %s: %s", stem, exc)


def _declared_name(content: str) -> str:
    """The ``name:`` a recipe file declares, or an empty string."""
    try:
        data = yaml.safe_load(content) or {}
    except Exception:
        return ""
    return str(data.get("name", "")).strip() if isinstance(data, dict) else ""


def _recipe_stem(recipe_name: str) -> str:
    """The recipe's name without its extension, whether or not it had one.

    ``Path.suffix`` cannot be used for this. Recipe names carry version
    numbers — ``GLM-4.7-Flash-AWQ``, ``Qwen3.8-27B`` — and Python reads
    ``.7-Flash-AWQ`` as an extension, so a name that came from a collection
    listing resolved to a metadata file that has never existed. That is why
    uninstalling from the browse drawer answered "not found" while the same
    recipe uninstalled fine from the installed list, which passes the name
    *with* ``.yaml``.
    """
    name = str(recipe_name).strip()
    for suffix in (".yaml", ".yml"):
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return name


def _meta_path(recipe_filename: str) -> Path:
    """Where the metadata for a recipe lives.

    Always ``<stem>.yaml.meta``, which is what every install has written —
    with the stem resolved by :func:`_installed_stem`, so a name that is not
    the one on disk (a display name, or one from before the slug rule) finds
    the sidecar that is.
    """
    return RECIPES_DIR / f"{_installed_stem(recipe_filename)}.yaml.meta"


def _recipe_path(recipe_name: str) -> Path:
    """The recipe file itself.

    ``.yaml`` is what an install writes, but a collection may ship ``.yml`` and
    that extension is kept on disk, so the one that exists wins. The ``.yaml``
    form is the answer when neither does — a caller asking where a recipe
    *would* go gets the name it would be given.
    """
    stem = _installed_stem(recipe_name)
    for suffix in (".yaml", ".yml"):
        candidate = RECIPES_DIR / f"{stem}{suffix}"
        if candidate.exists():
            return candidate
    return RECIPES_DIR / f"{stem}.yaml"


def _write_recipe_meta(
    recipe_filename: str,
    source: str,
    collection: str,
    version: str,
    digest: str,
    display_name: str = "",
    collection_digest: str = "",
) -> None:
    """Write (or update) a recipe's metadata sidecar file."""
    meta_path = _meta_path(recipe_filename)
    now = datetime.now(timezone.utc).isoformat()

    existing = {}
    if meta_path.exists():
        try:
            with open(meta_path) as f:
                existing = yaml.safe_load(f) or {}
        except Exception:
            existing = {}

    meta = {
        "source": source,
        "collection": collection,
        "version": version,
        "digest": digest,
        # The collection's own digest at install (:func:`index_digest`).
        "collection_digest": collection_digest or existing.get("collection_digest", ""),
        "installed_at": existing.get("installed_at", now),
        "updated_at": now,
        "local_changes": existing.get("local_changes", False),
        # What the collection calls this recipe, and every stem it has been on
        # disk under: the two halves of the alias that keeps an id minted
        # before the slug rule resolving. Carried forward rather than rebuilt,
        # because an update writes this file again and losing them here would
        # lose the only record that the rename happened.
        "display_name": display_name or existing.get("display_name", ""),
        "previous_names": list(existing.get("previous_names") or []),
    }

    meta_path.parent.mkdir(parents=True, exist_ok=True)
    write_text_atomic(meta_path, yaml.dump(meta, default_flow_style=False))


def _read_recipe_meta(recipe_filename: str) -> RecipeMeta | None:
    """Read metadata for a recipe. Returns None if no metadata exists."""
    meta_path = _meta_path(recipe_filename)
    if not meta_path.exists():
        return None

    try:
        with open(meta_path) as f:
            data = yaml.safe_load(f) or {}
    except Exception:
        return None

    # Check if the recipe file has local modifications
    recipe_file = _recipe_path(recipe_filename)
    local_changes = False
    if recipe_file.exists():
        try:
            with open(recipe_file) as f:
                content = f.read()
            # Compare with the recorded digest. Stored digests are written as
            # "sha256:<hex>", so strip the algorithm prefix before comparing.
            content_hash = hashlib.sha256(content.encode()).hexdigest()
            recorded = (data.get("digest") or "").split(":")[-1]
            if not recorded or content_hash != recorded:
                local_changes = True
        except OSError:
            pass

    return RecipeMeta(
        # The stem on disk, not the one asked for: a display name resolves to
        # the file it was installed as, and the installed list must name the
        # file, because that name is the recipe's id.
        name=f"{_installed_stem(recipe_filename)}.yaml",
        source=data.get("source", ""),
        collection=data.get("collection", ""),
        version=data.get("version", ""),
        digest=data.get("digest", ""),
        collection_digest=str(data.get("collection_digest", "") or ""),
        installed_at=data.get("installed_at", ""),
        updated_at=data.get("updated_at", ""),
        local_changes=local_changes,
        display_name=str(data.get("display_name", "") or ""),
        previous_names=[str(n) for n in (data.get("previous_names") or [])],
    )


def list_oci_recipes() -> list[RecipeMeta]:
    """List all recipes that were installed from OCI collections."""
    normalize_installed_recipe_names()
    if not RECIPES_DIR.is_dir():
        return []

    result = []
    for meta_file in sorted(RECIPES_DIR.glob("*.meta")):
        # Derive the recipe filename from the meta filename
        base = meta_file.stem  # e.g. "qwen3-8b.yaml"
        recipe_filename = f"{base}.yaml" if not base.endswith(".yaml") else base
        meta = _read_recipe_meta(recipe_filename)
        if meta:
            result.append(meta)

    return result


def get_oci_meta(recipe_name: str) -> RecipeMeta | None:
    """Get metadata for a specific recipe."""
    return _read_recipe_meta(recipe_name)


def apply_updates(
    updates: list[dict],
    overwrite_local: bool = False,
) -> list[dict]:
    """Apply a list of updates.

    Each update dict has: collection, target_version, registry.
    Returns list of result dicts with success/error info.
    """
    # Every collection is fetched first, with no lock held; then one lock for
    # all the writes, so the kind is pulled once and pushed once.
    fetched: list[tuple[int, str, dict, list[dict], str]] = []
    results: list[dict | None] = [None] * len(updates)
    for i, upd in enumerate(updates):
        coll = upd["collection"]
        version = upd["target_version"]
        try:
            got = _fetch_collection(coll, version, upd.get("registry"))
            assert got is not None
            fetched.append((i, coll, got[0], got[1], version))
        except Exception as exc:
            results[i] = {"collection": coll, "success": False, "error": str(exc)}

    if fetched:
        with library_store.syncing(library_store.OCI_RECIPES):
            for i, coll, reg, recipes, version in fetched:
                before = library_store.checkpoint(library_store.OCI_RECIPES)
                try:
                    installed = _write_collection(reg, coll, version, recipes)
                    results[i] = {
                        "collection": coll,
                        "success": True,
                        "installed": installed,
                    }
                except Exception as exc:
                    # A collection that failed halfway is not pushed: its
                    # files go back, and the others are pushed once at the end.
                    library_store.rollback(before)
                    results[i] = {
                        "collection": coll,
                        "success": False,
                        "error": str(exc),
                    }

    return [r for r in results if r is not None]


# ── A collection's recipes, against what is installed ────────────────────────
#
# The collection view asks one question per recipe — is it here, and is it the
# one the collection now ships — and it is answered here rather than in the
# browser, because the answer needs the slug rule and the sidecars, and a
# second copy of the slug rule in TypeScript is how the drawer came to offer
# Install on every installed recipe: it compared the collection's display name
# to the file's stem, and since the slug rule those are different strings.

#: Every state a recipe in the collection view can be in. ``removed`` is the
#: one that is not in the listing at all: installed from this collection, gone
#: from its newest version.
RECIPE_STATES = ("not_installed", "installed", "update", "local_edits", "removed")


def match_installed(
    listed_names: list[str],
    metas: list[RecipeMeta],
    file_stems: dict[str, str] | None = None,
) -> dict[str, RecipeMeta]:
    """Which installed recipe each listed one is, by identity.

    Three ways a listed name is an installed recipe, strongest first: its slug
    — or the slug of the file the collection ships it in, when that is known —
    *is* the installed stem; it is the ``display_name`` the sidecar recorded at
    install; it is one of the stems the rename sweep moved the file away from
    (``previous_names``). Each pass only claims what the passes before it left,
    so an installed recipe is one listed recipe and never two.

    Equality, never similarity: ``Qwen3.5-X`` and ``Qwen3-5-X`` slug to
    ``qwen3.5-x`` and ``qwen3-5-x``, and those are two recipes.
    """
    file_stems = file_stems or {}
    by_stem = {_recipe_stem(m.name): m for m in metas}
    claimed: set[str] = set()
    out: dict[str, RecipeMeta] = {}

    def claim(name: str, meta: RecipeMeta | None) -> None:
        if meta is None or name in out:
            return
        stem = _recipe_stem(meta.name)
        if stem in claimed:
            return
        claimed.add(stem)
        out[name] = meta

    for name in listed_names:
        for stem in (recipe_slug(name), file_stems.get(name, "")):
            if stem:
                claim(name, by_stem.get(stem))
    for name in listed_names:
        claim(name, next((m for m in metas if m.display_name == name), None))
    for name in listed_names:
        claim(name, next((m for m in metas if name in m.previous_names), None))
    return out


def recipe_states(
    listed: list[CollectionRecipe],
    metas: list[RecipeMeta],
    latest_digests: dict[str, str] | None,
    file_stems: dict[str, str] | None = None,
) -> list[dict]:
    """Each listed recipe's one state, then the installed ones no longer listed.

    ``update`` means the content the collection now ships differs from the
    content installed: ``latest_digests`` is the sha256 of each recipe file in
    the newest version, the same digest an install records on the sidecar, so
    the two compare like with like. A recipe whose installed file has been
    edited is ``local_edits`` whatever upstream did — that is the thing an
    operator has to know before anything overwrites it — and carries
    ``update_available`` separately. ``latest_digests`` is ``None`` when the
    newest version could not be read; nothing is then called an update,
    because unknown is not changed.
    """
    file_stems = file_stems or {}
    matched = match_installed([r.name for r in listed], metas, file_stems)
    out: list[dict] = []
    for r in listed:
        meta = matched.get(r.name)
        if meta:
            stem = _recipe_stem(meta.name)
        else:
            stem = file_stems.get(r.name) or recipe_slug(r.name)
        latest = (latest_digests or {}).get(r.name, "")
        update_available = bool(meta and latest and latest != meta.digest)
        if meta is None:
            state = "not_installed"
        elif meta.local_changes:
            state = "local_edits"
        elif update_available:
            state = "update"
        else:
            state = "installed"
        out.append(
            {
                "name": r.name,
                "recipe_id": installed_recipe_id(stem),
                "description": r.description or "",
                "model": r.model or "",
                "container": r.container or "",
                "solo_only": r.solo_only,
                "cluster_only": r.cluster_only,
                "serves": r.serves,
                "state": state,
                "installed_version": meta.version if meta else "",
                "update_available": update_available,
                "local_changes": bool(meta and meta.local_changes),
            }
        )

    listed_stems = {_recipe_stem(m.name) for m in matched.values()}
    for meta in metas:
        stem = _recipe_stem(meta.name)
        if stem in listed_stems:
            continue
        out.append(
            {
                "name": meta.display_name or stem,
                "recipe_id": installed_recipe_id(stem),
                "description": "",
                "model": "",
                "container": "",
                "solo_only": False,
                "cluster_only": False,
                "serves": "chat",
                "state": "removed",
                "installed_version": meta.version,
                "update_available": False,
                "local_changes": meta.local_changes,
            }
        )
    return out


def _version_sort_key(version: str) -> tuple:
    """A version tag as something sortable: numbers by value, anything else first."""
    try:
        return (1, tuple(int(p) for p in version.lstrip("v").split(".")))
    except ValueError:
        return (0, ())


def _latest_collection(name: str, registry_name: str | None) -> CollectionInfo:
    """The newest published version of a collection. ``ValueError`` when none."""
    matching = [
        c for c in list_collections(registry_name=registry_name) if c.name == name
    ]
    if not matching:
        raise ValueError(f"Collection '{name}' not found")
    return max(matching, key=lambda c: _version_sort_key(c.version))


def _collection_layout(reg: dict, name: str, tag: str) -> list[dict]:
    """Every recipe file in one version of a collection, with its content digest.

    Pulled into a directory named for the index's own content, so a tag that
    is re-pushed with different recipes is a different directory — never the
    old files with the new ones laid on top — and a version already pulled is
    read from disk instead of asked for again. A pull that came back short (a
    layer that would not download is logged and skipped by the puller) is not
    marked complete, so it is tried again next time rather than cached as the
    truth.
    """
    url = reg.get("url", "")
    auth = reg.get("auth")
    index = _fetch_oci_index(url, tag, auth=auth)
    manifests = index.get("manifests", []) or []
    key = hashlib.sha256(json.dumps(manifests, sort_keys=True).encode()).hexdigest()
    layout = OCI_CACHE_DIR / reg["name"] / name / "by-index" / key[:16]
    marker = layout / ".complete"
    if not marker.exists():
        _pull_oci_to_layout(url, tag, layout, auth=auth)
        pulled = list(layout.glob("*.yaml")) + list(layout.glob("*.yml"))
        if len(pulled) >= len(manifests):
            marker.write_text(tag)
    recipes = _extract_recipes_from_layout(layout, layout / "extracted")
    for recipe in recipes:
        recipe["collection_digest"] = index_digest(manifests)
    return recipes


def collection_state(name: str, registry_name: str | None = None) -> dict:
    """The collection view: the newest version, and each recipe's state in it.

    Only recipes installed *from this collection* are compared — the sidecar
    names its collection, and a recipe of the same name from another one is
    not this collection's to call installed or out of date.
    """
    latest = _latest_collection(name, registry_name)
    reg = get_registry(latest.registry) or {"name": latest.registry}
    listed = list_collection_recipes(
        collection_name=name, registry_name=latest.registry, version=latest.version
    )

    latest_digests: dict[str, str] | None = None
    latest_collection_digest = ""
    file_stems: dict[str, str] = {}
    try:
        pulled = _collection_layout(reg, name, latest.version)
        latest_collection_digest = next(
            (r.get("collection_digest", "") for r in pulled), ""
        )
        latest_digests = {}
        for r in listed:
            target = _find_in_layout(pulled, r.name)
            if target:
                latest_digests[r.name] = target["digest"]
                file_stems[r.name] = recipe_slug(target["filename"])
    except Exception as exc:
        logger.warning("Could not read %s:%s to compare: %s", name, latest.version, exc)

    metas = [
        m
        for m in list_oci_recipes()
        if m.collection == name and (not m.source or m.source == latest.registry)
    ]
    installed_versions = sorted(
        {m.version for m in metas if m.version}, key=_version_sort_key
    )
    installed_digests = sorted(
        {m.collection_digest for m in metas if m.collection_digest}
    )
    states = recipe_states(listed, metas, latest_digests, file_stems)
    return {
        "collection": name,
        "registry": latest.registry,
        "description": latest.description,
        # What the newest version is, and what was installed. ``digest_changes``
        # is true only when something *installed* would change (a recipe that
        # is behind or gone), even under the same version string: a recipe
        # added to the collection that nobody installed is not a change.
        "latest_digest": latest_collection_digest,
        "installed_digest": installed_digests[0] if len(installed_digests) == 1 else "",
        "digest_changes": bool(
            latest_collection_digest
            and installed_digests
            and installed_digests != [latest_collection_digest]
            and any(r["update_available"] or r["state"] == "removed" for r in states)
        ),
        "latest_version": latest.version,
        "display_version": latest.display_version or latest.version,
        # The oldest version anything was installed from: the header's
        # "1.0.0 → 1.1.0" is about the recipe furthest behind, not the newest.
        "installed_version": installed_versions[0] if installed_versions else "",
        # False when the newest version's files could not be read: every
        # installed recipe is then "installed", and this says it is a guess.
        "checked": latest_digests is not None,
        "recipes": states,
    }


def apply_collection_recipes(
    collection_name: str,
    recipe_names: list[str],
    version: str | None = None,
    registry_name: str | None = None,
    overwrite_local: bool = False,
) -> dict:
    """Install or update several recipes from one version of a collection.

    One pull for all of them, and one result per recipe: a bulk action that
    stops at the first failure, or reports only a count, leaves the operator
    guessing which recipes landed. A recipe whose installed file was edited
    since its install is *skipped* unless ``overwrite_local`` — Update all is
    not consent to throw an edit away, and saying how many were skipped is
    what lets the operator decide one at a time.
    """
    if version:
        tag = version
        reg = get_registry(registry_name) if registry_name else get_default_registry()
        if not reg:
            raise ValueError(f"Registry '{registry_name}' not found")
    else:
        latest = _latest_collection(collection_name, registry_name)
        tag = latest.version
        reg = get_registry(latest.registry) or {"name": latest.registry}

    pulled = _collection_layout(reg, collection_name, tag)
    with library_store.syncing(library_store.OCI_RECIPES):
        results = _write_collection_recipes(
            reg, pulled, collection_name, tag, recipe_names, overwrite_local
        )
    return {"collection": collection_name, "version": tag, "results": results}


def _write_collection_recipes(
    reg: dict,
    pulled: list[dict],
    collection_name: str,
    tag: str,
    recipe_names: list[str],
    overwrite_local: bool,
) -> list[dict]:
    """The writes of :func:`apply_collection_recipes`, inside the kind's lock:
    each file is compared with what is on disk now, not before the pull."""
    RECIPES_DIR.mkdir(parents=True, exist_ok=True)
    normalize_installed_recipe_names()

    results: list[dict] = []
    for recipe_name in recipe_names:
        result: dict = {"recipe": recipe_name, "recipe_id": "", "success": False}
        try:
            target = _find_in_layout(pulled, recipe_name)
            if not target:
                raise ValueError(
                    f"Recipe '{recipe_name}' is not in {collection_name}:{tag}"
                )
            filename = _installed_filename(target["filename"])
            result["recipe_id"] = installed_recipe_id(filename)
            dest = RECIPES_DIR / filename
            action = "installed"
            if dest.exists():
                if dest.read_text() == target["content"]:
                    result.update(success=True, action="up_to_date")
                    results.append(result)
                    continue
                meta = _read_recipe_meta(filename)
                # A file with no sidecar was put there by hand: it is somebody's
                # edit just as surely as a changed one is.
                if (meta is None or meta.local_changes) and not overwrite_local:
                    result.update(success=True, action="skipped_local_edits")
                    results.append(result)
                    continue
                action = "updated"
            write_text_atomic(dest, target["content"])
            _write_recipe_meta(
                filename,
                reg["name"],
                collection_name,
                tag,
                target["digest"],
                display_name=_declared_name(target["content"]) or recipe_name,
                collection_digest=target.get("collection_digest", ""),
            )
            result.update(success=True, action=action)
        except Exception as exc:
            logger.warning("collection update failed", exc_info=exc)
            result["error"] = failure_line(exc)
        results.append(result)
    return results


# ── Auto-update ──────────────────────────────────────────────────────────────


def run_auto_update(dry_run: bool = False, *, by_hand: bool = False) -> dict:
    """Run the auto-update check and apply updates.

    With ``dry_run`` it reports what would be updated and changes nothing; it
    does so whether or not auto-update is enabled, since a report harms
    nothing. ``by_hand`` is a person asking for one run: it updates whether or
    not the background switch is on. Returns a summary dict with results; ``failed`` names the
    collections that could not be updated, and ``success`` is false when every
    one of them failed.
    """
    global _last_run_log
    result = _run_auto_update(dry_run, by_hand)
    # The background loop runs this every few minutes. A run that says what the
    # last one said (a collection skipped for its local edits, again) is not news.
    lines = result.get("log", [])
    said = [line.partition("] ")[2] for line in lines]
    emit = logger.debug if said == _last_run_log else logger.info
    for line in lines:
        emit("%s", line)
    _last_run_log = said
    return result


_last_run_log: list[str] = []


def _run_auto_update(dry_run: bool, by_hand: bool) -> dict:
    settings = (
        config.oci_auto_update_enabled
        if hasattr(config, "oci_auto_update_enabled")
        else False
    )
    if not settings and not dry_run and not by_hand:
        return {"skipped": True, "reason": "Auto-update disabled"}

    overwrite = (
        config.oci_auto_update_overwrite_local
        if hasattr(config, "oci_auto_update_overwrite_local")
        else False
    )

    log_lines = []

    def log(msg: str):
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        line = f"[{ts}] {msg}"
        log_lines.append(line)

    def nothing_to_do() -> dict:
        report = {"success": True, "updated": 0, "log": log_lines}
        if dry_run:
            report |= {"dry_run": True, "would_update": 0}
        return report

    log("Auto-update started")

    try:
        updates = check_updates()
        if not updates:
            log("No updates available")
            return nothing_to_do()

        log(f"Found {len(updates)} available update(s)")

        update_params = []
        for upd in updates:
            log(f"  {upd.collection}: {upd.current_version} -> {upd.latest_version}")
            if upd.local_changes and not overwrite:
                log(f"    Skipping {upd.collection}: local changes detected")
                continue
            update_params.append(
                {
                    "collection": upd.collection,
                    "target_version": upd.latest_version,
                    "registry": None,  # Will use default
                }
            )

        if not update_params:
            log("No updates to apply (all have local changes)")
            return nothing_to_do()

        if dry_run:
            log(f"Dry run: {len(update_params)} collection(s) would be updated")
            return {
                "success": True,
                "updated": 0,
                "dry_run": True,
                "would_update": len(update_params),
                "log": log_lines,
            }

        results = apply_updates(update_params, overwrite_local=overwrite)
        total_installed = sum(
            len(r.get("installed", [])) for r in results if r["success"]
        )

        for r in results:
            if r["success"]:
                log(
                    f"  Updated {r['collection']}: {len(r['installed'])} recipes installed"
                )
            else:
                log(
                    f"  Failed to update {r['collection']}: {r.get('error', 'unknown')}"
                )

        log(f"Auto-update complete: {total_installed} recipes updated")
        failed = [r["collection"] for r in results if not r["success"]]
        report = {"success": True, "updated": total_installed, "log": log_lines}
        if failed:
            report["failed"] = failed
            if len(failed) == len(results):
                report["success"] = False
                report["error"] = f"could not update {', '.join(failed)}"
        return report

    except Exception as exc:
        log(f"Auto-update failed: {exc}")
        logger.warning("auto-update failed", exc_info=exc)
        return {"success": False, "error": failure_line(exc), "log": log_lines}


def save_auto_update_log() -> None:
    """Append the latest auto-update log to the persistent log file."""
    # This is called after run_auto_update() to persist the log
    pass  # Log is already written via logger; file persistence handled by caller
