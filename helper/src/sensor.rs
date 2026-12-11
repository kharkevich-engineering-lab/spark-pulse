//! The GPU sensor (#251): `spark-pulse-helper gpu-sensor`.
//!
//! The agent is static musl and cannot `dlopen` the driver's glibc
//! `libnvidia-ml.so.1`, so NVML is read here, in a glibc process the agent
//! spawns and supervises. It is **not** a service and holds no privilege: it
//! runs as the agent's own user (#245 measured that NVML needs no root for any
//! call used here), reads length-prefixed [`SensorRequest`]s on stdin and
//! writes one length-prefixed [`SensorReply`] to stdout for each.
//!
//! A wedged driver hangs a call and a thread cannot be cancelled, so a
//! watchdog thread `abort()`s the whole process when one sample runs past
//! [`WATCHDOG`]; the agent sees the pipe close and restarts it.
//!
//! The reading is split from NVML: [`sample`] works over the [`Gpus`] trait,
//! which [`NvmlGpus`] implements and the fixture tests implement from the
//! `agent/tests/fixtures/nvml/` recordings, so what is absent and what is a
//! problem is decided in one place and tested without a driver.
//!
//! **A field is never zero for want of a measurement.** A call NVML answers
//! `NotSupported` (a GB10's memory totals and power limit) leaves the field
//! absent and says nothing; any other failure leaves it absent and adds a
//! line to `problems`.

use crate::proto::{
    sensor_reply, sensor_request, Failure, FailureKind, GpuEvents, GpuSample, SensorGpu,
    SensorProcess, SensorReply, SensorRequest, ThrottleReasons,
};
use prost::Message;
use std::io::{Read, Write};
use std::sync::Mutex;
use std::time::{Duration, Instant};

/// The library NVML is loaded from: the driver ships it, so it is a name for
/// the dynamic loader, never a NEEDED entry.
pub const NVML_LIB: &str = "libnvidia-ml.so.1";

/// One sample may run this long before the process aborts itself.
pub const WATCHDOG: Duration = Duration::from_secs(6);

/// The largest frame either side sends.
pub const MAX_FRAME: usize = 1 << 20;

/// Why one NVML call gave nothing.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ReadError {
    /// The device does not have the measurement. Expected; not reported.
    NotSupported,
    /// Anything else; the text is what goes into `problems`.
    Other(String),
}

pub type Read1<T> = Result<T, ReadError>;

/// A clock domain.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum ClockKind {
    Graphics,
    Sm,
    Video,
    Memory,
}

/// NVML's clocks-event (throttle) reason bits and the names they are reported
/// under, in bit order. `idle` is nothing running on the GPU: reported, not a
/// fault.
pub const THROTTLE_REASONS: [(u64, &str); 9] = [
    (0x1, "idle"),
    (0x2, "applications_clocks_setting"),
    (0x4, "sw_power_cap"),
    (0x8, "hw_slowdown"),
    (0x10, "sync_boost"),
    (0x20, "sw_thermal_slowdown"),
    (0x40, "hw_thermal_slowdown"),
    (0x80, "hw_power_brake_slowdown"),
    (0x100, "display_clock_setting"),
];

/// The names of the bits set in a clocks-event reason mask. A bit NVML has
/// added since is dropped rather than guessed at.
pub fn throttle_reason_names(mask: u64) -> Vec<String> {
    THROTTLE_REASONS
        .iter()
        .filter(|(bit, _)| mask & bit != 0)
        .map(|(_, name)| (*name).to_string())
        .collect()
}

/// `nvmlSystemGetCudaDriverVersion`'s integer (`13000`) as `13.0`.
pub fn cuda_version(v: i32) -> String {
    format!("{}.{}", v / 1000, (v % 1000) / 10)
}

