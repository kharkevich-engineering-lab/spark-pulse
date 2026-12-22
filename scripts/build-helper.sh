#!/usr/bin/env bash
# Build the node helper, the glibc binary that ships beside the agent.
#
# Built like `build-agent.sh` — natively in a container, never emulated — but
# for glibc, on ubuntu:22.04, so the symbol floor is glibc 2.35 and the binary
# runs on DGX OS (Ubuntu 24.04) and later. After the build,
# `check-helper-binary.sh` fails on a GLIBC_ version above 2.35 and on a
# libnvidia-ml or libbpf NEEDED entry. Unsigned: signing is a later issue.
set -euo pipefail

TARGET="${TARGET:-aarch64-unknown-linux-gnu}"
# One explicit toolchain, the one the CI `rust-helper` job also pins, so what is
# tested is what is built and a new stable cannot change a release silently.
RUST_TOOLCHAIN="${RUST_TOOLCHAIN:-1.100.1}"
ENGINE="${CONTAINER_ENGINE:-}"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OUT="$ROOT/spark_pulse/agent/bin"

# A Mac's helper (#532) is built on a Mac with no container, and signed, as its
# agent is (`build-agent.sh`): CODESIGN_IDENTITY for a release, else ad hoc.
if [[ "$TARGET" == *-apple-darwin ]]; then
  if [[ "$(uname -s)/$(uname -m)" != "Darwin/arm64" || "$TARGET" != aarch64-* ]]; then
    echo "build-helper: refusing to build $TARGET here: only aarch64-apple-darwin, on an Apple Silicon Mac." >&2
    exit 1
  fi
  mkdir -p "$OUT"
  BINARY="$OUT/spark-pulse-helper-$TARGET"
  CARGO_TARGET_DIR="${CARGO_TARGET_DIR:-$ROOT/.helper-build-cache}"
  export CARGO_TARGET_DIR MACOSX_DEPLOYMENT_TARGET="${MACOSX_DEPLOYMENT_TARGET:-14.0}"
  (cd "$ROOT/helper" && cargo build --release --locked --target "$TARGET")
  # Removed first: replacing a signed Mach-O in place gets the next run killed.
  rm -f "$BINARY"
  cp "$CARGO_TARGET_DIR/$TARGET/release/spark-pulse-helper" "$BINARY"
  chmod 755 "$BINARY"
  if [[ -n "${CODESIGN_IDENTITY:-}" ]]; then
    codesign --force --sign "$CODESIGN_IDENTITY" --identifier com.sparkpulse.helper \
      --options runtime --timestamp "$BINARY"
  else
    codesign --force --sign - --identifier com.sparkpulse.helper "$BINARY"
  fi
  # The same rules as the agent: arm64, signed, nothing linked but macOS.
  "$ROOT/scripts/check-darwin-agent.sh" "$BINARY"
  "$BINARY" --version | awk 'NR == 1 { print $2 }' >"$BINARY.version"
  grep -Eq '^[0-9]+\.[0-9]+\.[0-9]+' "$BINARY.version" ||
    { echo "build-helper: $BINARY --version printed no version" >&2; exit 1; }
  exit 0
fi

if [[ -z "$ENGINE" ]]; then
  for candidate in podman docker; do
    if command -v "$candidate" >/dev/null 2>&1; then ENGINE="$candidate"; break; fi
  done
fi
if [[ -z "$ENGINE" ]]; then
  echo "build-helper: need podman or docker to build the helper." >&2
  exit 1
fi

mkdir -p "$OUT" "$ROOT/.helper-build-cache"

canonical() {
  case "$1" in
    aarch64|arm64) echo arm64 ;;
    x86_64|amd64) echo amd64 ;;
    *) echo "$1" ;;
  esac
}
TARGET_ARCH="$(canonical "${TARGET%%-*}")"
HOST_ARCH="$(canonical "$(uname -m)")"
if [[ "$TARGET_ARCH" != "$HOST_ARCH" ]]; then
  echo "build-helper: refusing to build $TARGET on $HOST_ARCH (it would run under emulation)." >&2
  echo "  Run this on a $TARGET_ARCH machine or CI runner." >&2
  exit 1
fi

echo "build-helper: building $TARGET natively on $HOST_ARCH with $ENGINE"
"$ENGINE" run --rm --platform "linux/$TARGET_ARCH" \
  -v "$ROOT":/src:z \
  -v "$ROOT/.helper-build-cache":/target:z \
  -w /src/helper \
  -e CARGO_TARGET_DIR=/target \
  -e SPARK_PULSE_VERSION="${SPARK_PULSE_VERSION:-}" \
  -e RUST_TOOLCHAIN="$RUST_TOOLCHAIN" \
  docker.io/library/ubuntu:22.04 \
  bash -euc '
    export DEBIAN_FRONTEND=noninteractive
    apt-get update -qq >/dev/null
    apt-get install -y -qq --no-install-recommends curl ca-certificates gcc libc6-dev binutils protobuf-compiler libprotobuf-dev >/dev/null
    # The toolchain lives outside the mounted cache and is installed fresh each
    # run, so a cached build never pins an old stable; only build output is
    # cached, and cargo fingerprints that by rustc version.
    export RUSTUP_HOME=/root/.rustup CARGO_HOME=/root/.cargo PATH=/root/.cargo/bin:$PATH
    curl -fsSL https://sh.rustup.rs | sh -s -- -y --profile minimal --default-toolchain "$RUST_TOOLCHAIN" >/dev/null
    cargo build --locked --release --target '"$TARGET"'
    BUILT="/target/'"$TARGET"'/release/spark-pulse-helper"
    cp "$BUILT" /src/spark_pulse/agent/bin/spark-pulse-helper-'"$TARGET"'
    # --version must print the spark-pulse version, on the machine that built it.
    # The version is then written *beside* the binary, so nothing ever has to
    # execute a helper again (not as root, not on another architecture) to
    # learn what it is: the bundle carries this file and the install records it.
    # The version token on the first line of `--version` (`spark-pulse-helper
    # <version>`), whole: a dev or pre-release build (2.6.0.dev3, 2.6.0-rc.1)
    # keeps its suffix. The build fails on anything that is not a version.
    "$BUILT" --version | awk "NR == 1 { print \$2 }" \
      > /src/spark_pulse/agent/bin/spark-pulse-helper-'"$TARGET"'.version
    grep -Eq "^[0-9]+(\.[0-9]+)*([.-]?[A-Za-z]+[.-]?[0-9]*|-[0-9A-Za-z.-]+)?(\+[0-9A-Za-z.-]+)?$" \
      /src/spark_pulse/agent/bin/spark-pulse-helper-'"$TARGET"'.version \
      || { echo "build-helper: --version did not print a version" >&2; exit 1; }
    # The glibc floor and NEEDED check runs here, where the matching objdump is.
    /src/scripts/check-helper-binary.sh "$BUILT"
  '

BINARY="$OUT/spark-pulse-helper-$TARGET"
chmod 755 "$BINARY"
echo "build-helper: $(du -h "$BINARY" | cut -f1) -> ${BINARY#"$ROOT"/}"
