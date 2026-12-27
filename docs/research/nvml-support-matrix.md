# NVML support matrix

What NVML answers on the hardware spark-pulse runs on, and what it needs root for. Measured once, before the sensor (#251) is built against it (#245, part of #244).

The GB10 column is measured: both Sparks, through `libnvidia-ml.so.1`, as uid 1000 and as root (root with `--try-set`), with the compiled dump below and identical answers for user and root. The committed fixtures are the raw dumps, with the host name and GPU UUID redacted. The RTX 3060 column is `not run`: the workstation was not measured, and the owner decided to build on the GB10 data. The RTX 4090 Laptop column is a stand-in discrete card, x86_64, measured the same way (#484): as uid 1000 idle and with a vLLM engine serving, and as root with `--try-set`; user and root answered alike. Its fixtures are `rtx4090l-laptop-user.json` (serving) and `rtx4090l-laptop-root.json` (idle). The WSL2 column is the same laptop under Windows: `rtx4090l-wsl-user.json` and `rtx4090l-wsl-root.json`, both with a vLLM engine serving.

## Setup

| | GB10 (DGX Spark) | RTX 3060 | RTX 4090 Laptop | RTX 4090 Laptop, WSL2 |
|---|---|---|---|---|
| Hosts | the Spark and its peer | `not run` | an x86_64 laptop (Manjaro, rootless Podman) | the same laptop under Windows, WSL2 (Ubuntu 24.04, rootful Docker) |
| Kernel | 6.17 and 7.0 | `not run` | 7.3.4 | 6.18.58.1-microsoft-standard-WSL2 |
| Driver | 580.159.03 and 580.173.02 | `not run` | 620.70.06 | 621.24 (the Windows driver, through `/usr/lib/wsl/lib`) |
| CUDA | 13.0 | `not run` | 13.5 | 13.5 |
| Compute capability | 12.1 | `not run` | 8.9 | 8.9 |

The RTX 3060 column is `not run` because the workstation was not measured; the owner decided to build on the GB10 data. A later issue that needs it re-runs the dump below on the workstation and commits `rtx3060-<user|root>.json`.

## Matrix

`ok` answers a value. `NotSupported` is the driver saying so, and the sensor reports absence, never zero. User and root gave the same answer for every call on the GB10, so one cell serves both.

| Call | Dump call | GB10, user | GB10, root | RTX 3060 | RTX 4090 Laptop | RTX 4090 Laptop, WSL2 |
|---|---|---|---|---|---|---|
| Device name, UUID | `name` `uuid` | ok | ok | not run | ok | ok |
| Compute capability (12.1) | `cuda_compute_capability` | ok | ok | not run | ok (8.9) | ok (8.9) |
| Architecture (Blackwell) | `architecture` | ok | ok | not run | ok (Ada) | ok (Ada) |
| Memory info v1 | `memory_info_v1` | NotSupported | NotSupported | not run | ok | ok |
| Memory info v2 | `memory_info_v2` | NotSupported | NotSupported | not run | ok (16 GiB; `reserved` 381 MiB) | ok (16 GiB; `reserved` 328 MiB) |
| BAR1 memory | `bar1_memory_info` | NotSupported | NotSupported | not run | ok (16 GiB) | ok (16 GiB; `used` reads 0) |
| Utilization | `utilization_rates` | ok | ok | not run | ok | ok |
| Temperature | `temperature_gpu_c` | ok | ok | not run | ok | ok |
| Fan speed | `fan_speed_percent` | InvalidArg (no fan 0) | InvalidArg | not run | InvalidArg (a laptop: no fan on the GPU) | InvalidArg |
| Power usage | `power_usage_mw` | ok | ok | not run | ok | ok |
| Power limit, enforced limit | `power_limit_mw` `enforced_power_limit_mw` | NotSupported | NotSupported | not run | limit NotSupported; enforced ok (80 W) | limit NotSupported; enforced ok (80 to 93 W) |
| Total energy counter | `total_energy_consumption_mj` | ok | ok | not run | ok | ok |
| Graphics, SM and video clocks, and their maxima | `clock_graphics_mhz` `clock_sm_mhz` `clock_video_mhz` `max_clock_graphics_mhz` `max_clock_sm_mhz` `max_clock_video_mhz` | ok | ok | not run | ok | ok |
| Memory clock and its maximum | `clock_memory_mhz` `max_clock_memory_mhz` | NotSupported | NotSupported | not run | ok (7001 / 9001 MHz) | ok (405 to 810 / 9001 MHz) |
| Performance state (P0 under load, P8 idle) | `performance_state` | ok | ok | not run | ok (P8 idle, P3 serving) | ok (P8 and P5 across the dumps) |
| Clocks-event (throttle) reasons, supported (`0x1ff`) and current | `supported_clocks_event_reasons` `current_clocks_event_reasons` | ok | ok | not run | ok (supported `0x7ff`) | ok (supported `0x7ff`) |
| ECC mode and counters | `ecc_mode` `ecc_errors_corrected_aggregate` `ecc_errors_uncorrected_aggregate` | NotSupported | NotSupported | not run | NotSupported | NotSupported |
| PCIe link generation and width | `pcie_link_gen` `pcie_link_width` | ok, but 1 and x1 and meaningless | same | not run | ok: x16, gen 1 idle and gen 4 serving (the link steps down) | ok: x16, gen 4 idle and serving |
| PCIe throughput | `pcie_throughput_tx_kbs` `pcie_throughput_rx_kbs` | NotSupported | NotSupported | not run | ok | ok |
| NVLink state | `nvlink_link0_active` | NotSupported | NotSupported | not run | NotSupported | NotSupported |
| C2C mode | `c2c_mode_info` | ok | ok | not run | NotSupported | NotSupported |
| Persistence mode (already on) | `persistence_mode` | ok | ok | not run | ok (off) | ok (on) |
| Compute mode | `compute_mode` | ok | ok | not run | ok | ok |
| Accounting mode | `accounting_mode` | ok | ok | not run | ok | ok |
| Set persistence, compute, accounting mode to the value they hold | root dumps only (below) | not run (needs root) | ok | not run | ok (root) | **fails as root:** persistence NotSupported, compute and accounting NoPermission |
| Compute running processes, with `usedGpuMemory` per pid | `running_compute_processes` | ok | ok | not run | ok; the desktop (`kwin_wayland`, 14 MiB) is listed too | ok, but **always `[]`**, also with a vLLM engine holding 5.2 GB |
| Graphics running processes | `running_graphics_processes` | ok | ok | not run | ok (Xorg, `kwin_wayland`) | ok, but always `[]` |
| Process utilization | `process_utilization` | NotFound, also with a vLLM engine on the GPU | same | not run | NotFound idle; ok with a vLLM engine on the GPU | ok idle and serving, with **Windows-side pids** that do not exist in the distribution |
| Supported event types (412: Xid, PState, clock and others; no ECC) | `supported_event_types` | ok | ok | not run | ok (412) | ok, but **0: no event type** |
| Event: critical Xid | `event_register_critical_xid_error` | ok | ok | not run | ok | **NotSupported** |
| Event: PState change, clock change | `event_register_pstate_change` `event_register_clock_change` | ok | ok | not run | ok | **NotSupported** |
| Event: single-bit and double-bit ECC | `event_register_single_bit_ecc_error` `event_register_double_bit_ecc_error` | NotSupported | NotSupported | not run | NotSupported | NotSupported |
| Event: the full mask in one registration | not recorded | fails (ECC is NotSupported) | fails | not run | not recorded | not recorded |
| Event wait (5 s) | `event_wait` | ok | ok | not run | ok | ok, with nothing registered (every type skipped) |
| Driver and CUDA driver version, device count | `driver_version` `cuda_driver_version` `device_count` | ok | ok | not run | ok | ok |

"Set" writes each mode back to the value it already holds (`--try-set`, root only; the root fixtures record it as `set_persistence_mode_unchanged`, `set_compute_mode_unchanged` and `set_accounting_mode_unchanged`); it succeeded on both Sparks and left persistence on, compute mode Default and accounting off, checked with `nvidia-smi -q` before and after.

### What follows from it

- **Memory.** NVML reports no memory on a GB10 (`Memory info` v1 and v2, BAR1). The fallback is `/proc/meminfo` for the node plus the per-process NVML figure below.
- **Per process.** Compute running processes carry `usedGpuMemory` per pid, as user. This is the one GPU memory number a GB10 offers. On the Spark serving a vLLM engine, NVML and `nvidia-smi --query-compute-apps` named the same pid with the same 13415 MiB; the peer served nothing on its GPU at the time, and both said so.
- **Root.** No call the telemetry plan uses needs it. Xid registration and process listing work as uid 1000.
- **Events.** Register one type per event set. The full mask fails because ECC events are NotSupported, which would hide the types that work.
- **Process utilization.** It answered NotFound on both, including beside a running engine; the sensor treats it as absent and takes utilization per device.
- **A discrete card** (the RTX 4090 Laptop) answers everything the GB10 does not: memory v1 and v2, BAR1, the memory clock, PCIe throughput, and process utilization once an engine runs. ECC, NVLink and C2C are NotSupported; the fan is InvalidArg on a laptop. The PCIe link steps down to gen 1 when idle, so a reading of gen 1 there is a power state, not a fault. The desktop's own processes (`Xorg`, `kwin_wayland`) appear in the process lists, compute included, which is what #171 calls the desktop's known holders.
- **The same card under WSL2** answers 38 of the 50 calls, as user and as root alike (41 natively). What is lost is what the driver on the Windows side keeps to itself: **no event type is supported** (`supported_event_types` is 0, so there is no Xid event to wait for), **the process lists are always empty** (`nvidia-smi --query-compute-apps` prints nothing either, with a vLLM engine holding 5.2 GB), `process_utilization` names Windows pids, and root can set nothing (`--try-set`: NotSupported and NoPermission). Memory, BAR1, clocks, PCIe, temperature, power and energy all answer, so the device is readable and a run is not: the memory budget lists a run by its fraction (`measured_bytes` null), never by what it holds.

## Cost

Measured on the GB10 through the library:

| Operation | Cost |
|---|---|
| `nvmlInit`, once | 5.1 to 6.4 ms |
| The first poll, right after init | 15.6 to 28.5 ms |
| A steady poll (every field of one device, 50 runs) | median 2.0 ms on one Spark and 3.0 ms on the other; min 2.0 / 2.7 ms, max 4.3 / 4.8 ms |
| A maximum clock | 3 to 5 ms each, and it never changes (read once) |
| One `nvidia-smi --query-compute-apps` fork, for comparison | 20.9 to 24.7 ms |

On the RTX 4090 Laptop (x86_64, driver 620.70.06), from the dump's own `cost`: `nvmlInit` 5.3 to 8.7 ms, the first poll 11.7 to 15.8 ms, a steady poll median 1.9 ms with an engine serving and 3.2 ms idle (max 11.9 ms idle, the card waking from P8).

Under WSL2 on the same card (driver 621.24), every call crosses into the Windows driver and costs about ten times as much: `nvmlInit` 12 to 69 ms, the first poll 33 to 54 ms, a steady poll median 36.7 to 37.7 ms (max 59 ms), idle or serving, user or root. A one-second poll is still affordable; a poll every 100 ms is not.

The ranges for this card, native and WSL2, are wider than the committed dumps, whose figures fall inside them.

## The glibc floor and the static-musl failure

Measured on `ubuntu:22.04` (aarch64), with the dump example built for `aarch64-unknown-linux-gnu` and `aarch64-unknown-linux-musl` (static); the glibc build is the one that ran on both Sparks (glibc 2.39):

| Question | Answer |
|---|---|
| Highest `GLIBC_` symbol version the example needs (`objdump -T`) | `GLIBC_2.34` (also `2.32`, `2.33`); the release helper is held to 2.35 by `scripts/check-helper-binary.sh` |
| `NEEDED` entries (`ldd`, `objdump -p`) | `libgcc_s.so.1`, `libc.so.6`; no `libnvidia-ml` |
| `init` with no driver library, glibc build | a clean error: `a libloading error occurred: …: cannot open shared object file: No such file or directory`, returned in 43 to 129 microseconds on the Sparks (the dump asks for a library name that does not exist) |
| `init`, static musl build | a clean error that has nothing to do with the driver: `a libloading error occurred: Dynamic loading not supported`. A static musl binary has no dynamic loader, so `dlopen` of `libnvidia-ml.so.1` cannot succeed whatever is installed. |

The musl run was made on a machine with no driver, so it records that `dlopen` is refused outright; it does not show the library being found and then refused. That is the point: the agent stays static, and NVML lives in the glibc helper.

## Running the dump

`helper/examples/nvml_dump.rs` is a throwaway: it calls every query above one at a time, each with a per-call timeout, prints one JSON line per call (`{call, status, value | error_code, micros}`) and writes the whole run as one document. It also runs `nvidia-smi --query-compute-apps=pid,used_gpu_memory --format=csv,noheader,nounits` once and stores it beside the NVML process list, so per-pid parity between the two can be checked from a raw dump. It changes nothing unless `--try-set` is passed.

The binary lands in `.helper-build-cache/nvml_dump` (git-ignored). Build a glibc binary for the node's architecture, on a machine of that architecture (this is `scripts/build-helper.sh`'s toolchain and floor, building the example instead of the release binary):

```bash
mkdir -p .helper-build-cache
podman run --rm --platform linux/arm64 -v "$PWD":/src:z -v "$PWD/.helper-build-cache":/target:z -w /src/helper \
  -e CARGO_TARGET_DIR=/target docker.io/library/ubuntu:22.04 bash -euc '
    export DEBIAN_FRONTEND=noninteractive
    apt-get update -qq >/dev/null
    apt-get install -y -qq --no-install-recommends curl ca-certificates gcc libc6-dev binutils protobuf-compiler libprotobuf-dev >/dev/null
    export RUSTUP_HOME=/root/.rustup CARGO_HOME=/root/.cargo PATH=/root/.cargo/bin:$PATH
    curl -fsSL https://sh.rustup.rs | sh -s -- -y --profile minimal --default-toolchain 1.100.1 >/dev/null
    cargo build --locked --release --example nvml_dump
    install -m 755 /target/release/examples/nvml_dump /target/nvml_dump'
```

On a node with a Rust toolchain, `cd helper && cargo build --release --example nvml_dump` gives `helper/target/release/examples/nvml_dump`. The release build unwinds, so a panicking call is recorded as `Panicked` rather than ending the run. Copy the binary to the node.

Run it twice, as the operator and as root. A raw dump contains the host name and the GPU UUID, so it must be redacted before it is copied into the fixtures: `--redact` replaces the host name and every UUID inside the file (the default file name still carries the host, to keep two nodes apart, and is ignored by the repository). Rename the file to the fixture name when you copy it.

```bash
./nvml_dump --redact
sudo ./nvml_dump --try-set --redact
```

Run it once with a model serving, so the process list is not empty, and once idle. Output is `--out` (default `./nvml-<host>-<user|root>.json`, matching the ignored `nvml-*.json`). Other flags: `--device N`, `--lib PATH`, `--timeout-ms N` (default 10000), `--event-wait-ms N` (default 5000), `--redact`. Event types that fail to register are listed, with their error code, under `skipped` in the `event_wait` entry.

Commit the files under `agent/tests/fixtures/nvml/` as `gb10-<host>-<user|root>.json`, `rtx3060-<user|root>.json` and `rtx4090l-<laptop|wsl>-<user|root>.json`; a new card's prefix also goes into `file_names_say_what_they_hold`. `helper/tests/nvml_fixtures.rs` parses every one and pins the schema; #251 and #304 read the same directory.

### The fixtures

The four `gb10-spark-a-*` and `gb10-spark-b-*` files are raw dumps (`"transcribed": false`) from the two Sparks, with the host name replaced by a label and the GPU UUID by `GPU-redacted`. `spark-a` was serving a vLLM embedding engine during the run, `spark-b` had nothing on its GPU.
