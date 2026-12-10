#!/usr/bin/env bash
# Build the helper's BPF objects (#255) into helper/ebpf/prebuilt/.
#
# The programs are Rust (helper/ebpf/, aya-ebpf), compiled here, in CI, to a
# CO-RE object for `bpfel-unknown-none`; helper/build.rs embeds the result with
# include_bytes!. Nothing is compiled on a node. The object does not depend on
# the architecture of the machine that builds it, so one build serves both
# helper targets.
#
# Needs the pinned nightly (the same date the workflows install) with rust-src (for -Z build-std=core) and
# `bpf-linker` (a prebuilt release binary; `cargo install` needs a matching LLVM). Without the object the helper still
# builds, and its eBPF probes report "built without its BPF object".
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT/helper/ebpf"

command -v bpf-linker >/dev/null 2>&1 || {
  echo "build-helper-ebpf: bpf-linker is not installed (github.com/aya-rs/bpf-linker/releases)." >&2
  exit 1
}

cargo "+${EBPF_TOOLCHAIN:-nightly-2026-12-07}" build --release --locked \
  --target bpfel-unknown-none -Z build-std=core

mkdir -p prebuilt
for object in oom reclaim rdma hello; do
  cp "target/bpfel-unknown-none/release/$object" "prebuilt/$object.bpf.o"
  echo "build-helper-ebpf: $(du -h "prebuilt/$object.bpf.o" | cut -f1) -> helper/ebpf/prebuilt/$object.bpf.o"
done
