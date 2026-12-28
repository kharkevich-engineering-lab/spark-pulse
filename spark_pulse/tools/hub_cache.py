"""HuggingFace hub-cache layout: manifests, verification and completion markers.

A hub cache entry is four directories that only mean something together::

    models--org--name/
      blobs/<hash>              content-addressed file, the actual bytes
      snapshots/<commit>/<rel>  a *relative* symlink into ../../blobs/<hash>
      refs/<branch>             a file holding a commit hash
      trees/<commit>.json       the manifest: every file, its size and hashes

The symlinks are what make the tree movable, and the manifest is what makes it
checkable.  Copy the snapshot without the blobs and every link dangles; copy it
with a tool that does not preserve symlinks and the snapshot arrives empty;
copy the blobs without the manifest and nothing can ever prove the copy is
complete.  All four travel together or none of them do.

Verification exists because nothing else in the stack does it.  ``hf`` checks a
file's *size* on download and never a hash, and its "already cached" test is a
path-existence check that follows symlinks, so a truncated blob reads as a
finished download.  :func:`verify_snapshot` compares the tree on disk against
the manifest the hub published for that commit — every file present, every size
exact, every symlink resolving — and, with ``deep``, the hashes too: SHA-256
for LFS/Xet files, git SHA-1 for the rest, which are the two algorithms the
hub itself publishes.

**This module imports nothing but the standard library, and nothing from
spark_pulse.**  That is a hard constraint, not an accident: the same file is
copied to a worker node and run there by the node's system python, so a replica
is verified *on the machine that holds it* rather than by trusting a transfer
that reported success.  It is therefore also runnable as a script::

    python3 hub_cache.py verify --repo <repo dir> [--revision <commit>] \\
        [--deep] [--require-manifest] [--write-marker <json>]

which prints one JSON object on stdout.
"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import os
import re
import shlex
import sys
import tempfile
from datetime import datetime, timezone
from typing import Any

# ── Layout ───────────────────────────────────────────────────────────────────

#: The four directories that make up a cache entry.  A replication that copies
#: any subset of these is broken in one of the ways described above.
CACHE_SUBDIRS = ("blobs", "snapshots", "refs", "trees")

#: Manifest format version written by ``huggingface_hub``'s tree cache.
TREE_CACHE_FORMAT_VERSION = 1

#: Where our own completion marker lives inside a cache entry.  Dotted so it
#: never collides with a repo-relative filename, and inside the entry so it
#: travels (and is deleted) with it.
MARKER_DIRNAME = ".spark-pulse"
MARKER_FILENAME = "replica.json"
MARKER_VERSION = 1

#: Per-node replication state.  ``partial`` is the state the old
#: directory-exists check could not express and the one that matters.
STATE_ABSENT = "absent"
STATE_PARTIAL = "partial"
STATE_VERIFIED = "verified"

#: How the verdict was reached, weakest first.  ``structure`` means the layout
#: is self-consistent but no manifest was available to check it against, and is
#: never good enough to publish a replica.
EVIDENCE_NONE = "none"
EVIDENCE_STRUCTURE = "structure"
EVIDENCE_MANIFEST = "manifest"
EVIDENCE_HASHES = "hashes"

#: What a completion marker written by a *download* claims.  Not a verdict of
#: this module's: the files arrived one at a time and each was sized by
#: ``huggingface_hub`` as it landed.  It is on the marker so a reader can tell
#: a marker a download wrote from one a verified replication wrote.
EVIDENCE_DOWNLOAD = "download"

#: Cap on how many offending paths a report carries, so a wholly-missing tree
#: does not return fifty thousand strings over SSH.
MAX_REPORTED_PATHS = 20

_HEX = set("0123456789abcdef")
_CHUNK = 1024 * 1024


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def repo_dir_name(model_id: str) -> str:
    """``org/name`` -> ``models--org--name``."""
    return "models--" + model_id.replace("/", "--")


def is_commit_hash(value: str) -> bool:
    """Whether ``value`` looks like a 40-character git commit hash."""
    return len(value) == 40 and all(c in _HEX for c in value.lower())


#: A hub repository id: ``name`` or ``org/name``, each part starting with a
#: letter, digit or underscore (never ``-``, so no id reads as an option) and
#: continuing with letters, digits, ``.``, ``_`` and ``-``.
_MODEL_ID = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]*(?:/[A-Za-z0-9_][A-Za-z0-9._-]*)*")

#: A ref name below ``refs/``: the same parts, so ``main`` and ``pr/1`` are refs
#: and nothing that leaves the directory is.
_REF_NAME = _MODEL_ID


def is_model_id(value: object) -> bool:
    """Whether ``value`` has the form of a hub repository id."""
    if not isinstance(value, str) or not _MODEL_ID.fullmatch(value):
        return False
    return not any(part in (".", "..") for part in value.split("/"))


def is_commit_name(value: object) -> bool:
    """Whether ``value`` can be the one directory name of a snapshot: a commit
    hash, or what a cache that names its snapshots otherwise calls one."""
    return is_model_id(value) and "/" not in str(value)


def is_ref_name(value: object) -> bool:
    """Whether ``value`` can name a file below ``refs/``."""
    return is_model_id(value)


def entry_dir(hub: str, model_id: str) -> str:
    """The cache entry of ``model_id``: ``<hub>/models--org--name``.

    The id is checked for its form, the path is built and normalised, and it
    must be directly inside ``hub`` (which may itself be a link: only the
    spelling of the path is compared, nothing is resolved). Everything that
    reads or writes an entry takes this path and no other.
    """
    if not is_model_id(model_id):
        raise ValueError(f"{model_id!r} is not a model id")
    base = os.path.normpath(os.fspath(hub))
    path = os.path.normpath(os.path.join(base, repo_dir_name(model_id)))
    if not path.startswith(base.rstrip(os.sep) + os.sep) or os.sep in path[
        len(base) :
    ].strip(os.sep):
        raise ValueError(f"{model_id!r} does not name an entry directly inside {hub}")
    return path


# ── Manifest ─────────────────────────────────────────────────────────────────


def resolve_commit(repo: str, revision: str | None = None) -> str | None:
    """Resolve ``revision`` to a commit hash inside a cache entry.

    Accepts a commit hash directly, a ref name, or nothing at all — in which
    case ``refs/main`` wins, and failing that a single snapshot directory.  An
    ambiguous entry (several snapshots, no ref) returns ``None`` rather than
    guessing, because guessing is how the wrong revision gets published.
    """
    if revision and is_commit_hash(revision):
        return revision.lower()
    refs = os.path.join(repo, "refs")
    if revision:
        # The caller names the revision: only a file under ``refs/`` is a ref,
        # never what an absolute path, ``..`` or a link out of it leads to.
        if not is_ref_name(revision):
            return None
        refs_root = os.path.realpath(refs)
        ref_path = os.path.realpath(os.path.join(refs_root, revision))
        if not ref_path.startswith(refs_root + os.sep) or not os.path.isfile(ref_path):
            return None
        return _read_ref(ref_path)
    main = os.path.join(refs, "main")
    if os.path.isfile(main):
        resolved = _read_ref(main)
        if resolved:
            return resolved
    snapshots = os.path.join(repo, "snapshots")
    try:
        candidates = [
            name
            for name in sorted(os.listdir(snapshots))
            if os.path.isdir(os.path.join(snapshots, name))
        ]
    except OSError:
        return None
    if len(candidates) == 1:
        return candidates[0]
    return None


def _read_ref(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8") as handle:
            return handle.read().strip() or None
    except OSError:
        return None


def _inside(base: str, *names: str) -> str:
    """``base/names``, normalised, and required to stay inside ``base``."""
    root = os.path.normpath(base)
    path = os.path.normpath(os.path.join(root, *names))
    if not path.startswith(root.rstrip(os.sep) + os.sep):
        raise ValueError(f"{path} is not inside {root}")
    return path


def snapshot_dir(repo: str, commit: str) -> str:
    """The snapshot directory of ``commit``: ``<repo>/snapshots/<commit>``.

    ``commit`` is one plain name (a commit hash); anything else is a
    ``ValueError``.
    """
    if not is_commit_name(commit):
        raise ValueError(f"{commit!r} is not a snapshot name")
    return _inside(os.path.join(repo, "snapshots"), commit)


def manifest_path(repo: str, commit: str) -> str:
    """Path of the local manifest for ``commit``."""
    if not is_commit_name(commit):
        raise ValueError(f"{commit!r} is not a snapshot name")
    return _inside(os.path.join(repo, "trees"), f"{commit}.json")


def chown_remedy(path: str) -> str:
    """The command that gives a root-owned cache back to the user running us.

    One sentence, and it is the whole point of reporting a permissions
    problem at all: an operator who is told "not readable" learns nothing they
    could not see, and an operator who is told which directory and which
    command has already fixed it.
    """
    return f"run: sudo chown -R $USER {shlex.quote(path)}"


def manifest_unreadable(repo: str, commit: str) -> dict[str, Any] | None:
    """Why the manifest is there but unusable — path, owner, and the remedy.

    ``None`` means either it was read fine or it genuinely does not exist.
    This distinction matters on a real host: an engine container that runs as
    root writes into the bind-mounted hub cache, so the manifest lands
    root-owned (or uid 65534) and the control-plane user cannot read it.
    Reporting that as "no manifest" hides a fixable permissions problem behind
    what looks like a missing feature, and silently drops verification to its
    weakest evidence — which is how a replica gets published on structural
    evidence and then fails its node-side verify.

    Deploys started by a current spark-pulse run the engine as the operator, so
    nothing new arrives this way; what is already on disk from before still
    does, and this is what names it.
    """
    path = manifest_path(repo, commit)
    if not os.path.exists(path):
        return None
    try:
        with open(path, encoding="utf-8") as handle:
            handle.read(1)
    except PermissionError:
        try:
            owner = os.stat(path).st_uid
        except OSError:  # pragma: no cover - defensive
            owner = -1
        hub = os.path.dirname(os.path.abspath(repo)) or os.path.abspath(repo)
        remedy = chown_remedy(hub)
        return {
            "path": path,
            "owner": owner,
            "remedy": remedy,
            "reason": (
                f"manifest {path} is not readable by this user "
                f"(owned by uid {owner}); {remedy}"
            ),
        }
    except OSError as exc:
        return {
            "path": path,
            "owner": None,
            "remedy": None,
            "reason": f"manifest {path} could not be read: {exc}",
        }
    return None


def read_manifest(repo: str, commit: str) -> dict[str, dict[str, Any]] | None:
    """Return ``{repo-relative path: entry}`` from ``trees/<commit>.json``.

    ``None`` when the manifest is absent, unreadable, or written in a format
    version we do not know — all three mean "cannot prove anything", which the
    caller must not confuse with "nothing is wrong".
    """
    try:
        with open(manifest_path(repo, commit), encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if data.get("format_version") != TREE_CACHE_FORMAT_VERSION:
        return None
    files = data.get("files")
    if not isinstance(files, dict):
        return None
    return {
        str(path): entry for path, entry in files.items() if isinstance(entry, dict)
    }


def manifest_bytes(manifest: dict[str, dict[str, Any]]) -> int:
    """Total size the manifest says the revision should occupy."""
    return sum(int(entry.get("size") or 0) for entry in manifest.values())


# ── A download's own file set ────────────────────────────────────────────────


def marker_patterns(
    marker: dict[str, Any] | None, commit: str | None = None
) -> list[str] | None:
    """The ``allow_patterns`` a completion marker records, when it records any.

    A download started with ``allow_patterns`` fetches a deliberate subset —
    one GGUF quantisation out of a repo carrying nine — and nothing on disk
    said so, which is why a finished filtered download verified as ``partial``
    for ever after and could never be replicated.  The marker names the filter;
    this reads it back.

    The patterns are only honoured for the revision the marker names: a filter
    recorded for one commit says nothing about what another commit should hold.
    """
    if not isinstance(marker, dict):
        return None
    patterns = marker.get("allow_patterns")
    if not isinstance(patterns, list) or not patterns:
        return None
    revision = marker.get("revision")
    if commit and revision and str(revision) != str(commit):
        return None
    return [str(p) for p in patterns]


def filter_manifest(
    manifest: dict[str, dict[str, Any]], patterns: list[str] | None
) -> dict[str, dict[str, Any]]:
    """The manifest narrowed to the files ``patterns`` admits.

    The same ``fnmatch`` rule ``huggingface_hub`` filters a download by, so
    what is expected back is exactly what was asked for.
    """
    if not patterns:
        return manifest
    return {
        path: entry
        for path, entry in manifest.items()
        if any(fnmatch.fnmatch(path, pattern) for pattern in patterns)
    }


# ── Hashing ──────────────────────────────────────────────────────────────────


def sha256_of(path: str) -> str:
    """Streaming SHA-256, the algorithm the hub publishes for LFS/Xet files."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(_CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def git_sha1_of(path: str) -> str:
    """Streaming git blob SHA-1, the algorithm the hub publishes for the rest.

    git hashes ``blob <size>\\0<content>``, so the size prefix has to be known
    up front; that is a ``stat`` rather than a second pass over the file.
    """
    size = os.path.getsize(path)
    digest = hashlib.sha1(f"blob {size}\0".encode())  # noqa: S324 — git's format
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(_CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def expected_hash(entry: dict[str, Any]) -> tuple[str, str] | None:
    """``(algorithm, digest)`` the hub published for a manifest entry."""
    lfs = entry.get("lfs_sha256")
    if lfs:
        return ("sha256", str(lfs).lower())
    blob_id = entry.get("blob_id")
    if blob_id:
        return ("git-sha1", str(blob_id).lower())
    return None


# ── Verification ─────────────────────────────────────────────────────────────


def _blank_report(state: str, reason: str, revision: str | None) -> dict[str, Any]:
    return {
        "state": state,
        "reason": reason,
        "revision": revision,
        "evidence": EVIDENCE_NONE,
        "files_expected": 0,
        "files_present": 0,
        "bytes_expected": 0,
        "bytes_present": 0,
        "missing": [],
        "missing_count": 0,
        "mismatched": [],
        "mismatched_count": 0,
        "dangling": [],
        "dangling_count": 0,
        "marker": None,
        # A deliberately narrowed download — ``allow_patterns`` — is not a
        # broken one.  When the entry's marker records a filter, the files it
        # excludes are *not expected*, the verdict is reached over what was
        # asked for, and these two say so rather than leaving a caller to
        # wonder why the file count is short.
        "filtered": False,
        "allow_patterns": None,
        "files_excluded": 0,
        # What the operator would have to do about it, when there is something
        # to do. Present on every report so a caller can render it without
        # asking which kind of failure it is looking at.
        "remedy": None,
        "verified_at": None,
        "checked_at": _now(),
    }


def verify_snapshot(
    repo: str,
    revision: str | None = None,
    *,
    deep: bool = False,
    require_manifest: bool = False,
) -> dict[str, Any]:
    """Decide whether a cache entry holds a complete, correct revision.

    Three outcomes, and the middle one is the point of the whole exercise:

    * ``absent`` — no entry, or no snapshot for the revision at all.
    * ``partial`` — something is there but it is not the revision: files
      missing, symlinks dangling because the blobs never arrived, a blob
      truncated so its size no longer matches the manifest, or (with ``deep``)
      a blob whose bytes hash to something else.  The report names what is
      wrong.
    * ``verified`` — every file the manifest lists is present at the size it
      lists, reachable through the snapshot's symlinks.

    A download made with ``allow_patterns`` is a fourth thing that used to
    read as the second: the files it deliberately did not fetch are missing
    from the snapshot and the whole-repo manifest counts them against it.  When
    the entry's completion marker records the filter, those files are *not
    expected* — the verdict is reached over the files the patterns admit, and
    the report comes back ``verified`` with ``filtered`` set and the patterns
    on it.  A file missing from *inside* the filter is still ``partial``.

    Args:
        repo: The cache entry directory (``…/hub/models--org--name``).
        revision: Commit hash or ref name; ``None`` resolves ``refs/main``.
        deep: Also hash every file.  Correct but expensive — hundreds of
            gigabytes of SHA-256 — so it is opt-in, and sizes alone already
            catch every truncation, which is the failure this stack produces.
        require_manifest: Refuse to return ``verified`` on structural evidence
            alone.  Replication sets this: it ships ``trees/`` itself, so a
            replica without a manifest means the transfer lost files.

    Returns:
        A report dict; see the module docstring for the CLI that prints it.
    """
    if not os.path.isdir(repo):
        return _blank_report(STATE_ABSENT, "no cache entry", None)

    commit = resolve_commit(repo, revision)
    if commit is None:
        return _blank_report(
            STATE_ABSENT,
            f"no snapshot for revision {revision!r}" if revision else "no snapshot",
            None,
        )

    snapshot = snapshot_dir(repo, commit)
    report = _blank_report(STATE_PARTIAL, "", commit)
    report["marker"] = read_marker(repo)
    if not os.path.isdir(snapshot):
        report["state"] = STATE_ABSENT
        report["reason"] = f"no snapshot directory for {commit}"
        return report

    manifest = read_manifest(repo, commit)
    if manifest is None:
        return _verify_structurally(repo, commit, snapshot, report, require_manifest)
    return _verify_against_manifest(
        manifest,
        snapshot,
        commit,
        report,
        deep,
        allow_patterns=marker_patterns(report["marker"], commit),
    )


def verify_against(
    repo: str,
    commit: str,
    manifest: dict[str, dict[str, Any]],
    *,
    allow_patterns: list[str] | None = None,
    deep: bool = False,
) -> dict[str, Any]:
    """Judge one revision of a cache entry against a manifest the caller holds.

    :func:`verify_snapshot` reads the manifest out of the entry and the filter
    off the entry's marker. Neither is always there to read, or to believe: an
    older download left no ``trees/<commit>.json`` in the entry while the
    control plane kept the same revision's manifest elsewhere, and a marker
    can name a filter narrower than what is on disk (a one-file download made
    after the whole revision was already here). This takes both from the
    caller: ``manifest`` is the revision's file list wherever it was kept, and
    ``allow_patterns`` the filter to judge by, ``None`` for the whole revision
    whatever the marker says.
    """
    snapshot = snapshot_dir(repo, commit)
    report = _blank_report(STATE_PARTIAL, "", commit)
    report["marker"] = read_marker(repo)
    if not os.path.isdir(snapshot):
        report["state"] = STATE_ABSENT
        report["reason"] = f"no snapshot directory for {commit}"
        return report
    return _verify_against_manifest(
        manifest, snapshot, commit, report, deep, allow_patterns=allow_patterns
    )


def _apply_filter(
    manifest: dict[str, dict[str, Any]],
    allow_patterns: list[str] | None,
    report: dict[str, Any],
) -> dict[str, dict[str, Any]]:
    """Narrow the manifest to the download's own file set, and say so.

    A filter that admits nothing is not applied: an entry checked against an
    empty manifest would come back ``verified`` having proved nothing at all,
    which is a worse answer than the ``partial`` it replaces.
    """
    if not allow_patterns:
        return manifest
    narrowed = filter_manifest(manifest, allow_patterns)
    if not narrowed:
        return manifest
    report["filtered"] = True
    report["allow_patterns"] = list(allow_patterns)
    report["files_excluded"] = len(manifest) - len(narrowed)
    return narrowed


def _verified_reason(files: int, commit: str | None, report: dict[str, Any]) -> str:
    """The one line a passing report carries, filter named when there is one."""
    if report.get("filtered"):
        return (
            f"{files} file(s) match the manifest for {commit}, "
            f"filtered to {', '.join(report.get('allow_patterns') or [])}"
        )
    return f"{files} files match the manifest for {commit}"


def _verify_against_manifest(
    manifest: dict[str, dict[str, Any]],
    snapshot: str,
    commit: str,
    report: dict[str, Any],
    deep: bool,
    allow_patterns: list[str] | None = None,
) -> dict[str, Any]:
    """Compare the snapshot against the hub's own manifest for the commit."""
    manifest = _apply_filter(manifest, allow_patterns, report)
    missing: list[str] = []
    dangling: list[str] = []
    mismatched: list[dict[str, Any]] = []
    present = 0
    bytes_present = 0

    for rel_path in sorted(manifest):
        entry = manifest[rel_path]
        expected_size = int(entry.get("size") or 0)
        local = os.path.join(snapshot, rel_path)
        if not os.path.lexists(local):
            missing.append(rel_path)
            continue
        # A snapshot entry is normally a relative symlink into ../../blobs.
        # The link existing while its target does not is exactly what copying
        # snapshots without blobs produces, and it is not "present".
        if not os.path.exists(local):
            dangling.append(rel_path)
            continue
        try:
            actual_size = os.path.getsize(local)
        except OSError as exc:  # pragma: no cover — races and permissions
            mismatched.append(
                {"path": rel_path, "kind": "unreadable", "detail": str(exc)}
            )
            continue
        present += 1
        bytes_present += actual_size
        if actual_size != expected_size:
            mismatched.append(
                {
                    "path": rel_path,
                    "kind": "size",
                    "expected": expected_size,
                    "actual": actual_size,
                }
            )
            continue
        if deep:
            algorithm_digest = expected_hash(entry)
            if algorithm_digest is None:
                continue
            algorithm, expected_digest = algorithm_digest
            actual_digest = (
                sha256_of(local) if algorithm == "sha256" else git_sha1_of(local)
            )
            if actual_digest != expected_digest:
                mismatched.append(
                    {
                        "path": rel_path,
                        "kind": algorithm,
                        "expected": expected_digest,
                        "actual": actual_digest,
                    }
                )

    report.update(
        {
            "evidence": EVIDENCE_HASHES if deep else EVIDENCE_MANIFEST,
            "files_expected": len(manifest),
            "files_present": present,
            "bytes_expected": manifest_bytes(manifest),
            "bytes_present": bytes_present,
            "missing": missing[:MAX_REPORTED_PATHS],
            "missing_count": len(missing),
            "dangling": dangling[:MAX_REPORTED_PATHS],
            "dangling_count": len(dangling),
            "mismatched": mismatched[:MAX_REPORTED_PATHS],
            "mismatched_count": len(mismatched),
        }
    )
    if missing or dangling or mismatched:
        report["state"] = STATE_PARTIAL
        report["reason"] = _describe(len(missing), len(dangling), len(mismatched))
        return report
    report["state"] = STATE_VERIFIED
    report["reason"] = _verified_reason(len(manifest), commit, report)
    marker = report.get("marker")
    if isinstance(marker, dict) and marker.get("revision") == commit:
        report["verified_at"] = marker.get("verified_at")
    return report


def verify_listing(
    files: list[dict[str, Any]],
    *,
    commit: str | None,
    present: bool = True,
    manifest: dict[str, dict[str, Any]] | None = None,
    deep: bool = False,
    require_manifest: bool = False,
    allow_patterns: list[str] | None = None,
) -> dict[str, Any]:
    """Decide the same three states from a *listing* rather than from disk.

    The node walked its own snapshot and said what is there — paths, resolved
    sizes, whether each entry is a symlink and whether it leads to bytes. This
    turns that into the verdict, against the manifest the control plane already
    holds.

    The split is deliberate. Deciding on the node would need a second copy of
    this verifier over there — which is what shipping ``hub_cache.py`` over SSH
    was, and what re-implementing it in the agent would be a third of. A
    directory listing cannot disagree with itself.

    Args:
        files: ``{path, size, sha256, is_symlink, resolved}`` per entry.
        commit: The revision the listing is of, for the report.
        present: Whether the snapshot directory existed at all.
        manifest: The hub's manifest for ``commit``, when we have it.
        deep: Compare hashes as well as sizes. Only the SHA-256 entries can be
            checked this way: the agent hashes with SHA-256, and a manifest
            entry with only a git blob id has no comparable digest, exactly as
            the on-disk verifier skips it when the hub published no hash.
        require_manifest: Refuse ``verified`` on structure alone.
        allow_patterns: The download filter the copy was made with, when it
            was made with one. The node holds what replication shipped it,
            which is the control node's own filtered set, so the filter comes
            from here rather than from a marker the listing cannot see.
    """
    if not present:
        return _blank_report(
            STATE_ABSENT,
            f"no snapshot for revision {commit}" if commit else "no snapshot",
            commit,
        )

    report = _blank_report(STATE_PARTIAL, "", commit)
    by_path = {str(entry.get("path") or ""): entry for entry in files}

    if manifest is None:
        return _listing_structurally(by_path, report, require_manifest)
    manifest = _apply_filter(manifest, allow_patterns, report)

    missing: list[str] = []
    dangling: list[str] = []
    mismatched: list[dict[str, Any]] = []
    found = 0
    bytes_present = 0

    for rel_path in sorted(manifest):
        entry = manifest[rel_path]
        expected_size = int(entry.get("size") or 0)
        actual = by_path.get(rel_path)
        if actual is None:
            missing.append(rel_path)
            continue
        # A link the node could not follow is not a small file: it is a
        # snapshot copied without its blobs, which is the failure this whole
        # exercise exists to name.
        if not actual.get("resolved", True):
            dangling.append(rel_path)
            continue
        actual_size = int(actual.get("size") or 0)
        found += 1
        bytes_present += actual_size
        if actual_size != expected_size:
            mismatched.append(
                {
                    "path": rel_path,
                    "kind": "size",
                    "expected": expected_size,
                    "actual": actual_size,
                }
            )
            continue
        if deep:
            algorithm_digest = expected_hash(entry)
            digest = str(actual.get("sha256") or "")
            if algorithm_digest is None or not digest:
                continue
            algorithm, expected_digest = algorithm_digest
            if algorithm != "sha256":
                # The node hashes with SHA-256; a git blob id is not something
                # it can be compared against. Skipped rather than failed —
                # claiming a mismatch here would be inventing one.
                continue
            if digest.lower() != expected_digest:
                mismatched.append(
                    {
                        "path": rel_path,
                        "kind": algorithm,
                        "expected": expected_digest,
                        "actual": digest.lower(),
                    }
                )

    report.update(
        {
            "evidence": EVIDENCE_HASHES if deep else EVIDENCE_MANIFEST,
            "files_expected": len(manifest),
            "files_present": found,
            "bytes_expected": manifest_bytes(manifest),
            "bytes_present": bytes_present,
            "missing": missing[:MAX_REPORTED_PATHS],
            "missing_count": len(missing),
            "dangling": dangling[:MAX_REPORTED_PATHS],
            "dangling_count": len(dangling),
            "mismatched": mismatched[:MAX_REPORTED_PATHS],
            "mismatched_count": len(mismatched),
        }
    )
    if missing or dangling or mismatched:
        report["state"] = STATE_PARTIAL
        report["reason"] = _describe(len(missing), len(dangling), len(mismatched))
        return report
    report["state"] = STATE_VERIFIED
    report["reason"] = _verified_reason(len(manifest), commit, report)
    return report


def _listing_structurally(
    by_path: dict[str, dict[str, Any]],
    report: dict[str, Any],
    require_manifest: bool,
) -> dict[str, Any]:
    """No manifest: prove it broken if it is, never prove it whole.

    A listing with a link that leads nowhere is definitely partial. A listing
    where everything resolves is *consistent*, which is not the same as
    complete — nothing here knows how many files the revision should have.
    """
    dangling = sorted(
        path for path, entry in by_path.items() if not entry.get("resolved", True)
    )
    found = len(by_path) - len(dangling)
    report.update(
        {
            "evidence": EVIDENCE_STRUCTURE,
            "files_expected": len(by_path),
            "files_present": found,
            "bytes_present": sum(
                int(entry.get("size") or 0)
                for entry in by_path.values()
                if entry.get("resolved", True)
            ),
            "dangling": dangling[:MAX_REPORTED_PATHS],
            "dangling_count": len(dangling),
        }
    )
    if dangling:
        report["state"] = STATE_PARTIAL
        report["reason"] = _describe(0, len(dangling), 0)
        return report
    if not by_path:
        report["state"] = STATE_ABSENT
        report["reason"] = "the snapshot directory is empty"
        return report
    if require_manifest:
        report["state"] = STATE_PARTIAL
        report["reason"] = "no manifest to check the copy against"
        return report
    report["state"] = STATE_VERIFIED
    report["reason"] = (
        f"{found} file(s) present, with no manifest to check them against"
    )
    return report


def _describe(missing: int, dangling: int, mismatched: int) -> str:
    parts = []
    if missing:
        parts.append(f"{missing} file(s) missing")
    if dangling:
        parts.append(f"{dangling} symlink(s) with no blob")
    if mismatched:
        parts.append(f"{mismatched} file(s) do not match")
    return ", ".join(parts)


def _verify_structurally(
    repo: str,
    commit: str,
    snapshot: str,
    report: dict[str, Any],
    require_manifest: bool,
) -> dict[str, Any]:
    """Fall back to checking the layout when no manifest is available.

    This can prove a tree is broken — an empty snapshot, a dangling link, a
    download left ``.incomplete`` — but it cannot prove one is complete, so it
    never satisfies ``require_manifest``.
    """
    dangling: list[str] = []
    present = 0
    bytes_present = 0
    # A broken symlink is not a directory, so os.walk always reports it among
    # ``files`` — which is where the dangling links left by a blob-less copy
    # show up.
    for root, _dirs, files in os.walk(snapshot):
        for name in files:
            path = os.path.join(root, name)
            if not os.path.exists(path):
                dangling.append(os.path.relpath(path, snapshot))
                continue
            present += 1
            try:
                bytes_present += os.path.getsize(path)
            except OSError:  # pragma: no cover — races and permissions
                pass

    incomplete = _incomplete_blobs(repo)
    report.update(
        {
            "evidence": EVIDENCE_STRUCTURE,
            "files_expected": present + len(dangling),
            "files_present": present,
            "bytes_expected": bytes_present,
            "bytes_present": bytes_present,
            "dangling": sorted(set(dangling))[:MAX_REPORTED_PATHS],
            "dangling_count": len(set(dangling)),
        }
    )
    if require_manifest:
        report["state"] = STATE_PARTIAL
        report["reason"] = f"no manifest (trees/{commit}.json) to verify against"
        return report
    if dangling:
        report["state"] = STATE_PARTIAL
        report["reason"] = _describe(0, len(set(dangling)), 0)
        return report
    if incomplete:
        report["state"] = STATE_PARTIAL
        report["reason"] = f"{len(incomplete)} unfinished blob download(s)"
        report["missing"] = incomplete[:MAX_REPORTED_PATHS]
        report["missing_count"] = len(incomplete)
        return report
    if present == 0:
        report["state"] = STATE_PARTIAL
        report["reason"] = "snapshot is empty"
        return report

    unreadable = manifest_unreadable(repo, commit)
    if unreadable:
        # Not ``verified``. The manifest is right there and says what this
        # snapshot should contain; we simply cannot read it. Calling that
        # "verified on structural evidence" is the report that let a replica
        # ship and fail its node-side verify an hour later, and it is not
        # something the operator can act on. ``partial`` with the path, the
        # owner and the command is.
        report["state"] = STATE_PARTIAL
        report["manifest_unreadable"] = unreadable["reason"]
        report["manifest_path"] = unreadable["path"]
        report["manifest_owner"] = unreadable["owner"]
        report["remedy"] = unreadable["remedy"]
        report["reason"] = unreadable["reason"]
        return report

    report["state"] = STATE_VERIFIED
    report["reason"] = f"{present} file(s) resolve, but no manifest to check them"
    return report


def tree_bytes(path: str) -> dict[str, int]:
    """Apparent bytes and file count under ``path``, each inode counted once.

    ``du`` would do this, except that ``-b`` is GNU-only and the block-based
    answer every ``du`` agrees on is not the number a progress bar wants. The
    verifier is already on the node, so it answers this too and the control
    plane gets the same arithmetic on every platform.
    """
    total = 0
    files = 0
    seen: set[tuple[int, int]] = set()
    for root, _dirs, names in os.walk(path):
        for name in names:
            full = os.path.join(root, name)
            try:
                stat = os.stat(full)
            except OSError:
                continue
            key = (stat.st_dev, stat.st_ino)
            if key in seen:
                continue
            seen.add(key)
            total += stat.st_size
            files += 1
    return {"bytes": total, "files": files}


def _incomplete_blobs(repo: str) -> list[str]:
    """Blob downloads ``huggingface_hub`` left half-written."""
    blobs = os.path.join(repo, "blobs")
    try:
        return sorted(
            name for name in os.listdir(blobs) if name.endswith(".incomplete")
        )
    except OSError:
        return []


# ── Completion marker ────────────────────────────────────────────────────────


def marker_dir(repo: str) -> str:
    return os.path.join(repo, MARKER_DIRNAME)


def marker_path(repo: str) -> str:
    """Where the completion marker for a cache entry lives."""
    return os.path.join(marker_dir(repo), MARKER_FILENAME)


def read_marker(repo: str) -> dict[str, Any] | None:
    """Return the completion marker, or ``None`` when there is none."""
    try:
        with open(marker_path(repo), encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def write_marker(repo: str, payload: dict[str, Any]) -> str:
    """Write the completion marker atomically and return its path.

    The marker is written *into the staging directory*, before the rename that
    publishes it, so that finding a marker in the published entry means the
    rename happened after a verification passed.  A control plane that restarts
    mid-replication can then tell a finished replica from an interrupted one
    without re-reading a hundred gigabytes.
    """
    directory = marker_dir(repo)
    os.makedirs(directory, exist_ok=True)
    body = dict(payload)
    body.setdefault("marker_version", MARKER_VERSION)
    body.setdefault("verified_at", _now())
    handle_fd, tmp = tempfile.mkstemp(dir=directory, suffix=".tmp")
    try:
        with os.fdopen(handle_fd, "w", encoding="utf-8") as handle:
            json.dump(body, handle, indent=1, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, marker_path(repo))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return marker_path(repo)


def marker_payload(
    model_id: str,
    commit: str,
    report: dict[str, Any],
    source: str = "",
    allow_patterns: list[str] | None = None,
) -> dict[str, Any]:
    """The completion marker for a verified replica of ``commit``.

    ``allow_patterns`` travels with the copy: a replica of a filtered download
    holds the same subset, and a marker that did not say so would leave the
    node's own verify counting the files nobody ever asked for.
    """
    return {
        "marker_version": MARKER_VERSION,
        "model": model_id,
        "revision": commit,
        "bytes": int(report.get("bytes_present") or 0),
        "files": int(report.get("files_present") or 0),
        "evidence": report.get("evidence"),
        "allow_patterns": list(allow_patterns) if allow_patterns else None,
        "verified_at": _now(),
        "source": source,
    }


# ── Narrowing a copy to the files a run still reads ─────────────────────────

#: On a marker whose filter is being applied by :func:`narrow_snapshot`: the
#: filter is recorded before the first file goes, so a copy interrupted half
#: way is a filtered copy with files left over, never a ``partial`` one. The
#: key is dropped when the last file has gone.
MARKER_NARROWING = "narrowing"

#: On the marker of a copy that :func:`narrow_snapshot` (or a node's agent)
#: cut down for a recipe's ``keep_after_start``, as opposed to a filtered
#: download: the copy once held files a run of another recipe may need.
MARKER_NARROWED = "narrowed_after_start"


def _link_target(path: str) -> str | None:
    """Where a symlink leads, one hop, as a normalised absolute path."""
    try:
        target = os.readlink(path)
    except OSError:
        return None
    if not os.path.isabs(target):
        target = os.path.join(os.path.dirname(path), target)
    return os.path.normpath(target)


def _raise(error: OSError) -> None:
    raise error


def _linked_blobs(repo: str, skip: set[str]) -> tuple[set[str], set[str]]:
    """What some snapshot of ``repo`` links, bar the entries in ``skip``.

    All snapshots, not one: the cache stores a blob once and links it from
    each revision that has the file, so a blob is only free to go when no
    revision's snapshot leads to it. Two sets: each link's one-hop target as
    written, and the file it finally resolves to, so a link spelled another
    way (an absolute path through a home that is itself a link) still keeps
    its blob. Raises ``OSError`` when any part of a snapshot cannot be read:
    a revision that was not seen protects nothing, so nothing may go.
    """
    linked: set[str] = set()
    resolved: set[str] = set()
    snapshots = os.path.join(repo, "snapshots")
    for root, _dirs, names in os.walk(snapshots, onerror=_raise):
        for name in names:
            path = os.path.join(root, name)
            if path in skip:
                continue
            target = _link_target(path)
            if target is not None:
                linked.add(target)
                resolved.add(os.path.realpath(path))
    return linked, resolved


def narrow_snapshot(repo: str, commit: str, keep: set[str]) -> dict[str, Any]:
    """Delete from one revision every manifest file that is not in ``keep``.

    The caller decides what is kept and has verified the copy; this only
    removes, and only inside ``repo``:

    * a snapshot entry of ``commit`` the manifest lists and ``keep`` does not
      is unlinked — another revision's snapshot is never opened for writing,
      and a file the manifest does not list is left where it is;
    * the blob it led to goes with it only when it sits directly in this
      entry's ``blobs/`` and no snapshot entry of any revision still links
      it. A blob that is itself a link (a shared blob store) is unlinked, and
      the bytes it names are left.

    Returns ``{"removed": [...paths], "freed_bytes": n, "shared": [...paths
    whose blob another snapshot still links]}``. Raises ``ValueError`` when
    there is no manifest for the revision or ``keep`` names no file of it:
    both mean the caller is about to delete a model. Raises it too, before
    anything is removed, for a manifest key that is not a plain relative path
    (absolute, ``..``, empty parts): the agent refuses the same.
    """
    manifest = read_manifest(repo, commit)
    if manifest is None:
        raise ValueError(f"no manifest (trees/{commit}.json) to narrow against")
    if not keep or not (set(manifest) & set(keep)):
        raise ValueError("nothing of the revision would be kept")
    for rel in manifest:
        if not _plain_relative(rel):
            raise ValueError(
                f"the manifest names {rel!r}, which is not a path inside the "
                "snapshot; nothing was removed"
            )
    snapshot = snapshot_dir(repo, commit)
    blobs = os.path.normpath(os.path.join(repo, "blobs"))
    going = [
        os.path.join(snapshot, rel)
        for rel in sorted(manifest)
        if rel not in keep and os.path.lexists(os.path.join(snapshot, rel))
    ]
    # Read before the first unlink: a snapshot that cannot be read raises
    # here, with nothing removed.
    linked, resolved = _linked_blobs(repo, set(going))
    removed: list[str] = []
    shared: list[str] = []
    gone: set[str] = set()
    freed = 0
    for path in going:
        rel = os.path.relpath(path, snapshot)
        target = _link_target(path)
        if target is None:
            # A plain file in the snapshot (a copy that lost its links).
            try:
                size = os.path.getsize(path)
            except OSError:
                size = 0
            os.unlink(path)
            freed += size
            removed.append(rel)
            continue
        os.unlink(path)
        removed.append(rel)
        if os.path.dirname(target) != blobs:
            continue
        if target in linked or os.path.realpath(target) in resolved:
            shared.append(rel)
            continue
        if target in gone:
            # Two entries of this revision led to one blob, and it went with
            # the first.
            continue
        gone.add(target)
        try:
            size = 0 if os.path.islink(target) else os.path.getsize(target)
            os.unlink(target)
        except FileNotFoundError:
            continue
        freed += size
    _prune_empty_dirs(snapshot)
    return {"removed": removed, "freed_bytes": freed, "shared": shared}


def _plain_relative(rel: str) -> bool:
    """Whether ``rel`` names something inside a directory and nowhere else."""
    if not rel or rel.startswith("/") or "\\" in rel:
        return False
    return all(part not in ("", ".", "..") for part in rel.split("/"))


def _prune_empty_dirs(snapshot: str) -> None:
    """Drop directories of the snapshot that narrowing left empty."""
    for root, _dirs, _names in os.walk(snapshot, topdown=False):
        if root == snapshot:
            continue
        try:
            os.rmdir(root)
        except OSError:
            pass


# ── Script entry point (this file also runs on a worker node) ────────────────


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    verify = sub.add_parser("verify", help="verify a hub cache entry")
    verify.add_argument("--repo", required=True, help="the models--org--name directory")
    verify.add_argument("--revision", default=None, help="commit hash or ref name")
    verify.add_argument("--deep", action="store_true", help="hash every file too")
    verify.add_argument(
        "--require-manifest",
        action="store_true",
        help="refuse to pass on structural evidence alone",
    )
    verify.add_argument(
        "--write-marker",
        default=None,
        metavar="JSON",
        help="on success, record this JSON object as the completion marker",
    )
    usage = sub.add_parser("du", help="apparent bytes under a path")
    usage.add_argument("--path", required=True)
    args = parser.parse_args(argv)

    if args.command == "du":
        json.dump(tree_bytes(args.path), sys.stdout)
        sys.stdout.write("\n")
        return 0

    report = verify_snapshot(
        args.repo,
        args.revision,
        deep=args.deep,
        require_manifest=args.require_manifest,
    )
    if args.write_marker and report["state"] == STATE_VERIFIED:
        payload = dict(json.loads(args.write_marker))
        payload.setdefault("revision", report["revision"])
        payload["bytes"] = int(report.get("bytes_present") or 0)
        payload["files"] = int(report.get("files_present") or 0)
        payload["evidence"] = report.get("evidence")
        write_marker(args.repo, payload)
        report["marker"] = read_marker(args.repo)
        report["verified_at"] = (report["marker"] or {}).get("verified_at")
    json.dump(report, sys.stdout)
    sys.stdout.write("\n")
    return 0 if report["state"] == STATE_VERIFIED else 1


if __name__ == "__main__":  # pragma: no cover — exercised over SSH, not in-process
    raise SystemExit(_main())
