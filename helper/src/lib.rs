//! The spark-pulse helper: the glibc half of a node's software.
//!
//! The agent is a static musl binary and cannot `dlopen` the driver's
//! glibc-linked `libnvidia-ml.so.1`, so NVML and the root services live here.
//! `serve` and `actions` are the two root services (#248): a typed protocol over
//! a unix socket, a closed catalogue of actions, and nothing a caller can use to
//! name a path or a command. `gpu-sensor` is the unprivileged NVML reader the
//! agent supervises (#251), and `gpu-settle` what it runs after a stop (#545).

pub mod budget;
pub mod catalogue;
pub mod client;
pub mod config;
pub mod ebpf;
pub mod gpu;
pub mod gpu_clock;
pub mod gpu_events;
pub mod kernel;
pub mod mac;
pub mod proto;
pub mod repairs;
pub mod sensor;
pub mod server;
pub mod services;
pub mod settle;
pub mod trust;
pub mod tunings;
pub mod units;
pub mod update;

use proto::Unit;

/// The spark-pulse version this binary was built as.
pub const VERSION: &str = env!("SPARK_PULSE_VERSION");

/// Where the installer (#250) puts the helper binary. Defined here once: the
/// agent reads it to tell a stopped unit from an absent one, and
/// `tests/test_helper_binary_path.py` holds `bootstrap.HELPER_BINARY` (which
/// the units' `ExecStart=` is rendered from) to the same string.
pub const INSTALLED_BINARY: &str = "/usr/local/lib/spark-pulse/spark-pulse-helper";

/// The helper protocol version. Mirrored by `HELPER_PROTOCOL_VERSION` in
/// `spark_pulse/agent/bundle.py`, which the bundle manifest records.
pub const PROTOCOL_VERSION: u32 = 1;

/// What a caught panic said.
pub(crate) fn panic_text(panic: &(dyn std::any::Any + Send)) -> String {
    panic
        .downcast_ref::<&str>()
        .map(|s| s.to_string())
        .or_else(|| panic.downcast_ref::<String>().cloned())
        .unwrap_or_else(|| "unknown".to_string())
}

/// Start a thread the process is no use without: a panic in it ends the
/// process, and the service manager or the agent starts it again.
pub(crate) fn vital(work: impl FnOnce() + Send + 'static) {
    std::thread::spawn(move || {
        if std::panic::catch_unwind(std::panic::AssertUnwindSafe(work)).is_err() {
            std::process::abort();
        }
    });
}

/// What `--version` prints.
pub fn version_line() -> String {
    format!("spark-pulse-helper {VERSION}")
}

const USAGE: &str = "usage: spark-pulse-helper --version | serve | actions | caches | list-actions --json | dry-run <name> [--infiniband-dir D] [--nmcli P] | hello <socket> | trust-status | gpu-sensor | gpu-settle";

/// Run one invocation; returns the process exit code.
pub fn run(args: &[String]) -> i32 {
    match args.first().map(String::as_str) {
        Some("--version") | Some("-V") => {
            println!("{}", version_line());
            0
        }
        Some("serve") => serve(Unit::Serve),
        Some("actions") => serve(Unit::Actions),
        Some("caches") => serve(Unit::Caches),
        Some("list-actions") => list_actions(args.get(1).map(String::as_str) == Some("--json")),
        Some("dry-run") => match args.get(1) {
            Some(name) => match dry_run_env(&args[2..]) {
                Ok(env) => dry_run(name, &catalogue::registry(), &env),
                Err(e) => {
                    eprintln!("spark-pulse-helper: {e}");
                    usage()
                }
            },
            None => usage(),
        },
        Some("trust-status") => {
            let roots = trust::compiled_roots();
            if roots.is_empty() {
                println!("{}", trust::Reason::NoRoots.message());
            } else {
                println!("{} trust roots compiled in", roots.len());
            }
            0
        }
        Some("hello") => match args.get(1) {
            Some(socket) => hello(socket),
            None => usage(),
        },
        Some("gpu-sensor") => sensor::run_sensor(),
        Some("gpu-settle") => match settle::settle() {
            Ok(_) => 0,
            Err(why) => {
                eprintln!("{why}");
                1
            }
        },
        Some(other) => {
            eprintln!("spark-pulse-helper: unknown argument {other:?}");
            usage()
        }
        None => usage(),
    }
}

