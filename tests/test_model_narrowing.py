"""Narrowing a model to the files a run still reads after it has started.

Deletion is the whole subject, so nothing here is asserted about strings: the
control node's hub is a real directory tree shaped like ``huggingface_hub``'s,
each node is a real tree of its own that rsync really copies into, and what
is checked afterwards is which files and blobs are still on disk and what the
verifier says about them.
"""

from __future__ import annotations

import importlib
import json
import os
import threading
import time
from pathlib import Path
from unittest.mock import patch

import pytest
from hub_cache_fixtures import (
    SAMPLE_COMMIT,
    SAMPLE_FILES,
    SAMPLE_MODEL,
    blob_for,
    build_cache_entry,
    sample_entry,
    truncate,
)
from test_model_replication import (
    LoopbackNodeService,
    LoopbackSSHClient,
    requires_rsync,
)

models_tool = importlib.import_module("spark_pulse.tools.models")
hub_cache = importlib.import_module("spark_pulse.tools.hub_cache")

#: What the run still reads: the small files and the first shard.
KEEP = ["*.json", "model-00001-of-00002.safetensors"]
KEPT = {"config.json", "tokenizer.json", "model-00001-of-00002.safetensors"}
GONE = "model-00002-of-00002.safetensors"
GONE_BYTES = len(SAMPLE_FILES[GONE])

OTHER_COMMIT = "ffeeddccbbaa99887766554433221100ffeeddcc"


class PruningNodeService(LoopbackNodeService):
    """A node's agent over that node's real tree, with its ``PruneSnapshot``.

    The listing hands the node's marker over, as the agent's does. The prune
    does what the agent's does, in its order: refuse with nothing changed
    unless every kept path is there, write the marker, then remove the rest of
    the revision and the blobs no snapshot links. The Rust one is
    tested beside its source; this stands for it so the control plane's side
    is asserted over real files.
    """

    def __init__(self, root: Path, hub: str, journal: list, pruned: list):
        super().__init__(root, hub)
        self.journal = journal
        self.pruned = pruned

    def list_snapshot(self, repo_path, revision="", deep=False):
        self.journal.append("list_snapshot")
        listing = super().list_snapshot(repo_path, revision, deep)
        marker = self._local(repo_path) / ".spark-pulse" / "replica.json"
        if listing.present and marker.is_file():
            listing.marker_json = marker.read_text()
        return listing

    def remove_snapshot(self, repo_path, revision=""):
        self.journal.append("remove_snapshot")
        return super().remove_snapshot(repo_path, revision)

    def prune_snapshot(self, repo_path, revision, keep_paths, marker_json):
        from spark_pulse.agent import agent_pb2 as pb
        from spark_pulse.agent.errors import NodeOperationError

        self.journal.append("prune_snapshot")
        keep = list(keep_paths)
        self.pruned.append(
            {"revision": revision, "keep": keep, "marker": json.loads(marker_json)}
        )
        repo = self._local(repo_path)
        snapshot = repo / "snapshots" / revision
        for path in keep:
            if not (snapshot / path).exists():
                raise NodeOperationError(
                    "n",
                    "ValueError",
                    f"{path} is to be kept and is not in the snapshot",
                )
        marker = repo / ".spark-pulse" / "replica.json"
        marker.parent.mkdir(exist_ok=True)
        marker.write_text(marker_json)
        # As the agent does, and with no manifest: it is told what to keep.
        going = [
            p
            for p in snapshot.rglob("*")
            if not p.is_dir() and str(p.relative_to(snapshot)) not in keep
        ]
        for path in going:
            path.unlink()
        linked = {
            p.resolve()
            for p in (repo / "snapshots").rglob("*")
            if p.is_symlink() and not p.is_dir()
        }
        freed = blobs = 0
        for blob in (repo / "blobs").iterdir():
            if blob.resolve() not in linked:
                freed += blob.stat().st_size
                blob.unlink()
                blobs += 1
        return pb.SnapshotPruning(
            files_removed=len(going),
            blobs_removed=blobs,
            freed_bytes=freed,
            files_kept=len(keep),
        )


@pytest.fixture
def hub(tmp_path, monkeypatch):
    """A control node hub holding one complete model. Never the real cache."""
    home = tmp_path / "control" / "hf"
    hub_path = home / "hub"
    hub_path.mkdir(parents=True)
    monkeypatch.setenv("HF_HOME", str(home))
    sample_entry(hub_path)
    return hub_path


@pytest.fixture
def repo(hub) -> Path:
    return hub / hub_cache.repo_dir_name(SAMPLE_MODEL)


@pytest.fixture
def nodes(tmp_path, hub):
    roots = {"n1": tmp_path / "node-n1", "n2": tmp_path / "node-n2"}
    for root in roots.values():
        root.mkdir(parents=True)
    return LoopbackSSHClient(roots, hub)


@pytest.fixture
def journal() -> list:
    return []


@pytest.fixture
def pruned() -> list:
    """Every ``PruneSnapshot`` a node was sent."""
    return []


@pytest.fixture
def agents(nodes, journal, pruned):
    def _resolve(node):
        return PruningNodeService(nodes.roots[node.label], nodes.hub, journal, pruned)

    return _resolve


def _capabilities(*names):
    """What every node's agent says it answers."""
    from types import SimpleNamespace

    return patch.object(
        models_tool, "_facts_of", lambda _node: SimpleNamespace(capabilities=[*names])
    )


def _snapshot_names(repo: Path, commit: str = SAMPLE_COMMIT) -> set[str]:
    return {p.name for p in (repo / "snapshots" / commit).iterdir()}


def _blob_names(repo: Path) -> set[str]:
    return {p.name for p in (repo / "blobs").iterdir()}


def _narrow(patterns=None, **kwargs):
    return models_tool.narrow_model(SAMPLE_MODEL, patterns or KEEP, **kwargs)


def _replicate_whole(nodes, *names):
    result = models_tool.replicate_to_nodes(SAMPLE_MODEL, list(names), client=nodes)
    assert result["ok"] is True


# ── The control node's copy ──────────────────────────────────────────────────


