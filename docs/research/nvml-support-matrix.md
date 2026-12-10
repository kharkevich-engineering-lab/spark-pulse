# NVML support matrix

What NVML answers on the hardware spark-pulse runs on, and what it needs root for. Measured once, before the sensor (#251) is built against it (#245, part of #244).

The GB10 column is measured: both Sparks, read-only, through `libnvidia-ml.so.1`, as uid 1000 and as root, with identical answers. The RTX 3060 column is `not run`: the workstation was not measured, and the owner decided to build on the GB10 data.

## Setup

| | GB10 (DGX Spark) | RTX 3060 |
|---|---|---|
| Hosts | the Spark and its peer | `not run` |
| Kernel | 6.17 and 7.0 | `not run` |
| Driver | 580.159.03 and 580.173.02 | `not run` |
| CUDA | 13.0 | `not run` |
| Compute capability | 12.1 | `not run` |

The RTX 3060 column is `not run` because the workstation was not measured; the owner decided to build on the GB10 data. A later issue that needs it re-runs the dump below on the workstation and commits `rtx3060-<user|root>.json`.

## Matrix

`ok` answers a value. `NotSupported` is the driver saying so, and the sensor reports absence, never zero. User and root gave the same answer for every call on the GB10, so one cell serves both.

| Call | GB10, user | GB10, root | RTX 3060 |
|---|---|---|---|
| Device name, UUID | ok | ok | not run |
| Compute capability (12.1) | ok | ok | not run |
| Architecture | ok | ok | not run |
| Memory info v1 | NotSupported | NotSupported | not run |
| Memory info v2 | NotSupported | NotSupported | not run |
| BAR1 memory | NotSupported | NotSupported | not run |
| Utilization | ok | ok | not run |
| Temperature | ok | ok | not run |
| Fan speed | NotSupported | NotSupported | not run |
| Power usage | ok | ok | not run |
| Power limit, enforced limit | NotSupported | NotSupported | not run |
| Total energy counter | ok | ok | not run |
| Graphics, SM and video clocks, and their maxima | ok | ok | not run |
| Memory clock and its maximum | NotSupported | NotSupported | not run |
| Performance state (P0) | ok | ok | not run |
| Clocks-event (throttle) reasons, supported (`0x1ff`) and current | ok | ok | not run |
| ECC mode and counters | NotSupported | NotSupported | not run |
| PCIe link generation and width | ok, but 1 and x1 and meaningless | ok, same | not run |
| PCIe throughput | NotSupported | NotSupported | not run |
| NVLink state | NotSupported | NotSupported | not run |
| C2C mode | ok | ok | not run |
| Persistence mode (already on) | ok | ok | not run |
| Compute mode | ok | ok | not run |
| Accounting mode | ok | ok | not run |
| Set persistence, compute, accounting mode | not run | not run | not run |
| Compute running processes, with `usedGpuMemory` per pid | ok | ok | not run |
| Graphics running processes | ok | ok | not run |
| Process utilization | ok after a size query; NotFound while idle on a bare call | same | not run |
| Event: critical Xid | ok | ok | not run |
| Event: PState change, clock change | ok | ok | not run |
| Event: single-bit and double-bit ECC | NotSupported | NotSupported | not run |
| Event: the full mask in one registration | fails (ECC is NotSupported) | fails | not run |
| Event wait (5 s) | ok | ok | not run |
| Driver and CUDA driver version | ok | ok | not run |

"Set" is `not run` in every column: the dump writes a mode back to the value it already has only with `--try-set`, and nobody has run that as root yet. Persistence mode is already on.

### What follows from it

- **Memory.** NVML reports no memory on a GB10 (`Memory info` v1 and v2, BAR1). The fallback is `/proc/meminfo` for the node plus the per-process NVML figure below.
- **Per process.** Compute running processes carry `usedGpuMemory` per pid, as user. This is the one GPU memory number a GB10 offers.
- **Root.** No call the telemetry plan uses needs it. Xid registration and process listing work as uid 1000.
- **Events.** Register one type per event set. The full mask fails because ECC events are NotSupported, which would hide the types that work.
- **Process utilization.** Ask for the size first; the bare call answers NotFound on an idle GPU.

## Cost

Measured on the GB10 through the library:

| Operation | Cost |
|---|---|
| `nvmlInit`, once | 4.5 to 5.6 ms |
| A steady poll | under 1 ms |
| A maximum clock | 3 to 5 ms each, and it never changes (read once) |
| One `nvidia-smi --query-gpu` fork, for comparison | 25 to 28 ms |

## The glibc floor and the static-musl failure

Measured without hardware, on `ubuntu:22.04` (aarch64), with the dump example built for `aarch64-unknown-linux-gnu` and `aarch64-unknown-linux-musl` (static):

| Question | Answer |
|---|---|
| Highest `GLIBC_` symbol version the example needs (`objdump -T`) | `GLIBC_2.34` (also `2.32`, `2.33`); the release helper is held to 2.35 by `scripts/check-helper-binary.sh` |
| `NEEDED` entries (`ldd`, `objdump -p`) | `libgcc_s.so.1`, `libc.so.6`; no `libnvidia-ml` |
| `init` with no driver library, glibc build | a clean error: `a libloading error occurred: libnvidia-ml.so.1: cannot open shared object file: No such file or directory`, returned in about 20 microseconds |
| `init`, static musl build | a clean error that has nothing to do with the driver: `a libloading error occurred: Dynamic loading not supported`. A static musl binary has no dynamic loader, so `dlopen` of `libnvidia-ml.so.1` cannot succeed whatever is installed. |

The musl run was made on a machine with no driver, so it records that `dlopen` is refused outright; it does not show the library being found and then refused. That is the point: the agent stays static, and NVML lives in the glibc helper.

## Running the dump

`helper/examples/nvml_dump.rs` is a throwaway: it calls every query above one at a time, each with a per-call timeout, prints one JSON line per call (`{call, status, value | error_code, micros}`) and writes the whole run as one document. It also runs `nvidia-smi --query-compute-apps=pid,used_gpu_memory --format=csv,noheader,nounits` once and stores it beside the NVML process list, so per-pid parity can be asserted from the fixture alone. It changes nothing unless `--try-set` is passed.

Build a glibc binary for the node's architecture, on a machine of that architecture (this is `scripts/build-helper.sh`'s toolchain and floor, building the example instead of the release binary):

