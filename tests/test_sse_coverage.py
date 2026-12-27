"""What the SSE generators actually put on the wire.

``tests/test_sse_streams.py`` guards the two things that are invisible from
outside — no blocking call on the event loop, no import form that defeats
simulation mode. This file drives the generators themselves: the exact frames
they emit, what happens when a producer raises, and what happens when the
browser goes away mid-stream.

Everything here runs the generators directly rather than over HTTP, because a
stream only ends when the client disconnects and a test client that never
disconnects would hang. Nothing sleeps: the ``sleeps`` fixture swaps
``asyncio.sleep`` for a yield to the loop and records what the interval would
have been, so the tick intervals are asserted rather than waited out.
"""

from __future__ import annotations

import asyncio
import json
import threading

import pytest

from spark_pulse import sse
from spark_pulse import tools
from spark_pulse.tools.events import DeploymentEvent, EventBroadcaster, EventType

# Captured before any test can replace ``asyncio.sleep``.
_REAL_SLEEP = asyncio.sleep


# ── Helpers ──────────────────────────────────────────────────────────────────


def parse(frame: str) -> tuple[str | None, dict]:
    """Split one SSE frame into (event name or None, decoded payload).

    Also asserts the frame is well formed: one trailing blank line, a single
    ``data:`` line, and JSON the browser can actually parse.
    """
    assert frame.endswith("\n\n"), f"frame is not terminated: {frame!r}"
    lines = frame[:-2].split("\n")
    event = None
    if lines[0].startswith("event: "):
        event = lines[0][len("event: ") :]
        lines = lines[1:]
    assert len(lines) == 1, f"frame has {len(lines)} data lines: {frame!r}"
    assert lines[0].startswith("data: "), f"no data line: {frame!r}"
    return event, json.loads(lines[0][len("data: ") :])


async def take(agen, count: int, timeout: float = 2.0) -> list[str]:
    """Pull up to ``count`` frames, leaving the generator suspended."""
    frames: list[str] = []

    async def _run():
        async for chunk in agen:
            frames.append(chunk)
            if len(frames) >= count:
                return

    await asyncio.wait_for(_run(), timeout)
    return frames


async def drain(agen, timeout: float = 2.0, limit: int = 200) -> list[str]:
    """Run the generator to completion. Fails loudly if it never ends."""
    frames: list[str] = []

    async def _run():
        async for chunk in agen:
            frames.append(chunk)
            assert len(frames) < limit, "stream did not end"

    await asyncio.wait_for(_run(), timeout)
    return frames


async def until(predicate, timeout: float = 2.0) -> None:
    """Spin the loop until ``predicate()`` holds."""

    async def _spin():
        while not predicate():
            await _REAL_SLEEP(0)

    await asyncio.wait_for(_spin(), timeout)


async def pump(agen, frames: list[str]) -> None:
    """Forward every frame into ``frames`` until cancelled."""
    async for chunk in agen:
        frames.append(chunk)


@pytest.fixture
def sleeps(monkeypatch):
    """Replace every await on ``asyncio.sleep`` with a yield to the loop."""
    recorded: list[float] = []

    async def _instant(delay, *args, **kwargs):
        recorded.append(delay)
        await _REAL_SLEEP(0)

    monkeypatch.setattr(asyncio, "sleep", _instant)
    return recorded


@pytest.fixture
def broadcaster(monkeypatch):
    """A broadcaster of this test's own, not the process-wide one."""
    monkeypatch.setattr(sse, "_event_broadcaster", None)
    return sse._get_event_broadcaster()


@pytest.fixture
def loops(monkeypatch):
    """Record the loop each catalogue tool is handed, and never keep it.

    The generators register the running loop with modules that outlive the
    test; left registered, a later emit would target a closed loop.
    """
    registered: dict[str, object] = {}

    for name in ("models", "images", "native_runtime"):
        module = getattr(tools, name)
        monkeypatch.setattr(
            module,
            "register_event_loop",
            lambda loop, _name=name: registered.__setitem__(_name, loop),
        )
    return registered