fn usage() -> i32 {
    eprintln!("{USAGE}");
    2
}

/// Serve the socket the service manager opened.
fn serve_activated(unit: Unit, activated: std::io::Result<server::Server>) -> i32 {
    match activated {
        Ok(s) => {
            let s = with_probes(s, unit);
            eprintln!(
                "spark-pulse-helper: {} serving the activated socket",
                unit.as_str_name()
            );
            if units::def(unit).publishes_digest {
                server::publish_digest(unit, &server::default_runtime_dir(unit));
            }
            s.run();
            0
        }
        Err(e) => {
            eprintln!("spark-pulse-helper: {e}");
            1
        }
    }
}

fn serve(unit: Unit) -> i32 {
    if !units::on_host().iter().any(|d| d.unit == unit) {
        eprintln!(
            "spark-pulse-helper: this platform has no {} unit",
            unit.as_str_name()
        );
        return 2;
    }
    #[cfg(target_os = "macos")]
    server::executable_sha256();
    let config = match config::load(&config::config_path()) {
        Ok(c) => c,
        Err(e) => {
            eprintln!("spark-pulse-helper: {e}");
            return 2;
        }
    };
    let env = || catalogue::Env::for_config(&config);
    if unit == Unit::Actions && catalogue::HOST_PLATFORM == proto::Platform::Darwin {
        match mac::reapply_wired_limit(&env()) {
            Some(Ok(mb)) => eprintln!("spark-pulse-helper: GPU wired limit set to {mb} MB"),
            Some(Err(e)) => eprintln!("spark-pulse-helper: GPU wired limit not applied: {e}"),
            None => {}
        }
    }
    #[cfg(target_os = "macos")]
    if let Some(activated) = server::Server::from_launchd(unit, config.agent_uid, env()) {
        return serve_activated(unit, activated);
    }
    // Under systemd the `.socket` unit owns the socket and hands it over.
    if std::env::var_os("LISTEN_FDS").is_some() {
        return serve_activated(
            unit,
            server::Server::from_activation(unit, config.agent_uid, env()),
        );
    }
    let dir = match std::env::var_os(server::RUNTIME_DIR_ENV) {
        Some(d) if !d.is_empty() && config::overrides_allowed() => std::path::PathBuf::from(d),
        _ => server::default_runtime_dir(unit),
    };
    if started_without_socket(unit, &dir) {
        eprintln!("{}", missing_socket_message(unit));
        return 1;
    }
    match server::Server::bind(unit, &dir, config.agent_uid, env()) {
        Ok(s) => {
            let s = with_probes(s, unit);
            if units::def(unit).publishes_digest {
                server::publish_digest(unit, &dir);
            }
            eprintln!(
                "spark-pulse-helper: {} listening on {}",
                unit.as_str_name(),
                s.socket_path()
                    .map(|p| p.display().to_string())
                    .unwrap_or_default()
            );
            s.run();
            0
        }
        Err(e) => {
            eprintln!("spark-pulse-helper: cannot bind: {e}");
            1
        }
    }
}

/// The `serve` unit's probes (#255); the other units have none.
fn with_probes(server: server::Server, unit: Unit) -> server::Server {
    if unit == Unit::Serve {
        server.with_probes(ebpf::ProbeSet::host())
    } else {
        server
    }
}

/// Whether this is a systemd service about to bind the system socket path
/// itself: it carries an invocation id (which every child of a unit inherits,
/// so its parent being pid 1 is the part that says it is the unit's own
/// process) and the runtime directory is the system one. Only reached with no
/// `LISTEN_FDS`, so the `.socket` unit did not hand it a socket, and the
/// sandbox refuses the bind. A run with an overridden runtime directory binds
/// its own path and is not this.
fn started_without_socket(unit: Unit, dir: &std::path::Path) -> bool {
    std::env::var_os("INVOCATION_ID").is_some()
        && unsafe { libc::getppid() } == 1
        && dir == server::default_runtime_dir(unit)
}

/// What a unit says when systemd started it without its socket.
pub fn missing_socket_message(unit: Unit) -> String {
    let name = units::def(unit).service;
    format!(
        "spark-pulse-helper: {name}.service started without its socket; \
         stop it and start it through {name}.socket (systemctl stop {name}.service; \
         systemctl restart {name}.socket)"
    )
}