```bash
podman run --rm --platform linux/arm64 -v "$PWD":/src:z -v "$PWD/.helper-build-cache":/target:z -w /src/helper \
  -e CARGO_TARGET_DIR=/target docker.io/library/ubuntu:22.04 bash -euc '
    export DEBIAN_FRONTEND=noninteractive
    apt-get update -qq >/dev/null
    apt-get install -y -qq --no-install-recommends curl ca-certificates gcc libc6-dev binutils protobuf-compiler libprotobuf-dev >/dev/null
    export RUSTUP_HOME=/root/.rustup CARGO_HOME=/root/.cargo PATH=/root/.cargo/bin:$PATH
    curl -fsSL https://sh.rustup.rs | sh -s -- -y --profile minimal --default-toolchain 1.100.1 >/dev/null
    cargo build --locked --release --example nvml_dump
    install -m 755 /target/release/examples/nvml_dump /src/nvml_dump'
```

On a node with a Rust toolchain, `cd helper && cargo build --release --example nvml_dump` gives `helper/target/release/examples/nvml_dump`. Copy the binary to the node.

Run it twice, as the operator and as root, with the output named for the fixture it becomes:

```bash
./nvml_dump --out gb10-$(hostname)-user.json
sudo ./nvml_dump --try-set --out gb10-$(hostname)-root.json
```

Run it once with a model serving, so the process list is not empty, and once idle. Output is `--out` (default `./nvml-<host>-<user|root>.json`). Other flags: `--device N`, `--lib PATH`, `--timeout-ms N` (default 10000), `--event-wait-ms N` (default 5000).

Commit the files under `agent/tests/fixtures/nvml/` as `gb10-<host>-<user|root>.json` and `rtx3060-<user|root>.json`. `helper/tests/nvml_fixtures.rs` parses every one and pins the schema; #251 and #304 read the same directory.

### Fixtures that are transcribed

The four `gb10-*.json` files committed with this spike have `"transcribed": true`. They were written from the measurements above, not captured, so every `micros` is `null`, `nvidia_smi_compute_apps` and `init_missing_library` are `null`, and values the issue did not record (name, UUID, temperatures) are `null`. They replace with raw dumps when the dump is run on the Sparks.