def model_event(resource: str = "qwen") -> DeploymentEvent:
    return DeploymentEvent(
        event_type=EventType.MODEL_DOWNLOAD_PROGRESS,
        resource=resource,
        resource_type="model",
        message="downloading",
        metadata={"percent": 12},
    )


def image_event(resource: str = "vllm:0.1.0") -> DeploymentEvent:
    return DeploymentEvent(
        event_type=EventType.IMAGE_PULL_PROGRESS,
        resource=resource,
        resource_type="image",
        message="pulling",
        metadata={"percent": 40},
    )


def deployment_event(resource: str = "d1") -> DeploymentEvent:
    return DeploymentEvent(
        event_type=EventType.DEPLOYMENT_READY,
        resource=resource,
        resource_type="deployment",
        message="ready",
    )


# ── /sse/metrics ─────────────────────────────────────────────────────────────


@pytest.fixture
def metrics_source(monkeypatch):
    """One canned answer for every node, and a count of how often it was asked.

    The stream used to read this machine's own `nvidia-smi` and then mark the
    processes it recognised. It asks every node through its agent now, and the
    node says which container each process is in — so what is canned here is
    the whole cluster's answer rather than one host's.
    """
    state = {
        "memory": {
            "gpu": [{"uuid": "GPU-0", "name": "NVIDIA GB10"}],
            "processes": [{"pid": 7, "used_memory": 900, "deployment": "run-1"}],
            "nodes": [
                {"name": "spark-01", "reachable": True},
                {"name": "spark-02", "reachable": False},
            ],
        },
        "collected": 0,
    }

    def _collect():
        state["collected"] += 1
        if isinstance(state["memory"], Exception):
            raise state["memory"]
        return json.loads(json.dumps(state["memory"]))

    monkeypatch.setattr(tools.node_stats, "collect", _collect)
    return state


class TestMetricsStream:
    """The stream the monitoring page lives on."""

    async def test_the_first_frame_carries_the_snapshot(self, sleeps, metrics_source):
        agen = sse.metrics_generator()

        (frame,) = await take(agen, 1)
        await agen.aclose()

        event, payload = parse(frame)
        assert event == "metrics"
        assert payload["processes"][0]["deployment"] == "run-1"

    async def test_every_node_is_in_the_frame_including_one_that_did_not_answer(
        self, sleeps, metrics_source
    ):
        """A node missing from the frame and an idle node look the same."""
        agen = sse.metrics_generator()

        (frame,) = await take(agen, 1)
        await agen.aclose()

        _event, payload = parse(frame)
        assert [n["name"] for n in payload["nodes"]] == ["spark-01", "spark-02"]
        assert payload["nodes"][1]["reachable"] is False

    async def test_collection_happens_off_the_event_loop(
        self, sleeps, metrics_source, monkeypatch
    ):
        """A gRPC round trip per node would stall every other stream."""
        seen: list[int] = []
        original = tools.node_stats.collect

        def _record():
            seen.append(threading.get_ident())
            return original()

        monkeypatch.setattr(tools.node_stats, "collect", _record)

        agen = sse.metrics_generator()
        await take(agen, 1)
        await agen.aclose()

        assert seen and seen[0] != threading.get_ident()

    async def test_a_failed_collection_becomes_an_error_frame(
        self, sleeps, metrics_source
    ):
        metrics_source["memory"] = RuntimeError("nvidia-smi: no devices found")
        agen = sse.metrics_generator()

        (frame,) = await take(agen, 1)
        await agen.aclose()

        assert parse(frame) == (
            "error",
            {"message": "nvidia-smi: no devices found"},
        )

    async def test_an_error_message_is_encoded_not_interpolated(
        self, sleeps, metrics_source
    ):
        """Regression: a quote made the frame unparseable, a newline split it.

        The message was pasted into the JSON by hand, so anything docker or
        nvidia-smi said with a quote or a line break in it arrived at the
        browser as a broken frame.
        """
        metrics_source["memory"] = RuntimeError('Container "qwen" died\nexit 137')
        agen = sse.metrics_generator()

        (frame,) = await take(agen, 1)
        await agen.aclose()

        assert frame.count("\n\n") == 1
        assert parse(frame) == (
            "error",
            {"message": 'Container "qwen" died\nexit 137'},
        )

    async def test_a_failure_does_not_wedge_the_stream(
        self, sleeps, metrics_source, monkeypatch
    ):
        """One bad reading, then back to metrics — the stream must survive."""
        calls = {"n": 0}
        good = metrics_source["memory"]

        def _flaky():
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("transient")
            return json.loads(json.dumps(good))

        monkeypatch.setattr(tools.node_stats, "collect", _flaky)

        agen = sse.metrics_generator()
        first, second = await take(agen, 2)
        await agen.aclose()

        assert parse(first) == ("error", {"message": "transient"})
        assert parse(second)[0] == "metrics"

    async def test_the_stream_ticks_every_five_seconds(self, sleeps, metrics_source):
        agen = sse.metrics_generator()

        await take(agen, 3)
        await agen.aclose()

        assert sleeps == [5, 5]

    async def test_a_disconnect_stops_the_collection(self, sleeps, metrics_source):
        """Closing the stream must stop the work, not just the frames."""
        agen = sse.metrics_generator()
        await take(agen, 1)

        await agen.aclose()
        before = metrics_source["collected"]
        with pytest.raises(StopAsyncIteration):
            await agen.__anext__()

        assert metrics_source["collected"] == before == 1