/// What one device answers. Memory is `(total, used, free)` in bytes; power in
/// milliwatts; processes `(pid, used bytes if the driver says)`.
pub trait Device {
    fn name(&self) -> Read1<String>;
    fn uuid(&self) -> Read1<String>;
    fn memory(&self) -> Read1<(u64, u64, u64)>;
    fn utilization(&self) -> Read1<u32>;
    fn temperature(&self) -> Read1<u32>;
    fn power_milliwatts(&self) -> Read1<u32>;
    fn power_limit_milliwatts(&self) -> Read1<u32>;
    fn compute_processes(&self) -> Read1<Vec<(u32, Option<u64>)>>;
    /// The current clock of a domain, in MHz.
    fn clock(&self, kind: ClockKind) -> Read1<u32>;
    /// The domain's maximum, in MHz. It does not change while the driver is
    /// loaded, so [`NvmlGpus`] reads it once per handle.
    fn max_clock(&self, kind: ClockKind) -> Read1<u32>;
    /// The performance state's number: 0 for `P0`.
    fn performance_state(&self) -> Read1<u32>;
    /// The current clocks-event (throttle) reason mask.
    fn clocks_event_reasons(&self) -> Read1<u64>;
    /// Aggregate ECC errors, corrected or not.
    fn ecc_errors(&self, corrected: bool) -> Read1<u64>;
    /// The energy counter since the driver loaded, in millijoules.
    fn energy_millijoules(&self) -> Read1<u64>;
    /// The current PCIe link `(generation, width)`.
    fn pcie_link(&self) -> Read1<(u32, u32)>;
}

/// What the driver answers.
pub trait Gpus {
    fn driver_version(&self) -> Read1<String>;
    /// `nvmlSystemGetCudaDriverVersion`: `13000` for CUDA 13.0.
    fn cuda_driver_version(&self) -> Read1<i32>;
    fn count(&self) -> Read1<u32>;
    fn device(&self, index: u32) -> Read1<Box<dyn Device + '_>>;
    /// The process's name, when something can say.
    fn process_name(&self, pid: u32) -> Option<String>;
}

/// The value of a call, or nothing; a failure other than "not supported" is
/// recorded.
fn take<T>(problems: &mut Vec<String>, index: u32, what: &str, r: Read1<T>) -> Option<T> {
    match r {
        Ok(v) => Some(v),
        Err(ReadError::NotSupported) => None,
        Err(ReadError::Other(detail)) => {
            problems.push(format!("GPU {index} {what}: {detail}"));
            None
        }
    }
}

