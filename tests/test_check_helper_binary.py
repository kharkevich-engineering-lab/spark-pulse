"""The glibc-floor and NEEDED check, run against a fake ``objdump``."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "check-helper-binary.sh"


def run(tmp_path: Path, dynamic_symbols: str, headers: str):
    binary = tmp_path / "helper"
    binary.write_bytes(b"x")
    fake = tmp_path / "objdump"
    fake.write_text(
        "#!/usr/bin/env bash\n"
        'if [ "$1" = "-T" ]; then\n'
        f"cat <<'EOF'\n{dynamic_symbols}\nEOF\n"
        "else\n"
        f"cat <<'EOF'\n{headers}\nEOF\n"
        "fi\n"
    )
    fake.chmod(0o755)
    return subprocess.run(
        ["bash", str(SCRIPT), str(binary)],
        capture_output=True,
        text=True,
        env={**os.environ, "OBJDUMP": str(fake)},
    )


OK_SYMBOLS = "0 DF *UND* 0 (GLIBC_2.17) memcpy\n0 DF *UND* 0 (GLIBC_2.35) dlopen"
OK_HEADERS = "  NEEDED               libc.so.6\n  NEEDED               libgcc_s.so.1"


def test_a_helper_within_the_floor_passes(tmp_path):
    result = run(tmp_path, OK_SYMBOLS, OK_HEADERS)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("version", ["2.36", "2.38", "3.0"])
def test_a_glibc_symbol_above_the_floor_fails(tmp_path, version):
    result = run(
        tmp_path, OK_SYMBOLS + f"\n0 DF *UND* 0 (GLIBC_{version}) x", OK_HEADERS
    )
    assert result.returncode == 1
    assert f"GLIBC_{version}" in result.stderr


@pytest.mark.parametrize("lib", ["libnvidia-ml.so.1", "libbpf.so.1"])
def test_an_unwanted_needed_entry_fails(tmp_path, lib):
    result = run(tmp_path, OK_SYMBOLS, OK_HEADERS + f"\n  NEEDED               {lib}")
    assert result.returncode == 1
    assert lib in result.stderr


def test_a_missing_binary_fails(tmp_path):
    result = subprocess.run(
        ["bash", str(SCRIPT), str(tmp_path / "nope")], capture_output=True, text=True
    )
    assert result.returncode == 1


def test_objdump_failing_fails_the_check(tmp_path):
    binary = tmp_path / "helper"
    binary.write_bytes(b"not an elf")
    fake = tmp_path / "objdump"
    fake.write_text(
        "#!/usr/bin/env bash\necho 'file format not recognized' >&2\nexit 1\n"
    )
    fake.chmod(0o755)
    result = subprocess.run(
        ["bash", str(SCRIPT), str(binary)],
        capture_output=True,
        text=True,
        env={**os.environ, "OBJDUMP": str(fake)},
    )
    assert result.returncode == 1
    assert "objdump" in result.stderr


def test_a_binary_with_no_glibc_versions_fails(tmp_path):
    """A static or musl binary lists no GLIBC_ versions: that is not a pass."""
    result = run(tmp_path, "0 DF *UND* 0 memcpy", OK_HEADERS)
    assert result.returncode == 1
    assert "no GLIBC_" in result.stderr


def test_the_real_objdump_refuses_a_non_elf_file(tmp_path):
    """Shell level, with whatever objdump this machine has: a text file is not
    a helper, whether objdump errors or reports no symbols."""
    import shutil

    if shutil.which("objdump") is None:
        pytest.skip("no objdump here")
    binary = tmp_path / "helper"
    binary.write_text("#!/bin/sh\n")
    result = subprocess.run(
        ["bash", str(SCRIPT), str(binary)], capture_output=True, text=True
    )
    assert result.returncode == 1
