"""Narrowing a model to the files a run still reads after it has started.

Deletion is the whole subject, so nothing here is asserted about strings: the
control node's hub is a real directory tree shaped like ``huggingface_hub``'s,
each node is a real tree of its own that rsync really copies into, and what
is checked afterwards is which files and blobs are still on disk and what the
verifier says about them.
"""

from __future__ import annotations

import importlib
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


class ScanningNodeService(LoopbackNodeService):
    """A node's agent that also hands over its marker and counts entries."""

    def __init__(self, root: Path, hub: str, journal: list):
        super().__init__(root, hub)
        self.journal = journal

    def list_snapshot(self, repo_path, revision="", deep=False):
        self.journal.append("list_snapshot")
        listing = super().list_snapshot(repo_path, revision, deep)
        # The agent hands the completion marker over with the listing.
        marker = self._local(repo_path) / ".spark-pulse" / "replica.json"
        if listing.present and marker.is_file():
            listing.marker_json = marker.read_text()
        return listing

    def remove_snapshot(self, repo_path, revision=""):
        self.journal.append("remove_snapshot")
        return super().remove_snapshot(repo_path, revision)

    def scan_cache(self, paths):
        from spark_pulse.agent import agent_pb2 as pb

        self.journal.append("scan_cache")
        scan = pb.CacheScan()
        for path in paths:
            local = self._local(path)
            entry = scan.dirs.add()
            entry.path = str(path)
            entry.exists = local.is_dir()
            if entry.exists:
                entry.files = sum(
                    1 for p in local.rglob("*") if p.is_symlink() or p.is_file()
                )
        return scan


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
def agents(nodes, journal):
    def _resolve(node):
        return ScanningNodeService(nodes.roots[node.label], nodes.hub, journal)

    return _resolve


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


# ── The layout rules, on their own ───────────────────────────────────────────


