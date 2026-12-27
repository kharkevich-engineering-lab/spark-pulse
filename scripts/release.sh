#!/usr/bin/env bash
set -euo pipefail

VERSION=${1:?Usage: release.sh <version>}

# Build frontend
echo "Building frontend for version ${VERSION}..."
cd web
npm ci
npm run build
cd ..

# Set version in pyproject.toml
echo "Setting version to ${VERSION}..."
python3 -c "
import re
from pathlib import Path

version = '${VERSION}'
path = Path('pyproject.toml')
text = path.read_text(encoding='utf-8')

project_section = re.search(r'(?ms)^\[project\]\n(.*?)(?:^\[|\Z)', text)
if not project_section:
    raise SystemExit('Could not find [project] section in pyproject.toml')

section_body = project_section.group(1)
if not re.search(r'(?m)^version\s*=\s*\"[^\"]*\"\s*$', section_body):
    raise SystemExit('Could not find version key in [project] section')

updated_section_body = re.sub(
    r'(?m)^version\s*=\s*\"[^\"]*\"\s*$',
    f'version = \"{version}\"',
    section_body,
    count=1,
)

start, end = project_section.span(1)
updated_text = text[:start] + updated_section_body + text[end:]
path.write_text(updated_text, encoding='utf-8')
"

# This script runs in the release workflow's `wheel` job, which can neither
# tag nor publish; semantic-release runs no build command.
#
# The node agent has to be in the wheel before the wheel is built.
#
# This guard exists because its absence is *silent*: `python -m build` happily
# produces a wheel with an empty `spark_pulse/agent/bin/`, and nothing goes
# wrong until an operator installs it — at which point every node install
# raises MissingAgentBinary and, worse, the control plane cannot start an agent
# for itself and so refuses to boot at all. A release that cannot run is not a
# release, and it must not be possible to cut one by forgetting a step.
#
# The binaries are built natively, per architecture, by the release workflow's
# `agent` matrix (see .github/workflows/release.yml) and downloaded here.
# `scripts/build-agent.sh` refuses to build under emulation, so this script
# deliberately does not try to build them itself: on an x86_64 release runner
# it could only produce the wrong thing or nothing.
AGENT_BIN="spark_pulse/agent/bin"
# Both architectures (#170): aarch64 is every Spark, x86_64 a workstation node
# or a control plane that is one; and the Mac (#516). A wheel missing one installs, and then
# cannot enrol a node of that architecture.
REQUIRED_AGENTS="${REQUIRED_AGENTS:-spark-pulse-agent-aarch64-unknown-linux-musl spark-pulse-agent-x86_64-unknown-linux-musl spark-pulse-agent-aarch64-apple-darwin}"
for required in ${REQUIRED_AGENTS}; do
  if [[ ! -f "${AGENT_BIN}/${required}" ]]; then
    {
      echo "release: ${AGENT_BIN}/${required} is missing."
      echo
      echo "  The wheel would install and then fail on first use: every node"
      echo "  install for that architecture raises MissingAgentBinary, and a"
      echo "  control plane of that architecture refuses to boot because it"
      echo "  cannot start an agent for itself."
      echo
      echo "  Build it natively with TARGET=<triple> ./scripts/build-agent.sh,"
      echo "  or let the release workflow's agent job produce it."
    } >&2
    exit 1
  fi
done
echo "Agent binaries in the wheel:"
for binary in "${AGENT_BIN}"/spark-pulse-agent-*; do
  echo "  $(basename "$binary")  $(du -h "$binary" | cut -f1)"
done

# The glibc helper (#247) is listed, never required: a release without one still
# builds. The signing it will need and the guard that requires it are #300.
for binary in "${AGENT_BIN}"/spark-pulse-helper-*; do
  [[ -f "$binary" ]] || continue
  [[ "$binary" == *.version || "$binary" == *.sig || "$binary" == *.cert ]] && continue
  echo "  $(basename "$binary")  $(du -h "$binary" | cut -f1)"
done

# A signature that does not match the binary beside it would ship a helper every
# node refuses to install (#302). With helper/trust/roots.pub present (the key
# ceremony, #297) each signed helper is verified against it; a mismatch, a
# half-present .sig/.cert pair or a malformed roots file fails the release.
# The check imports the package, which reads its own version from the installed
# metadata, so the checkout is installed (editable, no dependencies) first. It
# must stay a checkout: the roots are read from helper/trust/, never site-packages.
python3 -m pip install --quiet "cryptography>=49"
python3 -m pip install --quiet --no-deps -e .
python3 -c "
from spark_pulse.agent.bundle import verify_packaged_helpers
checked = verify_packaged_helpers()
print('Helper signatures checked:', ', '.join(checked) if checked else 'none')
"

# Build Python package
echo "Building Python package..."
python3 -m pip install --quiet build==1.6.1
python3 -m build

echo "Release ${VERSION} complete."