/// One reading of every GPU. `Err` is "could not read at all".
pub fn sample(gpus: &dyn Gpus) -> Result<GpuSample, String> {
    let count = gpus.count().map_err(|e| match e {
        ReadError::NotSupported => "device count: not supported".to_string(),
        ReadError::Other(d) => format!("device count: {d}"),
    })?;
    let mut out = GpuSample {
        driver_version: gpus.driver_version().unwrap_or_default(),
        cuda_driver_version: gpus
            .cuda_driver_version()
            .map(cuda_version)
            .unwrap_or_default(),
        ..GpuSample::default()
    };
    let mut opened = 0;
    for index in 0..count {
        let device = match gpus.device(index) {
            Ok(d) => {
                opened += 1;
                d
            }
            Err(e) => {
                let detail = match e {
                    ReadError::NotSupported => "not supported".to_string(),
                    ReadError::Other(d) => d,
                };
                out.problems.push(format!("GPU {index}: {detail}"));
                continue;
            }
        };
        let p = &mut out.problems;
        let memory_read = device.memory();
        // A GPU on a unified pool (a GB10: memory info NotSupported) answers
        // PCIe 1 / x1, which says nothing about it. Only that answer skips the
        // link; a card whose memory read failed this once still reports it.
        let unified = matches!(memory_read, Err(ReadError::NotSupported));
        let memory = take(p, index, "memory", memory_read);
        let pcie = if unified {
            None
        } else {
            take(p, index, "pcie link", device.pcie_link())
        };
        let clock = |p: &mut Vec<String>, kind: ClockKind, what: &str| {
            take(p, index, what, device.clock(kind))
        };
        let max_clock = |p: &mut Vec<String>, kind: ClockKind, what: &str| {
            take(p, index, what, device.max_clock(kind))
        };
        let gpu = SensorGpu {
            index,
            name: take(p, index, "name", device.name()).unwrap_or_default(),
            uuid: take(p, index, "uuid", device.uuid()).unwrap_or_default(),
            memory_total_bytes: memory.map(|m| m.0),
            memory_used_bytes: memory.map(|m| m.1),
            memory_free_bytes: memory.map(|m| m.2),
            utilization_percent: take(p, index, "utilization", device.utilization()).map(f64::from),
            temperature_celsius: take(p, index, "temperature", device.temperature()).map(f64::from),
            power_watts: take(p, index, "power", device.power_milliwatts())
                .map(|mw| f64::from(mw) / 1000.0),
            power_limit_watts: take(p, index, "power limit", device.power_limit_milliwatts())
                .map(|mw| f64::from(mw) / 1000.0),
            graphics_clock_mhz: clock(p, ClockKind::Graphics, "graphics clock"),
            graphics_clock_max_mhz: max_clock(p, ClockKind::Graphics, "graphics clock max"),
            sm_clock_mhz: clock(p, ClockKind::Sm, "SM clock"),
            sm_clock_max_mhz: max_clock(p, ClockKind::Sm, "SM clock max"),
            video_clock_mhz: clock(p, ClockKind::Video, "video clock"),
            video_clock_max_mhz: max_clock(p, ClockKind::Video, "video clock max"),
            mem_clock_mhz: clock(p, ClockKind::Memory, "memory clock"),
            mem_clock_max_mhz: max_clock(p, ClockKind::Memory, "memory clock max"),
            performance_state: take(p, index, "performance state", device.performance_state())
                .map(|n| format!("P{n}")),
            throttle_reasons: take(p, index, "throttle reasons", device.clocks_event_reasons())
                .map(|mask| ThrottleReasons {
                    active: throttle_reason_names(mask),
                }),
            ecc_corrected: take(p, index, "ECC corrected", device.ecc_errors(true)),
            ecc_uncorrected: take(p, index, "ECC uncorrected", device.ecc_errors(false)),
            energy_millijoules: take(p, index, "energy", device.energy_millijoules()),
            pcie_gen: pcie.map(|l| l.0),
            pcie_width: pcie.map(|l| l.1),
        };
        let procs = take(p, index, "processes", device.compute_processes());
        out.gpus.push(gpu);
        for (pid, used) in procs.unwrap_or_default() {
            out.processes.push(SensorProcess {
                pid,
                name: gpus.process_name(pid).unwrap_or_default(),
                used_memory_bytes: used,
                gpu_index: index,
            });
        }
    }
    // A driver that counts devices and opens fewer has not fully answered, and
    // a partial list passed off as the node's GPUs would read as the others
    // being gone. A whole-sample failure makes the agent fall back to
    // `nvidia-smi`, which can show every one.
    if opened < count {
        return Err(format!(
            "{opened} of {count} GPUs could be opened ({})",
            out.problems.join("; ")
        ));
    }
    if let Some(p) = out.problems.iter().find(|p| is_driver_down(p)) {
        return Err(format!("the driver is not answering: {p}"));
    }
    Ok(out)
}

/// Problems that mean NVML itself is gone (`Uninitialized`, `DriverNotLoaded`)
/// rather than one call failing.
fn is_driver_down(problem: &str) -> bool {
    let lower = problem.to_lowercase();
    [
        "uninitialized",
        "not initialized",
        "driver not loaded",
        "driver is not loaded",
    ]
    .iter()
    .any(|m| lower.contains(m))
}

// ── NVML ─────────────────────────────────────────────────────────────────────

mod nvml_impl {
    use super::*;
    use nvml_wrapper::enum_wrappers::device::{
        Clock, EccCounter, MemoryError, PerformanceState, TemperatureSensor,
    };
    use nvml_wrapper::enums::device::UsedGpuMemory;
    use nvml_wrapper::error::NvmlError;
    use nvml_wrapper::Nvml;
    use std::collections::HashMap;
    use std::ffi::OsStr;

    type MaxClocks = Mutex<HashMap<(u32, ClockKind), Read1<u32>>>;

    /// The driver, through `nvml-wrapper`.
    pub struct NvmlGpus {
        nvml: Nvml,
        /// Max clocks per `(device, domain)`, read once per handle: an answer
        /// or `NotSupported` is kept, any other failure is asked again.
        max_clocks: MaxClocks,
    }