class TestTheCopyOnTheControlNode:
    def test_the_files_outside_the_patterns_go_and_the_kept_ones_stay(self, repo):
        gone_blob = blob_for(repo, SAMPLE_COMMIT, GONE)

        result = _narrow()

        row = result["copies"][0]
        assert row["node"] == ""
        assert row["state"] == models_tool.NARROW_NARROWED
        assert row["freed_bytes"] == GONE_BYTES
        assert row["files_removed"] == 1
        assert result["revision"] == SAMPLE_COMMIT
        assert _snapshot_names(repo) == KEPT
        assert not gone_blob.exists()
        for name in KEPT:
            assert (repo / "snapshots" / SAMPLE_COMMIT / name).read_bytes() == (
                SAMPLE_FILES[name]
            )

    def test_the_marker_records_the_filter_as_a_filtered_download_would(self, repo):
        _narrow()

        marker = hub_cache.read_marker(str(repo))
        assert hub_cache.marker_patterns(marker, SAMPLE_COMMIT) == KEEP
        assert marker["revision"] == SAMPLE_COMMIT
        assert marker["files"] == len(KEPT)
        assert marker["bytes"] == sum(len(SAMPLE_FILES[n]) for n in KEPT)
        assert hub_cache.MARKER_NARROWING not in marker

    def test_the_narrowed_copy_still_verifies(self, repo):
        _narrow()

        report = hub_cache.verify_snapshot(str(repo))
        assert report["state"] == hub_cache.STATE_VERIFIED
        assert report["filtered"] is True
        assert report["files_expected"] == len(KEPT)

    def test_the_catalogue_still_lists_a_narrowed_model(self, repo):
        """``intent._present`` asks the catalogue by repository, and it answers."""
        _narrow()

        assert models_tool.get_model(SAMPLE_MODEL) is not None

    def test_a_second_narrowing_reads_the_marker_and_touches_nothing(self, repo):
        _narrow()
        before = sorted(p.stat().st_mtime_ns for p in repo.rglob("*"))
        said: list = []

        with (
            patch.object(
                hub_cache, "verify_snapshot", side_effect=AssertionError("listed")
            ),
            patch.object(
                hub_cache, "narrow_snapshot", side_effect=AssertionError("deleted")
            ),
        ):
            result = _narrow(notify=lambda event, row: said.append(event))

        assert result["copies"][0]["state"] == models_tool.NARROW_UNCHANGED
        assert result["freed_bytes"] == 0
        assert said == []
        assert sorted(p.stat().st_mtime_ns for p in repo.rglob("*")) == before

    def test_patterns_that_match_no_file_delete_nothing(self, repo):
        """A typo in the recipe must not be the deletion of a model."""
        result = _narrow(["*.safetensor", "modle-*"])

        row = result["copies"][0]
        assert row["state"] == models_tool.NARROW_SKIPPED
        assert "match no file" in row["reason"]
        assert _snapshot_names(repo) == set(SAMPLE_FILES)
        assert hub_cache.read_marker(str(repo)) is None

    def test_no_patterns_at_all_delete_nothing(self, repo):
        result = models_tool.narrow_model(SAMPLE_MODEL, ["", "  "])

        assert result["copies"][0]["state"] == models_tool.NARROW_SKIPPED
        assert _snapshot_names(repo) == set(SAMPLE_FILES)

    def test_a_copy_that_does_not_verify_is_left_alone(self, repo):
        truncate(blob_for(repo, SAMPLE_COMMIT, "model-00001-of-00002.safetensors"), 10)

        result = _narrow()

        row = result["copies"][0]
        assert row["state"] == models_tool.NARROW_SKIPPED
        assert "partial" in row["reason"]
        assert _snapshot_names(repo) == set(SAMPLE_FILES)
        assert hub_cache.read_marker(str(repo)) is None

    def test_a_copy_without_a_manifest_is_left_alone(self, repo):
        """Structure alone cannot say which files the patterns keep."""
        (repo / "trees" / f"{SAMPLE_COMMIT}.json").unlink()

        result = _narrow()

        assert result["copies"][0]["state"] == models_tool.NARROW_SKIPPED
        assert "manifest" in result["copies"][0]["reason"]
        assert _snapshot_names(repo) == set(SAMPLE_FILES)

    def test_a_blob_another_snapshot_still_links_stays(self, hub, repo):
        """The cache stores a blob once and links it from every revision."""
        other = repo / "snapshots" / OTHER_COMMIT
        other.mkdir()
        shared = blob_for(repo, SAMPLE_COMMIT, GONE)
        (other / GONE).symlink_to(os.path.relpath(shared, other))

        result = _narrow()

        row = result["copies"][0]
        assert row["state"] == models_tool.NARROW_NARROWED
        assert row["freed_bytes"] == 0
        assert "another revision" in row["reason"]
        assert GONE not in _snapshot_names(repo)
        assert shared.exists()
        assert (other / GONE).read_bytes() == SAMPLE_FILES[GONE]

    def test_another_revisions_files_and_blobs_are_never_touched(self, hub, repo):
        files = {"config.json": b'{"v": 2}', GONE: b"\x09" * 5000}
        build_cache_entry(hub, SAMPLE_MODEL, OTHER_COMMIT, files, ref="older")

        _narrow()

        other = repo / "snapshots" / OTHER_COMMIT
        assert {p.name for p in other.iterdir()} == set(files)
        for name, data in files.items():
            assert (other / name).read_bytes() == data
        assert _snapshot_names(repo) == KEPT

    def test_another_model_is_never_touched(self, hub, repo):
        other = build_cache_entry(
            hub, "acme/other-7b", SAMPLE_COMMIT, dict(SAMPLE_FILES)
        )
        before = sorted(str(p) for p in other.rglob("*"))

        _narrow()

        assert sorted(str(p) for p in other.rglob("*")) == before
        assert hub_cache.read_marker(str(other)) is None

    def test_a_file_the_manifest_does_not_list_is_left_where_it_is(self, repo):
        stray = repo / "snapshots" / SAMPLE_COMMIT / "notes.txt"
        stray.write_text("the operator's own")

        _narrow()

        assert stray.read_text() == "the operator's own"

    def test_a_copy_downloaded_with_a_narrower_filter_is_left_alone(self, repo):
        """Recording a filter the copy cannot satisfy would make it partial."""
        (repo / "snapshots" / SAMPLE_COMMIT / "tokenizer.json").unlink()
        hub_cache.write_marker(
            str(repo),
            {
                "revision": SAMPLE_COMMIT,
                "allow_patterns": ["config.json", "*.safetensors"],
            },
        )

        result = _narrow()

        row = result["copies"][0]
        assert row["state"] == models_tool.NARROW_SKIPPED
        assert "tokenizer.json" in row["reason"]
        assert GONE in _snapshot_names(repo)
        marker = hub_cache.read_marker(str(repo))
        assert marker["allow_patterns"] == ["config.json", "*.safetensors"]

    def test_a_copy_downloaded_with_a_wider_filter_is_narrowed_further(self, repo):
        hub_cache.write_marker(
            str(repo),
            {"revision": SAMPLE_COMMIT, "allow_patterns": ["*.json", "*.safetensors"]},
        )

        result = _narrow()

        assert result["copies"][0]["state"] == models_tool.NARROW_NARROWED
        assert _snapshot_names(repo) == KEPT
        assert hub_cache.verify_snapshot(str(repo))["state"] == "verified"

    def test_a_narrowing_cut_short_is_finished_by_the_next_one(self, repo):
        """The filter goes down before the first file, so a copy interrupted
        between two files is a filtered copy with files left over."""
        with patch.object(
            hub_cache, "narrow_snapshot", side_effect=OSError("the disk went away")
        ):
            first = _narrow()

        assert first["copies"][0]["state"] == models_tool.NARROW_FAILED
        assert "the disk went away" in first["copies"][0]["reason"]
        assert hub_cache.verify_snapshot(str(repo))["state"] == "verified"
        assert GONE in _snapshot_names(repo)

        second = _narrow()

        assert second["copies"][0]["state"] == models_tool.NARROW_NARROWED
        assert second["copies"][0]["freed_bytes"] == GONE_BYTES
        assert _snapshot_names(repo) == KEPT

    def test_a_reason_to_stop_given_before_the_first_file_stops_it(self, repo):
        said: list = []

        result = _narrow(
            proceed=lambda: "another run uses it",
            notify=lambda event, row: said.append(event),
        )

        row = result["copies"][0]
        assert row["state"] == models_tool.NARROW_SKIPPED
        assert row["reason"] == "another run uses it"
        assert said == []
        assert _snapshot_names(repo) == set(SAMPLE_FILES)
        assert hub_cache.read_marker(str(repo)) is None

    def test_a_running_download_of_the_model_defers_it(self, repo):
        job = {"id": "job-1", "model": SAMPLE_MODEL, "status": "running"}
        with patch.dict(models_tool._jobs, {"job-1": job}):
            result = _narrow()

        assert result["copies"][0]["state"] == models_tool.NARROW_SKIPPED
        assert "job-1" in result["copies"][0]["reason"]
        assert _snapshot_names(repo) == set(SAMPLE_FILES)

    def test_each_copy_is_announced_when_it_starts_and_when_it_ends(self, repo):
        said: list = []

        _narrow(notify=lambda event, row: said.append((event, dict(row))))

        assert [event for event, _row in said] == ["started", "finished"]
        assert said[0][1]["bytes_expected"] == GONE_BYTES
        assert said[1][1]["freed_bytes"] == GONE_BYTES
        assert said[1][1]["state"] == models_tool.NARROW_NARROWED


