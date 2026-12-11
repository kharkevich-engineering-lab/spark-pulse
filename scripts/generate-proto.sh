#!/usr/bin/env bash
# Regenerate the node-agent protocol stubs from spark_pulse/agent/agent.proto.
#
# The generated modules are committed. protoc is not a build-time dependency of
# an install, and `pip install spark-pulse` must not need grpcio-tools; only a
# developer changing the protocol runs this.
#
# It is run from the repository root with `-I.` on purpose: that makes the
# generated import read `from spark_pulse.agent import agent_pb2`, which is
# importable from inside the package. Running it from inside the package
# directory instead emits a bare `import agent_pb2`, which is not.
set -euo pipefail

cd "$(dirname "$0")/.."

# The generator is pinned to the grpcio floor in pyproject.toml (#486): a newer
# grpcio-tools writes its own version into `GRPC_GENERATED_VERSION`, and the
# stubs then refuse to import on an install at the floor.
# tests/test_generate_proto.py holds this pin, the floor and the committed
# stubs to one another.
GRPCIO_TOOLS_VERSION=1.83.1

PYTHON_SET="${PYTHON:-}"
BASE="${PYTHON:-python3}"
if [ -z "${PYTHON:-}" ] && [ -x .venv/bin/python ]; then
    BASE=.venv/bin/python
fi

tools_version() {
    "$1" -c 'import importlib.metadata as m; print(m.version("grpcio-tools"))' 2>/dev/null || true
}

PYTHON="$BASE"
if [ -n "${PYTHON_SET:-}" ] && [ "$(tools_version "$PYTHON")" != "$GRPCIO_TOOLS_VERSION" ]; then
    echo "generate-proto.sh: $PYTHON has grpcio-tools '$(tools_version "$PYTHON")'," \
        "not $GRPCIO_TOOLS_VERSION; install that, or unset PYTHON to use a cached venv" >&2
    exit 1
fi
if [ "$(tools_version "$PYTHON")" != "$GRPCIO_TOOLS_VERSION" ]; then
    # Not the pinned generator: use (or make) a venv that has it, beside the
    # other caches rather than in the tree.
    VENV="${XDG_CACHE_HOME:-$HOME/.cache}/spark-pulse/grpcio-tools-$GRPCIO_TOOLS_VERSION"
    if [ "$(tools_version "$VENV/bin/python")" != "$GRPCIO_TOOLS_VERSION" ]; then
        echo "installing grpcio-tools==$GRPCIO_TOOLS_VERSION into $VENV" >&2
        "$BASE" -m venv "$VENV"
        "$VENV/bin/python" -m pip install --quiet "grpcio-tools==$GRPCIO_TOOLS_VERSION"
    fi
    PYTHON="$VENV/bin/python"
fi

"$PYTHON" -m grpc_tools.protoc \
    -I. \
    --python_out=. \
    --pyi_out=. \
    --grpc_python_out=. \
    spark_pulse/agent/agent.proto

# The helper protocol is plain messages over a unix socket: no gRPC service, so
# no `_grpc` module.
"$PYTHON" -m grpc_tools.protoc \
    -I. \
    --python_out=. \
    --pyi_out=. \
    spark_pulse/agent/helper.proto

echo "regenerated spark_pulse/agent/{agent,helper}_pb2.py, *_pb2.pyi, agent_pb2_grpc.py"
