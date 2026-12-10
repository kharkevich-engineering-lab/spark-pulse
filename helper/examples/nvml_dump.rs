//! The NVML spike (#245): ask NVML every question the telemetry plan might
//! ask, one call at a time, and write down what it answered and what it cost.
//!
//! Throwaway by design. It is an *example* of the helper crate, so it is built
//! only on request, never ships in the bundle, and shares no code with the
//! production sensor (#251). The glibc build is the point: NVML is `dlopen`ed
//! from `libnvidia-ml.so.1`, which a static musl binary cannot do.
//!
//! ```text
//! nvml_dump [--out PATH] [--device N] [--lib PATH] [--timeout-ms N]
//!           [--event-wait-ms N] [--try-set] [--redact]
//! ```
//!
//! Every call runs on its own thread with a deadline, so a wedged driver costs
//! one `Timeout` entry rather than the run. Each answer is printed as one JSON
//! line and the whole run is written as one document to `--out` (default
//! `./nvml-<host>-<user|root>.json`); the schema is pinned by
//! `tests/nvml_fixtures.rs`. `--try-set` also writes persistence, compute and
//! accounting mode back *to the value they already have* (a no-op that still
//! shows whether the driver would allow the write); it matters only as root.
//!
//! It reads NVML and runs `nvidia-smi --query-compute-apps` once, so the
//! fixture can prove per-pid parity between the two. It changes nothing else.
//!
//! NVML is a Linux driver library: off Linux this example builds to a stub that
//! says so, so `cargo check --examples` still passes on a development Mac.

#[cfg(not(target_os = "linux"))]
fn main() {
    eprintln!("nvml_dump: NVML is Linux-only; build this example for a *-linux-gnu target");
    std::process::exit(2);
}

#[cfg(target_os = "linux")]
fn main() {
    linux::main();
}

#[cfg(target_os = "linux")]
mod linux {
    use std::ffi::OsStr;
    use std::process::Command;
    use std::sync::mpsc;
    use std::sync::Arc;
    use std::time::{Duration, Instant};

    use nvml_wrapper::bitmasks::event::EventTypes;
    use nvml_wrapper::enum_wrappers::device::{
        Clock, EccCounter, MemoryError, MemoryLocation, PcieUtilCounter, TemperatureSensor,
    };
    use nvml_wrapper::enums::device::UsedGpuMemory;
    use nvml_wrapper::error::NvmlError;
    use nvml_wrapper::{Device, Nvml};
    use serde_json::{json, Value};

    const SCHEMA_VERSION: u64 = 1;
    const DEFAULT_LIB: &str = "libnvidia-ml.so.1";

    /// One failed call: the NVML error's variant name (`NotSupported`,
    /// `NoPermission`, `NotFound`, `Timeout`, ...) and its message.
    struct Fail {
        code: String,
        detail: String,
    }

    impl From<NvmlError> for Fail {
        fn from(e: NvmlError) -> Self {
            let detail = e.to_string();
            let dbg = format!("{e:?}");
            let code: String = dbg
                .chars()
                .take_while(|c| c.is_ascii_alphanumeric() || *c == '_')
                .collect();
            Fail { code, detail }
        }
    }

    type Answer = Result<Value, Fail>;

    struct Ctx {
        nvml: Arc<Nvml>,
        index: u32,
        try_set: bool,
        event_wait_ms: u32,
    }

    type CallFn = fn(&Ctx, &Nvml) -> Answer;

    fn micros_since(t: Instant) -> u64 {
        t.elapsed().as_micros() as u64
    }

    fn entry(call: &str, started: Instant, answer: Answer) -> Value {
        let micros = micros_since(started);
        match answer {
            Ok(value) => json!({"call": call, "status": "ok", "value": value, "micros": micros}),
            Err(f) => json!({
                "call": call, "status": "error", "error_code": f.code,
                "detail": f.detail, "value": null, "micros": micros,
            }),
        }
    }