    impl NvmlGpus {
        /// Load the library and initialise it. The error text names which of
        /// the two failed (the wrapper's own message carries the loader's or
        /// NVML's reason).
        pub fn init() -> Result<Self, String> {
            Nvml::builder()
                .lib_path(OsStr::new(NVML_LIB))
                .init()
                .map(|nvml| NvmlGpus {
                    nvml,
                    max_clocks: Mutex::new(HashMap::new()),
                })
                .map_err(|e| format!("NVML did not start: {e}"))
        }
    }

    fn map<T>(r: Result<T, NvmlError>) -> Read1<T> {
        r.map_err(|e| match e {
            NvmlError::NotSupported => ReadError::NotSupported,
            other => ReadError::Other(other.to_string()),
        })
    }

    struct NvmlDevice<'a> {
        device: nvml_wrapper::Device<'a>,
        index: u32,
        max_clocks: &'a MaxClocks,
    }

    fn clock_of(kind: ClockKind) -> Clock {
        match kind {
            ClockKind::Graphics => Clock::Graphics,
            ClockKind::Sm => Clock::SM,
            ClockKind::Video => Clock::Video,
            ClockKind::Memory => Clock::Memory,
        }
    }

    fn pstate_number(p: PerformanceState) -> Option<u32> {
        use PerformanceState::*;
        Some(match p {
            Zero => 0,
            One => 1,
            Two => 2,
            Three => 3,
            Four => 4,
            Five => 5,
            Six => 6,
            Seven => 7,
            Eight => 8,
            Nine => 9,
            Ten => 10,
            Eleven => 11,
            Twelve => 12,
            Thirteen => 13,
            Fourteen => 14,
            Fifteen => 15,
            Unknown => return None,
        })
    }

    impl Device for NvmlDevice<'_> {
        fn clock(&self, kind: ClockKind) -> Read1<u32> {
            map(self.device.clock_info(clock_of(kind)))
        }
        fn max_clock(&self, kind: ClockKind) -> Read1<u32> {
            let mut cache = self.max_clocks.lock().unwrap_or_else(|e| e.into_inner());
            if let Some(hit) = cache.get(&(self.index, kind)) {
                return hit.clone();
            }
            let read = map(self.device.max_clock_info(clock_of(kind)));
            if !matches!(read, Err(ReadError::Other(_))) {
                cache.insert((self.index, kind), read.clone());
            }
            read
        }
        fn performance_state(&self) -> Read1<u32> {
            // NVML's "unknown" state is not a measurement.
            map(self.device.performance_state())
                .and_then(|p| pstate_number(p).ok_or(ReadError::NotSupported))
        }
        fn clocks_event_reasons(&self) -> Read1<u64> {
            // The clocks-event symbol (the throttle one, renamed), called as
            // #245's dump did: `nvml-wrapper` wraps only the old name.
            let sym = map(nvml_wrapper::error::nvml_sym(
                self.device
                    .nvml()
                    .lib()
                    .nvmlDeviceGetCurrentClocksEventReasons
                    .as_ref(),
            ))?;
            let mut mask: u64 = 0;
            // SAFETY: the handle is live for `self`'s lifetime and `mask` is a
            // valid out-pointer for the one u64 NVML writes.
            map(unsafe { nvml_wrapper::error::nvml_try(sym(self.device.handle(), &mut mask)) })?;
            Ok(mask)
        }
        fn ecc_errors(&self, corrected: bool) -> Read1<u64> {
            let kind = if corrected {
                MemoryError::Corrected
            } else {
                MemoryError::Uncorrected
            };
            map(self.device.total_ecc_errors(kind, EccCounter::Aggregate))
        }
        fn energy_millijoules(&self) -> Read1<u64> {
            map(self.device.total_energy_consumption())
        }
        fn pcie_link(&self) -> Read1<(u32, u32)> {
            Ok((
                map(self.device.current_pcie_link_gen())?,
                map(self.device.current_pcie_link_width())?,
            ))
        }
        fn name(&self) -> Read1<String> {
            map(self.device.name())
        }
        fn uuid(&self) -> Read1<String> {
            map(self.device.uuid())
        }
        fn memory(&self) -> Read1<(u64, u64, u64)> {
            map(self.device.memory_info()).map(|m| (m.total, m.used, m.free))
        }
        fn utilization(&self) -> Read1<u32> {
            map(self.device.utilization_rates()).map(|u| u.gpu)
        }
        fn temperature(&self) -> Read1<u32> {
            map(self.device.temperature(TemperatureSensor::Gpu))
        }
        fn power_milliwatts(&self) -> Read1<u32> {
            map(self.device.power_usage())
        }
        fn power_limit_milliwatts(&self) -> Read1<u32> {
            map(self.device.power_management_limit())
        }
        fn compute_processes(&self) -> Read1<Vec<(u32, Option<u64>)>> {
            map(self.device.running_compute_processes()).map(|list| {
                list.into_iter()
                    .map(|p| {
                        (
                            p.pid,
                            match p.used_gpu_memory {
                                UsedGpuMemory::Used(b) => Some(b),
                                UsedGpuMemory::Unavailable => None,
                            },
                        )
                    })
                    .collect()
            })
        }
    }

    impl Gpus for NvmlGpus {
        fn driver_version(&self) -> Read1<String> {
            map(self.nvml.sys_driver_version())
        }
        fn cuda_driver_version(&self) -> Read1<i32> {
            map(self.nvml.sys_cuda_driver_version())
        }
        fn count(&self) -> Read1<u32> {
            map(self.nvml.device_count())
        }
        fn device(&self, index: u32) -> Read1<Box<dyn Device + '_>> {
            map(self.nvml.device_by_index(index)).map(|device| {
                Box::new(NvmlDevice {
                    device,
                    index,
                    max_clocks: &self.max_clocks,
                }) as _
            })
        }
        fn process_name(&self, pid: u32) -> Option<String> {
            // The driver's answer is the full command path, which is what
            // `nvidia-smi` prints; `comm` is the fallback for a process it
            // cannot name.
            self.nvml
                .sys_process_name(pid, 256)
                .ok()
                .filter(|n| !n.is_empty())
                .or_else(|| {
                    std::fs::read_to_string(format!("/proc/{pid}/comm"))
                        .ok()
                        .map(|c| c.trim().to_string())
                })
        }
    }
}

