//! The #246 spike's loader: loads `hello.bpf.o`, attaches its tracepoint
//! program to `oom:mark_victim` and prints every record it receives, plus how
//! long loading took. Run it as the user and with the capabilities under test
//! (see `docs/research/ebpf-kernel-matrix.md`); it prints `key=value` lines and
//! exits 0 only if the program loaded and attached. `loaded=true` means the
//! verifier accepted it; a failure after that (`attach`, the map) says so with
//! `stage=` and `error=`.
//!
//!     cargo run --release --example bpf_hello -- helper/ebpf/prebuilt/hello.bpf.o [seconds [category name]]
//!
//! The tracepoint defaults to `oom mark_victim`. The program reads no
//! tracepoint field, so any other (`vmscan mm_vmscan_direct_reclaim_begin`)
//! attaches too: that is how the cost of a program on a busy event is measured.
//!
//! It loads the object from a path rather than embedding it, so the example
//! builds without the BPF toolchain (`cargo check --examples`) and one binary
//! can be tried against any object. Linux only; elsewhere it says so.

#[cfg(not(target_os = "linux"))]
fn main() {
    eprintln!("bpf_hello: eBPF needs Linux");
    std::process::exit(2);
}

#[cfg(target_os = "linux")]
fn main() {
    std::process::exit(linux::run());
}

#[cfg(target_os = "linux")]
mod linux {
    use aya::maps::RingBuf;
    use aya::programs::TracePoint;
    use aya::Ebpf;
    use std::time::{Duration, Instant};

    /// The record `ebpf/src/hello.rs` writes: 32 bytes, little-endian.
    const RECORD_LEN: usize = 32;

    pub fn run() -> i32 {
        let mut args = std::env::args().skip(1);
        let Some(path) = args.next() else {
            eprintln!("usage: bpf_hello <hello.bpf.o> [seconds [category name]]");
            return 2;
        };
        let seconds: u64 = args.next().and_then(|s| s.parse().ok()).unwrap_or(10);
        let category = args.next().unwrap_or_else(|| "oom".to_string());
        let name = args.next().unwrap_or_else(|| "mark_victim".to_string());
        let object = match std::fs::read(&path) {
            Ok(bytes) => bytes,
            Err(e) => {
                println!("loaded=false\nstage=read\nerror={path}: {e}");
                return 1;
            }
        };
        println!("uid={}", unsafe { libc::geteuid() });
        // Nothing is loaded yet: `loaded=true` is printed once it is, and a
        // later failure names its stage without taking that back.
        let fail = |stage: &str, error: &str| -> i32 {
            println!("stage={stage}\nerror={error}");
            1
        };
        let started = Instant::now();
        let mut ebpf = match Ebpf::load(&object) {
            Ok(e) => e,
            Err(e) => return fail_load("load-object", &e.to_string()),
        };
        let program: &mut TracePoint = match ebpf.program_mut("hello") {
            Some(p) => match p.try_into() {
                Ok(p) => p,
                Err(e) => return fail_load("program-type", &format!("{e}")),
            },
            None => return fail_load("find-program", "the object has no `hello` program"),
        };
        if let Err(e) = program.load() {
            return fail_load("load-program", &e.to_string());
        }
        println!("loaded=true");
        if let Err(e) = program.attach(&category, &name) {
            println!("attached=false");
            return fail("attach", &e.to_string());
        }
        println!("attached={category}:{name}");
        println!("load_attach_ms={}", started.elapsed().as_millis());
        let Some(map) = ebpf.take_map("EVENTS") else {
            return fail("find-map", "the object has no EVENTS map");
        };
        let mut ring = match RingBuf::try_from(map) {
            Ok(r) => r,
            Err(e) => return fail("ring-buffer", &e.to_string()),
        };
        let deadline = Instant::now() + Duration::from_secs(seconds);
        let mut events = 0u64;
        while Instant::now() < deadline {
            while let Some(item) = ring.next() {
                if item.len() == RECORD_LEN {
                    events += 1;
                    // A busy tracepoint must not turn the example into a
                    // terminal benchmark: the first 20 are shown.
                    if events <= 20 {
                        println!("{}", describe(&item));
                    }
                }
            }
            std::thread::sleep(Duration::from_millis(100));
        }
        println!("events={events}");
        0
    }

    /// A failure before the program is in the kernel.
    fn fail_load(stage: &str, error: &str) -> i32 {
        println!("loaded=false\nstage={stage}\nerror={error}");
        1
    }

    fn describe(record: &[u8]) -> String {
        let pid = u32::from_le_bytes(record[0..4].try_into().unwrap());
        let tid = u32::from_le_bytes(record[4..8].try_into().unwrap());
        let cgroup = u64::from_le_bytes(record[8..16].try_into().unwrap());
        let comm = &record[16..32];
        let end = comm.iter().position(|b| *b == 0).unwrap_or(comm.len());
        format!(
            "event pid={pid} tid={tid} cgroup_id={cgroup} comm={}",
            String::from_utf8_lossy(&comm[..end])
        )
    }
}