class TestNarrowSnapshot:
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
    def test_a_nodes_copy_is_replaced_by_the_narrowed_one(self, repo, nodes, agents):
        _replicate_whole(nodes, "n1")

        result = _narrow(nodes=["n1"], client=nodes, services=agents)

        control, node = result["copies"]
        assert control["state"] == models_tool.NARROW_NARROWED
        assert node["node"] == "n1"
        assert node["state"] == models_tool.NARROW_NARROWED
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

    def test_the_nodes_marker_records_the_same_filter(self, repo, nodes, agents):
        _replicate_whole(nodes, "n1")

        _narrow(nodes=["n1"], client=nodes, services=agents)

        marker = hub_cache.read_marker(str(nodes.node_repo("n1")))
        assert hub_cache.marker_patterns(marker, SAMPLE_COMMIT) == KEEP

    def test_presence_says_verified_on_the_node_and_on_the_control_node(
        self, repo, nodes, agents
    ):
        """What the copy stage before the next start asks, so it sends nothing."""
        _replicate_whole(nodes, "n1")
        _narrow(nodes=["n1"], client=nodes, services=agents)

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
        _narrow(nodes=["n1"], client=nodes, services=agents)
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
        _narrow(nodes=["n1"], client=nodes, services=agents)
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

    def test_a_second_narrowing_asks_each_node_once_and_removes_nothing(
        self, repo, nodes, agents, journal
    ):
        _replicate_whole(nodes, "n1")
        _narrow(nodes=["n1"], client=nodes, services=agents)
        journal.clear()
        nodes.copy_dirs.clear()
        said: list = []

        result = _narrow(
            nodes=["n1"],
            client=nodes,
            services=agents,
            notify=lambda event, row: said.append(event),
        )

        assert [r["state"] for r in result["copies"]] == [
            models_tool.NARROW_UNCHANGED,
            models_tool.NARROW_UNCHANGED,
        ]
        assert journal == ["list_snapshot"]
        assert nodes.copy_dirs == []
        assert said == []

    def test_a_node_whose_copy_does_not_verify_is_left_alone(
        self, repo, nodes, agents, journal
    ):
        _replicate_whole(nodes, "n1")
        there = nodes.node_repo("n1")
        (there / "snapshots" / SAMPLE_COMMIT / "tokenizer.json").unlink()

        result = _narrow(nodes=["n1"], client=nodes, services=agents)

        node = result["copies"][1]
        assert node["state"] == models_tool.NARROW_SKIPPED
        assert "partial" in node["reason"]
        assert "remove_snapshot" not in journal
        assert GONE in _snapshot_names(there)

    def test_a_node_holding_another_revision_is_left_alone(
        self, repo, nodes, agents, journal
    ):
        """Removing a node's repository would take the other revision with it."""
        _replicate_whole(nodes, "n1")
        there = nodes.node_repo("n1")
        other = there / "snapshots" / OTHER_COMMIT
        other.mkdir()
        (other / "config.json").write_text("{}")

        result = _narrow(nodes=["n1"], client=nodes, services=agents)

        node = result["copies"][1]
        assert node["state"] == models_tool.NARROW_SKIPPED
        assert "another revision" in node["reason"]
        assert "remove_snapshot" not in journal
        assert (other / "config.json").read_text() == "{}"
        assert _snapshot_names(there) == set(SAMPLE_FILES)

    def test_a_node_that_cannot_be_asked_is_left_and_the_rest_go_on(
        self, repo, nodes, agents
    ):
        _replicate_whole(nodes, "n1", "n2")

        def _resolve(node):
            if node.label == "n1":
                raise RuntimeError("agent is not connected")
            return agents(node)

        result = _narrow(nodes=["n1", "n2"], client=nodes, services=_resolve)

        _control, first, second = result["copies"]
        assert first["state"] == models_tool.NARROW_SKIPPED
        assert "agent is not connected" in first["reason"]
        assert second["state"] == models_tool.NARROW_NARROWED
        assert GONE in _snapshot_names(nodes.node_repo("n1"))
        assert _snapshot_names(nodes.node_repo("n2")) == KEPT

    def test_a_node_without_the_model_is_left_alone(self, repo, nodes, agents, journal):
        result = _narrow(nodes=["n1"], client=nodes, services=agents)

        assert result["copies"][1]["state"] == models_tool.NARROW_SKIPPED
        assert "holds no copy" in result["copies"][1]["reason"]
        assert "remove_snapshot" not in journal
        assert not nodes.node_repo("n1").exists()

    def test_the_nodes_are_skipped_when_the_control_node_holds_no_copy(
        self, hub, repo, nodes, agents, journal
    ):
        """A node is narrowed by sending it the control node's narrowed copy."""
        _replicate_whole(nodes, "n1")
        import shutil

        shutil.rmtree(repo)

        result = _narrow(nodes=["n1"], client=nodes, services=agents)

        control, node = result["copies"]
        assert control["state"] == models_tool.NARROW_SKIPPED
        assert node["state"] == models_tool.NARROW_SKIPPED
        assert "the control node holds no copy" in node["reason"]
        assert journal == []
        assert _snapshot_names(nodes.node_repo("n1")) == set(SAMPLE_FILES)

    def test_the_nodes_are_skipped_when_the_control_nodes_copy_was_refused(
        self, repo, nodes, agents, journal
    ):
        _replicate_whole(nodes, "n1")
        truncate(blob_for(repo, SAMPLE_COMMIT, GONE), 3)

        result = _narrow(nodes=["n1"], client=nodes, services=agents)

        assert [r["state"] for r in result["copies"]] == [
            models_tool.NARROW_SKIPPED,
            models_tool.NARROW_SKIPPED,
        ]
        assert journal == []

    def test_a_reason_to_stop_given_before_a_node_leaves_that_node_whole(
        self, repo, nodes, agents, journal
    ):
        """Asked again before each copy: a run that began meanwhile is seen."""
        _replicate_whole(nodes, "n1")
        answers = iter([None, "deployment d2 uses it too"])

        result = _narrow(
            nodes=["n1"],
            client=nodes,
            services=agents,
            proceed=lambda: next(answers),
        )

        control, node = result["copies"]
        assert control["state"] == models_tool.NARROW_NARROWED
        assert node["state"] == models_tool.NARROW_SKIPPED
        assert node["reason"] == "deployment d2 uses it too"
        assert "remove_snapshot" not in journal
        assert _snapshot_names(nodes.node_repo("n1")) == set(SAMPLE_FILES)

    def test_a_copy_that_cannot_be_sent_back_says_the_node_is_empty(
        self, repo, nodes, agents
    ):
        _replicate_whole(nodes, "n1")
        real = models_tool.replicate_to_nodes

        def _refuse(model_id, names, **kwargs):
            raise RuntimeError("no route to n1")

        with patch.object(models_tool, "replicate_to_nodes", side_effect=_refuse):
            result = _narrow(nodes=["n1"], client=nodes, services=agents)

        node = result["copies"][1]
        assert node["state"] == models_tool.NARROW_FAILED
        assert "no route to n1" in node["reason"]
        assert "holds no copy now" in node["reason"]
        assert node["freed_bytes"] == 0

        # And the copy stage before the next start puts the kept files back.
        sent = real(SAMPLE_MODEL, ["n1"], client=nodes)
        assert sent["ok"] is True
        assert _snapshot_names(nodes.node_repo("n1")) == KEPT

    def test_the_control_node_is_not_asked_as_one_of_its_own_nodes(
        self, repo, nodes, agents, journal
    ):
        result = _narrow(nodes=["", "127.0.0.1"], client=nodes, services=agents)

        assert [r["node"] for r in result["copies"]] == [""]
        assert journal == []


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