pub use nvml_impl::NvmlGpus;

// ── The frames ───────────────────────────────────────────────────────────────

/// One frame: a 4-byte big-endian length, then that many bytes. `Ok(None)` is
/// a clean end of stream before a frame began.
pub fn read_frame<R: Read>(r: &mut R) -> std::io::Result<Option<Vec<u8>>> {
    let mut len = [0u8; 4];
    match r.read_exact(&mut len) {
        Ok(()) => {}
        Err(e) if e.kind() == std::io::ErrorKind::UnexpectedEof => return Ok(None),
        Err(e) => return Err(e),
    }
    let len = u32::from_be_bytes(len) as usize;
    if len > MAX_FRAME {
        return Err(std::io::Error::new(
            std::io::ErrorKind::InvalidData,
            format!("a frame of {len} bytes is over the {MAX_FRAME} byte limit"),
        ));
    }
    let mut body = vec![0u8; len];
    r.read_exact(&mut body)?;
    Ok(Some(body))
}

pub fn write_frame<W: Write>(w: &mut W, body: &[u8]) -> std::io::Result<()> {
    w.write_all(&(body.len() as u32).to_be_bytes())?;
    w.write_all(body)?;
    w.flush()
}

fn failure(kind: FailureKind, detail: impl Into<String>) -> SensorReply {
    SensorReply {
        outcome: Some(sensor_reply::Outcome::Failure(Failure::new(kind, detail))),
    }
}

/// Answer requests from `input` on `output` until the input closes. `read` is
/// the one thing a sample asks of the driver. A `ReadGpuEvents` is answered
/// as unsupported: [`serve_with_events`] is the sensor that watches.
pub fn serve<R: Read, W: Write>(
    input: &mut R,
    output: &mut W,
    read: impl FnMut() -> Result<GpuSample, String>,
) -> std::io::Result<()> {
    serve_with_events(input, output, read, |_, _| {
        Err("this sensor does not watch GPU events".to_string())
    })
}