# ── /sse/logs/{deployment_id} ────────────────────────────────────────────────


@pytest.fixture
def dispatch(monkeypatch):
    """A scriptable stand-in for ``tools.deploy_dispatch``."""
    state = {"deployments": [], "logs": [], "records": []}

    def _get(deployment_id):
        state.setdefault("record_threads", []).append(threading.get_ident())
        return next(
            (dict(r) for r in state["deployments"] if r["id"] == deployment_id), None
        )

    def _get_logs(_deployment_id, _lines):
        state.setdefault("log_threads", []).append(threading.get_ident())
        return state["logs"].pop(0) if len(state["logs"]) > 1 else state["logs"][0]

    def _get_deployment(_deployment_id):
        return (
            state["records"].pop(0)
            if len(state["records"]) > 1
            else (state["records"][0] if state["records"] else None)
        )

    monkeypatch.setattr(tools.deployment_records, "get", _get)
    monkeypatch.setattr(tools.deploy_dispatch, "get_logs", _get_logs)
    monkeypatch.setattr(tools.deploy_dispatch, "get_deployment", _get_deployment)
    return state


class TestLogStreamEnds:
    async def test_an_unknown_deployment_gets_one_error_frame(self, sleeps, dispatch):
        frames = await drain(sse.log_generator("ghost"))

        assert len(frames) == 1
        assert parse(frames[0]) == ("error", {"message": "Deployment not found"})

    @pytest.mark.parametrize("deployment", ["ghost", "d1"])
    async def test_every_way_out_ends_with_the_end_marker(
        self, sleeps, dispatch, deployment
    ):
        """``EventSource`` reconnects whenever the server closes the stream and
        cannot be told not to. A stopped deployment was therefore re-streamed
        from the top every few seconds — the same lines appended again and
        again, which an operator reads as a repeating log. The marker is what
        lets the client close it, so an exit path that forgets it is the bug.
        """
        dispatch["deployments"] = [{"id": "d1"}]
        dispatch["logs"] = ["boot\n"]
        dispatch["records"] = [{"status": "stopped"}]

        frames = await drain(sse._terminated_log_generator(deployment))

        assert parse(frames[-1]) == ("end", {})

    async def test_opening_a_log_lists_no_runs_and_reads_off_the_loop(
        self, sleeps, dispatch, monkeypatch
    ):
        """Listing asks every node, and it ran on the event loop: one slow node
        held up every other request while a log was opened."""

        def _list():
            raise AssertionError("a log stream does not list the runs")

        monkeypatch.setattr(tools.deploy_dispatch, "list_deployments", _list)
        dispatch["deployments"] = [{"id": "d1"}]
        dispatch["logs"] = ["alpha\n"]
        dispatch["records"] = [{"status": "stopped"}]

        await drain(sse.log_generator("d1"))

        assert dispatch["record_threads"]
        assert threading.get_ident() not in dispatch["record_threads"]