/// `s` as a JSON string literal: `"`, `\\` and control characters escaped, and
/// anything non-ASCII as `\uXXXX` (a surrogate pair above the BMP), so the
/// output is valid whatever a declaration contains.
pub fn json_string(s: &str) -> String {
    let mut out = String::with_capacity(s.len() + 2);
    out.push('"');
    for c in s.chars() {
        match c {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if (' '..='~').contains(&c) => out.push(c),
            c => {
                let mut units = [0u16; 2];
                for unit in c.encode_utf16(&mut units) {
                    out.push_str(&format!("\\u{:04x}", unit));
                }
            }
        }
    }
    out.push('"');
    out
}

/// The registry as JSON: the declaration of every action, from the proto.
pub fn registry_json() -> String {
    let list = |items: &[&str]| {
        items
            .iter()
            .map(|i| json_string(i))
            .collect::<Vec<_>>()
            .join(",")
    };
    let timeouts: Vec<_> = catalogue::registry()
        .iter()
        .map(|r| (r.name, r.timeout.as_secs()))
        .collect();
    let rows: Vec<String> = catalogue::SPECS
        .iter()
        .map(|s| {
            let unit = Unit::try_from(s.unit).map(|u| u.as_str_name()).unwrap_or("?");
            let registered = timeouts.iter().find(|(n, _)| *n == s.name);
            format!(
                "{{\"name\":{},\"capability\":{},\"unit\":{},\"capabilities\":[{}],\"write_paths\":[{}],\"disruptive\":{},\"platform\":{},\"registered\":{},\"timeout_seconds\":{}}}",
                json_string(s.name),
                json_string(s.capability),
                json_string(unit),
                list(s.capabilities),
                list(s.write_paths),
                s.disruptive,
                json_string(
                    proto::Platform::try_from(s.platform)
                        .map(|p| p.as_str_name())
                        .unwrap_or("?")
                ),
                registered.is_some(),
                registered.map(|(_, t)| t.to_string()).unwrap_or_else(|| "null".into()),
            )
        })
        .collect();
    format!("[{}]", rows.join(","))
}

fn list_actions(json: bool) -> i32 {
    if !json {
        return usage();
    }
    println!("{}", registry_json());
    0
}

/// The host a `dry-run` looks at: the agent the config names when it can be
/// read (the sandbox harness runs under the unit's own properties), else the
/// bare defaults, which leaves the actions that need an agent unavailable.
///
/// The host a dry run looks at. `--infiniband-dir` and `--nmcli` point it at
/// stand-ins, which is how the sandbox harness exercises an action on a runner
/// with no ConnectX port or NetworkManager. Only `dry-run` reads them: `serve`
/// and `actions` never take a path from their command line or environment.
pub fn dry_run_env(flags: &[String]) -> Result<catalogue::Env, String> {
    // The agent's user comes from the config, as `serve` reads it, so a repair
    // action that acts on that user can be dry-run.
    let mut env = match config::load(&config::config_path()) {
        Ok(c) => catalogue::Env::for_config(&c),
        Err(_) => catalogue::Env::default(),
    };
    let mut flags = flags.iter();
    while let Some(flag) = flags.next() {
        let value = flags
            .next()
            .ok_or_else(|| format!("{flag} needs a value"))?;
        match flag.as_str() {
            "--infiniband-dir" => env.infiniband_dir = value.into(),
            "--nmcli" => env.nmcli = value.into(),
            other => return Err(format!("unknown dry-run flag {other:?}")),
        }
    }
    Ok(env)
}

/// Run `validate` on the action's sample and then its `dry_run`. The sandbox
/// harness runs this under the action's own unit properties, so an action that
/// needs something its unit does not grant fails here.
pub fn dry_run(name: &str, registry: &[catalogue::Registered], env: &catalogue::Env) -> i32 {
    let Some(action) = registry.iter().find(|r| r.name == name) else {
        eprintln!("spark-pulse-helper: no registered action {name:?}");
        return 2;
    };
    match (action.dry_run_sample)(env) {
        Ok(()) => {
            println!("{name}: dry run ok");
            0
        }
        // The host cannot run this action at all (no RDMA device, no
        // NetworkManager): nothing about the sandbox was learned. Say so apart
        // from a real failure; the harness skips it.
        Err(e) if e.starts_with(catalogue::UNAVAILABLE_HERE) => {
            eprintln!("{name}: dry run skipped: {e}");
            3
        }
        Err(e) => {
            eprintln!("{name}: dry run failed: {e}");
            1
        }
    }
}

