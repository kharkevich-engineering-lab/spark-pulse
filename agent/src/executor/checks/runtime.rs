//! What a node's container runtime needs to run an engine, judged on the node
//! (#365).
//!
//! The control plane used to send each set its shell (`docker info --format`,
//! `command -v`, `ls /etc/cdi`, `sed` over `storage.conf`, `systemctl --user`,
//! `grep` over `/etc/subuid`) and evaluate the output in Python. The agent
//! already knows which runtime it reached, so it runs the matching set itself:
//!
//! * **Docker** — the daemon, how a container reaches the GPU (the toolkit's
//!   hook, a registered `nvidia` runtime, or a CDI spec) and where it keeps
//!   images.
//! * **Podman** — the daemon, a CDI spec naming a GPU (the only way Podman
//!   reaches one) and, rootless, `podman.socket` enabled and subuid/subgid
//!   ranges.
//! * **Unknown** — a connected agent that reached no daemon, naming the socket
//!   that does exist.
//!
//! The judgments are pure functions of an [`Observed`] (what the daemon
//! client said) and a [`Host`] (the files), so the tests run each set over
//! fixture trees.

use std::os::unix::fs::FileTypeExt;
use std::path::PathBuf;
use std::process::Command;
use std::time::Duration;

use super::host::Host;
use super::{finding, flag, list, text, BROKEN, OK, UNKNOWN, WARN};
use crate::executor::bounded;
use crate::proto::CheckFinding;

/// Docker's data root when the daemon does not say.
pub const DOCKER_ROOT: &str = "/var/lib/docker";

const SYSTEMCTL_TIMEOUT: Duration = Duration::from_secs(10);

/// What the daemon said about itself, for Docker.
#[derive(Debug, Clone, Default)]
pub struct DockerInfo {
    pub server_version: String,
    pub root_dir: String,
    /// The runtimes registered with the daemon, sorted.
    pub runtimes: Vec<String>,
}

/// What the executor learned from the daemon client.
#[derive(Debug, Clone, Default)]
pub struct Observed {
    /// `docker` · `podman` · empty (no daemon answered).
    pub name: String,
    pub version: String,
    pub rootless: bool,
    /// The CDI devices the spec directories name, as `kind=name`.
    pub cdi_devices: Vec<String>,
    /// Docker's `info`; `None` when it did not answer or the runtime is not Docker.
    pub docker: Option<DockerInfo>,
}

/// How long the daemon gets to describe itself when somebody asked for the
/// runtime check. A daemon that accepts the connection and never answers must
/// not hold up a request that did not ask about it.
pub const DAEMON_TIMEOUT: Duration = Duration::from_secs(5);

/// The cheapest honest answer to "where does this node keep images", with no
/// daemon call: the agent's own socket says which runtime it is configured for,
/// and Docker's `daemon.json` names a moved data root. What it cannot know
/// (registered runtimes, the version) is left empty; only the runtime check
/// reads those, and it asks the daemon.
pub fn cheap_observed(socket: Option<&str>, host: &Host) -> Observed {
    let socket = socket.unwrap_or_default();
    if socket.contains("podman") {
        return Observed {
            name: "podman".to_string(),
            rootless: socket.starts_with("/run/user/"),
            ..Observed::default()
        };
    }
    let root_dir = host
        .read("/etc/docker/daemon.json")
        .and_then(|text| serde_json::from_str::<serde_json::Value>(&text).ok())
        .and_then(|json| json.get("data-root")?.as_str().map(str::to_string))
        .unwrap_or_default();
    Observed {
        name: "docker".to_string(),
        docker: Some(DockerInfo {
            root_dir,
            ..DockerInfo::default()
        }),
        ..Observed::default()
    }
}

/// What the checks should be judged against: the daemon's own answer, bounded,
/// when the runtime check was asked for, and the cheap lookup otherwise.
pub async fn observe<F>(wanted: bool, daemon: F, cheap: Observed, limit: Duration) -> Observed
where
    F: std::future::Future<Output = Observed>,
{
    if !wanted {
        return cheap;
    }
    match tokio::time::timeout(limit, daemon).await {
        Ok(observed) => observed,
        // No answer in time reads as no daemon reached: the unknown set.
        Err(_) => Observed {
            cdi_devices: cheap.cdi_devices,
            ..Observed::default()
        },
    }
}