class TestNativeLogStream:
    """A native deployment writes to docker's stdout, not to a file."""

    async def test_docker_logs_are_diffed_against_what_was_already_sent(
        self, sleeps, dispatch
    ):
        dispatch["deployments"] = [{"id": "d1", "runtime": "native"}]
        dispatch["logs"] = ["alpha\nbeta\n", "alpha\nbeta\ngamma\n"]
        dispatch["records"] = [{"status": "running"}, {"status": "stopped"}]

        frames = await drain(sse.log_generator("d1"))

        assert [parse(f) for f in frames] == [
            ("log", {"text": "alpha"}),
            ("log", {"text": "beta"}),
            ("status", {"status": "running"}),
            ("log", {"text": "gamma"}),
            ("status", {"status": "stopped"}),
        ]

    async def test_the_poll_interval_is_two_seconds(self, sleeps, dispatch):
        dispatch["deployments"] = [{"id": "d1", "runtime": "native"}]
        dispatch["logs"] = ["alpha\n", "alpha\n"]
        dispatch["records"] = [{"status": "running"}, {"status": "error"}]

        await drain(sse.log_generator("d1"))

        assert sleeps == [2]

    async def test_a_vanished_record_ends_the_stream_without_a_status_frame(
        self, sleeps, dispatch
    ):
        dispatch["deployments"] = [{"id": "d1", "runtime": "native"}]
        dispatch["logs"] = ["alpha\n"]
        dispatch["records"] = []

        frames = await drain(sse.log_generator("d1"))

        assert [parse(f) for f in frames] == [("log", {"text": "alpha"})]

    async def test_docker_is_reached_off_the_event_loop(self, sleeps, dispatch):
        """These calls go over SSH for a remote node — never on the loop."""
        dispatch["deployments"] = [{"id": "d1", "runtime": "native"}]
        dispatch["logs"] = ["alpha\n"]
        dispatch["records"] = [{"status": "stopped"}]

        await drain(sse.log_generator("d1"))

        assert dispatch["log_threads"]
        assert threading.get_ident() not in dispatch["log_threads"]


# ── /sse/models, /sse/images, /sse/events/deployments ────────────────────────


