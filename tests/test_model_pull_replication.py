"""A node pulls a model from another through the agents (#313).

The destination's agent is a real filesystem per node (``LoopbackNodeService``)
that does what the Rust agent does with ``DownloadSnapshot.peer``: reads the
plan's files, refuses a hash that is not the manifest's, builds the layout and
writes the marker. The control plane's half — the route, the ticket, the serve
and its closing, the verdict from the node's own listing — is the real code.
The wire itself (mTLS, ranged reads, the wrong-source verifier) is proven in
``agent/tests/peer_pull.rs``.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import shutil
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from hub_cache_fixtures import (
    SAMPLE_COMMIT,
    SAMPLE_FILES,
    SAMPLE_MODEL,
    sample_entry,
)
from test_model_replication import (
    LoopbackNodeService,
    LoopbackSSHClient,
    _RecordingSSHClient,
)

from spark_pulse.agent import agent_pb2 as pb
from spark_pulse.agent.errors import NodeOperationError

models_tool = importlib.import_module("spark_pulse.tools.models")
hub_cache = importlib.import_module("spark_pulse.tools.hub_cache")

CONTROL = SimpleNamespace(
    id="ctl",
    name="control",
    address="10.0.0.1",
    is_control_plane=True,
    fabric_addresses=("10.10.10.1",),
)


def _peer(node: str, fabric: str) -> SimpleNamespace:
    return SimpleNamespace(
        id=node,
        name=node,
        address=node,
        is_control_plane=False,
        fabric_addresses=(fabric,),
        ssh_user="",
    )


class _AgentNode(LoopbackNodeService):
    """A destination agent that can be told to pull from a peer."""

    def __init__(self, root: Path, hub: str, source_hub: Path, corrupt: bool = False):
        super().__init__(root, hub)
        self.source_hub = source_hub
        self.corrupt = corrupt
        self.pulls: list[dict] = []

    def download_snapshot(self, repo_path, model_id, revision, files, **kwargs):
        self.pulls.append({"repo_path": repo_path, "files": files, **kwargs})
        peer = kwargs.get("peer")
        if peer is None:
            raise AssertionError("a node-to-node copy names its source")
        repo = self._local(repo_path)
        source = self.source_hub / hub_cache.repo_dir_name(model_id)
        done = 0
        for entry in files:
            data = (source / "snapshots" / revision / entry["path"]).read_bytes()
            if self.corrupt:
                data = b"\xff" + data[1:]
            want = entry["sha256"] or entry["git_sha1"]
            got = (
                hashlib.sha256(data).hexdigest()
                if entry["sha256"]
                else hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()
            )
            if got != want:
                raise NodeOperationError(
                    "n", "HashMismatch", f"{entry['path']} refused"
                )
            blob = repo / "blobs" / want
            blob.parent.mkdir(parents=True, exist_ok=True)
            blob.write_bytes(data)
            link = repo / "snapshots" / revision / entry["path"]
            link.parent.mkdir(parents=True, exist_ok=True)
            rel = Path("../" * (len(Path(entry["path"]).parts) + 1)) / "blobs" / want
            link.symlink_to(rel)
            done += len(data)
        (repo / "trees").mkdir(parents=True, exist_ok=True)
        (repo / "trees" / f"{revision}.json").write_text(kwargs["trees_json"])
        if kwargs.get("ref"):
            (repo / "refs").mkdir(parents=True, exist_ok=True)
            (repo / "refs" / kwargs["ref"]).write_text(revision)
        if kwargs.get("marker_json"):
            marker = repo / ".spark-pulse" / "replica.json"
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text(kwargs["marker_json"])
        if kwargs.get("progress"):
            kwargs["progress"]({"bytes_done": done, "bytes_total": done})
        return pb.SnapshotTransfer(
            files_done=len(files), bytes_done=done, address_used=peer["addresses"][0]
        )


class _SourceAgent:
    def __init__(self):
        self.served: list[tuple] = []
        self.stopped: list[str] = []

    def serve_snapshot(self, repo_path, revision, bind_addresses, verifier, ttl):
        self.served.append((repo_path, revision, list(bind_addresses), ttl))
        return pb.SnapshotServed(
            serve_id=f"s{len(self.served)}",
            port=40001,
            expires_unix=0,
            addresses=list(bind_addresses),
        )

    def stop_serve(self, serve_id):
        self.stopped.append(serve_id)
        return True


@pytest.fixture
def world(tmp_path, monkeypatch):
    home = tmp_path / "control" / "hf"
    hub = home / "hub"
    hub.mkdir(parents=True)
    monkeypatch.setenv("HF_HOME", str(home))
    sample_entry(hub)
    roots = {n: tmp_path / f"node-{n}" for n in ("n1", "n2")}
    for root in roots.values():
        root.mkdir()
    source = _SourceAgent()
    agents = {n: _AgentNode(roots[n], str(hub), hub) for n in roots}

    def resolve(node):
        label = getattr(node, "label", None) or getattr(node, "address", "")
        return agents.get(label, source)

    capable = {"ctl": True, "n1": True, "n2": True}
    peers = {"n1": _peer("n1", "10.10.10.11"), "n2": _peer("n2", "192.168.9.5")}
    monkeypatch.setattr(models_tool, "_control_record", lambda: CONTROL)
    monkeypatch.setattr(models_tool, "_record_for", lambda node: peers.get(node))
    monkeypatch.setattr(models_tool, "_can_pull", lambda record: capable[record.id])
    monkeypatch.setattr(models_tool, "publish_event", lambda *a, **k: None)
    return SimpleNamespace(
        hub=hub,
        roots=roots,
        source=source,
        agents=agents,
        resolve=resolve,
        capable=capable,
        ssh=_RecordingSSHClient(),
        monkeypatch=monkeypatch,
    )


def _replicate(world, nodes, **kwargs):
    return models_tool.replicate_to_nodes(
        SAMPLE_MODEL,
        nodes,
        client=kwargs.pop("client", world.ssh),
        services=world.resolve,
        **kwargs,
    )


def test_a_model_is_pulled_through_the_agents_and_verified(world):
    result = _replicate(world, ["n1"])

    entry = result["results"][0]
    assert result["ok"] is True
    assert entry["transfer_via"] == "pull"
    assert entry["state"] == hub_cache.STATE_VERIFIED
    # The cable the two machines share, never the management network.
    assert entry["transfer_address"] == "10.10.10.1"
    assert entry["transfer_via_fabric"] is True
    assert world.source.served[0][2] == ["10.10.10.1"]
    assert world.source.stopped == ["s1"]
    # No SSH login, no rsync, nothing shipped.
    assert (world.ssh.execs, world.ssh.copies, world.ssh.copy_dirs) == ([], [], [])
    assert entry["warnings"] == []


def test_a_node_with_no_shared_fabric_is_reached_at_its_registered_address(world):
    entry = _replicate(world, ["n2"])["results"][0]

    assert entry["ok"] is True
    assert entry["transfer_address"] == "10.0.0.1"
    assert entry["transfer_via_fabric"] is False
    assert "no fabric subnet is shared" in entry["transfer_reason"]


def test_a_second_pull_is_skipped_because_the_node_already_verifies(world):
    _replicate(world, ["n1"])
    again = _replicate(world, ["n1"])["results"][0]

    assert (again["skipped"], again["ok"]) == (True, True)
    assert len(world.agents["n1"].pulls) == 1


def test_a_corrupt_chunk_is_refused_and_does_not_fall_back_when_pull_is_forced(world):
    world.agents["n1"].corrupt = True
    result = _replicate(world, ["n1"], via="pull")

    entry = result["results"][0]
    assert result["ok"] is False
    assert "HashMismatch" in entry["error"]
    assert entry["transfer_via"] == "pull"
    assert world.ssh.copy_dirs == []
    assert world.source.stopped == ["s1"]


def test_pull_is_refused_for_an_agent_that_lacks_the_capability(world):
    world.capable["n1"] = False
    entry = _replicate(world, ["n1"], via="pull")["results"][0]

    assert entry["ok"] is False
    assert "peer_pull" in entry["error"]
    assert world.ssh.copy_dirs == [] and world.source.served == []


def test_auto_falls_back_to_rsync_for_an_old_agent_and_says_so(world, tmp_path):
    shutil.which("rsync") or pytest.skip("rsync is not installed")
    world.capable["n1"] = False
    ssh = LoopbackSSHClient({"n1": world.roots["n1"]}, world.hub)
    result = _replicate(world, ["n1"], client=ssh)

    entry = result["results"][0]
    assert entry["ok"] is True
    assert entry["transfer_via"] == "rsync"
    assert any("peer_pull" in w for w in entry["warnings"])
    assert result["warnings"] == entry["warnings"]
    assert ssh.copy_dirs and world.source.served == []


def test_auto_keeps_rsync_for_a_node_whose_agent_never_reported(world):
    shutil.which("rsync") or pytest.skip("rsync is not installed")
    world.capable["n1"] = None
    ssh = LoopbackSSHClient({"n1": world.roots["n1"]}, world.hub)
    entry = _replicate(world, ["n1"], client=ssh)["results"][0]

    assert entry["transfer_via"] == "rsync"
    assert entry["warnings"] == []


def test_auto_falls_back_to_ssh_when_the_agents_cannot_copy(world):
    shutil.which("rsync") or pytest.skip("rsync is not installed")

    def broken(*args, **kwargs):
        raise NodeOperationError("n1", "RuntimeError", "no address accepted")

    world.agents["n1"].download_snapshot = broken
    ssh = LoopbackSSHClient({"n1": world.roots["n1"]}, world.hub)
    entry = _replicate(world, ["n1"], client=ssh)["results"][0]

    assert entry["ok"] is True and entry["transfer_via"] == "rsync"
    assert "SSH was used instead" in entry["warnings"][0]


def test_rsync_can_be_forced(world):
    shutil.which("rsync") or pytest.skip("rsync is not installed")
    ssh = LoopbackSSHClient({"n1": world.roots["n1"]}, world.hub)
    entry = _replicate(world, ["n1"], client=ssh, via="rsync")["results"][0]

    assert entry["transfer_via"] == "rsync" and world.source.served == []


def test_a_filtered_copy_ships_its_subset_and_its_filter(world):
    repo = world.hub / hub_cache.repo_dir_name(SAMPLE_MODEL)
    for name in SAMPLE_FILES:
        if name.endswith(".safetensors"):
            blob = (repo / "snapshots" / SAMPLE_COMMIT / name).resolve()
            (repo / "snapshots" / SAMPLE_COMMIT / name).unlink()
            blob.unlink()
    hub_cache.write_marker(
        str(repo),
        hub_cache.marker_payload(
            SAMPLE_MODEL,
            SAMPLE_COMMIT,
            {"bytes_present": 1, "files_present": 2, "evidence": "download"},
            allow_patterns=["*.json"],
        ),
    )

    result = _replicate(world, ["n1"], via="pull")

    entry = result["results"][0]
    assert entry["ok"] is True, entry
    sent = {f["path"] for f in world.agents["n1"].pulls[0]["files"]}
    assert sent == {"config.json", "tokenizer.json"}
    marker = json.loads(world.agents["n1"].pulls[0]["marker_json"])
    assert marker["allow_patterns"] == ["*.json"]
    assert json.loads(
        (
            world.roots["n1"]
            / str(world.hub).lstrip("/")
            / hub_cache.repo_dir_name(SAMPLE_MODEL)
            / ".spark-pulse"
            / "replica.json"
        ).read_text()
    )["allow_patterns"] == ["*.json"]


def test_a_copy_with_no_manifest_cannot_be_pulled(world):
    repo = world.hub / hub_cache.repo_dir_name(SAMPLE_MODEL)
    with pytest.raises(models_tool._PullUnavailable):
        models_tool._pull_plan(repo, "0" * 40, None)


def test_an_unknown_via_is_refused(world):
    with pytest.raises(ValueError, match="replicate via"):
        _replicate(world, ["n1"], via="carrier-pigeon")


def test_force_and_deep_tell_the_agent_to_distrust_what_is_already_there(world):
    _replicate(world, ["n1"], via="pull")
    assert world.agents["n1"].pulls[0]["force"] is False

    _replicate(world, ["n1"], via="pull", force=True)
    assert world.agents["n1"].pulls[1]["force"] is True

    # A deep copy re-hashes on the node as well, and its skip check is deep.
    seen = []
    real = models_tool.presence

    def spy(*args, **kwargs):
        seen.append(kwargs.get("deep"))
        return real(*args, **kwargs)

    world.monkeypatch.setattr(models_tool, "presence", spy)
    _replicate(world, ["n2"], via="pull", deep=True)
    assert world.agents["n2"].pulls[0]["force"] is True
    assert seen and all(seen)


def test_a_failed_verdict_is_reported_and_never_triggers_a_second_copy(world):
    calls = []
    real_presence = models_tool.presence

    def flaky(*args, **kwargs):
        calls.append(1)
        if len(calls) > 1:
            raise RuntimeError("the listing could not be read")
        return real_presence(*args, **kwargs)

    world.monkeypatch.setattr(models_tool, "presence", flaky)
    copies = []
    real = world.agents["n1"].download_snapshot
    world.agents["n1"].download_snapshot = lambda *a, **k: (
        copies.append(1) or real(*a, **k)
    )
    entry = _replicate(world, ["n1"])["results"][0]

    assert entry["ok"] is False
    assert entry["reason"] == "the copy could not be checked"
    assert entry["transfer_via"] == "pull"
    assert world.ssh.copy_dirs == []
    assert len(copies) <= 1


def test_a_fallback_publishes_a_pull_failed_event(world):
    shutil.which("rsync") or pytest.skip("rsync is not installed")
    events = []
    world.monkeypatch.setattr(
        models_tool, "publish_event", lambda kind, *a, **k: events.append(kind)
    )

    def broken(*args, **kwargs):
        raise NodeOperationError("n1", "RuntimeError", "no address accepted")

    world.agents["n1"].download_snapshot = broken
    ssh = LoopbackSSHClient({"n1": world.roots["n1"]}, world.hub)
    _replicate(world, ["n1"], client=ssh)
    assert models_tool.EVENT_REPLICATION_PULL_FAILED in events


def test_an_error_is_scrubbed_of_tickets_and_bearers_before_it_is_cut():
    ticket = "v1." + "A" * 700 + "." + "f" * 64
    text = models_tool._scrub_error(
        RuntimeError(f"refused {ticket} with Authorization: Bearer abc123")
    )
    assert "AAAA" not in text and "abc123" not in text
    assert text.count("[REDACTED]") == 2


def test_parallel_nodes_share_one_ssh_client(world):
    shutil.which("rsync") or pytest.skip("rsync is not installed")
    world.capable["n1"] = world.capable["n2"] = False
    built = []
    ssh = LoopbackSSHClient(world.roots, world.hub)
    world.monkeypatch.setattr(
        models_tool, "_make_ssh_client", lambda user: built.append(user) or ssh
    )
    models_tool.replicate_to_nodes(SAMPLE_MODEL, ["n1", "n2"], services=world.resolve)
    assert len(built) == 1


def _flaky_download(world, node, error_type, failures=1):
    """Make a node's pull fail ``failures`` times with ``error_type``, then work."""
    real = world.agents[node].download_snapshot
    calls = []

    def download(*args, **kwargs):
        calls.append(1)
        if len(calls) <= failures:
            raise NodeOperationError(node, error_type, "refused")
        return real(*args, **kwargs)

    world.agents[node].download_snapshot = download
    return calls


