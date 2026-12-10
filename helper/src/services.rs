//! The doctor's disruptive service repairs (#307), hosted by the `actions` unit.
//!
//! Three actions, every one a fixed argv: restart Docker (refused while a
//! container the agent manages is running, unless forced), restart the agent's
//! own user manager (replying first), and move Docker's BuildKit database
//! aside and restart Docker. None takes a command, a unit name or a path from
//! the caller: the units are `docker.service` and `user@<agent uid>.service`,
//! the path is `<docker dir>/buildkit`, and every process is run by an absolute
//! path with an empty environment.

use crate::catalogue::{agent_of, Action, Env};
use crate::proto::{self, helper_reply::Outcome, helper_request, Failure, FailureKind};
use std::io::{Read, Write};
use std::os::unix::net::UnixStream;
use std::path::Path;
use std::process::Command;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

pub(crate) fn failed(detail: impl Into<String>) -> Failure {
    Failure::new(FailureKind::Failed, detail)
}

/// A refusal that sending the same request again with `force` would change:
/// the only kind a caller may offer that for.
pub(crate) fn needs_decision(detail: impl Into<String>) -> Failure {
    Failure::new(FailureKind::NeedsDecision, detail)
}

pub(crate) fn refused(detail: impl Into<String>) -> Failure {
    Failure::new(FailureKind::Refused, detail)
}

pub(crate) const NO_SYSTEMCTL: &str = "systemctl is missing: ";
const NO_SYSTEMD_RUN: &str = "systemd-run is missing: ";
const NO_DOCKER_DIR: &str = "this host has no docker data directory: ";

const DOCKER_UNIT: &str = "docker.service";
/// The label every container the agent starts carries
/// (`agent/src/executor/labels.rs`, `MANAGED_FILTER`).
const MANAGED_LABEL: &str = "spark-pulse.managed=true";
/// How long Docker's answer is waited for.
const SOCKET_WAIT: Duration = Duration::from_secs(5);
/// The most of Docker's answer that is read.
const ANSWER_LIMIT: u64 = 1 << 20;
/// Room for the status line and headers beyond the body's own limit.
const HEAD_ALLOWANCE: u64 = 16 << 10;
/// How far out the user-manager restart is queued: long enough for this reply
/// to reach the agent's caller before the agent goes down with the manager.
const RESTART_AFTER: &str = "--on-active=2s";

/// The unit of a user's service manager.
pub fn user_manager_unit(uid: u32) -> String {
    format!("user@{uid}.service")
}

fn percent_encode(text: &str) -> String {
    let mut out = String::new();
    for b in text.bytes() {
        if b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_' | b'.' | b'~') {
            out.push(b as char);
        } else {
            out.push_str(&format!("%{b:02X}"));
        }
    }
    out
}

/// Whether nothing listens on Docker's socket: it is absent or refuses the
/// connection. A socket that exists and cannot be opened for another reason
/// (permission, a daemon that hangs) is not this.
fn not_listening(socket: &Path) -> bool {
    matches!(
        UnixStream::connect(socket).map_err(|e| e.kind()),
        Err(std::io::ErrorKind::NotFound | std::io::ErrorKind::ConnectionRefused)
    )
}

/// What `systemctl is-active` says of Docker's unit, whatever its exit status
/// (it exits non-zero for every state but `active`).
fn docker_unit_down(env: &Env) -> bool {
    let output = Command::new(&env.systemctl)
        .args(["is-active", DOCKER_UNIT])
        .env_clear()
        .output();
    match output {
        Ok(out) => matches!(
            String::from_utf8_lossy(&out.stdout).trim(),
            "inactive" | "failed"
        ),
        Err(_) => false,
    }
}