# ── A copy as older downloads left it ────────────────────────────────────────

#: What a one-file download made after the whole revision was already here
#: left on the marker: a filter far narrower than what is on disk.
STALE = ["config.json"]


def _strip_manifest(entry: Path) -> dict:
    """Take ``trees/`` out of a cache entry, as an older download left it."""
    import shutil

    trees = json.loads((entry / "trees" / f"{SAMPLE_COMMIT}.json").read_text())
    shutil.rmtree(entry / "trees")
    return trees


def _stale_marker(entry: Path) -> None:
    hub_cache.write_marker(
        str(entry),
        {
            "revision": SAMPLE_COMMIT,
            "allow_patterns": STALE,
            "files": 1,
            "evidence": hub_cache.EVIDENCE_DOWNLOAD,
        },
    )


@pytest.fixture
def storeless(repo) -> Path:
    """The control node's copy with no manifest in it, and none in the store."""
    _strip_manifest(repo)
    return repo


@pytest.fixture
def stored(repo) -> Path:
    """The same copy, with the revision's manifest kept in the control plane's
    store for *another* copy, as presence leaves it for a node."""
    trees = _strip_manifest(repo)
    models_tool._store_manifest(SAMPLE_MODEL, SAMPLE_COMMIT, "main", trees, "spark-2")
    return repo


class TestACopyWithNoManifestOfItsOwn:
    def test_it_is_narrowed_by_the_manifest_the_store_holds_for_the_revision(
        self, stored
    ):
        result = _narrow()

        row = result["copies"][0]
        assert row["state"] == models_tool.NARROW_NARROWED, row["reason"]
        assert row["freed_bytes"] == GONE_BYTES
        assert _snapshot_names(stored) == KEPT

    def test_the_manifest_is_put_into_the_copy_with_the_filter(self, stored):
        """From then on the verifier, presence and a pull read it there."""
        _narrow()

        assert hub_cache.read_manifest(str(stored), SAMPLE_COMMIT).keys() == (
            SAMPLE_FILES.keys()
        )
        report = hub_cache.verify_snapshot(str(stored))
        assert report["state"] == hub_cache.STATE_VERIFIED
        assert report["evidence"] == hub_cache.EVIDENCE_MANIFEST
        assert report["filtered"] is True
        assert report["files_expected"] == len(KEPT)

    def test_a_truncated_file_is_caught_by_that_manifest(self, stored):
        """Judged against the stored manifest, not on structure alone."""
        truncate(blob_for(stored, SAMPLE_COMMIT, "tokenizer.json"), 3)

        result = _narrow()

        row = result["copies"][0]
        assert row["state"] == models_tool.NARROW_SKIPPED
        assert "partial" in row["reason"]
        assert _snapshot_names(stored) == set(SAMPLE_FILES)
        assert not (stored / "trees").exists(), "a refused copy is left as it was"

    def test_with_no_manifest_anywhere_nothing_is_deleted_and_the_hub_is_not_asked(
        self, storeless
    ):
        with patch.object(
            models_tool, "_hub_manifest", side_effect=AssertionError("asked the hub")
        ):
            result = _narrow()

        row = result["copies"][0]
        assert row["state"] == models_tool.NARROW_SKIPPED
        assert "no manifest" in row["reason"]
        assert _snapshot_names(storeless) == set(SAMPLE_FILES)

    def test_a_second_narrowing_touches_nothing(self, stored):
        _narrow()

        with patch.object(
            hub_cache, "narrow_snapshot", side_effect=AssertionError("deleted")
        ):
            again = _narrow()

        assert again["copies"][0]["state"] == models_tool.NARROW_UNCHANGED

    def test_the_plan_is_told_how_much_would_go(self, stored):
        assert models_tool.narrow_pending(SAMPLE_MODEL, KEEP) == {
            "pending": True,
            "bytes": GONE_BYTES,
        }
        assert not (stored / "trees").exists(), "asking writes nothing"