def test_a_listener_ttl_refusal_is_carried_on_by_a_second_serve(world):
    calls = _flaky_download(world, "n1", "TicketExpired")
    entry = _replicate(world, ["n1"], via="pull")["results"][0]
    assert entry["ok"] is True
    assert len(calls) == 2


def test_any_other_failure_is_not_retried_before_a_serve_ran_out(world):
    calls = _flaky_download(world, "n1", "RuntimeError", failures=5)
    entry = _replicate(world, ["n1"], via="pull")["results"][0]
    assert entry["ok"] is False
    assert len(calls) == 1


def test_an_early_cut_is_carried_on_by_a_new_serve(world):
    calls = _flaky_download(world, "n1", "TransferInterrupted", failures=2)
    entry = _replicate(world, ["n1"], via="pull")["results"][0]
    assert entry["ok"] is True
    assert len(calls) == 3


def test_early_cuts_are_bounded(world):
    calls = _flaky_download(world, "n1", "TransferInterrupted", failures=50)
    entry = _replicate(world, ["n1"], via="pull")["results"][0]
    assert entry["ok"] is False
    assert len(calls) == models_tool.MAX_EARLY_CUT_RETRIES + 1


def test_the_early_cut_bound_sits_below_the_attempt_cap():
    assert models_tool.MAX_EARLY_CUT_RETRIES < models_tool.MAX_PULL_ATTEMPTS