/// The set's verdict.
pub struct Judged {
    pub runtime: &'static str,
    pub findings: Vec<CheckFinding>,
    pub storage_root: String,
}

fn kind_name(observed: &Observed) -> &'static str {
    match observed.name.as_str() {
        "docker" => "docker",
        "podman" => "podman",
        _ => "unknown",
    }
}

/// Where this runtime keeps images, which is what the disk check measures.
pub fn storage_root(observed: &Observed, host: &Host) -> String {
    match kind_name(observed) {
        "docker" => observed
            .docker
            .as_ref()
            .map(|info| info.root_dir.trim().to_string())
            .filter(|root| !root.is_empty())
            .unwrap_or_else(|| DOCKER_ROOT.to_string()),
        "podman" => podman_store_root(host),
        _ => String::new(),
    }
}

/// Judge the runtime the node's agent reached.
pub fn judge(observed: &Observed, host: &Host) -> Judged {
    judge_with(observed, host, &read_socket_state)
}

/// [`judge`] with the `podman.socket` reader supplied, for the tests.
pub fn judge_with(
    observed: &Observed,
    host: &Host,
    socket_state: &dyn Fn() -> Option<String>,
) -> Judged {
    let storage = storage_root(observed, host);
    let (runtime, findings) = match kind_name(observed) {
        "docker" => ("docker", docker(observed, host, &storage)),
        "podman" => ("podman", podman(observed, host, &storage, socket_state)),
        _ => ("unknown", unknown(host)),
    };
    Judged {
        runtime,
        findings,
        storage_root: storage,
    }
}

// ── Docker ───────────────────────────────────────────────────────────────────

/// The three ways a container can reach the GPU, as evidence rather than a
/// verdict: `--gpus all` makes the daemon hand a device request to the
/// toolkit's hook found on `PATH`, no registered runtime involved.
pub struct Toolkit {
    pub hook: bool,
    pub ctk: bool,
    pub cdi: Vec<String>,
}

pub fn toolkit(host: &Host) -> Toolkit {
    let mut cdi = Vec::new();
    for dir in ["/etc/cdi", "/var/run/cdi"] {
        let Ok(entries) = std::fs::read_dir(host.at(dir)) else {
            continue;
        };
        for entry in entries.flatten() {
            let name = entry.file_name().to_string_lossy().into_owned();
            if name.ends_with(".yaml") || name.ends_with(".json") {
                cdi.push(format!("{dir}/{name}"));
            }
        }
    }
    cdi.sort();
    Toolkit {
        hook: host.on_path("nvidia-container-runtime-hook"),
        ctk: host.on_path("nvidia-ctk"),
        cdi,
    }
}

fn docker(observed: &Observed, host: &Host, storage: &str) -> Vec<CheckFinding> {
    let version = observed
        .docker
        .as_ref()
        .map(|info| info.server_version.trim().to_string())
        .filter(|v| !v.is_empty())
        .unwrap_or_else(|| observed.version.clone());
    let daemon = finding(
        "docker-daemon",
        "daemon",
        OK,
        "docker.responding",
        "",
        vec![text("version", version), text("root", storage)],
    );

    let evidence = toolkit(host);
    let gpu = match observed.docker.as_ref() {
        // The runtimes are registered with the daemon, so a daemon that would
        // not answer `info` cannot be asked.
        None => finding(
            "gpu-access",
            "gpu",
            BROKEN,
            "gpu_access.runtimes_unreadable",
            "",
            vec![],
        ),
        Some(info) => {
            let named = info.runtimes.iter().find(|n| n.contains("nvidia"));
            let readings = |extra: Vec<crate::proto::Reading>| {
                let mut all = vec![
                    list("runtimes", &info.runtimes),
                    flag("hook", evidence.hook),
                    list("cdi_specs", &evidence.cdi),
                ];
                all.extend(extra);
                all
            };
            if evidence.hook {
                let extra = named
                    .map(|n| vec![text("runtime", n.clone())])
                    .unwrap_or_default();
                finding(
                    "gpu-access",
                    "gpu",
                    OK,
                    "gpu_access.hook",
                    "",
                    readings(extra),
                )
            } else if named.is_some() {
                finding(
                    "gpu-access",
                    "gpu",
                    OK,
                    "gpu_access.runtime",
                    "",
                    readings(vec![]),
                )
            } else if !evidence.cdi.is_empty() {
                finding(
                    "gpu-access",
                    "gpu",
                    OK,
                    "gpu_access.cdi",
                    "",
                    readings(vec![]),
                )
            } else {
                finding(
                    "gpu-access",
                    "gpu",
                    BROKEN,
                    "gpu_access.none",
                    "",
                    readings(vec![]),
                )
            }
        }
    };
    vec![daemon, gpu]
}

