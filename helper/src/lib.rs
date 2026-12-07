//! The spark-pulse helper: the glibc half of a node's software.
//!
//! The agent is a static musl binary and cannot `dlopen` the driver's
//! glibc-linked `libnvidia-ml.so.1`, so NVML and the root services live here.
//! This crate is the place later work lands; today every subcommand is a stub
//! that says so.

/// The spark-pulse version this binary was built as.
pub const VERSION: &str = env!("SPARK_PULSE_VERSION");

/// The helper protocol version. Mirrored by `HELPER_PROTOCOL_VERSION` in
/// `spark_pulse/agent/bundle.py`, which the bundle manifest records.
pub const PROTOCOL_VERSION: u32 = 1;

/// What `--version` prints.
pub fn version_line() -> String {
    format!("spark-pulse-helper {VERSION}")
}

/// Run one invocation; returns the process exit code.
pub fn run(args: &[String]) -> i32 {
    match args.first().map(String::as_str) {
        Some("--version") | Some("-V") => {
            println!("{}", version_line());
            0
        }
        Some(sub @ ("serve" | "actions" | "gpu-sensor")) => {
            eprintln!("spark-pulse-helper: `{sub}` is not implemented yet");
            2
        }
        Some(other) => {
            eprintln!("spark-pulse-helper: unknown argument {other:?}");
            eprintln!("usage: spark-pulse-helper --version | serve | actions | gpu-sensor");
            2
        }
        None => {
            eprintln!("usage: spark-pulse-helper --version | serve | actions | gpu-sensor");
            2
        }
    }
}