class TestAMarkerThatSaysLessThanTheCopyHolds:
    def test_a_whole_copy_under_a_stale_narrower_marker_is_narrowed(self, repo):
        """The files on disk and the manifest decide, not the marker alone."""
        _stale_marker(repo)

        result = _narrow()

        row = result["copies"][0]
        assert row["state"] == models_tool.NARROW_NARROWED, row["reason"]
        assert row["freed_bytes"] == GONE_BYTES
        assert _snapshot_names(repo) == KEPT

    def test_the_new_marker_replaces_the_stale_one(self, repo):
        _stale_marker(repo)

        _narrow()

        marker = hub_cache.read_marker(str(repo))
        assert marker["allow_patterns"] == KEEP
        assert marker["files"] == len(KEPT)
        assert hub_cache.verify_snapshot(str(repo))["files_expected"] == len(KEPT)

    def test_a_copy_that_is_not_whole_under_such_a_marker_is_still_left_alone(
        self, repo
    ):
        _stale_marker(repo)
        (repo / "snapshots" / SAMPLE_COMMIT / "tokenizer.json").unlink()

        result = _narrow()

        row = result["copies"][0]
        assert row["state"] == models_tool.NARROW_SKIPPED
        assert "filter that leaves out" in row["reason"]
        assert GONE in _snapshot_names(repo)
        assert hub_cache.read_marker(str(repo))["allow_patterns"] == STALE

    def test_the_plan_figure_assumes_the_copy_is_whole(self, repo):
        _stale_marker(repo)

        assert models_tool.narrow_pending(SAMPLE_MODEL, KEEP) == {
            "pending": True,
            "bytes": GONE_BYTES,
        }

    def test_the_copy_the_cluster_holds_no_manifest_and_a_stale_marker(self, stored):
        """Both at once: 49 files, no ``trees/``, a marker naming one file."""
        _stale_marker(stored)

        result = _narrow()

        assert result["copies"][0]["state"] == models_tool.NARROW_NARROWED
        assert _snapshot_names(stored) == KEPT
        assert hub_cache.read_marker(str(stored))["allow_patterns"] == KEEP


@requires_rsync
class TestSuchACopyOnTheControlNodeAndOnANode:
    @pytest.fixture
    def as_on_the_cluster(self, repo, nodes):
        """Control node and node both hold every file, neither holds a
        manifest in its entry, and both carry the stale one-file marker."""
        _replicate_whole(nodes, "n1")
        trees = _strip_manifest(repo)
        models_tool._store_manifest(
            SAMPLE_MODEL, SAMPLE_COMMIT, "main", trees, "spark-2"
        )
        _stale_marker(repo)
        there = nodes.node_repo("n1")
        _strip_manifest(there)
        _stale_marker(there)
        return there

    def test_both_copies_are_narrowed(self, repo, as_on_the_cluster, agents, pruned):
        result = _narrow(nodes=["n1"], services=agents)

        control, node = result["copies"]
        assert control["state"] == models_tool.NARROW_NARROWED, control["reason"]
        assert node["state"] == models_tool.NARROW_NARROWED, node["reason"]
        assert node["freed_bytes"] == GONE_BYTES
        assert pruned[0]["keep"] == sorted(KEPT)
        assert _snapshot_names(repo) == KEPT
        assert _snapshot_names(as_on_the_cluster) == KEPT

    def test_presence_then_reads_both_verified_by_the_new_filter(
        self, repo, as_on_the_cluster, agents
    ):
        _narrow(nodes=["n1"], services=agents)

        answer = models_tool.presence(SAMPLE_MODEL, ["n1"], services=agents)

        assert answer["revision"] == SAMPLE_COMMIT
        assert answer["local"] is True
        assert answer["local_state"] == hub_cache.STATE_VERIFIED
        assert answer["local_filtered"] is True
        assert answer["local_report"]["allow_patterns"] == KEEP
        assert answer["local_report"]["files_expected"] == len(KEPT)
        node = answer["nodes"][0]
        assert node["state"] == hub_cache.STATE_VERIFIED
        assert node["filtered"] is True
        assert node["files_expected"] == len(KEPT)

    def test_a_node_missing_a_file_under_its_stale_marker_is_left_alone(
        self, repo, as_on_the_cluster, agents, pruned
    ):
        (as_on_the_cluster / "snapshots" / SAMPLE_COMMIT / "tokenizer.json").unlink()

        result = _narrow(nodes=["n1"], services=agents)

        control, node = result["copies"]
        assert control["state"] == models_tool.NARROW_NARROWED
        assert node["state"] == models_tool.NARROW_SKIPPED
        assert "filter that leaves out" in node["reason"]
        assert pruned == []
        assert GONE in _snapshot_names(as_on_the_cluster)


# ── The layout rules, on their own ───────────────────────────────────────────


