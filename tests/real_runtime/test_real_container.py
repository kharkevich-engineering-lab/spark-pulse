"""A run, taken from create to removal through the real agent and a real Docker.

Everything else in the suite reaches containers through the simulation, or
through the agent against a Docker that is not there. Nothing starts a
container. This does, with no GPU: the engine is a CPU stub built in the job
(``stub_engine/``), described to the control plane by an engine index file the
way any other engine is, and the run goes through the API as an operator's
would: the real control plane (not simulation), its own real agent, the
runner's Docker daemon.

What it checks is what has only ever been checked against mocks: that the
agent creates the container with the binds and the user the plan says, that the
launch script lands and is executed, that readiness is observed at the address
the run reports, and that a stop removes the container and keeps what the
engine had printed.

Run by ``.github/workflows/real-runtime.yml``, which builds the agent and the
stub image and makes ``--gpus`` accepted without a GPU. Skipped anywhere else:
``SPARK_PULSE_REAL_RUNTIME=1`` is the switch, set by that job.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest
import yaml

if not os.environ.get("SPARK_PULSE_REAL_RUNTIME"):
    pytest.skip(
        "SPARK_PULSE_REAL_RUNTIME is not set: needs Docker and a built agent",
        allow_module_level=True,
    )

REPO = Path(__file__).resolve().parents[2]
IMAGE = "spark-pulse-ci/stub-engine"
TAG = "ci"
API_PORT = int(os.environ.get("SPARK_PULSE_REAL_RUNTIME_API_PORT", "8175"))
ENGINE_PORT = int(os.environ.get("SPARK_PULSE_REAL_RUNTIME_ENGINE_PORT", "8765"))
BASE = f"http://127.0.0.1:{API_PORT}"

ENGINE_SPEC = {
    "schema_version": "1",
    "engine": "ci-stub",
    "variant": "default",
    "description": "A CPU stub engine built by the CI job.",
    "image": IMAGE,
    "version": TAG,
    "tag": TAG,
    "arch": ["linux/amd64", "linux/arm64"],
    "sources": {"ci-stub": {"image": f"{IMAGE}:{TAG}"}},
    "runtime": {
        "serve": "stub-serve",
        "model_arg": "positional",
        "readiness": "/health",
        "models_endpoint": "/v1/models",
        "metrics": None,
        "ports": {"api": ENGINE_PORT},
        "cache_mounts": ["~/.cache/huggingface"],
        "container": {
            "privileged": False,
            "ipc_host": False,
            "network_host": True,
            "keepalive": "sleep infinity",
        },
        "multi_node": {"style": "none"},
        "param_flags": {"port": "--port", "host": "--host"},
    },
    "capabilities": {
        "mods": False,
        "pr_mods": False,
        "solo": True,
        "cluster": False,
        "mesh": False,
        "serves": ["chat"],
    },
}

RECIPE = {
    "recipe_version": "2",
    "name": "CI stub",
    "model": "ci/stub-model",
    "description": "Served by the CI stub engine.",
    "engine": "ci-stub",
    "constraints": {"solo_only": True, "cluster_only": False},
    "params": {"host": "0.0.0.0"},
}


def http(method: str, path: str, body: dict | None = None, timeout: float = 30):
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(
        f"{BASE}{path}",
        data=data,
        method=method,
        headers={"Content-Type": "application/json", "Origin": BASE},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
            raw = response.read().decode()
            return response.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode()
        try:
            return exc.code, json.loads(raw)
        except ValueError:
            return exc.code, raw


def docker(*args: str, check: bool = True) -> str:
    done = subprocess.run(
        ["docker", *args], capture_output=True, text=True, timeout=120, check=False
    )
    if check and done.returncode != 0:
        raise AssertionError(f"docker {' '.join(args)}: {done.stderr.strip()}")
    return done.stdout


def wait_for(predicate, seconds: float, what: str, every: float = 1.0):
    deadline = time.monotonic() + seconds
    last = None
    while time.monotonic() < deadline:
        last = predicate()
        if last:
            return last
        time.sleep(every)
    raise AssertionError(f"timed out after {seconds:.0f}s waiting for {what}")


@pytest.fixture(scope="module")
def control_plane(tmp_path_factory):
    """The real control plane (no simulation) on a throwaway home."""
    home = tmp_path_factory.mktemp("home")
    work = tmp_path_factory.mktemp("work")
    (home / ".cache" / "huggingface").mkdir(parents=True)

    index = work / "index.yaml"
    index.write_text(
        yaml.safe_dump(
            {
                "apiVersion": "spark-pulse.io/v1",
                "kind": "EngineIndex",
                "engines": [
                    {
                        "id": "ci-stub-default",
                        "engine": "ci-stub",
                        "variant": "default",
                        "version": TAG,
                        "image": IMAGE,
                        "tag": f"{IMAGE}:{TAG}",
                        "available": True,
                        "spec": ENGINE_SPEC,
                    }
                ],
            }
        )
    )
    recipes = home / ".config" / "spark-pulse" / "custom-recipes"
    recipes.mkdir(parents=True)
    (recipes / "ci-stub.yaml").write_text(yaml.safe_dump(RECIPE))

    env = {
        key: value
        for key, value in os.environ.items()
        if key not in {"SIMULATION_MODE", "SPARK_PULSE_STRICT_TRANSITIONS"}
    }
    env.update(
        {
            "HOME": str(home),
            "XDG_CONFIG_HOME": str(home / ".config"),
            "SPARK_PULSE_ENGINE_INDEXES": str(index),
            "SPARK_PULSE_AUTH_ENABLED": "false",
            "SPARK_PULSE_DATABASE_URL": f"sqlite:///{home}/spark-pulse.db",
        }
    )
    log = work / "control-plane.log"
    with log.open("wb") as sink:
        process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "spark_pulse.app:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(API_PORT),
            ],
            cwd=REPO,
            env=env,
            stdout=sink,
            stderr=subprocess.STDOUT,
        )
    artifacts = Path(
        os.environ.get("SPARK_PULSE_REAL_RUNTIME_ARTIFACTS", work / "artifacts")
    )
    artifacts.mkdir(parents=True, exist_ok=True)
    try:

        def healthy():
            if process.poll() is not None:
                raise AssertionError(
                    f"the control plane exited:\n{log.read_text()[-4000:]}"
                )
            try:
                return http("GET", "/health", timeout=3)[0] == 200
            except OSError:
                return False

        wait_for(healthy, 90, "the control plane to answer /health")
        yield {"home": home, "log": log, "artifacts": artifacts}
    finally:
        process.send_signal(signal.SIGTERM)
        try:
            process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            process.kill()
        shutil.copy(log, artifacts / "control-plane.log")


def test_a_run_goes_from_create_to_ready_to_removal(control_plane):
    artifacts: Path = control_plane["artifacts"]

    # The engine index names the stub, and the recipe resolves against it.
    status, engines = http("GET", "/api/engines")
    assert status == 200, engines
    names = [e.get("engine") or e.get("name") for e in engines.get("engines", engines)]
    assert "ci-stub" in names, engines

    # The control node's own agent is the node the run goes to.
    def control_node():
        status, nodes = http("GET", "/api/nodes")
        if status != 200:
            return None
        listed = nodes.get("nodes", nodes) if isinstance(nodes, dict) else nodes
        ready = [
            n
            for n in listed
            if n.get("is_control_plane") and (n.get("agent") or {}).get("connected")
        ]
        return ready[0] if ready else None

    node = wait_for(control_node, 90, "the control node's agent to connect")
    (artifacts / "node.json").write_text(json.dumps(node, indent=2, default=str))

    status, created = http(
        "POST",
        "/api/deployments",
        {
            "recipe_id": "custom-ci-stub",
            "name": "ci-stub-run",
            "params": {"port": ENGINE_PORT},
            "nodes": [node["address"]],
            # No GPU on the runner, and no model to download: the two things
            # the pre-flight exists to refuse. Everything after it is real.
            "skip_preflight": True,
            "allow_missing_model": True,
        },
        timeout=120,
    )
    (artifacts / "created.json").write_text(json.dumps(created, indent=2, default=str))
    assert status == 200, created
    run_id = created["id"]

    def record():
        status, run = http("GET", f"/api/deployments/{run_id}")
        return run if status == 200 else None

    def settled():
        run = record()
        if run is None:
            return None
        if run.get("status") in ("error", "stopped"):
            raise AssertionError(
                f"the run ended before it was ready: {json.dumps(run, indent=2)}"
            )
        return run if run.get("ready_at") else None

    try:
        ready = wait_for(settled, 240, "the run to be observed ready", every=2)
        (artifacts / "ready.json").write_text(json.dumps(ready, indent=2, default=str))
        assert ready["status"] == "running", ready

        # ── The container, as Docker holds it ─────────────────────────────
        containers = docker(
            "ps", "--filter", f"ancestor={IMAGE}:{TAG}", "--format", "{{.Names}}"
        ).split()
        assert len(containers) == 1, containers
        name = containers[0]
        inspected = json.loads(docker("inspect", name))[0]
        (artifacts / "inspect.json").write_text(json.dumps(inspected, indent=2))
        config, host = inspected["Config"], inspected["HostConfig"]

        uid = os.getuid()
        assert config["User"] not in ("", "root", "0", "0:0"), config["User"]
        assert config["User"].split(":")[0] == str(uid), (config["User"], uid)
        assert host["NetworkMode"] == "host"
        assert host["RestartPolicy"]["Name"] in ("no", ""), host["RestartPolicy"]
        binds = host.get("Binds") or []
        assert any(
            b.split(":")[0].endswith("/.cache/huggingface") for b in binds
        ), f"the model cache is not bound: {binds}"
        assert inspected["State"]["Running"]

        # ── The launch script landed and is what the engine is running ────
        script = docker("exec", name, "cat", "/workspace/exec-script.sh")
        assert "stub-serve" in script and "ci/stub-model" in script, script
        assert f"--port {ENGINE_PORT}" in script, script
        ps = docker("exec", name, "ps", "-eo", "pid,uid,args", check=False)
        (artifacts / "ps.txt").write_text(ps)

        # ── Readiness is the address the run reports ──────────────────────
        listing = urllib.request.urlopen(  # noqa: S310
            f"http://127.0.0.1:{ENGINE_PORT}/v1/models", timeout=10
        ).read()
        assert b"ci/stub-model" in listing, listing
        logs = docker("logs", name)
        assert f"uid={uid}" in logs and "listening on 0.0.0.0" in logs, logs

        # ── Stop: the engine is told, and the container is gone ───────────
        began = time.monotonic()
        status, answer = http("DELETE", f"/api/deployments/{run_id}")
        assert status == 200, answer

        def stopped():
            run = record()
            # `status` reads "stopped" as soon as the stop is asked for; the
            # logs are kept and `stopped_at` written when the containers are
            # confirmed gone (`sync: in_sync`). Reading in between gave a
            # stopped run with no final logs.
            ended = run and run.get("status") == "stopped"
            return run if ended and run.get("sync") == "in_sync" else None

        final = wait_for(stopped, 120, "the run to be stopped", every=1)
        took = time.monotonic() - began
        (artifacts / "stopped.json").write_text(
            json.dumps(final, indent=2, default=str)
        )
        (artifacts / "stop-seconds.txt").write_text(f"{took:.1f}\n")
        assert (
            docker(
                "ps", "-a", "--filter", f"name={name}", "--format", "{{.Names}}"
            ).strip()
            == ""
        )
        # What the product promises on a stop: the container is gone and what
        # the engine printed before it is kept on the record. (Docker signals
        # only PID 1, the keepalive, so nothing is claimed about the engine
        # being told: the stub's SIGTERM line is not in this record.)
        final_logs = json.dumps(final.get("final_logs") or {})
        assert "listening on" in final_logs, final_logs[-1500:]

        # ── A repeated stop changes nothing: the history is still there ───
        status, answer = http("DELETE", f"/api/deployments/{run_id}")
        assert status == 200, answer
        assert answer["noop"] is True, answer
        assert http("GET", f"/api/deployments/{run_id}")[0] == 200

        # ── Removal: the record goes, and nothing is left behind ──────────
        status, answer = http("DELETE", f"/api/deployments/{run_id}?remove=true")
        assert status == 200, answer
        wait_for(
            lambda: http("GET", f"/api/deployments/{run_id}")[0] == 404,
            60,
            "the record to be removed",
        )
        leftovers = docker(
            "ps", "-a", "--filter", f"ancestor={IMAGE}:{TAG}", "--format", "{{.Names}}"
        ).split()
        assert leftovers == []
    finally:
        # Whatever happened, the runner is left without the stub running.
        for leftover in docker(
            "ps", "-aq", "--filter", f"ancestor={IMAGE}:{TAG}", check=False
        ).split():
            docker("rm", "-f", leftover, check=False)