fn hello(socket: &str) -> i32 {
    let request = proto::HelperRequest {
        id: 1,
        action: Some(proto::helper_request::Action::Hello(proto::Hello {})),
    };
    match client::call(std::path::Path::new(socket), &request) {
        Ok(Some(reply)) => match reply.outcome {
            Some(proto::helper_reply::Outcome::Hello(h)) => {
                println!(
                    "unit={} version={} protocol={} capabilities={}",
                    Unit::try_from(h.unit)
                        .map(|u| u.as_str_name())
                        .unwrap_or("?"),
                    h.helper_version,
                    h.protocol_version,
                    h.capabilities.join(",")
                );
                0
            }
            other => {
                eprintln!("spark-pulse-helper: unexpected reply {other:?}");
                1
            }
        },
        Ok(None) => {
            eprintln!("spark-pulse-helper: the helper closed the connection");
            1
        }
        Err(e) => {
            eprintln!("spark-pulse-helper: {e}");
            1
        }
    }
}

#[cfg(test)]
mod testutil {
    use std::io::Write;
    use std::os::unix::fs::OpenOptionsExt;
    use std::path::Path;

    /// Write an executable script a test is about to run.
    ///
    /// Tests run on parallel threads, and another thread's `fork` holds every
    /// descriptor open until its child `exec`s: a script this thread has just
    /// written can still be open for writing in that child, and executing it
    /// fails with ETXTBSY ("Text file busy"). The file is written under a temp
    /// name, closed and renamed, and then run once with the probe variable set
    /// (the script's first line exits when it is) until the exec is accepted,
    /// so by the time the test runs it, no writer is left.
    pub(crate) fn write_executable(path: &Path, script: impl AsRef<str>) {
        let script = script.as_ref();
        assert!(
            script.starts_with("#!"),
            "a fixture script starts with its interpreter, so the probe never runs its body"
        );
        // Appended to the whole file name: `a.sh` and `a.py` must not share one.
        let mut temp_name = path.file_name().expect("a file name").to_os_string();
        temp_name.push(".tmp-write");
        let temp = path.with_file_name(temp_name);
        let body = match script.split_once('\n') {
            Some((shebang, rest)) if shebang.starts_with("#!") => {
                format!("{shebang}\n[ -z \"$SPARK_FIXTURE_PROBE\" ] || exit 0\n{rest}")
            }
            _ => script.to_string(),
        };
        let mut file = std::fs::OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o755)
            .open(&temp)
            .unwrap();
        file.write_all(body.as_bytes()).unwrap();
        file.sync_all().unwrap();
        drop(file);
        std::fs::rename(&temp, path).unwrap();
        // Bounded: a descriptor that never closes is a failure, not a hang.
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(10);
        loop {
            match std::process::Command::new(path)
                .env("SPARK_FIXTURE_PROBE", "1")
                .output()
            {
                Err(e) if e.kind() == std::io::ErrorKind::ExecutableFileBusy => {
                    assert!(
                        std::time::Instant::now() < deadline,
                        "{} is still busy after 10s",
                        path.display()
                    );
                    std::thread::sleep(std::time::Duration::from_millis(5))
                }
                _ => break,
            }
        }
    }

    #[test]
    fn scripts_sharing_a_stem_do_not_share_a_temp_name() {
        let dir = tempfile::tempdir().unwrap();
        let (sh, py) = (dir.path().join("a.sh"), dir.path().join("a.py"));
        std::thread::scope(|s| {
            s.spawn(|| write_executable(&sh, "#!/bin/sh\necho sh\n"));
            s.spawn(|| write_executable(&py, "#!/bin/sh\necho py\n"));
        });
        assert!(sh.exists() && py.exists());
        let left: Vec<_> = std::fs::read_dir(dir.path())
            .unwrap()
            .map(|e| e.unwrap().file_name())
            .collect();
        assert_eq!(left.len(), 2, "no temp file is left: {left:?}");
    }
}
