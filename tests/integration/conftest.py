"""Two-replica tests that need a real PostgreSQL (#284).

They run in the ``python-unit-tests-postgres`` job and nowhere else: the
``postgres`` marker is applied to everything here, and each test is skipped
unless the suite was started with ``SPARK_PULSE_DATABASE_URL`` naming a
PostgreSQL server. #286, #292, #310, #314, #315 and #316 add their two-replica
cases to this directory.
"""

from __future__ import annotations

import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

from spark_pulse import cluster, db

REPO_ROOT = Path(__file__).resolve().parents[2]


def pytest_collection_modifyitems(config, items):
    here = Path(__file__).resolve().parent
    for item in items:
        if here in Path(str(item.fspath)).resolve().parents:
            item.add_marker(pytest.mark.postgres)


@pytest.fixture(autouse=True)
def _needs_postgresql(isolate_the_database):
    # After the root fixture has pointed the environment at the test database.
    if not cluster.postgres_configured():
        pytest.skip("needs SPARK_PULSE_DATABASE_URL to be a PostgreSQL server")


@pytest.fixture
def ha_env(tmp_path, monkeypatch):
    """HA mode in this process: a cluster key, and PostgreSQL by URL."""
    key = cluster.generate_key_file(tmp_path / "cluster.key")
    monkeypatch.setenv(cluster.CLUSTER_KEY_FILE_ENV, str(key))
    monkeypatch.setenv("SPARK_PULSE_CONTROL_AGENT", "off")
    monkeypatch.setenv("SPARK_PULSE_ADVERTISE_URL", "https://replica.example")
    assert cluster.ha_mode()
    return key


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Replica:
    """One real control plane process on the shared database."""

    def __init__(self, name: str, tmp_path: Path, key: Path):
        self.name = name
        self.port = _free_port()
        home = tmp_path / f"home-{name}"
        home.mkdir()
        env = {
            **os.environ,
            "HOME": str(home),
            "SIMULATION_MODE": "1",
            "SPARK_PULSE_DATABASE_URL": db.database_url(),
            "SPARK_PULSE_CLUSTER_KEY_FILE": str(key),
            "SPARK_PULSE_CONTROL_AGENT": "off",
            "SPARK_PULSE_ADVERTISE_URL": f"https://{name}.example",
            "SPARK_PULSE_AUTH_ENABLED": "false",
        }
        self.log = (tmp_path / f"{name}.log").open("w")
        self.proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "spark_pulse.app:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(self.port),
            ],
            cwd=REPO_ROOT,
            env=env,
            stdout=self.log,
            stderr=subprocess.STDOUT,
        )

    def health(self) -> dict | None:
        try:
            return httpx.get(f"http://127.0.0.1:{self.port}/health", timeout=2).json()
        except (httpx.HTTPError, ValueError):
            return None

    def role(self) -> str | None:
        body = self.health()
        return body.get("role") if body else None

    def wait_until(self, predicate, timeout: float = 60.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                return False
            if predicate():
                return True
            time.sleep(0.5)
        return False

    def kill(self) -> None:
        if self.proc.poll() is None:
            self.proc.send_signal(signal.SIGKILL)
            self.proc.wait(timeout=10)

    def stop(self) -> None:
        if self.proc.poll() is None:
            self.proc.send_signal(signal.SIGTERM)
            try:
                self.proc.wait(timeout=20)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.log.close()


@pytest.fixture
def replicas(tmp_path, ha_env):
    """A factory for replica processes, stopped at the end of the test."""
    started: list[Replica] = []

    def start(name: str) -> Replica:
        replica = Replica(name, tmp_path, ha_env)
        started.append(replica)
        return replica

    yield start
    for replica in started:
        replica.stop()


@pytest.fixture(autouse=True)
def _simulation_on_postgres_is_wanted(monkeypatch):
    """These tests run the app in simulation on PostgreSQL, which it otherwise
    refuses (it would issue certificates from the database's cluster CA)."""
    monkeypatch.setenv("SPARK_PULSE_SIM_ALLOW_DATABASE", "1")