@pytest.mark.parametrize(
    "kind", ["DiskFull", "PermissionError", "ReadOnlyFilesystem", "StagedCheckFailed"]
)
def test_a_disk_failure_is_final(world, kind):
    calls = _flaky_download(world, "n1", kind, failures=5)
    entry = _replicate(world, ["n1"], via="pull")["results"][0]
    assert entry["ok"] is False
    assert len(calls) == 1


def test_a_fallback_announces_the_replication_once(world):
    shutil.which("rsync") or pytest.skip("rsync is not installed")
    started = []
    world.monkeypatch.setattr(
        models_tool,
        "publish_event",
        lambda kind, *a, **k: (
            started.append(kind)
            if kind == models_tool.EVENT_REPLICATION_STARTED
            else None
        ),
    )

    def broken(*args, **kwargs):
        raise NodeOperationError("n1", "RuntimeError", "no address accepted")

    world.agents["n1"].download_snapshot = broken
    ssh = LoopbackSSHClient({"n1": world.roots["n1"]}, world.hub)
    _replicate(world, ["n1"], client=ssh)
    assert len(started) == 1


@pytest.mark.parametrize("kind", ["OSError", "SwapFailed"])
def test_a_transient_failure_is_not_final_and_is_not_re_served(world, kind):
    assert kind not in models_tool._FINAL_PULL_ERRORS
    calls = _flaky_download(world, "n1", kind, failures=5)
    entry = _replicate(world, ["n1"], via="pull")["results"][0]
    assert entry["ok"] is False
    assert len(calls) == 1