class TestCatalogueStreams:
    """Model and image progress, filtered out of the one broadcaster."""

    async def test_the_models_stream_forwards_only_model_events(
        self, broadcaster, loops
    ):
        frames: list[str] = []
        task = asyncio.create_task(pump(sse.models_generator(), frames))
        await until(lambda: broadcaster.subscriber_count == 1)

        await broadcaster.emit(image_event())
        await broadcaster.emit(deployment_event())
        await broadcaster.emit(model_event("qwen"))
        await until(lambda: frames)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

        assert len(frames) == 1
        event, payload = parse(frames[0])
        # The catalogue streams send unnamed frames; the type is in the body.
        assert event is None
        assert payload["type"] == "model.download.progress"
        assert payload["resource"] == "qwen"
        assert payload["metadata"] == {"percent": 12}

    async def test_the_images_stream_forwards_only_image_events(
        self, broadcaster, loops
    ):
        frames: list[str] = []
        task = asyncio.create_task(pump(sse.images_generator(), frames))
        await until(lambda: broadcaster.subscriber_count == 1)

        await broadcaster.emit(model_event())
        await broadcaster.emit(image_event("vllm:0.1.0"))
        await until(lambda: frames)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

        assert len(frames) == 1
        _, payload = parse(frames[0])
        assert payload["type"] == "image.pull.progress"
        assert payload["resource"] == "vllm:0.1.0"

    async def test_the_deployment_stream_forwards_everything(self, broadcaster, loops):
        """Deploy-time pulls belong to the deployment's own timeline."""
        frames: list[str] = []
        task = asyncio.create_task(pump(sse.deployment_events_generator(), frames))
        await until(lambda: broadcaster.subscriber_count == 1)

        await broadcaster.emit(deployment_event("d1"))
        await broadcaster.emit(image_event())
        await until(lambda: len(frames) == 2)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

        assert [parse(f)[1]["resource_type"] for f in frames] == [
            "deployment",
            "image",
        ]

    @pytest.mark.parametrize(
        "generator, tool",
        [
            ("models_generator", "models"),
            ("images_generator", "images"),
            ("deployment_events_generator", "native_runtime"),
        ],
    )
    async def test_the_running_loop_is_handed_to_the_worker_threads(
        self, broadcaster, loops, generator, tool
    ):
        """Jobs emit from worker threads; without the loop nothing arrives."""
        frames: list[str] = []
        task = asyncio.create_task(pump(getattr(sse, generator)(), frames))
        await until(lambda: broadcaster.subscriber_count == 1)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

        assert loops[tool] is asyncio.get_running_loop()

    @pytest.mark.parametrize(
        "generator",
        ["models_generator", "images_generator", "deployment_events_generator"],
    )
    async def test_a_disconnect_unsubscribes(self, broadcaster, loops, generator):
        """A leaked queue per reconnect is an unbounded memory leak."""
        frames: list[str] = []
        task = asyncio.create_task(pump(getattr(sse, generator)(), frames))
        await until(lambda: broadcaster.subscriber_count == 1)

        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

        assert broadcaster.subscriber_count == 0

    async def test_every_stream_shares_one_broadcaster(self, broadcaster, loops):
        """Separate broadcasters would mean nothing was ever delivered."""
        model_frames: list[str] = []
        deployment_frames: list[str] = []
        tasks = [
            asyncio.create_task(pump(sse.models_generator(), model_frames)),
            asyncio.create_task(
                pump(sse.deployment_events_generator(), deployment_frames)
            ),
        ]
        await until(lambda: broadcaster.subscriber_count == 2)

        await broadcaster.emit(model_event("qwen"))
        await until(lambda: model_frames and deployment_frames)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

        assert model_frames == deployment_frames

    def test_the_broadcaster_is_created_once(self, monkeypatch):
        monkeypatch.setattr(sse, "_event_broadcaster", None)

        first = sse._get_event_broadcaster()

        assert isinstance(first, EventBroadcaster)
        assert sse._get_event_broadcaster() is first


# ── Endpoint wiring ──────────────────────────────────────────────────────────


class TestEndpoints:
    """Each route must hand back its own generator, unbuffered."""

    def test_the_advertised_paths(self):
        assert {route.path for route in sse.router.routes} == {
            "/sse/metrics",
            "/sse/logs/{deployment_id}",
            "/sse/models",
            "/sse/images",
            "/sse/events/deployments",
        }

    @pytest.mark.parametrize(
        "endpoint, generator",
        [
            ("sse_metrics", "metrics_generator"),
            ("sse_models", "models_generator"),
            ("sse_images", "images_generator"),
            ("sse_deployment_events", "deployment_events_generator"),
        ],
    )
    async def test_each_endpoint_streams_its_own_generator(self, endpoint, generator):
        response = await getattr(sse, endpoint)()

        assert response.media_type == "text/event-stream"
        assert response.headers["cache-control"] == "no-cache"
        assert response.headers["connection"] == "keep-alive"
        # Without this nginx buffers the stream into uselessness.
        assert response.headers["x-accel-buffering"] == "no"
        assert response.body_iterator.__name__ == generator
        await response.body_iterator.aclose()

    async def test_the_log_endpoint_streams_the_requested_deployment(
        self, sleeps, dispatch
    ):
        response = await sse.sse_logs("ghost")

        assert response.media_type == "text/event-stream"
        frames = await drain(response.body_iterator)
        assert parse(frames[0]) == ("error", {"message": "Deployment not found"})


