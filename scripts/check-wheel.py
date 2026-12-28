#!/usr/bin/env python3
"""Install a built wheel in a clean virtualenv and prove it is a product.

``tests/test_packaging.py`` reads ``pyproject.toml``; this reads what actually
shipped. Nothing else installs the wheel before it is published, so a file
missing from ``package-data``, a UI that was not built, or an import that only
works from a checkout is first found by the operator who installs the release.

    python scripts/check-wheel.py dist/spark_pulse-1.2.3-py3-none-any.whl
    python scripts/check-wheel.py dist/*.whl --require-agents   # a release

1. The wheel's contents: the UI, the bundled config, engines, recipes, schemas,
   the protocol and the doctor's table, always; the node agent and helper
   binaries when they are there, and with ``--require-agents`` the three agents and the three helpers a release ships.
2. A clean virtualenv *outside the checkout* (the working directory is a temp
   dir, so nothing is imported from the source tree), the wheel installed with
   its dependencies, and ``spark-pulse --help`` and the bundled data resolved
   from site-packages.
3. The installed package boots in simulation and answers ``/health``,
   ``/version`` (the wheel's own version) and ``/`` (the SPA).

Exit status is non-zero with every problem listed. Used by the PR job in
``.github/workflows/wheel.yml``; the release workflow should run it on the
wheel it is about to publish.
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import venv
import zipfile
from pathlib import Path

#: Patterns that must match at least one file in every wheel.
REQUIRED = [
    "spark_pulse/ui/index.html",
    "spark_pulse/ui/assets/*.js",
    "spark_pulse/ui/assets/*.css",
    "spark_pulse/config.yaml",
    "spark_pulse/registries.yaml",
    "spark_pulse/mock/engines/vllm.yaml",
    "spark_pulse/recipes/*.yaml",
    "spark_pulse/schemas/recipe-v2.schema.json",
    "spark_pulse/data/bench-audio/en.wav",
    "spark_pulse/data/bench-decision/questions.jsonl",
    "spark_pulse/agent/agent.proto",
    "spark_pulse/agent/known_issues.yaml",
    "spark_pulse/agent/agent_pb2.py",
]

#: What a release must carry: the three agents and the three helpers, one for
#: each platform the documentation names.
RELEASE_AGENTS = [
    "spark_pulse/agent/bin/spark-pulse-agent-aarch64-unknown-linux-musl",
    "spark_pulse/agent/bin/spark-pulse-agent-x86_64-unknown-linux-musl",
    "spark_pulse/agent/bin/spark-pulse-agent-aarch64-apple-darwin",
    "spark_pulse/agent/bin/spark-pulse-helper-aarch64-unknown-linux-gnu",
    "spark_pulse/agent/bin/spark-pulse-helper-x86_64-unknown-linux-gnu",
    "spark_pulse/agent/bin/spark-pulse-helper-aarch64-apple-darwin",
]


def check_contents(wheel: Path, require_agents: bool) -> tuple[list[str], str]:
    problems: list[str] = []
    with zipfile.ZipFile(wheel) as archive:
        names = archive.namelist()
        version = ""
        for name in names:
            if name.endswith(".dist-info/METADATA"):
                for line in archive.read(name).decode().splitlines():
                    if line.startswith("Version:"):
                        version = line.split(":", 1)[1].strip()
    for pattern in REQUIRED + (RELEASE_AGENTS if require_agents else []):
        if not any(fnmatch.fnmatch(name, pattern) for name in names):
            problems.append(f"the wheel has no {pattern}")
    binaries = [n for n in names if n.startswith("spark_pulse/agent/bin/")]
    print(f"wheel {wheel.name}: {len(names)} files, version {version or '?'}")
    print(
        "  binaries: "
        + (", ".join(sorted(Path(n).name for n in binaries)) or "none (not built here)")
    )
    # A binary that was packed without its executable bit is a wheel that
    # installs and then cannot run its own agent.
    with zipfile.ZipFile(wheel) as archive:
        for info in archive.infolist():
            if info.filename in binaries and not info.filename.endswith(
                (".version", ".sig", ".cert")
            ):
                if not (info.external_attr >> 16) & 0o111:
                    problems.append(f"{info.filename} is not executable in the wheel")
    return problems, version


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def get(url: str, timeout: float = 5.0) -> tuple[int, str]:
    """``(status, body)``; an HTTP error is an answer, not an exception."""
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:  # noqa: S310
            return response.status, response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")


def run(argv: list[str], **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(argv, capture_output=True, text=True, **kwargs)


def check_install_and_boot(wheel: Path, version: str) -> list[str]:
    problems: list[str] = []
    with tempfile.TemporaryDirectory(prefix="spark-pulse-wheel-") as tmp:
        root = Path(tmp)
        env_dir = root / "venv"
        venv.EnvBuilder(with_pip=True).create(env_dir)
        python = env_dir / "bin" / "python"
        install = run([str(python), "-m", "pip", "install", "--quiet", str(wheel)])
        if install.returncode != 0:
            return [f"pip install of the wheel failed:\n{install.stderr[-2000:]}"]

        home = root / "home"
        work = root / "work"
        home.mkdir()
        work.mkdir()
        env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": str(home),
            "SIMULATION_MODE": "1",
            "SPARK_PULSE_AUTH_ENABLED": "false",
            "XDG_CONFIG_HOME": str(home / ".config"),
            "SPARK_PULSE_DATABASE_URL": f"sqlite:///{home}/spark-pulse.db",
        }

        # Where the package resolves from, and what it reads from itself.
        probe = run(
            [
                str(python),
                "-I",
                "-c",
                "import json, spark_pulse, pathlib;"
                "from spark_pulse.config import _CONFIG_PATH;"
                "from spark_pulse.tools.oci_registry import BUNDLED_REGISTRIES_CONFIG as R;"
                "print(json.dumps({'file': spark_pulse.__file__,"
                "'config': _CONFIG_PATH.is_file(), 'registries': pathlib.Path(R).is_file(),"
                "'ui': (pathlib.Path(spark_pulse.__file__).parent/'ui'/'index.html').is_file()}))",
            ],
            cwd=work,
            env=env,
        )
        if probe.returncode != 0:
            problems.append(
                f"importing the installed package failed:\n{probe.stderr[-2000:]}"
            )
        else:
            facts = json.loads(probe.stdout.strip().splitlines()[-1])
            if "site-packages" not in facts["file"]:
                problems.append(
                    f"spark_pulse was imported from {facts['file']}, not site-packages"
                )
            for key in ("config", "registries", "ui"):
                if not facts[key]:
                    problems.append(
                        f"the installed package cannot find its bundled {key}"
                    )

        helped = run(
            [str(env_dir / "bin" / "spark-pulse"), "--help"], cwd=work, env=env
        )
        if helped.returncode != 0:
            problems.append(f"spark-pulse --help failed:\n{helped.stderr[-1000:]}")

        port = free_port()
        log = root / "server.log"
        with log.open("wb") as sink:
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
        try:
            base = f"http://127.0.0.1:{port}"
            deadline = time.monotonic() + 90
            healthy = False
            while time.monotonic() < deadline and server.poll() is None:
                try:
                    if get(f"{base}/health", 2)[0] == 200:
                        healthy = True
                        break
                except OSError:
                    time.sleep(1)
            if not healthy:
                problems.append(
                    "the installed package never answered /health:\n"
                    + log.read_text(errors="replace")[-3000:]
                )
            else:
                status, body = get(f"{base}/version")
                try:
                    reported = json.loads(body).get("version")
                except ValueError:
                    reported = None
                if status != 200:
                    problems.append(f"/version answered {status}")
                elif version and reported != version:
                    problems.append(
                        f"/version says {reported!r}, the wheel is {version!r}"
                    )
                status, body = get(f"{base}/")
                if status != 200 or '<div id="root"' not in body:
                    problems.append("/ did not serve the built SPA")
                status, body = get(f"{base}/api/recipes")
                try:
                    listed = json.loads(body) if status == 200 else None
                except ValueError:
                    listed = None
                if not listed:
                    problems.append(f"/api/recipes listed no recipes (status {status})")
        finally:
            server.terminate()
            try:
                server.wait(timeout=15)
            except subprocess.TimeoutExpired:
                server.kill()
    return problems


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("wheel", type=Path)
    parser.add_argument(
        "--require-agents",
        action="store_true",
        help="fail unless the three node agents a release ships are in the wheel",
    )
    args = parser.parse_args()
    if not args.wheel.is_file():
        print(f"no such wheel: {args.wheel}", file=sys.stderr)
        return 2
    problems, version = check_contents(args.wheel, args.require_agents)
    problems += check_install_and_boot(args.wheel.resolve(), version)
    if problems:
        print("\nThe wheel is not shippable:", file=sys.stderr)
        for problem in problems:
            print(f"  - {problem}", file=sys.stderr)
        return 1
    print("The wheel installs, boots in simulation and carries what it must.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