/// As [`serve`], with `events(since, max)` answering `ReadGpuEvents` from the
/// watcher's ring (#317). It never touches the driver itself, so it is not
/// under the watchdog.
pub fn serve_with_events<R: Read, W: Write>(
    input: &mut R,
    output: &mut W,
    mut read: impl FnMut() -> Result<GpuSample, String>,
    mut events: impl FnMut(u64, u32) -> Result<GpuEvents, String>,
) -> std::io::Result<()> {
    while let Some(body) = read_frame(input)? {
        let reply = match SensorRequest::decode(body.as_slice()) {
            Ok(SensorRequest {
                request: Some(sensor_request::Request::Sample(_)),
            }) => match read() {
                Ok(s) => SensorReply {
                    outcome: Some(sensor_reply::Outcome::Sample(s)),
                },
                Err(detail) => failure(FailureKind::Failed, detail),
            },
            Ok(SensorRequest {
                request: Some(sensor_request::Request::Events(r)),
            }) => match events(r.since, r.max) {
                Ok(page) => SensorReply {
                    outcome: Some(sensor_reply::Outcome::Events(page)),
                },
                Err(detail) => failure(FailureKind::Unsupported, detail),
            },
            Ok(_) => failure(FailureKind::InvalidArgument, "no request named"),
            Err(e) => failure(FailureKind::InvalidArgument, format!("undecodable: {e}")),
        };
        write_frame(output, &reply.encode_to_vec())?;
    }
    Ok(())
}

/// When the running sample started; `None` between samples.
static SAMPLE_STARTED: Mutex<Option<Instant>> = Mutex::new(None);

fn set_started(at: Option<Instant>) {
    *SAMPLE_STARTED.lock().unwrap_or_else(|e| e.into_inner()) = at;
}

/// One request's reading over a driver handle kept between requests.
///
/// The handle is dropped whenever a sample fails, so the next request runs
/// `init` again: after a driver reload or a lost GPU the old handle is stale
/// and nothing else would ever replace it (the agent leaves a child that
/// answered with a clean failure running).
pub fn read_once<G>(
    slot: &mut Option<G>,
    init: impl FnOnce() -> Result<G, String>,
    read: impl Fn(&G) -> Result<GpuSample, String>,
) -> Result<GpuSample, String> {
    let handle = match slot.take() {
        Some(g) => g,
        None => init()?,
    };
    let out = read(&handle);
    if out.is_ok() {
        *slot = Some(handle);
    }
    out
}

/// `spark-pulse-helper gpu-sensor`: serve stdin to stdout until it closes.
///
/// The watchdog is armed around the NVML reads only, not around the reply's
/// write to stdout. A write that blocks (the agent not reading) is the agent's
/// to notice: it kills a sensor that is silent past its own 8 s bound.
pub fn run_sensor() -> i32 {
    std::thread::spawn(|| loop {
        std::thread::sleep(Duration::from_millis(250));
        let started = *SAMPLE_STARTED.lock().unwrap_or_else(|e| e.into_inner());
        if started.is_some_and(|at| at.elapsed() > WATCHDOG) {
            eprintln!("spark-pulse-helper: gpu-sensor: a sample ran past the watchdog; aborting");
            std::process::abort();
        }
    });
    let mut gpus: Option<NvmlGpus> = None;
    // The event watcher (#317) starts with the first request for its events:
    // a sensor that is only ever asked for samples registers nothing.
    let mut watcher: Option<crate::gpu_events::Shared> = None;
    let stdin = std::io::stdin();
    let stdout = std::io::stdout();
    let result = serve_with_events(
        &mut stdin.lock(),
        &mut stdout.lock(),
        || {
            set_started(Some(Instant::now()));
            let out = read_once(&mut gpus, NvmlGpus::init, |g| sample(g));
            set_started(None);
            out
        },
        |since, max| {
            let shared = watcher.get_or_insert_with(crate::gpu_events::start);
            let state = shared.lock().unwrap_or_else(|e| e.into_inner());
            Ok(state.read(since, max))
        },
    );
    match result {
        Ok(()) => 0,
        Err(e) => {
            eprintln!("spark-pulse-helper: gpu-sensor: {e}");
            1
        }
    }
}