class TestNarrowSnapshot:
    def test_a_manifest_key_that_leaves_the_snapshot_is_refused_first(self, repo):
        path = hub_cache.manifest_path(str(repo), SAMPLE_COMMIT)
        data = json.loads(Path(path).read_text())
        outside = repo.parent / "outside.bin"
        outside.write_bytes(b"not a model file")
        data["files"]["../../../outside.bin"] = {"size": 16}
        Path(path).write_text(json.dumps(data))

        with pytest.raises(ValueError, match="not a path inside the snapshot"):
            hub_cache.narrow_snapshot(str(repo), SAMPLE_COMMIT, KEPT)

        assert outside.exists()
        assert _snapshot_names(repo) == set(SAMPLE_FILES)

    def test_narrowing_flags_the_marker_and_narrowed_to_reads_it(self, repo):
        assert models_tool.narrowed_to(SAMPLE_MODEL) is None

        _narrow()

        marker = hub_cache.read_marker(str(repo))
        assert marker[hub_cache.MARKER_NARROWED] is True
        assert models_tool.narrowed_to(SAMPLE_MODEL) == KEEP

    def test_a_filtered_download_is_not_a_narrowed_copy(self, repo):
        hub_cache.write_marker(
            str(repo),
            hub_cache.marker_payload(
                SAMPLE_MODEL, SAMPLE_COMMIT, {}, allow_patterns=KEEP
            ),
        )
        assert models_tool.narrowed_to(SAMPLE_MODEL) is None

    @pytest.mark.skipif(os.geteuid() == 0, reason="root reads a mode-000 directory")
    def test_a_revision_that_cannot_be_read_removes_nothing(self, repo):
        """A revision that was not read protects nothing, so nothing may go."""
        older = repo / "snapshots" / OTHER_COMMIT
        older.mkdir()
        older.chmod(0o000)
        try:
            with pytest.raises(OSError):
                hub_cache.narrow_snapshot(str(repo), SAMPLE_COMMIT, KEPT)
        finally:
            older.chmod(0o755)

        assert _snapshot_names(repo) == set(SAMPLE_FILES)
        assert len(_blob_names(repo)) == len(SAMPLE_FILES)

    def test_a_blob_linked_through_another_spelling_of_its_path_stays(
        self, tmp_path, repo
    ):
        """Another revision links the shard by an absolute path through a link
        to the hub: read as written it names nothing in ``blobs``."""
        blob = blob_for(repo, SAMPLE_COMMIT, GONE)
        alias = tmp_path / "alias"
        alias.symlink_to(repo.parent)
        older = repo / "snapshots" / OTHER_COMMIT
        older.mkdir()
        (older / GONE).symlink_to(alias / repo.name / "blobs" / blob.name)

        removed = hub_cache.narrow_snapshot(str(repo), SAMPLE_COMMIT, KEPT)

        assert removed["removed"] == [GONE]
        assert removed["shared"] == [GONE]
        assert (older / GONE).read_bytes() == SAMPLE_FILES[GONE]

    def test_keeping_nothing_of_the_revision_is_refused(self, repo):
        with pytest.raises(ValueError, match="nothing of the revision"):
            hub_cache.narrow_snapshot(str(repo), SAMPLE_COMMIT, {"not-in-it.bin"})
        with pytest.raises(ValueError, match="nothing of the revision"):
            hub_cache.narrow_snapshot(str(repo), SAMPLE_COMMIT, set())
        assert _snapshot_names(repo) == set(SAMPLE_FILES)

    def test_a_blob_kept_in_a_shared_store_is_unlinked_not_followed(self, hub, repo):
        """A blob that is itself a link out of the entry: the link goes, and
        the bytes it names are somebody else's to keep."""
        blob = blob_for(repo, SAMPLE_COMMIT, GONE)
        blob = repo / "blobs" / blob.name
        shared = hub / "blobs" / blob.name
        shared.parent.mkdir(parents=True)
        blob.rename(shared)
        blob.symlink_to(Path("..") / ".." / "blobs" / blob.name)

        removed = hub_cache.narrow_snapshot(str(repo), SAMPLE_COMMIT, KEPT)

        assert removed["removed"] == [GONE]
        assert removed["freed_bytes"] == 0
        assert not blob.is_symlink()
        assert shared.read_bytes() == SAMPLE_FILES[GONE]

    def test_two_entries_of_one_blob_free_it_once(self, hub):
        same = b"\x07" * 3000
        entry = build_cache_entry(
            hub,
            "acme/twins",
            SAMPLE_COMMIT,
            {"config.json": b"{}", "a.safetensors": same, "b.safetensors": same},
        )

        removed = hub_cache.narrow_snapshot(str(entry), SAMPLE_COMMIT, {"config.json"})

        assert sorted(removed["removed"]) == ["a.safetensors", "b.safetensors"]
        assert removed["freed_bytes"] == len(same)
        assert removed["shared"] == []
        assert len(_blob_names(entry)) == 1

    def test_a_blob_one_kept_entry_still_links_stays(self, hub):
        same = b"\x07" * 3000
        entry = build_cache_entry(
            hub,
            "acme/twins",
            SAMPLE_COMMIT,
            {"keep.safetensors": same, "drop.safetensors": same},
        )

        removed = hub_cache.narrow_snapshot(
            str(entry), SAMPLE_COMMIT, {"keep.safetensors"}
        )

        assert removed["freed_bytes"] == 0
        assert removed["shared"] == ["drop.safetensors"]
        assert (entry / "snapshots" / SAMPLE_COMMIT / "keep.safetensors").read_bytes()

    def test_a_directory_left_empty_goes_with_its_files(self, hub):
        entry = build_cache_entry(
            hub,
            "acme/nested",
            SAMPLE_COMMIT,
            {"config.json": b"{}", "vae/weights.safetensors": b"\x01" * 100},
        )

        hub_cache.narrow_snapshot(str(entry), SAMPLE_COMMIT, {"config.json"})

        assert not (entry / "snapshots" / SAMPLE_COMMIT / "vae").exists()


# ── The copies on the run's nodes ────────────────────────────────────────────