# ── Following a log that is longer than its window ───────────────────────────


class TestLogFollowsPastTheWindow:
    """The poll reads the last 1000 lines. A count of lines already sent stops
    moving once the window is full, so the stream went quiet for good."""

    async def test_a_full_window_that_slides_still_streams(self, sleeps, dispatch):
        window = [f"line {i}" for i in range(sse.LOG_WINDOW)]
        slid = window[3:] + ["new a", "new b", "new c"]
        dispatch["deployments"] = [{"id": "d1"}]
        dispatch["logs"] = ["\n".join(window), "\n".join(slid)]
        dispatch["records"] = [{"status": "running"}, {"status": "stopped"}]

        frames = [parse(f) for f in await drain(sse.log_generator("d1"), limit=5000)]

        texts = [p["text"] for e, p in frames if e == "log"]
        assert texts[-3:] == ["new a", "new b", "new c"]
        assert len(texts) == sse.LOG_WINDOW + 3
        assert not any(e == "gap" for e, _ in frames)

    async def test_a_burst_larger_than_the_window_says_lines_were_skipped(
        self, sleeps, dispatch
    ):
        dispatch["deployments"] = [{"id": "d1"}]
        dispatch["logs"] = ["a\nb\n", "\n".join(f"x{i}" for i in range(1000))]
        dispatch["records"] = [{"status": "running"}, {"status": "stopped"}]

        frames = [parse(f) for f in await drain(sse.log_generator("d1"), limit=5000)]

        names = [e for e, _ in frames]
        assert "gap" in names
        assert names.index("gap") < names.index("log", 3)

    async def test_an_unchanged_log_sends_nothing_twice(self, sleeps, dispatch):
        dispatch["deployments"] = [{"id": "d1"}]
        dispatch["logs"] = ["a\nb\n", "a\nb\n", "a\nb\nc\n"]
        dispatch["records"] = [
            {"status": "running"},
            {"status": "running"},
            {"status": "stopped"},
        ]

        frames = [parse(f) for f in await drain(sse.log_generator("d1"))]

        assert [p["text"] for e, p in frames if e == "log"] == ["a", "b", "c"]

    def test_overlap_is_found_by_content(self):
        assert sse.new_log_lines(["a", "b", "c"], ["b", "c", "d"]) == (["d"], None)
        assert sse.new_log_lines(["a"], []) == ([], None)

    def test_a_short_read_with_nothing_in_common_is_a_restarted_log(self):
        # No claim that lines were lost: the log started over, so all of it is new.
        assert sse.new_log_lines(["a", "b"], ["x", "y"]) == (["x", "y"], None)

    def test_a_full_read_with_nothing_in_common_is_a_miss(self):
        full = [f"x{i}" for i in range(sse.LOG_WINDOW)]
        assert sse.new_log_lines(["a", "b"], full) == (full, "missed")

    def test_a_full_window_of_one_line_cannot_say_whether_anything_is_new(self):
        same = ["tick"] * sse.LOG_WINDOW
        assert sse.new_log_lines(same, list(same)) == ([], "repeated")
        # A window that does not repeat is simply unchanged.
        distinct = [f"l{i}" for i in range(sse.LOG_WINDOW)]
        assert sse.new_log_lines(distinct, list(distinct)) == ([], None)

    def test_an_idle_window_that_starts_and_ends_alike_is_not_repeating(self):
        lines = ["start"] + [f"l{i}" for i in range(sse.LOG_WINDOW - 2)] + ["start"]
        assert sse.new_log_lines(lines, list(lines)) == ([], None)

    def test_a_short_motif_repeated_through_the_window_is_repeating(self):
        motif = ["a", "b", "c"]
        lines = (motif * sse.LOG_WINDOW)[: sse.LOG_WINDOW]
        assert sse.new_log_lines(lines, list(lines)) == ([], "repeated")
        # A motif longer than the cap is an ordinary log that happens to loop.
        long = [f"m{i}" for i in range(sse.MAX_MOTIF + 1)]
        looped = (long * sse.LOG_WINDOW)[: sse.LOG_WINDOW]
        assert sse.new_log_lines(looped, list(looped)) == ([], None)

    async def test_the_repeated_window_is_said_once_not_every_poll(
        self, sleeps, dispatch
    ):
        same = "\n".join(["tick"] * sse.LOG_WINDOW)
        dispatch["deployments"] = [{"id": "d1"}]
        dispatch["logs"] = [same, same, same, same]
        dispatch["records"] = [{"status": "running"}] * 3 + [{"status": "stopped"}]

        frames = [parse(f) for f in await drain(sse.log_generator("d1"), limit=5000)]

        gaps = [p for e, p in frames if e == "gap"]
        assert gaps == [{"reason": "repeated"}]