// ── Podman ───────────────────────────────────────────────────────────────────

fn podman(
    observed: &Observed,
    host: &Host,
    storage: &str,
    socket_state: &dyn Fn() -> Option<String>,
) -> Vec<CheckFinding> {
    let daemon = finding(
        "podman-daemon",
        "daemon",
        OK,
        "podman.responding",
        "",
        vec![
            text("version", observed.version.clone()),
            flag("rootless", observed.rootless),
            text("root", storage),
        ],
    );
    let gpus: Vec<&String> = observed
        .cdi_devices
        .iter()
        .filter(|d| d.starts_with("nvidia.com/gpu="))
        .collect();
    let gpu = if gpus.is_empty() {
        finding(
            "gpu-access",
            "gpu",
            BROKEN,
            "gpu_access.podman_no_cdi",
            "",
            vec![list("cdi_devices", &observed.cdi_devices)],
        )
    } else {
        let chosen = if gpus.iter().any(|d| d.as_str() == "nvidia.com/gpu=all") {
            "nvidia.com/gpu=all".to_string()
        } else {
            gpus[0].clone()
        };
        finding(
            "gpu-access",
            "gpu",
            OK,
            "gpu_access.podman_cdi",
            "",
            vec![
                text("chosen", chosen),
                list("cdi_devices", &observed.cdi_devices),
            ],
        )
    };
    let mut findings = vec![daemon, gpu];
    if observed.rootless {
        findings.push(match socket_state() {
            None => finding(
                "podman-socket",
                "host",
                UNKNOWN,
                "podman_socket.unasked",
                "",
                vec![],
            ),
            Some(state) if state == "enabled" => finding(
                "podman-socket",
                "host",
                OK,
                "podman_socket.enabled",
                "",
                vec![text("state", state)],
            ),
            Some(state) => finding(
                "podman-socket",
                "host",
                WARN,
                "podman_socket.not_enabled",
                "",
                vec![text("state", state)],
            ),
        });
        findings.push(subuid(host));
    }
    findings
}

/// `systemctl --user is-enabled podman.socket`, by direct exec: the first word
/// it says, or `None` when it could not be run. A socket that was only
/// *started* is gone after the next boot, which is what this is for.
fn read_socket_state() -> Option<String> {
    let mut command = Command::new("systemctl");
    command.args(["--user", "is-enabled", "podman.socket"]);
    let output = bounded::run(command, SYSTEMCTL_TIMEOUT).ok()?;
    if output.timed_out() {
        return None;
    }
    let stdout = String::from_utf8_lossy(&output.stdout).into_owned();
    let stderr = String::from_utf8_lossy(&output.stderr).into_owned();
    let said = if stdout.trim().is_empty() {
        stderr
    } else {
        stdout
    };
    Some(said.trim().lines().next().unwrap_or("").trim().to_string())
}