@requires_rsync
class TestTheCopiesOnTheNodes:
    def test_a_nodes_agent_is_sent_exactly_the_paths_to_keep(
        self, repo, nodes, agents, pruned, journal
    ):
        _replicate_whole(nodes, "n1")

        result = _narrow(nodes=["n1"], services=agents)

        control, node = result["copies"]
        assert control["state"] == models_tool.NARROW_NARROWED
        assert node["node"] == "n1"
        assert node["state"] == models_tool.NARROW_NARROWED
        assert len(pruned) == 1
        assert pruned[0]["revision"] == SAMPLE_COMMIT
        assert pruned[0]["keep"] == sorted(KEPT)
        assert pruned[0]["marker"]["allow_patterns"] == KEEP
        assert pruned[0]["marker"]["revision"] == SAMPLE_COMMIT
        # Nothing is removed whole and nothing is sent back any more.
        assert "remove_snapshot" not in journal
        assert nodes.copy_dirs == [] or len(nodes.copy_dirs) == 1  # the first copy

    def test_the_files_outside_the_patterns_go_from_the_node_and_the_rest_stay(
        self, repo, nodes, agents
    ):
        _replicate_whole(nodes, "n1")

        result = _narrow(nodes=["n1"], services=agents)

        node = result["copies"][1]
        assert node["freed_bytes"] == GONE_BYTES
        assert node["files_removed"] == 1
        assert result["freed_bytes"] == 2 * GONE_BYTES
        there = nodes.node_repo("n1")
        assert _snapshot_names(there) == KEPT
        assert len(_blob_names(there)) == len(KEPT)
        for name in KEPT:
            assert (there / "snapshots" / SAMPLE_COMMIT / name).read_bytes() == (
                SAMPLE_FILES[name]
            )

    def test_a_prune_cut_short_on_a_node_is_finished_by_the_next_one(
        self, repo, nodes, agents, pruned
    ):
        """The agent records the filter before the first file goes, so a prune
        stopped there leaves a marker that already names it over every file.
        The listing, not the marker, says there is still work to do."""
        _replicate_whole(nodes, "n1")
        there = nodes.node_repo("n1")
        hub_cache.write_marker(
            str(there),
            hub_cache.marker_payload(
                SAMPLE_MODEL, SAMPLE_COMMIT, {}, allow_patterns=KEEP
            ),
        )
        assert GONE in _snapshot_names(there)

        node = _narrow(nodes=["n1"], services=agents)["copies"][1]

        assert node["state"] == models_tool.NARROW_NARROWED
        assert len(pruned) == 1
        assert _snapshot_names(there) == KEPT
        assert len(_blob_names(there)) == len(KEPT)

    def test_a_finished_prune_is_left_alone(self, repo, nodes, agents, pruned):
        _replicate_whole(nodes, "n1")
        _narrow(nodes=["n1"], services=agents)
        pruned.clear()

        node = _narrow(nodes=["n1"], services=agents)["copies"][1]

        assert node["state"] == models_tool.NARROW_UNCHANGED
        assert pruned == []

    def test_a_cut_short_prune_whose_kept_files_are_broken_is_left_alone(
        self, repo, nodes, agents, pruned
    ):
        _replicate_whole(nodes, "n1")
        there = nodes.node_repo("n1")
        hub_cache.write_marker(
            str(there),
            hub_cache.marker_payload(
                SAMPLE_MODEL, SAMPLE_COMMIT, {}, allow_patterns=KEEP
            ),
        )
        truncate(blob_for(there, SAMPLE_COMMIT, "config.json"), 2)

        node = _narrow(nodes=["n1"], services=agents)["copies"][1]

        assert node["state"] == models_tool.NARROW_SKIPPED
        assert "stopped half way" in node["reason"]
        assert pruned == []
        assert GONE in _snapshot_names(there)

    def test_the_nodes_marker_records_the_same_filter(self, repo, nodes, agents):
        _replicate_whole(nodes, "n1")

        _narrow(nodes=["n1"], services=agents)

        marker = hub_cache.read_marker(str(nodes.node_repo("n1")))
        assert hub_cache.marker_patterns(marker, SAMPLE_COMMIT) == KEEP

    def test_presence_says_verified_on_the_node_and_on_the_control_node(
        self, repo, nodes, agents
    ):
        """What the copy stage before the next start asks, so it sends nothing."""
        _replicate_whole(nodes, "n1")
        _narrow(nodes=["n1"], services=agents)

        answer = models_tool.presence(SAMPLE_MODEL, ["n1"], services=agents)

        assert answer["local"] is True
        assert answer["local_state"] == hub_cache.STATE_VERIFIED
        assert answer["local_filtered"] is True
        assert answer["nodes"][0]["state"] == hub_cache.STATE_VERIFIED
        assert answer["nodes"][0]["filtered"] is True
        assert answer["nodes"][0]["files_expected"] == len(KEPT)

    def test_a_copy_asked_for_after_narrowing_has_nothing_to_send(
        self, repo, nodes, agents
    ):
        _replicate_whole(nodes, "n1")
        _narrow(nodes=["n1"], services=agents)
        nodes.copy_dirs.clear()

        again = models_tool.replicate_to_nodes(SAMPLE_MODEL, ["n1"], client=nodes)

        assert again["ok"] is True
        assert again["results"][0]["skipped"] is True
        assert nodes.copy_dirs == []

    def test_the_copy_stage_of_the_next_deploy_finds_nothing_to_send(
        self, repo, nodes, agents
    ):
        """So the next start is inline: no ``pulling`` record, no transfer."""
        from types import SimpleNamespace

        from spark_pulse import tools
        from spark_pulse.tools.backends.docker import replication

        _replicate_whole(nodes, "n1")
        _narrow(nodes=["n1"], services=agents)
        plan = SimpleNamespace(
            deployment_id="next",
            model=SAMPLE_MODEL,
            downloads=[],
            rpc_port=None,
            rank_plans=[SimpleNamespace(node="n1", is_head=True)],
        )

        with (
            patch.object(tools.models, "get_model", models_tool.get_model),
            patch.object(
                tools.models,
                "presence",
                lambda model, names, **_kw: models_tool.presence(
                    model, names, services=agents
                ),
            ),
        ):
            copies, warnings = replication.needed(plan)

        assert copies == []
        assert warnings == []

    def test_a_second_narrowing_asks_each_node_once_and_prunes_nothing(
        self, repo, nodes, agents, journal, pruned
    ):
        _replicate_whole(nodes, "n1")
        _narrow(nodes=["n1"], services=agents)
        journal.clear()
        pruned.clear()
        said: list = []

        result = _narrow(
            nodes=["n1"],
            services=agents,
            notify=lambda event, row: said.append(event),
        )

        assert [r["state"] for r in result["copies"]] == [
            models_tool.NARROW_UNCHANGED,
            models_tool.NARROW_UNCHANGED,
        ]
        assert journal == ["list_snapshot"]
        assert pruned == []
        assert said == []

    def test_a_node_whose_copy_does_not_verify_is_left_alone(
        self, repo, nodes, agents, pruned
    ):
        _replicate_whole(nodes, "n1")
        there = nodes.node_repo("n1")
        (there / "snapshots" / SAMPLE_COMMIT / "tokenizer.json").unlink()

        result = _narrow(nodes=["n1"], services=agents)

        node = result["copies"][1]
        assert node["state"] == models_tool.NARROW_SKIPPED
        assert "partial" in node["reason"]
        assert pruned == []
        assert GONE in _snapshot_names(there)

    def test_another_revision_on_the_node_keeps_its_files_and_the_node_is_narrowed(
        self, hub, repo, nodes, agents
    ):
        """The agent prunes one revision and keeps a blob another still links,
        so a second revision no longer forces the node to be left alone."""
        _replicate_whole(nodes, "n1")
        there = nodes.node_repo("n1")
        other = there / "snapshots" / OTHER_COMMIT
        other.mkdir()
        shared = blob_for(there, SAMPLE_COMMIT, GONE)
        (other / GONE).symlink_to(os.path.relpath(shared, other))
        (other / "old-only.json").write_text("{}")

        result = _narrow(nodes=["n1"], services=agents)

        node = result["copies"][1]
        assert node["state"] == models_tool.NARROW_NARROWED
        assert node["freed_bytes"] == 0, "the other revision still holds the bytes"
        assert _snapshot_names(there) == KEPT
        assert (other / GONE).read_bytes() == SAMPLE_FILES[GONE]
        assert (other / "old-only.json").read_text() == "{}"

    def test_a_file_on_the_node_the_manifest_does_not_list_is_kept(
        self, repo, nodes, agents, pruned
    ):
        """The agent removes whatever it is not told to keep, so it is told."""
        _replicate_whole(nodes, "n1")
        stray = nodes.node_repo("n1") / "snapshots" / SAMPLE_COMMIT / "notes.txt"
        stray.write_text("the operator's own")

        _narrow(nodes=["n1"], services=agents)

        assert pruned[0]["keep"] == sorted([*KEPT, "notes.txt"])
        assert stray.read_text() == "the operator's own"

    def test_a_node_that_cannot_be_asked_is_left_and_the_rest_go_on(
        self, repo, nodes, agents
    ):
        _replicate_whole(nodes, "n1", "n2")

        def _resolve(node):
            if node.label == "n1":
                raise RuntimeError("agent is not connected")
            return agents(node)

        result = _narrow(nodes=["n1", "n2"], services=_resolve)

        _control, first, second = result["copies"]
        assert first["state"] == models_tool.NARROW_SKIPPED
        assert "agent is not connected" in first["reason"]
        assert second["state"] == models_tool.NARROW_NARROWED
        assert GONE in _snapshot_names(nodes.node_repo("n1"))
        assert _snapshot_names(nodes.node_repo("n2")) == KEPT

    def test_a_node_whose_agent_is_older_is_skipped_and_the_others_are_narrowed(
        self, repo, nodes, agents, pruned
    ):
        from types import SimpleNamespace

        _replicate_whole(nodes, "n1", "n2")

        def _facts(node):
            known = ["probe_serve_process", "peer_pull"]
            if node == "n2":
                known.append(models_tool.CAP_PRUNE_SNAPSHOT)
            return SimpleNamespace(capabilities=known)

        with patch.object(models_tool, "_facts_of", _facts):
            result = _narrow(nodes=["n1", "n2"], services=agents)

        _control, old, current = result["copies"]
        assert old["state"] == models_tool.NARROW_SKIPPED
        assert "the agent on n1 is older than this control plane" in old["reason"]
        assert "Update agent" in old["reason"]
        assert current["state"] == models_tool.NARROW_NARROWED
        assert len(pruned) == 1, "the older agent was never sent the operation"
        assert _snapshot_names(nodes.node_repo("n1")) == set(SAMPLE_FILES)
        assert _snapshot_names(nodes.node_repo("n2")) == KEPT

    def test_an_agent_that_says_it_was_sent_nothing_is_an_older_agent(
        self, repo, nodes, agents
    ):
        """An agent that never listed what it answers is asked, and one that
        does not know the operation receives a command with nothing in it."""
        from spark_pulse.agent.errors import NodeOperationError

        _replicate_whole(nodes, "n1")

        def _resolve(node):
            service = agents(node)
            service.prune_snapshot = lambda *_a, **_kw: (_ for _ in ()).throw(
                NodeOperationError("n1", "ValueError", "command carries no op")
            )
            return service

        result = _narrow(nodes=["n1"], services=_resolve)

        node = result["copies"][1]
        assert node["state"] == models_tool.NARROW_SKIPPED
        assert "older than this control plane" in node["reason"]
        assert _snapshot_names(nodes.node_repo("n1")) == set(SAMPLE_FILES)

    def test_an_agent_that_refuses_leaves_the_node_whole_and_says_why(
        self, repo, nodes, agents
    ):
        from spark_pulse.agent.errors import NodeOperationError

        _replicate_whole(nodes, "n1")

        def _resolve(node):
            service = agents(node)
            service.prune_snapshot = lambda *_a, **_kw: (_ for _ in ()).throw(
                NodeOperationError("n1", "RuntimeError", "could not remove x: EROFS")
            )
            return service

        said: list = []
        result = _narrow(
            nodes=["n1"],
            services=_resolve,
            notify=lambda event, row: said.append((event, row["node"], row["state"])),
        )

        node = result["copies"][1]
        assert node["state"] == models_tool.NARROW_FAILED
        assert "EROFS" in node["reason"]
        assert ("started", "n1", "narrowed") in said
        assert ("finished", "n1", "failed") in said
        assert _snapshot_names(nodes.node_repo("n1")) == set(SAMPLE_FILES)

    def test_a_node_without_the_model_is_no_warning(self, repo, nodes, agents, pruned):
        result = _narrow(nodes=["n1"], services=agents)

        assert result["copies"][1]["state"] == models_tool.NARROW_ABSENT
        assert pruned == []
        assert not nodes.node_repo("n1").exists()

    def test_the_nodes_are_skipped_when_the_control_nodes_copy_was_refused(
        self, repo, nodes, agents, journal
    ):
        """Presence judges a node by the copy here: narrowing past it would
        make the node read partial and be sent the wider set again."""
        _replicate_whole(nodes, "n1")
        truncate(blob_for(repo, SAMPLE_COMMIT, GONE), 3)

        result = _narrow(nodes=["n1"], services=agents)

        assert [r["state"] for r in result["copies"]] == [
            models_tool.NARROW_SKIPPED,
            models_tool.NARROW_SKIPPED,
        ]
        assert "judged by that one" in result["copies"][1]["reason"]
        assert journal == []

    def test_a_reason_to_stop_given_before_a_node_leaves_that_node_whole(
        self, repo, nodes, agents, pruned
    ):
        """Asked again before each copy: a run that began meanwhile is seen."""
        _replicate_whole(nodes, "n1")
        answers = iter([None, "deployment d2 uses it too"])

        result = _narrow(
            nodes=["n1"],
            services=agents,
            proceed=lambda: next(answers),
        )

        control, node = result["copies"]
        assert control["state"] == models_tool.NARROW_NARROWED
        assert node["state"] == models_tool.NARROW_SKIPPED
        assert node["reason"] == "deployment d2 uses it too"
        assert pruned == []
        assert _snapshot_names(nodes.node_repo("n1")) == set(SAMPLE_FILES)

    def test_the_control_node_is_not_asked_as_one_of_its_own_nodes(
        self, repo, nodes, agents, journal
    ):
        result = _narrow(nodes=["", "127.0.0.1"], services=agents)

        assert [r["node"] for r in result["copies"]] == [""]
        assert journal == []