# ── Subscribers ──────────────────────────────────────────────────────────────


class TestSubscribersDoNotLeak:
    @pytest.mark.parametrize(
        "generator",
        ["models_generator", "images_generator", "deployment_events_generator"],
    )
    async def test_closing_at_a_yield_unsubscribes(self, broadcaster, loops, generator):
        """A client going away closes the generator with ``GeneratorExit``, not
        a cancellation, and only the cancellation unsubscribed."""
        agen = getattr(sse, generator)()
        task = asyncio.ensure_future(take(agen, 1))
        await until(lambda: broadcaster.subscriber_count == 1)
        await broadcaster.emit(
            DeploymentEvent(
                event_type=EventType.MODEL_DOWNLOAD_PROGRESS,
                resource="m",
                resource_type="model" if generator == "models_generator" else "image",
            )
        )
        await task
        await agen.aclose()

        assert broadcaster.subscriber_count == 0

    async def test_metadata_json_cannot_hold_does_not_end_the_stream(
        self, broadcaster, loops
    ):
        from datetime import datetime

        agen = sse.deployment_events_generator()
        task = asyncio.ensure_future(take(agen, 2))
        await until(lambda: broadcaster.subscriber_count == 1)
        for when in (datetime(2026, 1, 1), datetime(2026, 1, 2)):
            await broadcaster.emit(
                DeploymentEvent(
                    event_type=EventType.MODEL_DOWNLOAD_PROGRESS,
                    resource="m",
                    resource_type="model",
                    metadata={"at": when, "paths": {1, 2}},
                )
            )
        frames = await task
        await agen.aclose()

        assert len(frames) == 2
        assert parse(frames[0])[1]["metadata"]["at"].startswith("2026-01-01")

    async def test_a_subscriber_that_falls_behind_is_told_to_read_again(
        self, broadcaster
    ):
        from spark_pulse.tools.events import RESYNC_TYPE, SUBSCRIBER_QUEUE_SIZE

        queue = await broadcaster.subscribe()
        for _ in range(SUBSCRIBER_QUEUE_SIZE + 5):
            await broadcaster.emit(model_event())

        assert queue.qsize() <= SUBSCRIBER_QUEUE_SIZE
        first = queue.get_nowait()
        assert first["type"] == RESYNC_TYPE
        assert first["metadata"]["dropped"] > 0

    async def test_filtered_streams_pass_the_resync_marker_through(
        self, broadcaster, loops
    ):
        from spark_pulse.tools.events import RESYNC_TYPE, SUBSCRIBER_QUEUE_SIZE

        agen = sse.images_generator()
        task = asyncio.ensure_future(take(agen, 1))
        await until(lambda: broadcaster.subscriber_count == 1)
        for _ in range(SUBSCRIBER_QUEUE_SIZE + 1):
            await broadcaster.emit(model_event())
        frames = await task
        await agen.aclose()

        assert parse(frames[0])[1]["type"] == RESYNC_TYPE