/// How many managed containers Docker says are running, or why it could not be
/// asked. One `GET /containers/json` over the daemon's unix socket.
pub fn managed_running(socket: &Path) -> Result<u32, String> {
    let mut stream = UnixStream::connect(socket)
        .map_err(|e| format!("cannot reach Docker's socket {}: {e}", socket.display()))?;
    stream
        .set_read_timeout(Some(SOCKET_WAIT))
        .and_then(|()| stream.set_write_timeout(Some(SOCKET_WAIT)))
        .map_err(|e| format!("cannot set a timeout on Docker's socket: {e}"))?;
    let filters = format!(r#"{{"label":["{MANAGED_LABEL}"],"status":["running"]}}"#);
    let request = format!(
        "GET /containers/json?filters={} HTTP/1.0\r\nHost: docker\r\n\r\n",
        percent_encode(&filters)
    );
    stream
        .write_all(request.as_bytes())
        .map_err(|e| format!("cannot ask Docker: {e}"))?;
    let mut answer = Vec::new();
    stream
        .take(ANSWER_LIMIT + HEAD_ALLOWANCE + 1)
        .read_to_end(&mut answer)
        .map_err(|e| format!("Docker did not answer: {e}"))?;
    // Measured on the raw bytes: the lossy string's length is not the wire's.
    let too_long_head = || "Docker's answer headers are longer than allowed".to_string();
    let Some(split) = answer.windows(4).position(|w| w == b"\r\n\r\n") else {
        return Err(if answer.len() as u64 > HEAD_ALLOWANCE {
            too_long_head()
        } else {
            "Docker's answer was not HTTP".to_string()
        });
    };
    if split as u64 > HEAD_ALLOWANCE {
        return Err(too_long_head());
    }
    // A body past the limit may have been cut short: unknown, never a count
    // of the part that fit. Only the body counts against it, not the headers.
    if (answer.len() - split - 4) as u64 > ANSWER_LIMIT {
        return Err(format!(
            "Docker's list of containers is longer than {ANSWER_LIMIT} bytes"
        ));
    }
    let head = String::from_utf8_lossy(&answer[..split]).into_owned();
    let body = String::from_utf8_lossy(&answer[split + 4..]).into_owned();
    let (head, body) = (head.as_str(), body.as_str());
    // The body is read as one piece; a chunked one carries size lines that are
    // not JSON, so it is refused rather than miscounted.
    if head.lines().skip(1).any(|line| {
        line.split_once(':').is_some_and(|(name, value)| {
            name.trim().eq_ignore_ascii_case("transfer-encoding")
                && value.to_ascii_lowercase().contains("chunked")
        })
    }) {
        return Err("Docker answered with a chunked body, which is not read".to_string());
    }
    let status = head.lines().next().unwrap_or("");
    if !status.contains(" 200 ") {
        return Err(format!("Docker answered {status:?}"));
    }
    let body = body.trim();
    if body == "[]" {
        return Ok(0);
    }
    if !body.starts_with('[') {
        return Err("Docker's answer was not a list of containers".to_string());
    }
    count_objects(body)
}

/// How many objects a JSON array holds at its top level. Strings (and the
/// escapes in them) are skipped, so a brace inside a name or a label is not a
/// container; an array that is not closed is an error, never a count.
fn count_objects(body: &str) -> Result<u32, String> {
    let (mut depth, mut count) = (0u32, 0u32);
    let (mut in_string, mut escaped, mut closed) = (false, false, false);
    for c in body.chars() {
        if in_string {
            match (escaped, c) {
                (true, _) => escaped = false,
                (false, '\\') => escaped = true,
                (false, '"') => in_string = false,
                _ => {}
            }
            continue;
        }
        match c {
            '"' => in_string = true,
            '[' | '{' => {
                if depth == 1 && c == '{' {
                    count += 1;
                }
                depth += 1;
            }
            ']' | '}' => {
                depth = depth.saturating_sub(1);
                if depth == 0 {
                    closed = true;
                    break;
                }
            }
            _ => {}
        }
    }
    if !closed {
        return Err("Docker's list of containers was cut short".to_string());
    }
    Ok(count)
}

/// Run `systemctl` with a fixed argv and an empty environment.
pub(crate) fn systemctl(env: &Env, args: &[&str]) -> Result<String, String> {
    let output = Command::new(&env.systemctl)
        .args(args)
        .env_clear()
        .output()
        .map_err(|e| format!("cannot run {}: {e}", env.systemctl.display()))?;
    if output.status.success() {
        Ok(String::from_utf8_lossy(&output.stdout).trim().to_string())
    } else {
        Err(format!(
            "systemctl {} failed: {}",
            args.join(" "),
            String::from_utf8_lossy(&output.stderr).trim()
        ))
    }
}

/// Whether systemd has this unit loaded: the read a dry run makes of the
/// manager (D-Bus reachability and polkit are what it measures).
pub(crate) fn load_state(env: &Env, unit: &str) -> Result<(), String> {
    let state = systemctl(env, &["show", "--property=LoadState", "--value", unit])?;
    if state == "loaded" {
        Ok(())
    } else {
        Err(format!("{unit} is {state:?}, not loaded"))
    }
}

pub(crate) fn need_systemctl(env: &Env) -> Result<(), String> {
    if env.systemctl.exists() {
        Ok(())
    } else {
        Err(format!("{NO_SYSTEMCTL}{}", env.systemctl.display()))
    }
}

// ── RestartDocker ───────────────────────────────────────────────────────────

/// Whether Docker may be restarted now. `Ok(Some(n))`: `n` managed containers
/// run (only ever non-zero when forced); `Ok(None)`: Docker could not be asked
/// and the caller forced it anyway (unknown, not none). Unforced, a running
/// container or a Docker that cannot be asked is a refusal: unknown is not
/// "none running".
fn restart_gate(env: &Env, force: bool) -> Result<Option<u32>, Failure> {
    match managed_running(&env.docker_socket) {
        Ok(0) => Ok(Some(0)),
        Ok(n) if force => Ok(Some(n)),
        Ok(n) => Err(needs_decision(format!(
            "not restarting Docker: {n} managed container(s) are running and a \
             restart stops them; decide, then send it forced"
        ))),
        Err(_) if force => Ok(None),
        // A daemon that is down (the unit is inactive or failed and nothing
        // listens) runs nothing: there is nothing to decide, and a daemon that
        // crash-loops is exactly what is being repaired. Only a daemon that is
        // up and does not answer is unknown.
        Err(_) if not_listening(&env.docker_socket) && docker_unit_down(env) => Ok(Some(0)),
        Err(why) => Err(needs_decision(format!(
            "not restarting Docker: it could not be asked whether a managed \
             container is running ({why}); decide, then send it forced"
        ))),
    }
}

pub struct RestartDocker;

impl Action for RestartDocker {
    type Req = proto::RestartDocker;
    type Rep = proto::DockerRestarted;
    const NAME: &'static str = "RestartDocker";
    const TIMEOUT: Duration = Duration::from_secs(90);

    fn available(env: &Env) -> Result<(), String> {
        need_systemctl(env)
    }

    fn lacks_hardware(reason: &str) -> bool {
        reason.starts_with(NO_SYSTEMCTL)
    }

    fn validate(_req: &Self::Req) -> Result<(), String> {
        Ok(())
    }

    fn run(req: &Self::Req, env: &Env) -> Result<Self::Rep, Failure> {
        let running = restart_gate(env, req.force)?;
        systemctl(env, &["restart", DOCKER_UNIT]).map_err(failed)?;
        Ok(proto::DockerRestarted {
            managed_running: running.unwrap_or(0),
            managed_running_known: running.is_some(),
        })
    }

    fn sample() -> Self::Req {
        proto::RestartDocker { force: false }
    }

    /// The unit is loaded, and Docker's socket (when there is one) answers.
    fn dry_run(_req: &Self::Req, env: &Env) -> Result<(), String> {
        need_systemctl(env)?;
        load_state(env, DOCKER_UNIT)?;
        // A dead daemon is the usual case this repairs: only a socket that
        // is listening has to answer.
        if env.docker_socket.exists() && !not_listening(&env.docker_socket) {
            managed_running(&env.docker_socket)?;
        }
        Ok(())
    }

    fn pick(action: &helper_request::Action) -> Option<&Self::Req> {
        match action {
            helper_request::Action::RestartDocker(r) => Some(r),
            _ => None,
        }
    }

    fn outcome(rep: Self::Rep) -> Outcome {
        Outcome::DockerRestarted(rep)
    }
}

// ── RestartUserManager ──────────────────────────────────────────────────────

pub struct RestartUserManager;

impl Action for RestartUserManager {
    type Req = proto::RestartUserManager;
    type Rep = proto::UserManagerRestarting;
    const NAME: &'static str = "RestartUserManager";
    const TIMEOUT: Duration = Duration::from_secs(20);

    fn available(env: &Env) -> Result<(), String> {
        agent_of(env)?;
        need_systemctl(env)?;
        if env.systemd_run.exists() {
            Ok(())
        } else {
            Err(format!("{NO_SYSTEMD_RUN}{}", env.systemd_run.display()))
        }
    }

    fn lacks_hardware(reason: &str) -> bool {
        reason.starts_with(NO_SYSTEMCTL) || reason.starts_with(NO_SYSTEMD_RUN)
    }

    fn validate(_req: &Self::Req) -> Result<(), String> {
        Ok(())
    }

    /// The agent's own uid, or 0 for "the agent's own": any other is refused.
    fn validate_host(req: &Self::Req, env: &Env) -> Result<(), String> {
        let agent = agent_of(env)?;
        if req.uid != 0 && req.uid != agent.uid {
            return Err(format!(
                "only the agent's own user manager is restarted (uid {}), not uid {}",
                agent.uid, req.uid
            ));
        }
        if agent.uid == 0 {
            return Err("the agent runs as root: it has no user manager to restart".to_string());
        }
        Ok(())
    }

    /// Queue the restart on a timer systemd itself runs, then answer. The
    /// agent that relays this reply is a child of the manager being restarted;
    /// a restart made here would race the reply to the caller.
    fn run(_req: &Self::Req, env: &Env) -> Result<Self::Rep, Failure> {
        let agent = agent_of(env).map_err(failed)?;
        let unit = user_manager_unit(agent.uid);
        let output = Command::new(&env.systemd_run)
            .args(["--quiet", "--no-block", RESTART_AFTER])
            .arg(&env.systemctl)
            .args(["restart", &unit])
            .env_clear()
            .output()
            .map_err(|e| failed(format!("cannot run {}: {e}", env.systemd_run.display())))?;
        if !output.status.success() {
            return Err(failed(format!(
                "queuing the restart of {unit} failed: {}",
                String::from_utf8_lossy(&output.stderr).trim()
            )));
        }
        Ok(proto::UserManagerRestarting { unit })
    }

    fn sample() -> Self::Req {
        proto::RestartUserManager { uid: 0 }
    }

    /// The agent's manager unit is loaded; nothing is queued.
    fn dry_run(req: &Self::Req, env: &Env) -> Result<(), String> {
        Self::available(env)?;
        Self::validate_host(req, env)?;
        load_state(env, &user_manager_unit(agent_of(env)?.uid))
    }

    fn pick(action: &helper_request::Action) -> Option<&Self::Req> {
        match action {
            helper_request::Action::RestartUserManager(r) => Some(r),
            _ => None,
        }
    }

    fn outcome(rep: Self::Rep) -> Outcome {
        Outcome::UserManagerRestarting(rep)
    }
}

// ── MoveAsideBuildkitDb ─────────────────────────────────────────────────────

pub struct MoveAsideBuildkitDb;

fn unix_now() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0)
}