@requires_rsync
class TestAModelThatLivesOnlyOnTheNodes:
    """No copy on the control node: a node is judged by the manifest the store
    kept for it when the model was downloaded there."""

    @pytest.fixture
    def only_on_n1(self, hub, repo, nodes):
        import shutil

        _replicate_whole(nodes, "n1")
        trees = json.loads((repo / "trees" / f"{SAMPLE_COMMIT}.json").read_text())
        models_tool._store_manifest(SAMPLE_MODEL, SAMPLE_COMMIT, "main", trees, "n1")
        shutil.rmtree(repo)
        return nodes.node_repo("n1")

    def test_the_node_is_narrowed_by_the_manifest_kept_for_it(
        self, only_on_n1, agents, pruned
    ):
        result = _narrow(nodes=["n1"], services=agents)

        control, node = result["copies"]
        assert control["state"] == models_tool.NARROW_ABSENT
        assert node["state"] == models_tool.NARROW_NARROWED
        assert node["freed_bytes"] == GONE_BYTES
        assert result["revision"] == SAMPLE_COMMIT
        assert pruned[0]["keep"] == sorted(KEPT)
        assert _snapshot_names(only_on_n1) == KEPT

    def test_presence_then_says_verified_for_the_node(self, only_on_n1, agents):
        """The filter is recorded in the store too, which is what presence
        judges a node by when this machine holds no copy."""
        _narrow(nodes=["n1"], services=agents)

        answer = models_tool.presence(SAMPLE_MODEL, ["n1"], services=agents)

        assert answer["local"] is False
        assert answer["nodes"][0]["state"] == hub_cache.STATE_VERIFIED
        assert answer["nodes"][0]["filtered"] is True

    def test_a_second_narrowing_changes_nothing(self, only_on_n1, agents, pruned):
        _narrow(nodes=["n1"], services=agents)
        pruned.clear()

        again = _narrow(nodes=["n1"], services=agents)

        assert again["copies"][1]["state"] == models_tool.NARROW_UNCHANGED
        assert pruned == []

    def test_patterns_that_match_nothing_delete_nothing_there_either(
        self, only_on_n1, agents, pruned
    ):
        result = _narrow(["*.safetensor"], nodes=["n1"], services=agents)

        assert result["copies"][1]["state"] == models_tool.NARROW_SKIPPED
        assert "match no file" in result["copies"][1]["reason"]
        assert pruned == []

    def test_a_node_with_no_manifest_kept_for_it_is_left_alone(
        self, hub, repo, nodes, agents, journal
    ):
        """Nothing here says which files the patterns keep, and the hub is
        not asked on the way to a deletion."""
        import shutil

        _replicate_whole(nodes, "n1")
        shutil.rmtree(repo)

        result = _narrow(nodes=["n1"], services=agents)

        node = result["copies"][1]
        assert node["state"] == models_tool.NARROW_SKIPPED
        assert "no manifest was kept" in node["reason"]
        assert journal == []
        assert _snapshot_names(nodes.node_repo("n1")) == set(SAMPLE_FILES)


