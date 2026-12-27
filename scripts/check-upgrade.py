#!/usr/bin/env python3
"""Start this build's control plane on the data a previous release left.

An upgrade is the previous release's wheel, run for a while, then replaced by
this one on the same ``$HOME`` and database. Nothing else runs that: tests
create their state with the code under test. This does it end to end:

1. install the previous release from PyPI (or ``--previous <wheel>``) in one
   virtualenv and this build's wheel in another;
2. start the previous one in simulation on a fresh ``$HOME`` and SQLite file,
   make state the way an operator does (a saved setting), stop it with SIGTERM;
3. start this build on the same ``$HOME`` and database: it must come up, report
   the schema as current, and still have what was saved.

    python scripts/check-upgrade.py dist/spark_pulse-*.whl [--previous PATH_OR_SPEC]

Exit status is non-zero with the reason; the old and new server logs are
printed on failure.
"""

from __future__ import annotations

import argparse
import ast
import importlib.util
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import venv
from pathlib import Path


def _wheel_tools():
    spec = importlib.util.spec_from_file_location(
        "check_wheel", Path(__file__).with_name("check-wheel.py")
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


tools = _wheel_tools()


def request(method: str, url: str, body: dict | None = None) -> tuple[int, str]:
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={"Content-Type": "application/json", "Origin": url.split("/api")[0]},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as response:  # noqa: S310
            return response.status, response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")


def make_venv(root: Path, name: str, spec: str) -> Path:
    env_dir = root / name
    venv.EnvBuilder(with_pip=True).create(env_dir)
    python = env_dir / "bin" / "python"
    done = tools.run([str(python), "-m", "pip", "install", "--quiet", spec])
    if done.returncode != 0:
        raise SystemExit(f"pip install {spec} failed:\n{done.stderr[-2000:]}")
    return python


def start(
    python: Path, env: dict, work: Path, log: Path, port: int
) -> subprocess.Popen:
    sink = log.open("wb")
    server = subprocess.Popen(
        [
            str(python),
            "-I",
            "-m",
            "uvicorn",
            "spark_pulse.app:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
        ],
        cwd=work,
        env=env,
        stdout=sink,
        stderr=subprocess.STDOUT,
    )
    base = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline and server.poll() is None:
        try:
            if request("GET", f"{base}/health")[0] == 200:
                return server
        except OSError:
            pass
        time.sleep(1)
    server.kill()
    raise SystemExit(
        f"{python} never answered /health:\n{log.read_text(errors='replace')[-3000:]}"
    )


def stop(server: subprocess.Popen) -> int:
    server.send_signal(signal.SIGTERM)
    try:
        return server.wait(timeout=30)
    except subprocess.TimeoutExpired:
        server.kill()
        return server.wait()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("wheel", type=Path, help="this build's wheel")
    parser.add_argument(
        "--previous",
        default="spark-pulse",
        help="pip requirement or wheel of the previous release (default: PyPI's latest)",
    )
    args = parser.parse_args()

    with tempfile.TemporaryDirectory(prefix="spark-pulse-upgrade-") as tmp:
        root = Path(tmp)
        old_python = make_venv(root, "old", args.previous)
        new_python = make_venv(root, "new", str(args.wheel.resolve()))
        old_version = tools.run(
            [
                str(old_python),
                "-I",
                "-c",
                "import importlib.metadata as m;print(m.version('spark-pulse'))",
            ]
        ).stdout.strip()
        print(f"previous release: {old_version}")

        home = root / "home"
        work = root / "work"
        home.mkdir()
        work.mkdir()
        env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": str(home),
            "XDG_CONFIG_HOME": str(home / ".config"),
            "SIMULATION_MODE": "1",
            "SPARK_PULSE_AUTH_ENABLED": "false",
            "SPARK_PULSE_DATABASE_URL": f"sqlite:///{home}/spark-pulse.db",
        }

        problems: list[str] = []
        old_log, new_log = root / "old.log", root / "new.log"

        port = tools.free_port()
        base = f"http://127.0.0.1:{port}"
        server = start(old_python, env, work, old_log, port)
        try:
            status, body = request(
                "PUT", f"{base}/api/settings", {"models": {"replicate_via": "rsync"}}
            )
            if status != 200:
                problems.append(
                    f"the previous release refused a settings save: {status} {body[:200]}"
                )
            _, health = request("GET", f"{base}/health")
        finally:
            code = stop(server)
        print(f"previous release stopped with status {code}")
        if not (home / "spark-pulse.db").is_file():
            problems.append("the previous release left no database file")

        port = tools.free_port()
        base = f"http://127.0.0.1:{port}"
        server = start(new_python, env, work, new_log, port)
        try:
            status, body = request("GET", f"{base}/api/settings")
            replicate = (
                (json.loads(body).get("models") or {}).get("replicate_via")
                if status == 200
                else None
            )
            if replicate != "rsync":
                problems.append(
                    f"the saved setting did not survive the upgrade (models.replicate_via={replicate!r})"
                )
            status, body = request("GET", f"{base}/version")
            print(f"this build: {body.strip()}")
            for path in ("/api/nodes", "/api/recipes", "/api/deployments"):
                status, _ = request("GET", f"{base}{path}")
                if status != 200:
                    problems.append(
                        f"GET {path} answered {status} on the upgraded data"
                    )
        finally:
            stop(server)

        schema = tools.run(
            [
                str(new_python),
                "-I",
                "-c",
                "from spark_pulse import db; print(db.schema_status())",
            ],
            env=env,
            cwd=work,
        )
        print("schema (stored, wanted):", schema.stdout.strip() or schema.stderr[-300:])
        if schema.returncode == 0:
            try:
                stored, wanted = ast.literal_eval(schema.stdout.strip())
            except (ValueError, SyntaxError):
                problems.append(f"unreadable schema status: {schema.stdout.strip()!r}")
            else:
                if stored != wanted:
                    problems.append(
                        f"the schema is at {stored} after the upgrade, wanted {wanted}"
                    )
        else:
            problems.append(
                f"could not read the schema version: {schema.stderr[-300:]}"
            )

        log_text = new_log.read_text(errors="replace")
        for marker in ("Traceback", "SchemaTooNew", "MigrationsInvalid"):
            if marker in log_text:
                problems.append(
                    f"this build's log on the upgraded data contains {marker}"
                )

        if problems:
            print("\nThe upgrade is not clean:", file=sys.stderr)
            for problem in problems:
                print(f"  - {problem}", file=sys.stderr)
            print(
                "\n--- previous release log ---\n"
                + old_log.read_text(errors="replace")[-2500:],
                file=sys.stderr,
            )
            print("\n--- this build's log ---\n" + log_text[-4000:], file=sys.stderr)
            return 1
    print("This build starts on the previous release's data and keeps it.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