impl Action for MoveAsideBuildkitDb {
    type Req = proto::MoveAsideBuildkitDb;
    type Rep = proto::BuildkitMoved;
    const NAME: &'static str = "MoveAsideBuildkitDb";
    const TIMEOUT: Duration = Duration::from_secs(90);

    fn available(env: &Env) -> Result<(), String> {
        need_systemctl(env)?;
        if env.docker_dir.is_dir() {
            Ok(())
        } else {
            Err(format!("{NO_DOCKER_DIR}{}", env.docker_dir.display()))
        }
    }

    fn lacks_hardware(reason: &str) -> bool {
        reason.starts_with(NO_SYSTEMCTL) || reason.starts_with(NO_DOCKER_DIR)
    }

    fn validate(_req: &Self::Req) -> Result<(), String> {
        Ok(())
    }

    fn run(req: &Self::Req, env: &Env) -> Result<Self::Rep, Failure> {
        // Before anything is moved: the restart that follows stops whatever
        // the daemon still runs.
        let running = restart_gate(env, req.force)?;
        let source = env.docker_dir.join("buildkit");
        let meta = std::fs::symlink_metadata(&source)
            .map_err(|e| failed(format!("cannot read {}: {e}", source.display())))?;
        if !meta.is_dir() {
            return Err(refused(format!(
                "{} is not a plain directory: not moved",
                source.display()
            )));
        }
        let target = env.docker_dir.join(format!("buildkit.bak-{}", unix_now()));
        if target.exists() {
            return Err(failed(format!("{} already exists", target.display())));
        }
        std::fs::rename(&source, &target).map_err(|e| {
            failed(format!(
                "cannot move {} to {}: {e}",
                source.display(),
                target.display()
            ))
        })?;
        let moved_to = target.display().to_string();
        // The move is done whatever the restart does: a failed restart is a
        // reply of its own (never a failure, which a caller may retry another
        // way over a database that is no longer there).
        let restart_error = systemctl(env, &["restart", DOCKER_UNIT]).err();
        Ok(proto::BuildkitMoved {
            moved_to,
            restart_failed: restart_error.is_some(),
            restart_error: restart_error.unwrap_or_default(),
            managed_running: running.unwrap_or(0),
            managed_running_known: running.is_some(),
        })
    }