class TestWhatADeployWouldDelete:
    """``narrow_pending``: the plan's warning reads it before the fact."""

    def test_a_whole_copy_says_how_much_would_go(self, repo):
        assert models_tool.narrow_pending(SAMPLE_MODEL, KEEP) == {
            "pending": True,
            "bytes": GONE_BYTES,
        }
        assert _snapshot_names(repo) == set(SAMPLE_FILES), "it only reads"

    def test_a_narrowed_copy_has_nothing_pending(self, repo):
        _narrow()

        assert models_tool.narrow_pending(SAMPLE_MODEL, KEEP) == {
            "pending": False,
            "bytes": 0,
        }

    def test_what_cannot_be_told_is_pending_with_no_figure(self, hub, repo):
        unknown = {"pending": True, "bytes": None}
        assert models_tool.narrow_pending("acme/never-downloaded", KEEP) == unknown
        assert models_tool.narrow_pending(SAMPLE_MODEL, ["*.nothing"]) == unknown
        (repo / "trees" / f"{SAMPLE_COMMIT}.json").unlink()
        assert models_tool.narrow_pending(SAMPLE_MODEL, KEEP) == unknown


# ── Getting the whole model back ─────────────────────────────────────────────


def _wait_for(job_id, states, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        job = models_tool.get_download(job_id)
        if job and job["status"] in states:
            return job
        time.sleep(0.02)
    raise AssertionError(f"job {job_id} never reached {states}")


class TestAWholeDownloadAfterwards:
    def _download_everything(self, repo):
        snapshot = repo / "snapshots" / SAMPLE_COMMIT
        plan = [{"path": n, "size": len(d)} for n, d in sorted(SAMPLE_FILES.items())]

        def _fetch(**kwargs):
            path = snapshot / kwargs["filename"]
            if not path.exists():
                path.write_bytes(SAMPLE_FILES[kwargs["filename"]])
            return str(path)

        with (
            patch.object(models_tool, "_plan_files", return_value=plan),
            patch("huggingface_hub.hf_hub_download", side_effect=_fetch),
        ):
            job = models_tool.start_download(SAMPLE_MODEL)
            return _wait_for(job["id"], ("completed", "failed"))

    def test_a_narrowed_copy_downloaded_again_in_full_is_whole_again(self, repo):
        _narrow()
        assert hub_cache.verify_snapshot(str(repo))["filtered"] is True

        done = self._download_everything(repo)

        assert done["status"] == "completed"
        assert _snapshot_names(repo) == set(SAMPLE_FILES)
        assert hub_cache.read_marker(str(repo)) is None
        report = hub_cache.verify_snapshot(str(repo))
        assert report["state"] == hub_cache.STATE_VERIFIED
        assert report["filtered"] is False
        assert report["files_expected"] == len(SAMPLE_FILES)

    def test_a_whole_download_drops_a_filtered_downloads_filter_too(self, repo):
        hub_cache.write_marker(
            str(repo), {"revision": SAMPLE_COMMIT, "allow_patterns": ["*.json"]}
        )

        self._download_everything(repo)

        assert hub_cache.read_marker(str(repo)) is None

    def test_a_whole_download_leaves_another_revisions_marker_alone(self, repo):
        hub_cache.write_marker(
            str(repo), {"revision": OTHER_COMMIT, "allow_patterns": ["*.json"]}
        )

        self._download_everything(repo)

        assert hub_cache.read_marker(str(repo))["revision"] == OTHER_COMMIT

    def test_the_whole_copy_is_narrowed_again_by_the_next_ready_run(self, repo):
        """The recipe still says so: only removing the key keeps it whole."""
        _narrow()
        self._download_everything(repo)

        again = _narrow()

        assert again["copies"][0]["state"] == models_tool.NARROW_NARROWED
        assert _snapshot_names(repo) == KEPT


def test_nothing_is_left_running_behind_these_tests():
    """Narrowing itself starts no thread; the lifecycle's hook owns the one."""
    assert not [t for t in threading.enumerate() if t.name.startswith("native-narrow")]
