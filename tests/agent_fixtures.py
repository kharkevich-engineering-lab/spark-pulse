"""The Rust agent binary and the helpers that drive it, shared by the
interop suite and the topology scenarios (#444).

``rust_agent`` is registered as a fixture in ``tests/conftest.py``; the rest
are plain helpers imported by name.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
CRATE = REPO / "agent"


def _cargo() -> str | None:
    return shutil.which("cargo")


def build_rust_agent() -> Path:
    """The agent binary, built from source.

    Built rather than located, so a stale binary cannot pass a test the
    current source would fail. Skipped only when there is no Rust toolchain at
    all — never when the build fails, because a build failure is the finding.
    """
    cargo = _cargo()
    # protoc as well as cargo: build.rs regenerates the protocol types, so a
    # machine with cargo and no protoc cannot build this crate at all. That is
    # "no toolchain here", not "the agent is broken" — and the difference
    # matters, because GitHub's ubuntu runner ships cargo and not protoc, so
    # every job that did not install protoc reported 27 build failures as
    # findings about the agent.
    missing = [
        name
        for name, found in (("cargo", cargo), ("protoc", shutil.which("protoc")))
        if not found
    ]
    if missing:
        # A skip here is how a cross-language suite quietly stops running. The
        # CI job that *does* have a toolchain sets this, so a missing tool
        # there is a broken job rather than a machine without Rust.
        if os.environ.get("SPARK_PULSE_REQUIRE_RUST"):
            pytest.fail(
                "SPARK_PULSE_REQUIRE_RUST is set but "
                f"{' and '.join(missing)} is not on PATH"
            )
        pytest.skip(
            f"no {' or '.join(missing)} on PATH; the Rust agent cannot be built here"
        )
    build = subprocess.run(
        [cargo, "build", "--quiet"],
        cwd=CRATE,
        capture_output=True,
        text=True,
    )
    if build.returncode != 0:
        pytest.fail(f"the Rust agent does not build:\n{build.stderr[-4000:]}")
    binary = CRATE / "target" / "debug" / "spark-pulse-agent"
    assert binary.is_file(), f"{binary} was not produced by the build"
    return binary


async def run_agent(
    binary: Path, *args: str, timeout: int = 30
) -> subprocess.CompletedProcess:
    """Run the agent binary without blocking the control plane.

    ``asyncio.to_thread``, and it matters: the control plane under test is a
    ``grpc.aio`` server on *this* event loop, so a synchronous
    ``subprocess.run`` here blocks the loop that has to answer the child's
    enrolment request. The child then waits for a server that cannot run and
    the test waits for the child — a deadlock that looks exactly like a broken
    agent, and is not one.
    """
    return await asyncio.to_thread(
        subprocess.run,
        [str(binary), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
    )


async def enroll_with_rust(
    binary: Path, server, tmp_path: Path, *, name: str = "spark-rust", **overrides
) -> subprocess.CompletedProcess:
    """Enrol one node using the Rust binary, as the installer would."""
    directory = overrides.pop("directory", tmp_path / "identity")
    bundle = tmp_path / "ca.pem"
    bundle.write_bytes(server.trust_bundle_pem)
    token_file = tmp_path / "token"
    token_file.write_text(overrides.pop("token", server.mint_token(name)) + "\n")
    args = [
        "--control",
        server.session_target(),
        "--enroll-target",
        server.enrollment_target(),
        "--token-file",
        str(token_file),
        "--trust-bundle",
        str(overrides.pop("bundle_path", bundle)),
        "--pin",
        overrides.pop("pin", server.trust_bundle_pin),
        "--dir",
        str(directory),
        "--name",
        name,
        "--enroll-only",
    ]
    args.extend(overrides.pop("extra", []))
    assert not overrides, f"unused overrides: {overrides}"
    return await run_agent(binary, *args)


async def _wait_for(predicate, seconds: float = 15.0):
    for _ in range(int(seconds / 0.05)):
        if predicate():
            return True
        await asyncio.sleep(0.05)
    return False


async def _endpoints_on_disk(directory, wanted: str):
    """The identity's list once it holds ``wanted``: written after the Welcome."""
    meta: dict = {}
    for _ in range(300):
        meta = json.loads((directory / "identity.json").read_text())
        if wanted in meta.get("control_endpoints", []):
            break
        await asyncio.sleep(0.05)
    return meta.get("control_endpoints", [])


async def _run_listed(rust_agent, control: str, directory):
    return await asyncio.create_subprocess_exec(
        str(rust_agent),
        "--control",
        control,
        "--dir",
        str(directory),
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
        env={**os.environ, "SPARK_PULSE_AGENT_RECONNECT_MAX_MS": "300"},
    )