/// Rootless Podman maps container uids onto the user's subordinate ranges, and
/// refuses to create a container without them.
fn subuid(host: &Host) -> CheckFinding {
    let has = |file: &str| {
        host.read(file).is_some_and(|text| {
            text.lines()
                .any(|line| line.starts_with(&format!("{}:", host.user)))
        })
    };
    let missing: Vec<&str> = ["/etc/subuid", "/etc/subgid"]
        .into_iter()
        .filter(|file| !has(file))
        .collect();
    if missing.is_empty() {
        finding("subuid", "host", OK, "subuid.ok", "", vec![])
    } else {
        finding(
            "subuid",
            "host",
            BROKEN,
            "subuid.missing",
            "",
            vec![list("files", &missing)],
        )
    }
}

/// Where Podman keeps images, read from the files containers-storage reads, not
/// asked of `podman info` (which on 4.9 runs `dpkg -S` for every helper binary
/// and costs seconds of CPU, #211).
///
/// The order is containers-storage's own. As root: `graphroot` from the system
/// config, else the vendor's, else `/var/lib/containers/storage`. Rootless: the
/// user's `graphroot`, else the system's `rootless_storage_path`, else the
/// vendor's, else `$XDG_DATA_HOME/containers/storage`; with `$HOME`, `$UID` and
/// `$USER` expanded as Podman does. A `CONTAINERS_STORAGE_CONF` override is not
/// followed: it would be set in an operator's shell, not in the agent's unit.
pub fn podman_store_root(host: &Host) -> String {
    let system = host
        .read("/etc/containers/storage.conf")
        .unwrap_or_default();
    let vendor = host
        .read("/usr/share/containers/storage.conf")
        .unwrap_or_default();
    let root = if host.uid == 0 {
        conf_key(&system, "graphroot")
            .or_else(|| conf_key(&vendor, "graphroot"))
            .unwrap_or_else(|| "/var/lib/containers/storage".to_string())
    } else {
        let config_home = host
            .xdg_config_home
            .clone()
            .unwrap_or_else(|| host.home.join(".config"));
        let user_conf =
            std::fs::read_to_string(host.at(config_home.join("containers/storage.conf")))
                .unwrap_or_default();
        conf_key(&user_conf, "graphroot")
            .or_else(|| conf_key(&system, "rootless_storage_path"))
            .or_else(|| conf_key(&vendor, "rootless_storage_path"))
            .unwrap_or_else(|| {
                let data_home = host
                    .xdg_data_home
                    .clone()
                    .unwrap_or_else(|| host.home.join(".local/share"));
                data_home
                    .join("containers/storage")
                    .to_string_lossy()
                    .into_owned()
            })
    };
    root.replace("$HOME", &host.home.to_string_lossy())
        .replace("$UID", &host.uid.to_string())
        .replace("$USER", &host.user)
}

/// The first `key = "value"` line of a containers config, the way the shell
/// this replaces read it (`sed -n 's/^\s*KEY\s*=\s*["']\([^"']*\)["'].*/\1/p'`).
fn conf_key(conf: &str, key: &str) -> Option<String> {
    for line in conf.lines() {
        let Some(rest) = line.trim_start().strip_prefix(key) else {
            continue;
        };
        let Some(rest) = rest.trim_start().strip_prefix('=') else {
            continue;
        };
        let rest = rest.trim_start();
        let Some(quote) = rest.chars().next().filter(|c| *c == '"' || *c == '\'') else {
            continue;
        };
        let body = &rest[quote.len_utf8()..];
        if let Some(end) = body.find(['"', '\'']) {
            return Some(body[..end].to_string());
        }
    }
    None
}

// ── Nothing answered ─────────────────────────────────────────────────────────