    /// Run one call on a thread with a deadline. A call that never returns
    /// leaves its thread behind (it cannot be cancelled) and is `Timeout`.
    fn run_call(ctx: &Arc<Ctx>, name: &str, limit: Duration, f: CallFn) -> Value {
        let (tx, rx) = mpsc::channel();
        let c = ctx.clone();
        let started = Instant::now();
        std::thread::spawn(move || {
            let nvml = c.nvml.clone();
            let _ = tx.send(f(&c, &nvml));
        });
        let answer = match rx.recv_timeout(limit) {
            Ok(a) => a,
            // The worker dropped its sender without answering: it panicked.
            // (Needs the `dump` profile, which unwinds; the release profile
            // aborts, and one panic would end the run.)
            Err(mpsc::RecvTimeoutError::Disconnected) => Err(Fail {
                code: "Panicked".into(),
                detail: "the call panicked before it answered".into(),
            }),
            Err(mpsc::RecvTimeoutError::Timeout) => Err(Fail {
                code: "Timeout".into(),
                detail: format!("no answer within {} ms", limit.as_millis()),
            }),
        };
        entry(name, started, answer)
    }

    fn dev<'a>(ctx: &Ctx, nvml: &'a Nvml) -> Result<Device<'a>, Fail> {
        Ok(nvml.device_by_index(ctx.index)?)
    }

    fn val<T: serde::Serialize>(r: Result<T, NvmlError>) -> Answer {
        match r {
            Ok(v) => Ok(json!(v)),
            Err(e) => Err(e.into()),
        }
    }

    fn mask(v: u64) -> Value {
        json!({"mask": v, "hex": format!("{v:#x}")})
    }

    fn processes(list: Vec<nvml_wrapper::struct_wrappers::device::ProcessInfo>) -> Value {
        json!(list
            .iter()
            .map(|p| json!({
                "pid": p.pid,
                "used_gpu_memory_bytes": match p.used_gpu_memory {
                    UsedGpuMemory::Used(b) => json!(b),
                    UsedGpuMemory::Unavailable => Value::Null,
                },
            }))
            .collect::<Vec<_>>())
    }

    const EVENT_TYPES: [(EventTypes, &str); 5] = [
        (EventTypes::CRITICAL_XID_ERROR, "CRITICAL_XID_ERROR"),
        (EventTypes::SINGLE_BIT_ECC_ERROR, "SINGLE_BIT_ECC_ERROR"),
        (EventTypes::DOUBLE_BIT_ECC_ERROR, "DOUBLE_BIT_ECC_ERROR"),
        (EventTypes::PSTATE_CHANGE, "PSTATE_CHANGE"),
        (EventTypes::CLOCK_CHANGE, "CLOCK_CHANGE"),
    ];

    /// One type per event set: the full mask fails on a GB10 because ECC events
    /// are not supported, which would hide the types that are.
    fn register_one(ctx: &Ctx, nvml: &Nvml, ty: EventTypes) -> Answer {
        let d = dev(ctx, nvml)?;
        let set = nvml.create_event_set()?;
        match d.register_events(ty, set) {
            Ok(set) => {
                let _ = set.release_events();
                Ok(json!({"registered": true}))
            }
            Err(e) => Err(e.error.into()),
        }
    }

    /// Wait once, for `--event-wait-ms`, on every type that registers. A quiet
    /// GPU times out, which is the healthy outcome and is recorded as ok.
    fn event_wait(ctx: &Ctx, nvml: &Nvml) -> Answer {
        let d = dev(ctx, nvml)?;
        let mut set = nvml.create_event_set()?;
        let mut registered: Vec<&str> = Vec::new();
        let mut skipped: Vec<Value> = Vec::new();
        for (ty, name) in EVENT_TYPES {
            // A failed registration may leave the set undefined, so probe each
            // type on a scratch set first and only then add it to the real one.
            let scratch = nvml.create_event_set()?;
            match d.register_events(ty, scratch) {
                Ok(s) => {
                    let _ = s.release_events();
                    set = match d.register_events(ty, set) {
                        Ok(set) => set,
                        Err(e) => return Err(Fail::from(e.error)),
                    };
                    registered.push(name);
                }
                Err(e) => {
                    let f = Fail::from(e.error);
                    skipped.push(json!({"type": name, "error_code": f.code}));
                }
            }
        }
        let answer = match set.wait(ctx.event_wait_ms) {
            Ok(ev) => Ok(json!({
                "registered": registered, "skipped": skipped, "event": format!("{:?}", ev.event_type),
                "timed_out": false,
            })),
            Err(NvmlError::Timeout) => Ok(json!({
                "registered": registered, "skipped": skipped, "timed_out": true, "waited_ms": ctx.event_wait_ms,
            })),
            Err(e) => Err(e.into()),
        };
        let _ = set.release_events();
        answer
    }

    fn guard_try_set(ctx: &Ctx) -> Result<(), Fail> {
        if ctx.try_set {
            Ok(())
        } else {
            Err(Fail {
                code: "Skipped".into(),
                detail: "run with --try-set".into(),
            })
        }
    }

    macro_rules! calls {
        ($($name:literal => |$ctx:ident, $n:ident| $body:expr),* $(,)?) => {
            vec![$(($name, (|$ctx: &Ctx, $n: &Nvml| -> Answer { $body }) as CallFn)),*]
        };
    }

    fn calls() -> Vec<(&'static str, CallFn)> {
        calls![
            "driver_version" => |_c, n| val(n.sys_driver_version()),
            "cuda_driver_version" => |_c, n| val(n.sys_cuda_driver_version()),
            "device_count" => |_c, n| val(n.device_count()),
            "name" => |c, n| val(dev(c, n)?.name()),
            "uuid" => |c, n| val(dev(c, n)?.uuid()),
            "architecture" => |c, n| {
                Ok(json!(format!("{:?}", dev(c, n)?.architecture()?)))
            },
            "cuda_compute_capability" => |c, n| {
                let cc = dev(c, n)?.cuda_compute_capability()?;
                Ok(json!({"major": cc.major, "minor": cc.minor}))
            },
            // The wrapper's `memory_info` reads the v2 struct; v1 goes through
            // the raw symbol so both are recorded.
            "memory_info_v1" => |c, n| {
                let d = dev(c, n)?;
                let f = nvml_wrapper::error::nvml_sym(n.lib().nvmlDeviceGetMemoryInfo.as_ref())?;
                let mut m: nvml_wrapper_sys::bindings::nvmlMemory_t = unsafe { std::mem::zeroed() };
                unsafe { nvml_wrapper::error::nvml_try(f(d.handle(), &mut m))? };
                Ok(json!({"total": m.total, "free": m.free, "used": m.used}))
            },
            "memory_info_v2" => |c, n| {
                let m = dev(c, n)?.memory_info()?;
                Ok(json!({"total": m.total, "free": m.free, "used": m.used, "reserved": m.reserved}))
            },
            "bar1_memory_info" => |c, n| {
                let m = dev(c, n)?.bar1_memory_info()?;
                Ok(json!({"total": m.total, "free": m.free, "used": m.used}))
            },
            "utilization_rates" => |c, n| {
                let u = dev(c, n)?.utilization_rates()?;
                Ok(json!({"gpu": u.gpu, "memory": u.memory}))
            },
            "temperature_gpu_c" => |c, n| val(dev(c, n)?.temperature(TemperatureSensor::Gpu)),
            "fan_speed_percent" => |c, n| val(dev(c, n)?.fan_speed(0)),
            "power_usage_mw" => |c, n| val(dev(c, n)?.power_usage()),
            "power_limit_mw" => |c, n| val(dev(c, n)?.power_management_limit()),
            "enforced_power_limit_mw" => |c, n| val(dev(c, n)?.enforced_power_limit()),
            "total_energy_consumption_mj" => |c, n| val(dev(c, n)?.total_energy_consumption()),
            "clock_graphics_mhz" => |c, n| val(dev(c, n)?.clock_info(Clock::Graphics)),
            "clock_sm_mhz" => |c, n| val(dev(c, n)?.clock_info(Clock::SM)),
            "clock_video_mhz" => |c, n| val(dev(c, n)?.clock_info(Clock::Video)),
            "clock_memory_mhz" => |c, n| val(dev(c, n)?.clock_info(Clock::Memory)),
            "max_clock_graphics_mhz" => |c, n| val(dev(c, n)?.max_clock_info(Clock::Graphics)),
            "max_clock_sm_mhz" => |c, n| val(dev(c, n)?.max_clock_info(Clock::SM)),
            "max_clock_video_mhz" => |c, n| val(dev(c, n)?.max_clock_info(Clock::Video)),
            "max_clock_memory_mhz" => |c, n| val(dev(c, n)?.max_clock_info(Clock::Memory)),
            "performance_state" => |c, n| {
                Ok(json!(format!("{:?}", dev(c, n)?.performance_state()?)))
            },
            "supported_clocks_event_reasons" => |c, n| {
                let d = dev(c, n)?;
                let f = nvml_wrapper::error::nvml_sym(
                    n.lib().nvmlDeviceGetSupportedClocksEventReasons.as_ref(),
                )?;
                let mut v: u64 = 0;
                unsafe { nvml_wrapper::error::nvml_try(f(d.handle(), &mut v))? };
                Ok(mask(v))
            },
            "current_clocks_event_reasons" => |c, n| {
                let d = dev(c, n)?;
                let f = nvml_wrapper::error::nvml_sym(
                    n.lib().nvmlDeviceGetCurrentClocksEventReasons.as_ref(),
                )?;
                let mut v: u64 = 0;
                unsafe { nvml_wrapper::error::nvml_try(f(d.handle(), &mut v))? };
                Ok(mask(v))
            },
            "ecc_mode" => |c, n| {
                let e = dev(c, n)?.is_ecc_enabled()?;
                Ok(json!({"current": e.currently_enabled, "pending": e.pending_enabled}))
            },
            "ecc_errors_corrected_aggregate" => |c, n| {
                val(dev(c, n)?.memory_error_counter(
                    MemoryError::Corrected, EccCounter::Aggregate, MemoryLocation::Device))
            },
            "ecc_errors_uncorrected_aggregate" => |c, n| {
                val(dev(c, n)?.memory_error_counter(
                    MemoryError::Uncorrected, EccCounter::Aggregate, MemoryLocation::Device))
            },
            "pcie_link_gen" => |c, n| val(dev(c, n)?.current_pcie_link_gen()),
            "pcie_link_width" => |c, n| val(dev(c, n)?.current_pcie_link_width()),
            "pcie_throughput_tx_kbs" => |c, n| val(dev(c, n)?.pcie_throughput(PcieUtilCounter::Send)),
            "pcie_throughput_rx_kbs" => |c, n| val(dev(c, n)?.pcie_throughput(PcieUtilCounter::Receive)),
            "nvlink_link0_active" => |c, n| val(dev(c, n)?.link_wrapper_for(0).is_active()),
            "c2c_mode_info" => |c, n| {
                let d = dev(c, n)?;
                let f = nvml_wrapper::error::nvml_sym(n.lib().nvmlDeviceGetC2cModeInfoV.as_ref())?;
                let mut m: nvml_wrapper_sys::bindings::nvmlC2cModeInfo_v1_t =
                    unsafe { std::mem::zeroed() };
                unsafe { nvml_wrapper::error::nvml_try(f(d.handle(), &mut m))? };
                Ok(json!({"is_c2c_enabled": m.isC2cEnabled != 0}))
            },
            "persistence_mode" => |c, n| val(dev(c, n)?.is_in_persistent_mode()),
            "compute_mode" => |c, n| Ok(json!(format!("{:?}", dev(c, n)?.compute_mode()?))),
            "accounting_mode" => |c, n| val(dev(c, n)?.is_accounting_enabled()),
            "set_persistence_mode_unchanged" => |c, n| {
                guard_try_set(c)?;
                let mut d = dev(c, n)?;
                let now = d.is_in_persistent_mode()?;
                d.set_persistent(now)?;
                Ok(json!({"wrote": now}))
            },
            "set_compute_mode_unchanged" => |c, n| {
                guard_try_set(c)?;
                let mut d = dev(c, n)?;
                let now = d.compute_mode()?;
                d.set_compute_mode(now)?;
                Ok(json!({"wrote": format!("{now:?}")}))
            },
            "set_accounting_mode_unchanged" => |c, n| {
                guard_try_set(c)?;
                let mut d = dev(c, n)?;
                let now = d.is_accounting_enabled()?;
                d.set_accounting(now)?;
                Ok(json!({"wrote": now}))
            },
            "running_compute_processes" => |c, n| {
                Ok(processes(dev(c, n)?.running_compute_processes()?))
            },
            "running_graphics_processes" => |c, n| {
                Ok(processes(dev(c, n)?.running_graphics_processes()?))
            },
            // While idle this answers NotFound; the wrapper issues the size
            // query first, which is the sequence that works.
            "process_utilization" => |c, n| {
                let s = dev(c, n)?.process_utilization_stats(None)?;
                Ok(json!(s.iter().map(|s| json!({
                    "pid": s.pid, "sm": s.sm_util, "mem": s.mem_util,
                    "enc": s.enc_util, "dec": s.dec_util,
                })).collect::<Vec<_>>()))
            },
            "supported_event_types" => |c, n| {
                let t = dev(c, n)?.supported_event_types()?;
                let names: Vec<&str> = EVENT_TYPES
                    .iter()
                    .filter(|(b, _)| t.contains(*b))
                    .map(|(_, name)| *name)
                    .collect();
                Ok(json!({"bits": t.bits(), "names": names}))
            },
            "event_register_critical_xid_error" => |c, n| register_one(c, n, EventTypes::CRITICAL_XID_ERROR),
            "event_register_single_bit_ecc_error" => |c, n| register_one(c, n, EventTypes::SINGLE_BIT_ECC_ERROR),
            "event_register_double_bit_ecc_error" => |c, n| register_one(c, n, EventTypes::DOUBLE_BIT_ECC_ERROR),
            "event_register_pstate_change" => |c, n| register_one(c, n, EventTypes::PSTATE_CHANGE),
            "event_register_clock_change" => |c, n| register_one(c, n, EventTypes::CLOCK_CHANGE),
            "event_wait" => |c, n| event_wait(c, n),
        ]
    }

    /// The steady-state read the sensor will do: what one poll costs once NVML
    /// is up.
    fn poll_once(ctx: &Ctx, nvml: &Nvml) {
        let Ok(d) = dev(ctx, nvml) else { return };
        poll_device(&d);
    }

    fn poll_device(d: &Device) {
        let _ = d.utilization_rates();
        let _ = d.temperature(TemperatureSensor::Gpu);
        let _ = d.power_usage();
        let _ = d.total_energy_consumption();
        let _ = d.clock_info(Clock::Graphics);
        let _ = d.clock_info(Clock::SM);
        let _ = d.clock_info(Clock::Video);
        let _ = d.performance_state();
        let _ = d.running_compute_processes();
        let _ = d.running_graphics_processes();
        let _ = d.is_in_persistent_mode();
        let _ = d.current_throttle_reasons();
    }

    fn nvidia_smi_compute_apps() -> Value {
        let started = Instant::now();
        let (tx, rx) = mpsc::channel();
        std::thread::spawn(move || {
            let _ = tx.send(
                Command::new("nvidia-smi")
                    .args([
                        "--query-compute-apps=pid,used_gpu_memory",
                        "--format=csv,noheader,nounits",
                    ])
                    .output(),
            );
        });
        match rx.recv_timeout(Duration::from_secs(8)) {
            Ok(Ok(out)) => {
                let raw = String::from_utf8_lossy(&out.stdout).to_string();
                let rows: Vec<Value> = raw
                    .lines()
                    .filter_map(|l| {
                        let (pid, mem) = l.split_once(',')?;
                        Some(json!({
                            "pid": pid.trim().parse::<u64>().ok()?,
                            // MiB as printed; `[N/A]` is null.
                            "used_gpu_memory_mib": mem.trim().parse::<u64>().ok(),
                        }))
                    })
                    .collect();
                json!({
                    "ok": out.status.success(), "exit_code": out.status.code(),
                    "raw": raw, "rows": rows, "micros": micros_since(started),
                    "stderr": String::from_utf8_lossy(&out.stderr).trim().to_string(),
                })
            }
            Ok(Err(e)) => json!({
                "ok": false, "raw": "", "rows": [], "micros": micros_since(started),
                "error": e.to_string(),
            }),
            Err(_) => json!({
                "ok": false, "raw": "", "rows": [], "micros": micros_since(started),
                "error": "timed out after 8 s",
            }),
        }
    }

    fn read_trim(path: &str) -> Option<String> {
        std::fs::read_to_string(path)
            .ok()
            .map(|s| s.trim().to_string())
    }

    struct Args {
        out: Option<String>,
        device: u32,
        lib: String,
        timeout_ms: u64,
        event_wait_ms: u32,
        try_set: bool,
        redact: bool,
    }

    fn die(msg: &str) -> ! {
        eprintln!("nvml_dump: {msg}");
        std::process::exit(2);
    }

    fn parse_args() -> Args {
        let mut a = Args {
            out: None,
            device: 0,
            lib: DEFAULT_LIB.into(),
            timeout_ms: 10_000,
            event_wait_ms: 5_000,
            try_set: false,
            redact: false,
        };
        let mut it = std::env::args().skip(1);
        while let Some(arg) = it.next() {
            let mut value = |name: &str| {
                it.next()
                    .unwrap_or_else(|| die(&format!("{name} needs a value")))
            };
            match arg.as_str() {
                "--out" => a.out = Some(value("--out")),
                "--device" => {
                    a.device = value("--device")
                        .parse()
                        .unwrap_or_else(|_| die("--device"))
                }
                "--lib" => a.lib = value("--lib"),
                "--timeout-ms" => {
                    a.timeout_ms = value("--timeout-ms")
                        .parse()
                        .unwrap_or_else(|_| die("--timeout-ms"))
                }
                "--event-wait-ms" => {
                    a.event_wait_ms = value("--event-wait-ms")
                        .parse()
                        .unwrap_or_else(|_| die("--event-wait-ms"))
                }
                "--try-set" => a.try_set = true,
                "--redact" => a.redact = true,
                "-h" | "--help" => {
                    println!(
                        "nvml_dump [--out PATH] [--device N] [--lib PATH] [--timeout-ms N] \
                         [--event-wait-ms N] [--try-set] [--redact]"
                    );
                    std::process::exit(0);
                }
                other => die(&format!("unknown argument {other}")),
            }
        }
        a
    }

    pub fn main() {
        let args = parse_args();
        let euid = unsafe { libc::geteuid() };
        let role = if euid == 0 { "root" } else { "user" };
        let host = read_trim("/etc/hostname")
            .or_else(|| std::env::var("HOSTNAME").ok())
            .unwrap_or_else(|| "unknown".into());

        // What init says with no library at all: it must be a clean error.
        let missing = {
            let t = Instant::now();
            match Nvml::builder()
                .lib_path(OsStr::new("libnvidia-ml-absent.so.9"))
                .init()
            {
                Ok(_) => json!({"ok": true, "micros": micros_since(t)}),
                Err(e) => {
                    let f = Fail::from(e);
                    json!({"ok": false, "error_code": f.code, "detail": f.detail,
                           "micros": micros_since(t)})
                }
            }
        };

        let t0 = Instant::now();
        let init = Nvml::builder().lib_path(OsStr::new(&args.lib)).init();
        let init_micros = micros_since(t0);

        let mut doc = json!({
            "schema_version": SCHEMA_VERSION,
            "tool": "nvml_dump",
            "transcribed": false,
            "host": host,
            "role": role,
            "uid": unsafe { libc::getuid() },
            "euid": euid,
            "kernel": read_trim("/proc/sys/kernel/osrelease"),
            "build": {
                "arch": std::env::consts::ARCH,
                "target_env": if cfg!(target_env = "musl") { "musl" } else { "gnu" },
            },
            "lib": args.lib,
            "device_index": args.device,
            "try_set": args.try_set,
            "init_missing_library": missing,
            "nvidia_smi_compute_apps": nvidia_smi_compute_apps(),
        });

        let nvml = match init {
            Ok(n) => n,
            Err(e) => {
                let f = Fail::from(e);
                doc["init"] = json!({"ok": false, "error_code": f.code, "detail": f.detail,
                                     "micros": init_micros});
                doc["driver"] = json!({"version": null, "cuda": null});
                doc["cost"] = json!({"init_micros": init_micros,
                                     "first_poll_micros": null, "steady_poll_micros": null});
                doc["calls"] = json!([]);
                return finish(&args, role, &host, doc);
            }
        };
        doc["init"] = json!({"ok": true, "micros": init_micros});
        let nvml = Arc::new(nvml);
        doc["driver"] = json!({
            "version": nvml.sys_driver_version().ok(),
            "cuda": nvml.sys_cuda_driver_version().ok(),
        });

        // The first poll after init, before anything has warmed the driver.
        let first = {
            let t = Instant::now();
            if let Ok(d) = nvml.device_by_index(args.device) {
                poll_device(&d);
            }
            micros_since(t)
        };

        let ctx = Arc::new(Ctx {
            nvml: nvml.clone(),
            index: args.device,
            try_set: args.try_set,
            event_wait_ms: args.event_wait_ms,
        });
        let limit = Duration::from_millis(args.timeout_ms);
        let wait_limit = limit + Duration::from_millis(args.event_wait_ms as u64);

        let mut out: Vec<Value> = Vec::new();
        for (name, f) in calls() {
            let l = if name == "event_wait" {
                wait_limit
            } else {
                limit
            };
            let e = run_call(&ctx, name, l, f);
            // A skipped `--try-set` write is not an observation.
            if e["error_code"] == "Skipped" {
                continue;
            }
            println!("{e}");
            out.push(e);
        }

        // Cost: the steady state is 50 polls after the first; min, median and
        // max are all recorded because the minimum alone is a best case.
        let mut times: Vec<u64> = (0..50)
            .map(|_| {
                let t = Instant::now();
                poll_once(&ctx, &nvml);
                micros_since(t)
            })
            .collect();
        times.sort_unstable();
        doc["cost"] = json!({
            "init_micros": init_micros, "first_poll_micros": first,
            "steady_poll_micros": times[0],
            "steady_poll_median_micros": times[times.len() / 2],
            "steady_poll_max_micros": times[times.len() - 1],
        });
        println!("{}", json!({"cost": doc["cost"]}));
        doc["calls"] = Value::Array(out);
        finish(&args, role, &host, doc);
    }

    /// `--redact`: the host name and every GPU UUID become labels, so a dump
    /// can go into a fixture without hand editing.
    fn redact(doc: &mut Value) {
        doc["host"] = json!("redacted");
        if let Some(calls) = doc["calls"].as_array_mut() {
            for c in calls {
                if c["call"] == "uuid" && c["status"] == "ok" {
                    c["value"] = json!("GPU-redacted");
                }
            }
        }
    }

    fn finish(args: &Args, role: &str, host: &str, mut doc: Value) {
        // The default file name keeps the real host so two nodes never collide;
        // it matches the ignored `nvml-*.json`, and only the contents are
        // redacted.
        if args.redact {
            redact(&mut doc);
        }
        let path = args
            .out
            .clone()
            .unwrap_or_else(|| format!("nvml-{host}-{role}.json"));
        let text = serde_json::to_string_pretty(&doc).expect("a JSON value serialises");
        if let Err(e) = std::fs::write(&path, text + "\n") {
            die(&format!("cannot write {path}: {e}"));
        }
        eprintln!("nvml_dump: wrote {path}");
    }
}