    fn sample() -> Self::Req {
        proto::MoveAsideBuildkitDb { force: false }
    }

    /// The directory is writable from this unit, and Docker's unit is loaded;
    /// nothing is moved.
    fn dry_run(_req: &Self::Req, env: &Env) -> Result<(), String> {
        Self::available(env)?;
        let dir = std::ffi::CString::new(env.docker_dir.as_os_str().as_encoded_bytes())
            .map_err(|_| "the docker directory has a NUL in its name".to_string())?;
        if unsafe { libc::access(dir.as_ptr(), libc::W_OK) } != 0 {
            return Err(format!(
                "cannot write {}: {}",
                env.docker_dir.display(),
                std::io::Error::last_os_error()
            ));
        }
        load_state(env, DOCKER_UNIT)
    }

    fn pick(action: &helper_request::Action) -> Option<&Self::Req> {
        match action {
            helper_request::Action::MoveAsideBuildkitDb(r) => Some(r),
            _ => None,
        }
    }

    fn outcome(rep: Self::Rep) -> Outcome {
        Outcome::BuildkitMoved(rep)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::catalogue::AgentUser;
    use std::fs;
    use std::os::unix::net::UnixListener;
    use std::path::PathBuf;

    /// A script that appends its argv to `<dir>/<name>.log`.
    fn recorder(dir: &Path, name: &str, stdout: &str) -> PathBuf {
        let path = dir.join(name);
        crate::testutil::write_executable(
            &path,
            format!(
                "#!/bin/sh\necho \"$@\" >> {}/{name}.log\necho {stdout}\n",
                dir.display()
            ),
        );
        path
    }

    fn log(dir: &Path, name: &str) -> String {
        fs::read_to_string(dir.join(format!("{name}.log"))).unwrap_or_default()
    }

    fn env_in(dir: &Path) -> Env {
        Env {
            agent: Some(AgentUser {
                uid: 1000,
                gid: 1000,
                name: "spark".to_string(),
                home: dir.to_path_buf(),
            }),
            systemctl: recorder(dir, "systemctl", "loaded"),
            systemd_run: recorder(dir, "systemd-run", ""),
            docker_socket: dir.join("docker.sock"),
            docker_dir: dir.join("docker"),
            ..Env::default()
        }
    }

    /// A Docker that answers every request with `body`.
    fn docker_answering(socket: &Path, status: &str, body: &str) {
        let listener = UnixListener::bind(socket).unwrap();
        let reply = format!("HTTP/1.0 {status}\r\nContent-Type: application/json\r\n\r\n{body}");
        std::thread::spawn(move || {
            for stream in listener.incoming() {
                let Ok(mut stream) = stream else { return };
                let mut buf = [0u8; 2048];
                let _ = stream.read(&mut buf);
                let _ = stream.write_all(reply.as_bytes());
            }
        });
    }

    #[test]
    fn the_filter_is_the_managed_label_and_percent_encoded() {
        assert_eq!(percent_encode("a b{\"x\":1}"), "a%20b%7B%22x%22%3A1%7D");
    }

    #[test]
    fn containers_are_counted_from_the_parsed_list_not_from_matching_text() {
        assert_eq!(count_objects("[]"), Ok(0));
        // A brace, a bracket, a quote and an Id inside strings and nested
        // values are not containers.
        let body = r#"[{"Id":"a","Names":["/x{"],"Labels":{"k":"\"Id\":\"z\"}"}},{"Id":"b"}]"#;
        assert_eq!(count_objects(body), Ok(2));
        // Cut short anywhere: unknown, never the count of what arrived.
        assert!(count_objects(&body[..body.len() - 1]).is_err());
        assert!(count_objects(r#"[{"Id":"a"},{"Id":"b"#).is_err());
    }

    #[test]
    fn an_answer_that_fills_the_read_limit_is_unknown_not_a_count() {
        let dir = tempfile::tempdir().unwrap();
        let env = env_in(dir.path());
        let padding = "x".repeat(ANSWER_LIMIT as usize);
        docker_answering(
            &env.docker_socket,
            "200 OK",
            &format!(r#"[{{"Id":"a","Pad":"{padding}"}}]"#),
        );
        let why = managed_running(&env.docker_socket).unwrap_err();
        assert!(why.contains("longer than"), "{why}");
        let err = RestartDocker::run(&proto::RestartDocker { force: false }, &env).unwrap_err();
        assert_eq!(err.kind, FailureKind::NeedsDecision as i32, "{err:?}");
    }

    #[test]
    fn a_chunked_answer_is_refused_not_miscounted() {
        let dir = tempfile::tempdir().unwrap();
        let env = env_in(dir.path());
        let listener = std::os::unix::net::UnixListener::bind(&env.docker_socket).unwrap();
        std::thread::spawn(move || {
            for stream in listener.incoming() {
                let Ok(mut stream) = stream else { return };
                let mut buf = [0u8; 2048];
                let _ = stream.read(&mut buf);
                let _ = stream.write_all(
                    b"HTTP/1.0 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n2\r\n[]\r\n0\r\n\r\n",
                );
            }
        });
        let why = managed_running(&env.docker_socket).unwrap_err();
        assert!(why.contains("chunked"), "{why}");
    }

    #[test]
    fn a_running_managed_container_refuses_the_restart_unless_forced() {
        let dir = tempfile::tempdir().unwrap();
        let env = env_in(dir.path());
        docker_answering(
            &env.docker_socket,
            "200 OK",
            r#"[{"Id":"abc","Names":["/x"]}]"#,
        );
        let err = RestartDocker::run(&proto::RestartDocker { force: false }, &env).unwrap_err();
        assert_eq!(err.kind, FailureKind::NeedsDecision as i32, "{err:?}");
        assert!(err.detail.contains("1 managed"), "{err:?}");
        assert_eq!(log(dir.path(), "systemctl"), "");
        let done = RestartDocker::run(&proto::RestartDocker { force: true }, &env).unwrap();
        assert_eq!(done.managed_running, 1);
        assert_eq!(
            log(dir.path(), "systemctl").trim(),
            "restart docker.service"
        );
    }

    #[test]
    fn with_none_running_the_restart_goes_ahead_unforced() {
        let dir = tempfile::tempdir().unwrap();
        let env = env_in(dir.path());
        docker_answering(&env.docker_socket, "200 OK", "[]");
        let done = RestartDocker::run(&proto::RestartDocker { force: false }, &env).unwrap();
        assert_eq!(done.managed_running, 0);
        assert_eq!(
            log(dir.path(), "systemctl").trim(),
            "restart docker.service"
        );
    }

    #[test]
    fn a_docker_that_cannot_be_asked_refuses_unless_forced() {
        let dir = tempfile::tempdir().unwrap();
        let env = env_in(dir.path());
        // No socket at all.
        let err = RestartDocker::run(&proto::RestartDocker { force: false }, &env).unwrap_err();
        assert_eq!(err.kind, FailureKind::NeedsDecision as i32, "{err:?}");
        assert!(!log(dir.path(), "systemctl").contains("restart"));
        // An error answer is not "none running" either.
        docker_answering(&env.docker_socket, "500 Internal Server Error", "boom");
        let err = RestartDocker::run(&proto::RestartDocker { force: false }, &env).unwrap_err();
        assert_eq!(err.kind, FailureKind::NeedsDecision as i32, "{err:?}");
        let forced = RestartDocker::run(&proto::RestartDocker { force: true }, &env).unwrap();
        // Forced over a Docker that could not be asked: the count is unknown, not 0.
        assert!(!forced.managed_running_known && forced.managed_running == 0);
    }

    #[test]
    fn the_buildkit_move_is_gated_like_the_restart_and_moves_nothing_when_refused() {
        let dir = tempfile::tempdir().unwrap();
        let env = env_in(dir.path());
        fs::create_dir_all(env.docker_dir.join("buildkit")).unwrap();
        let unforced = proto::MoveAsideBuildkitDb { force: false };
        // Docker cannot be asked (no socket): unknown is a refusal.
        let err = MoveAsideBuildkitDb::run(&unforced, &env).unwrap_err();
        assert_eq!(err.kind, FailureKind::NeedsDecision as i32, "{err:?}");
        assert!(env.docker_dir.join("buildkit").exists());
        assert!(!log(dir.path(), "systemctl").contains("restart"));
        // A running managed container refuses it too.
        docker_answering(&env.docker_socket, "200 OK", r#"[{"Id":"abc"}]"#);
        let err = MoveAsideBuildkitDb::run(&unforced, &env).unwrap_err();
        assert_eq!(err.kind, FailureKind::NeedsDecision as i32, "{err:?}");
        assert!(env.docker_dir.join("buildkit").exists());
        // Forced, it goes ahead and says how many it stopped.
        let done =
            MoveAsideBuildkitDb::run(&proto::MoveAsideBuildkitDb { force: true }, &env).unwrap();
        assert!(done.managed_running_known && done.managed_running == 1);
        assert!(!env.docker_dir.join("buildkit").exists());
    }

    fn down_env(dir: &Path) -> Env {
        let mut env = env_in(dir);
        // `systemctl is-active docker.service` says the unit is failed.
        env.systemctl = recorder(dir, "systemctl", "failed");
        env
    }

    #[test]
    fn a_daemon_that_is_down_is_restarted_unforced() {
        let dir = tempfile::tempdir().unwrap();
        let env = down_env(dir.path());
        fs::create_dir_all(env.docker_dir.join("buildkit")).unwrap();
        // No socket, unit failed: nothing is running, so nothing to decide.
        let done = RestartDocker::run(&proto::RestartDocker { force: false }, &env).unwrap();
        assert!(done.managed_running_known && done.managed_running == 0);
        let moved =
            MoveAsideBuildkitDb::run(&proto::MoveAsideBuildkitDb { force: false }, &env).unwrap();
        assert!(moved.managed_running_known && !moved.restart_failed);
        assert!(!env.docker_dir.join("buildkit").exists());
        // A stale socket file (a crashed daemon's) refuses the connection: the
        // same answer.
        drop(UnixListener::bind(&env.docker_socket).unwrap());
        assert!(RestartDocker::run(&proto::RestartDocker { force: false }, &env).is_ok());
    }

    #[test]
    fn the_dry_run_tolerates_a_dead_daemons_stale_socket() {
        let dir = tempfile::tempdir().unwrap();
        let env = env_in(dir.path());
        drop(UnixListener::bind(&env.docker_socket).unwrap());
        assert!(RestartDocker::dry_run(&RestartDocker::sample(), &env).is_ok());
    }

    #[test]
    fn a_daemon_that_is_up_and_does_not_answer_still_needs_force() {
        let dir = tempfile::tempdir().unwrap();
        // The unit is active; the socket answers an error.
        let env = env_in(dir.path());
        docker_answering(&env.docker_socket, "500 Internal Server Error", "boom");
        let err = RestartDocker::run(&proto::RestartDocker { force: false }, &env).unwrap_err();
        assert_eq!(err.kind, FailureKind::NeedsDecision as i32, "{err:?}");
    }

    #[test]
    fn a_restart_that_fails_after_the_move_is_its_own_result_not_a_failure() {
        let dir = tempfile::tempdir().unwrap();
        let mut env = env_in(dir.path());
        let broken = dir.path().join("systemctl-broken");
        crate::testutil::write_executable(&broken, "#!/bin/sh\necho nope >&2\nexit 1\n");
        env.systemctl = broken;
        fs::create_dir_all(env.docker_dir.join("buildkit")).unwrap();
        let done =
            MoveAsideBuildkitDb::run(&proto::MoveAsideBuildkitDb { force: true }, &env).unwrap();
        assert!(
            done.restart_failed && done.restart_error.contains("nope"),
            "{done:?}"
        );
        assert!(Path::new(&done.moved_to).exists());
        assert!(!env.docker_dir.join("buildkit").exists());
    }

    #[test]
    fn with_none_running_the_buildkit_move_goes_ahead_unforced() {
        let dir = tempfile::tempdir().unwrap();
        let env = env_in(dir.path());
        fs::create_dir_all(env.docker_dir.join("buildkit")).unwrap();
        docker_answering(&env.docker_socket, "200 OK", "[]");
        let done =
            MoveAsideBuildkitDb::run(&proto::MoveAsideBuildkitDb { force: false }, &env).unwrap();
        assert!(done.managed_running_known && done.managed_running == 0);
    }

    #[test]
    fn the_user_manager_restart_is_queued_for_the_agents_own_unit_only() {
        let dir = tempfile::tempdir().unwrap();
        let env = env_in(dir.path());
        for uid in [0, 1000] {
            let done = RestartUserManager::run(&proto::RestartUserManager { uid }, &env).unwrap();
            assert_eq!(done.unit, "user@1000.service");
        }
        let queued = log(dir.path(), "systemd-run");
        let line = queued.lines().next().unwrap();
        assert!(
            line.starts_with("--quiet --no-block --on-active="),
            "{line}"
        );
        assert!(
            line.ends_with("systemctl restart user@1000.service"),
            "{line}"
        );
        // The restart itself is systemd's, not this process's.
        assert_eq!(log(dir.path(), "systemctl"), "");
        for other in [1, 999, 1001] {
            assert!(RestartUserManager::validate_host(
                &proto::RestartUserManager { uid: other },
                &env
            )
            .is_err());
        }
        let mut root = env_in(dir.path());
        root.agent.as_mut().unwrap().uid = 0;
        assert!(
            RestartUserManager::validate_host(&proto::RestartUserManager { uid: 0 }, &root)
                .is_err()
        );
    }

    #[test]
    fn the_buildkit_database_is_moved_beside_itself_and_docker_restarted() {
        let dir = tempfile::tempdir().unwrap();
        let env = env_in(dir.path());
        fs::create_dir_all(env.docker_dir.join("buildkit")).unwrap();
        fs::write(env.docker_dir.join("buildkit/cache.db"), "x").unwrap();
        let done =
            MoveAsideBuildkitDb::run(&proto::MoveAsideBuildkitDb { force: true }, &env).unwrap();
        assert!(!env.docker_dir.join("buildkit").exists());
        let moved = PathBuf::from(&done.moved_to);
        assert_eq!(moved.parent().unwrap(), env.docker_dir);
        assert!(moved
            .file_name()
            .unwrap()
            .to_str()
            .unwrap()
            .starts_with("buildkit.bak-"));
        assert_eq!(fs::read_to_string(moved.join("cache.db")).unwrap(), "x");
        assert_eq!(
            log(dir.path(), "systemctl").trim(),
            "restart docker.service"
        );
    }

    #[test]
    fn a_missing_or_linked_buildkit_database_is_not_moved() {
        let dir = tempfile::tempdir().unwrap();
        let env = env_in(dir.path());
        fs::create_dir_all(&env.docker_dir).unwrap();
        assert!(
            MoveAsideBuildkitDb::run(&proto::MoveAsideBuildkitDb { force: true }, &env).is_err()
        );
        let elsewhere = dir.path().join("elsewhere");
        fs::create_dir_all(&elsewhere).unwrap();
        std::os::unix::fs::symlink(&elsewhere, env.docker_dir.join("buildkit")).unwrap();
        let err = MoveAsideBuildkitDb::run(&proto::MoveAsideBuildkitDb { force: true }, &env)
            .unwrap_err();
        assert_eq!(err.kind, FailureKind::Refused as i32, "{err:?}");
        assert!(elsewhere.exists());
        assert_eq!(log(dir.path(), "systemctl"), "");
    }

    #[test]
    fn each_dry_run_passes_over_a_scratch_host_and_changes_nothing() {
        let dir = tempfile::tempdir().unwrap();
        let env = env_in(dir.path());
        fs::create_dir_all(env.docker_dir.join("buildkit")).unwrap();
        docker_answering(&env.docker_socket, "200 OK", "[]");
        assert!(RestartDocker::dry_run(&RestartDocker::sample(), &env).is_ok());
        assert!(RestartUserManager::dry_run(&RestartUserManager::sample(), &env).is_ok());
        assert!(MoveAsideBuildkitDb::dry_run(&MoveAsideBuildkitDb::sample(), &env).is_ok());
        assert!(env.docker_dir.join("buildkit").exists());
        assert!(!log(dir.path(), "systemctl").contains("restart"));
        assert_eq!(log(dir.path(), "systemd-run"), "");
    }

    #[test]
    fn a_host_without_the_tools_skips_the_dry_run_as_unavailable() {
        use crate::catalogue::{registered, UNAVAILABLE_HERE};
        let dir = tempfile::tempdir().unwrap();
        let mut env = env_in(dir.path());
        env.systemctl = dir.path().join("no-systemctl");
        for skip in [
            (registered::<RestartDocker>().dry_run_sample)(&env).unwrap_err(),
            (registered::<RestartUserManager>().dry_run_sample)(&env).unwrap_err(),
            (registered::<MoveAsideBuildkitDb>().dry_run_sample)(&env).unwrap_err(),
        ] {
            assert!(skip.starts_with(UNAVAILABLE_HERE), "{skip}");
        }
    }
}