/// A connected agent whose daemon answered nothing. Not "Docker is down": on a
/// rootless Podman desktop the default socket is rootful Podman's, which the
/// operator cannot read, and the useful finding is which socket *does* exist.
fn unknown(host: &Host) -> Vec<CheckFinding> {
    let runtime_dir: PathBuf = host
        .xdg_runtime_dir
        .clone()
        .unwrap_or_else(|| PathBuf::from(format!("/run/user/{}", host.uid)));
    let candidates = [
        "/var/run/docker.sock".to_string(),
        runtime_dir
            .join("podman/podman.sock")
            .to_string_lossy()
            .into_owned(),
    ];
    let sockets: Vec<String> = candidates
        .into_iter()
        .filter(|s| {
            std::fs::symlink_metadata(host.at(s)).is_ok_and(|m| m.file_type().is_socket())
                || std::fs::metadata(host.at(s)).is_ok_and(|m| m.file_type().is_socket())
        })
        .collect();
    vec![
        finding(
            "container-runtime",
            "daemon",
            BROKEN,
            "runtime.none",
            "",
            vec![list("sockets", &sockets)],
        ),
        finding(
            "gpu-access",
            "gpu",
            BROKEN,
            "gpu_access.unknown_runtime",
            "",
            vec![],
        ),
    ]
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::proto::reading::Value;
    use std::fs;
    use std::os::unix::fs::PermissionsExt;
    use std::os::unix::net::UnixListener;
    use std::path::Path;

    fn put(root: &Path, path: &str, body: &str) {
        let full = root.join(path.trim_start_matches('/'));
        fs::create_dir_all(full.parent().unwrap()).unwrap();
        fs::write(full, body).unwrap();
    }

    fn executable(root: &Path, path: &str) {
        put(root, path, "");
        let full = root.join(path.trim_start_matches('/'));
        fs::set_permissions(full, fs::Permissions::from_mode(0o755)).unwrap();
    }

    fn codes(judged: &Judged) -> Vec<&str> {
        judged
            .findings
            .iter()
            .map(|f| f.reason_code.as_str())
            .collect()
    }

    fn docker_observed(runtimes: &[&str]) -> Observed {
        Observed {
            name: "docker".into(),
            version: "27.5.1".into(),
            docker: Some(DockerInfo {
                server_version: "27.5.1".into(),
                root_dir: "/var/lib/docker".into(),
                runtimes: runtimes.iter().map(|s| s.to_string()).collect(),
            }),
            ..Observed::default()
        }
    }

    #[test]
    fn a_stock_spark_reaches_the_gpu_through_the_hook_with_no_nvidia_runtime() {
        let root = tempfile::tempdir().unwrap();
        executable(root.path(), "/usr/bin/nvidia-container-runtime-hook");
        let host = Host::for_tests(root.path());
        let judged = judge_with(
            &docker_observed(&["io.containerd.runc.v2", "runc"]),
            &host,
            &|| None,
        );
        assert_eq!(judged.runtime, "docker");
        assert_eq!(judged.storage_root, "/var/lib/docker");
        assert_eq!(codes(&judged), ["docker.responding", "gpu_access.hook"]);
        assert!(judged.findings.iter().all(|f| f.status == OK));
    }

    #[test]
    fn a_registered_runtime_or_a_cdi_spec_is_enough_and_nothing_is_not() {
        let root = tempfile::tempdir().unwrap();
        let host = Host::for_tests(root.path());
        let none = judge_with(&docker_observed(&["runc"]), &host, &|| None);
        assert_eq!(codes(&none)[1], "gpu_access.none");
        assert_eq!(none.findings[1].status, BROKEN);

        let registered = judge_with(&docker_observed(&["nvidia", "runc"]), &host, &|| None);
        assert_eq!(codes(&registered)[1], "gpu_access.runtime");

        put(
            root.path(),
            "/etc/cdi/nvidia.yaml",
            "kind: nvidia.com/gpu\n",
        );
        let cdi = judge_with(&docker_observed(&["runc"]), &host, &|| None);
        assert_eq!(codes(&cdi)[1], "gpu_access.cdi");
        assert!(matches!(
            cdi.findings[1].readings.iter().find(|r| r.name == "cdi_specs").unwrap().value.as_ref(),
            Some(Value::List(l)) if l.values == ["/etc/cdi/nvidia.yaml"]
        ));
    }

    #[test]
    fn a_daemon_that_would_not_answer_info_cannot_be_asked_about_its_runtimes() {
        let root = tempfile::tempdir().unwrap();
        let host = Host::for_tests(root.path());
        let mut observed = docker_observed(&[]);
        observed.docker = None;
        let judged = judge_with(&observed, &host, &|| None);
        assert_eq!(
            codes(&judged),
            ["docker.responding", "gpu_access.runtimes_unreadable"]
        );
        // The version the agent's own connection saw still stands.
        assert!(matches!(
            judged.findings[0].readings[0].value.as_ref(),
            Some(Value::Text(v)) if v == "27.5.1"
        ));
        assert_eq!(judged.storage_root, "/var/lib/docker");
    }

    fn podman_observed(rootless: bool, cdi: &[&str]) -> Observed {
        Observed {
            name: "podman".into(),
            version: "4.9.3".into(),
            rootless,
            cdi_devices: cdi.iter().map(|s| s.to_string()).collect(),
            docker: None,
        }
    }

    #[test]
    fn rootless_podman_with_cdi_and_ranges_is_all_ok() {
        let root = tempfile::tempdir().unwrap();
        put(root.path(), "/etc/subuid", "spark:100000:65536\n");
        put(root.path(), "/etc/subgid", "spark:100000:65536\n");
        let host = Host::for_tests(root.path());
        let judged = judge_with(
            &podman_observed(true, &["nvidia.com/gpu=0", "nvidia.com/gpu=all"]),
            &host,
            &|| Some("enabled".to_string()),
        );
        assert_eq!(judged.runtime, "podman");
        assert_eq!(
            codes(&judged),
            [
                "podman.responding",
                "gpu_access.podman_cdi",
                "podman_socket.enabled",
                "subuid.ok"
            ]
        );
        assert!(judged.findings.iter().all(|f| f.status == OK));
        assert!(matches!(
            judged.findings[1].readings[0].value.as_ref(),
            Some(Value::Text(c)) if c == "nvidia.com/gpu=all"
        ));
    }

    #[test]
    fn a_cdi_spec_that_names_no_gpu_breaks_podman() {
        let root = tempfile::tempdir().unwrap();
        let host = Host::for_tests(root.path());
        let judged = judge_with(
            &podman_observed(false, &["vendor.com/other=x"]),
            &host,
            &|| None,
        );
        assert_eq!(
            codes(&judged),
            ["podman.responding", "gpu_access.podman_no_cdi"]
        );
        assert_eq!(judged.findings[1].status, BROKEN);
    }

    #[test]
    fn a_missing_subuid_range_names_the_file_and_a_disabled_socket_warns() {
        let root = tempfile::tempdir().unwrap();
        put(root.path(), "/etc/subuid", "spark:100000:65536\n");
        put(root.path(), "/etc/subgid", "someoneelse:100000:65536\n");
        let host = Host::for_tests(root.path());
        let judged = judge_with(
            &podman_observed(true, &["nvidia.com/gpu=all"]),
            &host,
            &|| Some("disabled".to_string()),
        );
        let socket = &judged.findings[2];
        assert_eq!(
            (socket.status.as_str(), socket.reason_code.as_str()),
            (WARN, "podman_socket.not_enabled")
        );
        let ids = &judged.findings[3];
        assert_eq!(
            (ids.status.as_str(), ids.reason_code.as_str()),
            (BROKEN, "subuid.missing")
        );
        assert!(matches!(
            ids.readings[0].value.as_ref(),
            Some(Value::List(l)) if l.values == ["/etc/subgid"]
        ));
    }

    #[test]
    fn rootful_podman_asks_neither_the_socket_nor_the_ranges() {
        let root = tempfile::tempdir().unwrap();
        let host = Host::for_tests(root.path());
        let judged = judge_with(
            &podman_observed(false, &["nvidia.com/gpu=all"]),
            &host,
            &|| panic!("a rootful node has no user socket to ask"),
        );
        assert_eq!(judged.findings.len(), 2);
    }

    #[test]
    fn a_socket_that_could_not_be_asked_is_unknown_not_ok() {
        let root = tempfile::tempdir().unwrap();
        put(root.path(), "/etc/subuid", "spark:1:1\n");
        put(root.path(), "/etc/subgid", "spark:1:1\n");
        let host = Host::for_tests(root.path());
        let judged = judge_with(
            &podman_observed(true, &["nvidia.com/gpu=all"]),
            &host,
            &|| None,
        );
        assert_eq!(judged.findings[2].status, UNKNOWN);
    }

    #[test]
    fn podman_keeps_its_images_where_containers_storage_says() {
        let root = tempfile::tempdir().unwrap();
        let mut host = Host::for_tests(root.path());
        // Rootless with nothing configured: the XDG default.
        assert_eq!(
            podman_store_root(&host),
            "/home/spark/.local/share/containers/storage"
        );
        // The system's rootless_storage_path, with $HOME and $UID expanded.
        put(
            root.path(),
            "/etc/containers/storage.conf",
            "[storage]\n  rootless_storage_path = \"$HOME/store-$UID\"\n",
        );
        assert_eq!(podman_store_root(&host), "/home/spark/store-1000");
        // The user's own graphroot beats it.
        put(
            root.path(),
            "/home/spark/.config/containers/storage.conf",
            "graphroot = '/mnt/fast/containers'\n",
        );
        assert_eq!(podman_store_root(&host), "/mnt/fast/containers");
        // As root: graphroot from the system config, else the default.
        host.uid = 0;
        assert_eq!(podman_store_root(&host), "/var/lib/containers/storage");
        put(
            root.path(),
            "/etc/containers/storage.conf",
            "graphroot = \"/srv/containers\"\n",
        );
        assert_eq!(podman_store_root(&host), "/srv/containers");
    }

    #[test]
    fn an_unknown_runtime_names_the_socket_that_does_exist() {
        let root = tempfile::tempdir().unwrap();
        let host = Host::for_tests(root.path());
        let none = judge_with(&Observed::default(), &host, &|| None);
        assert_eq!(none.runtime, "unknown");
        assert_eq!(codes(&none), ["runtime.none", "gpu_access.unknown_runtime"]);
        assert!(matches!(
            none.findings[0].readings[0].value.as_ref(),
            Some(Value::List(l)) if l.values.is_empty()
        ));
        assert_eq!(none.storage_root, "");

        let socket = root.path().join("run/user/1000/podman/podman.sock");
        fs::create_dir_all(socket.parent().unwrap()).unwrap();
        let _listener = UnixListener::bind(&socket).unwrap();
        let found = judge_with(&Observed::default(), &host, &|| None);
        assert!(matches!(
            found.findings[0].readings[0].value.as_ref(),
            Some(Value::List(l)) if l.values == ["/run/user/1000/podman/podman.sock"]
        ));
    }

    #[tokio::test]
    async fn a_hung_daemon_does_not_hold_up_a_request_that_did_not_ask_for_it() {
        let root = tempfile::tempdir().unwrap();
        let host = Host::for_tests(root.path());
        let cheap = cheap_observed(None, &host);
        let started = std::time::Instant::now();
        let observed = observe(
            false,
            std::future::pending::<Observed>(),
            cheap,
            Duration::from_secs(30),
        )
        .await;
        assert!(started.elapsed() < Duration::from_secs(1));
        assert_eq!(observed.name, "docker");
        assert_eq!(storage_root(&observed, &host), "/var/lib/docker");
    }

    #[tokio::test]
    async fn a_hung_daemon_is_bounded_when_the_runtime_was_asked_for() {
        let observed = observe(
            true,
            std::future::pending::<Observed>(),
            Observed::default(),
            Duration::from_millis(50),
        )
        .await;
        assert_eq!(observed.name, "");
    }

    #[test]
    fn the_cheap_lookup_reads_a_moved_docker_root_and_the_podman_socket() {
        let root = tempfile::tempdir().unwrap();
        let host = Host::for_tests(root.path());
        std::fs::create_dir_all(root.path().join("etc/docker")).unwrap();
        std::fs::write(
            root.path().join("etc/docker/daemon.json"),
            r#"{"data-root": "/data/docker"}"#,
        )
        .unwrap();
        let docker = cheap_observed(Some("/var/run/docker.sock"), &host);
        assert_eq!(storage_root(&docker, &host), "/data/docker");
        let podman = cheap_observed(Some("/run/user/1000/podman/podman.sock"), &host);
        assert_eq!(podman.name, "podman");
        assert!(podman.rootless);
    }
}