def test_a_cut_after_a_whole_serve_is_resumed(world):
    class Clock:
        """Each reading of the clock is a whole serve lifetime later."""

        def __init__(self):
            self.now = 0.0

        def monotonic(self):
            self.now += models_tool.PULL_TTL_SECONDS
            return self.now

        def __getattr__(self, name):
            return getattr(time, name)

    world.monkeypatch.setattr(models_tool, "time", Clock())
    calls = _flaky_download(world, "n1", "TransferInterrupted")
    entry = _replicate(world, ["n1"], via="pull")["results"][0]
    assert entry["ok"] is True
    assert len(calls) == 2


def test_a_fallback_says_which_wire_the_copy_is_on(world):
    shutil.which("rsync") or pytest.skip("rsync is not installed")
    updates = []
    world.monkeypatch.setattr(
        models_tool,
        "publish_event",
        lambda kind, model, payload=None, **k: (
            updates.append(payload)
            if kind == models_tool.EVENT_REPLICATION_PROGRESS
            else None
        ),
    )

    def broken(*args, **kwargs):
        raise NodeOperationError("n1", "RuntimeError", "no address accepted")

    world.agents["n1"].download_snapshot = broken
    ssh = LoopbackSSHClient({"n1": world.roots["n1"]}, world.hub)
    _replicate(world, ["n1"], client=ssh)
    assert any("transfer_address" in (u or {}) for u in updates)
