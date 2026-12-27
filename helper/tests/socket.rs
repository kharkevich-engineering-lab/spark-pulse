//! The two units over their sockets, run as the test user. The peer check
//! compares against the test uid; the fork test uses a different uid only when
//! the suite runs as root.

use prost::Message;
use spark_pulse_helper::catalogue::Env;
use spark_pulse_helper::client::{call, call_length_only, call_raw};
use spark_pulse_helper::proto::{
    helper_reply::Outcome, helper_request::Action, FailureKind, Hello, HelperRequest, Ping,
    PollEvents, Unit, WriteKernelKnobs,
};
use spark_pulse_helper::server::{peer_allowed, Server, MAX_FRAME};
use std::os::unix::fs::{FileTypeExt, MetadataExt, PermissionsExt};
use std::path::PathBuf;
use std::sync::Arc;

use spark_pulse_helper::ebpf::cgroup::Resolver;
use spark_pulse_helper::ebpf::{oom, wall_clock, Loader, ProbeEnv, ProbeSet, RingSource};

struct Running {
    socket: PathBuf,
    vm: tempfile::TempDir,
    _dir: tempfile::TempDir,
}

fn me() -> u32 {
    unsafe { libc::geteuid() }
}

fn start(unit: Unit, agent_uid: u32) -> Running {
    start_with(unit, agent_uid, None)
}

fn start_with(unit: Unit, agent_uid: u32, probes: Option<Arc<ProbeSet>>) -> Running {
    let gid = if agent_uid == me() {
        spark_pulse_helper::server::primary_gid(agent_uid).unwrap()
    } else {
        unsafe { libc::getegid() }
    };
    let dir = tempfile::tempdir().unwrap();
    let vm = tempfile::tempdir().unwrap();
    for knob in ["drop_caches", "compact_memory"] {
        std::fs::write(vm.path().join(knob), "").unwrap();
    }
    let env = Env {
        vm_dir: vm.path().to_path_buf(),
        ..Env::default()
    };
    let mut server = Server::bind_with_group(unit, dir.path(), agent_uid, gid, env).unwrap();
    if let Some(probes) = probes {
        server = server.with_probes(probes);
    }
    let socket = server.socket_path().unwrap().to_path_buf();
    std::thread::spawn(move || server.run());
    Running {
        socket,
        vm,
        _dir: dir,
    }
}

fn request(action: Action) -> HelperRequest {
    HelperRequest {
        id: 7,
        action: Some(action),
    }
}

fn failure_kind(reply: spark_pulse_helper::proto::HelperReply) -> FailureKind {
    match reply.outcome {
        Some(Outcome::Failure(f)) => FailureKind::try_from(f.kind).unwrap(),
        other => panic!("expected a failure, got {other:?}"),
    }
}

fn knob(s: &Running, name: &str) -> String {
    std::fs::read_to_string(s.vm.path().join(name)).unwrap()
}

#[test]
fn serve_answers_hello_and_ping() {
    let s = start(Unit::Serve, me());
    let hello = call(&s.socket, &request(Action::Hello(Hello {})))
        .unwrap()
        .unwrap();
    assert_eq!(hello.id, 7);
    match hello.outcome {
        Some(Outcome::Hello(h)) => {
            assert_eq!(h.unit, Unit::Serve as i32);
            assert_eq!(h.protocol_version, spark_pulse_helper::PROTOCOL_VERSION);
            assert_eq!(h.helper_version, spark_pulse_helper::VERSION);
            // Always answered; a server with no probes reports none of them.
            assert!(h.capabilities.contains(&"events.poll".to_string()));
            assert!(!h
                .unavailable
                .iter()
                .any(|u| u.capability.starts_with("ebpf.")));
            assert!(h.capabilities.contains(&"protocol.ping".to_string()));
            assert!(!h
                .capabilities
                .contains(&"action.write_kernel_knobs".to_string()));
        }
        other => panic!("{other:?}"),
    }
    let pong = call(&s.socket, &request(Action::Ping(Ping {})))
        .unwrap()
        .unwrap();
    assert!(matches!(pong.outcome, Some(Outcome::Pong(_))));
    let events = call(
        &s.socket,
        &request(Action::PollEvents(PollEvents {
            after_cursor: 5,
            max: 10,
        })),
    )
    .unwrap()
    .unwrap();
    assert!(matches!(events.outcome, Some(Outcome::Events(e)) if e.next_cursor == 5));
}

#[test]
fn actions_answers_hello_ping_and_write_kernel_knobs() {
    let s = start(Unit::Actions, me());
    let hello = call(&s.socket, &request(Action::Hello(Hello {})))
        .unwrap()
        .unwrap();
    match hello.outcome {
        Some(Outcome::Hello(h)) => {
            assert_eq!(h.unit, Unit::Actions as i32);
            assert!(h
                .capabilities
                .contains(&"action.write_kernel_knobs".to_string()));
            assert!(!h.capabilities.contains(&"events.poll".to_string()));
        }
        other => panic!("{other:?}"),
    }
    assert!(call(&s.socket, &request(Action::Ping(Ping {})))
        .unwrap()
        .is_some());
    let written = call(
        &s.socket,
        &request(Action::WriteKernelKnobs(WriteKernelKnobs {
            drop_caches: 3,
            compact_memory: true,
        })),
    )
    .unwrap()
    .unwrap();
    match written.outcome {
        Some(Outcome::Knobs(k)) => assert!(k.drop_caches_written && k.compact_memory_written),
        other => panic!("{other:?}"),
    }
    assert_eq!(knob(&s, "drop_caches"), "3");
    assert_eq!(knob(&s, "compact_memory"), "1");
}

#[test]
fn serve_refuses_write_kernel_knobs_as_unsupported() {
    let s = start(Unit::Serve, me());
    let reply = call(
        &s.socket,
        &request(Action::WriteKernelKnobs(WriteKernelKnobs {
            drop_caches: 1,
            compact_memory: false,
        })),
    )
    .unwrap()
    .unwrap();
    assert_eq!(failure_kind(reply), FailureKind::Unsupported);
    assert_eq!(knob(&s, "drop_caches"), "");
}

#[test]
fn actions_refuses_poll_events_as_unsupported() {
    let s = start(Unit::Actions, me());
    let reply = call(
        &s.socket,
        &request(Action::PollEvents(PollEvents::default())),
    )
    .unwrap()
    .unwrap();
    assert_eq!(failure_kind(reply), FailureKind::Unsupported);
}

#[test]
fn an_invalid_write_kernel_knobs_is_invalid_argument() {
    let s = start(Unit::Actions, me());
    for bad in [
        WriteKernelKnobs {
            drop_caches: 9,
            compact_memory: false,
        },
        WriteKernelKnobs::default(),
    ] {
        let reply = call(&s.socket, &request(Action::WriteKernelKnobs(bad)))
            .unwrap()
            .unwrap();
        assert_eq!(failure_kind(reply), FailureKind::InvalidArgument);
    }
    assert_eq!(knob(&s, "drop_caches"), "");
}

#[test]
fn a_request_with_no_action_is_invalid_argument() {
    let s = start(Unit::Actions, me());
    let reply = call(
        &s.socket,
        &HelperRequest {
            id: 3,
            action: None,
        },
    )
    .unwrap()
    .unwrap();
    assert_eq!(reply.id, 3);
    assert_eq!(failure_kind(reply), FailureKind::InvalidArgument);
}

#[test]
fn unknown_fields_and_oneof_members_are_unsupported_with_the_requests_id() {
    let s = start(Unit::Actions, me());
    let valid = request(Action::Ping(Ping {}));
    let id = valid.id;

    // An unknown top-level field (number 99, varint 1).
    let mut unknown_field = valid.encode_to_vec();
    unknown_field.extend_from_slice(&[0x98, 0x06, 0x01]);
    // An unknown oneof member: field 9 as an empty message, under id 7.
    let unknown_member = vec![0x08, 0x07, 0x4a, 0x00];
    // An unknown field inside a known message (field 5, the knobs request).
    let nested = {
        let mut inner = WriteKernelKnobs {
            drop_caches: 1,
            compact_memory: false,
        }
        .encode_to_vec();
        inner.extend_from_slice(&[0x98, 0x06, 0x01]);
        let mut outer = vec![0x08, 0x09, 0x2a, inner.len() as u8];
        outer.extend(inner);
        outer
    };
    // A newer caller's field is not a malformed request: the helper says it is
    // too old (UNSUPPORTED) and names the request, so the caller can go
    // another way instead of reading a final refusal.
    for (body, want_id) in [(unknown_field, id), (unknown_member, 7), (nested, 9)] {
        let reply = call_raw(&s.socket, &body).unwrap().unwrap();
        assert_eq!(reply.id, want_id, "{body:?}");
        assert_eq!(failure_kind(reply), FailureKind::Unsupported, "{body:?}");
    }
    let reply = call_raw(&s.socket, &[0xff, 0xff, 0xff]).unwrap().unwrap();
    assert_eq!(failure_kind(reply), FailureKind::InvalidArgument);
    assert_eq!(knob(&s, "drop_caches"), "");
    // The server is still up.
    assert!(call(&s.socket, &request(Action::Ping(Ping {})))
        .unwrap()
        .is_some());
}

#[test]
fn an_oversize_frame_is_invalid_argument_and_unread() {
    let s = start(Unit::Actions, me());
    let reply = call_length_only(&s.socket, (MAX_FRAME + 1) as u32)
        .unwrap()
        .unwrap();
    assert_eq!(failure_kind(reply), FailureKind::InvalidArgument);
    assert!(call(&s.socket, &request(Action::Ping(Ping {})))
        .unwrap()
        .is_some());
}

#[test]
fn the_socket_is_0660_and_owned_by_the_agents_group() {
    let s = start(Unit::Actions, me());
    let meta = std::fs::metadata(&s.socket).unwrap();
    assert!(meta.file_type().is_socket());
    assert_eq!(meta.permissions().mode() & 0o7777, 0o660);
    assert_eq!(
        meta.gid(),
        spark_pulse_helper::server::primary_gid(me()).unwrap()
    );
    assert_eq!(meta.uid(), me());
}

#[test]
fn the_comparison_is_exact() {
    assert!(peer_allowed(1000, 1000));
    assert!(!peer_allowed(0, 1000), "root is not the agent");
    assert!(!peer_allowed(1001, 1000));
}

#[test]
fn a_foreign_caller_is_closed_with_no_reply() {
    // The configured agent uid is not ours, so this process is a foreign caller.
    let s = start(Unit::Actions, me().wrapping_add(1));
    assert!(matches!(
        call(&s.socket, &request(Action::Ping(Ping {}))),
        Ok(None)
    ));
}

fn run_dir() -> PathBuf {
    PathBuf::from(if cfg!(target_os = "macos") {
        "/var/run"
    } else {
        "/run"
    })
}

#[test]
fn each_units_runtime_directory_is_its_own() {
    use spark_pulse_helper::server::{default_runtime_dir, socket_name};
    assert_ne!(
        default_runtime_dir(Unit::Serve),
        default_runtime_dir(Unit::Actions)
    );
    assert_eq!(
        default_runtime_dir(Unit::Serve).join(socket_name(Unit::Serve)),
        run_dir().join("spark-pulse-helper/helper.sock")
    );
    assert_eq!(
        default_runtime_dir(Unit::Actions).join(socket_name(Unit::Actions)),
        run_dir().join("spark-pulse-actions/actions.sock")
    );
    // Removing one socket (what stopping a unit does to its directory) leaves
    // the other answering.
    let serve = start(Unit::Serve, me());
    let actions = start(Unit::Actions, me());
    std::fs::remove_file(&serve.socket).unwrap();
    assert!(call(&actions.socket, &request(Action::Ping(Ping {})))
        .unwrap()
        .is_some());
}

#[test]
fn a_connection_from_a_forked_process_with_another_uid_is_closed() {
    // Only meaningful as root, which can drop to another uid.
    if me() != 0 {
        return;
    }
    let s = start(Unit::Actions, 0);
    let pid = unsafe { libc::fork() };
    if pid == 0 {
        unsafe { libc::setuid(65534) };
        let closed = matches!(call(&s.socket, &request(Action::Ping(Ping {}))), Ok(None));
        unsafe { libc::_exit(if closed { 0 } else { 1 }) };
    }
    let mut status = 0;
    unsafe { libc::waitpid(pid, &mut status, 0) };
    assert_eq!(status, 0, "the other uid was not closed without a reply");
    // The same socket still answers the right uid.
    assert!(matches!(
        call(&s.socket, &request(Action::Ping(Ping {}))),
        Ok(Some(_))
    ));
}

#[test]
fn a_failure_after_drop_caches_says_it_was_written() {
    let dir = tempfile::tempdir().unwrap();
    let vm = tempfile::tempdir().unwrap();
    std::fs::write(vm.path().join("drop_caches"), "").unwrap();
    // A directory cannot be opened for writing: compact_memory fails.
    std::fs::create_dir(vm.path().join("compact_memory")).unwrap();
    let env = Env {
        vm_dir: vm.path().to_path_buf(),
        ..Env::default()
    };
    let gid = spark_pulse_helper::server::primary_gid(me()).unwrap();
    let server = Server::bind_with_group(Unit::Actions, dir.path(), me(), gid, env).unwrap();
    let socket = server.socket_path().unwrap().to_path_buf();
    std::thread::spawn(move || server.run());
    let reply = call(
        &socket,
        &request(Action::WriteKernelKnobs(WriteKernelKnobs {
            drop_caches: 1,
            compact_memory: true,
        })),
    )
    .unwrap()
    .unwrap();
    match reply.outcome {
        Some(Outcome::Failure(f)) => {
            assert_eq!(f.kind, FailureKind::Failed as i32);
            assert!(
                f.detail.contains("drop_caches was already written"),
                "{}",
                f.detail
            );
        }
        other => panic!("{other:?}"),
    }
    assert_eq!(
        std::fs::read_to_string(vm.path().join("drop_caches")).unwrap(),
        "1"
    );
}

#[test]
fn the_self_bind_refuses_a_group_it_cannot_give_and_leaves_no_socket() {
    if me() == 0 {
        return; // root can chown to any group
    }
    let dir = tempfile::tempdir().unwrap();
    // gid 0 is not one of ours.
    let result = Server::bind_with_group(Unit::Actions, dir.path(), me(), 0, Env::default());
    assert!(result.is_err());
    assert!(!dir.path().join("actions.sock").exists());
}

#[test]
fn from_activation_refuses_when_not_activated() {
    // LISTEN_PID is not this process.
    let result = Server::from_activation(Unit::Serve, me(), Env::default());
    assert!(result.is_err());
}

#[test]
fn the_client_waits_longer_than_the_slowest_action() {
    use spark_pulse_helper::{catalogue, client};
    assert!(client::read_timeout() > catalogue::longest_timeout());
    assert!(catalogue::longest_timeout() > std::time::Duration::ZERO);
}

#[test]
fn a_server_that_closes_before_reading_is_closed_without_a_reply_not_an_error() {
    use spark_pulse_helper::client::call_raw;
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("closing.sock");
    let listener = std::os::unix::net::UnixListener::bind(&path).unwrap();
    std::thread::spawn(move || {
        // Accept and close at once, reading nothing.
        while let Ok((stream, _)) = listener.accept() {
            drop(stream);
        }
    });
    // A body larger than the socket buffer, so a write after the close fails
    // with a broken pipe rather than being absorbed.
    let big = vec![0u8; 4 << 20];
    for _ in 0..20 {
        assert!(call_raw(&path, &big).unwrap().is_none());
    }
}

// ── eBPF (#255) ──────────────────────────────────────────────────────────────

/// A host with BTF, both capabilities and the tracepoint, in a scratch tree.
fn ebpf_host(btf: bool) -> (tempfile::TempDir, ProbeEnv) {
    let dir = tempfile::tempdir().unwrap();
    if btf {
        std::fs::write(dir.path().join("vmlinux"), b"BTF").unwrap();
    }
    let caps: u64 = (1 << 38) | (1 << 39);
    std::fs::write(dir.path().join("status"), format!("CapEff:\t{caps:016x}\n")).unwrap();
    let tp = dir.path().join("tracing/events/oom/mark_victim");
    std::fs::create_dir_all(&tp).unwrap();
    std::fs::write(
        tp.join("format"),
        "\tfield:int pid;\toffset:8;\tsize:4;\tsigned:1;\n\tfield:char comm[16];\toffset:12;\tsize:16;\tsigned:1;\n",
    )
    .unwrap();
    let env = ProbeEnv {
        btf: dir.path().join("vmlinux"),
        tracefs: vec![dir.path().join("tracing")],
        proc_status: dir.path().join("status"),
        infiniband: dir.path().join("infiniband"),
        page_size: 4096,
    };
    (dir, env)
}

struct OneKill(Vec<Vec<u8>>);

impl RingSource for OneKill {
    fn next_record(&mut self) -> Option<Vec<u8>> {
        self.0.pop()
    }
}

struct Scripted(Vec<Vec<u8>>);

impl Loader for Scripted {
    fn load_oom(
        &self,
        _: Option<&spark_pulse_helper::ebpf::btf::VictimOffsets>,
    ) -> Result<Box<dyn RingSource>, String> {
        Ok(Box::new(OneKill(self.0.clone())))
    }
}

fn kill_record(trigger: u32, victim: i32, comm: &str) -> Vec<u8> {
    let mut record = spark_pulse_ebpf_common::OomRecord::zeroed();
    record.kind = spark_pulse_ebpf_common::KIND_RECORD;
    record.ktime_ns = 1;
    record.tgid = trigger;
    record.tid = trigger;
    record.data[8..12].copy_from_slice(&victim.to_le_bytes());
    record.data[12..12 + comm.len()].copy_from_slice(comm.as_bytes());
    record.as_bytes().to_vec()
}

fn probes_for(btf: bool, records: Vec<Vec<u8>>) -> (tempfile::TempDir, Arc<ProbeSet>) {
    let (dir, env) = ebpf_host(btf);
    let set = ProbeSet::attach(&[Box::new(oom::OomProbe)], &env, &Scripted(records), 200);
    (dir, set)
}

#[test]
fn a_kernel_without_btf_is_reported_unavailable_and_nothing_else_changes() {
    let (_dir, set) = probes_for(false, vec![]);
    let s = start_with(Unit::Serve, me(), Some(set));
    let hello = call(&s.socket, &request(Action::Hello(Hello {})))
        .unwrap()
        .unwrap();
    let Some(Outcome::Hello(h)) = hello.outcome else {
        panic!("{hello:?}")
    };
    let reason = h
        .unavailable
        .iter()
        .find(|u| u.capability == "ebpf.oom")
        .map(|u| u.reason.clone())
        .expect("ebpf.oom is reported");
    assert!(reason.contains("no BTF"), "{reason}");
    assert!(!h.capabilities.contains(&"ebpf.oom".to_string()));
    // The rest of the unit answers as before.
    assert!(h.capabilities.contains(&"events.poll".to_string()));
    assert!(h.capabilities.contains(&"protocol.ping".to_string()));
    let events = call(
        &s.socket,
        &request(Action::PollEvents(PollEvents::default())),
    )
    .unwrap()
    .unwrap();
    assert!(matches!(events.outcome, Some(Outcome::Events(e)) if e.events.is_empty()));
}

#[test]
fn an_attached_probe_is_a_capability_and_its_kill_is_served_by_poll_events() {
    let (dir, set) = probes_for(true, vec![kill_record(777, 4242, "python3")]);
    let s = start_with(Unit::Serve, me(), Some(set.clone()));
    let hello = call(&s.socket, &request(Action::Hello(Hello {})))
        .unwrap()
        .unwrap();
    let Some(Outcome::Hello(h)) = hello.outcome else {
        panic!("{hello:?}")
    };
    assert!(h.capabilities.contains(&"ebpf.oom".to_string()));
    assert!(!h.unavailable.iter().any(|u| u.capability == "ebpf.oom"));
    // The drain thread is not running in a test: drive one pass.
    let mut resolver = Resolver::new(dir.path().join("cg"), dir.path().join("proc"));
    set.drain_once(&mut resolver, wall_clock());
    let events = call(
        &s.socket,
        &request(Action::PollEvents(PollEvents {
            after_cursor: 0,
            max: 10,
        })),
    )
    .unwrap()
    .unwrap();
    let Some(Outcome::Events(e)) = events.outcome else {
        panic!("{events:?}")
    };
    assert_eq!(e.events.len(), 1);
    let kill = &e.events[0];
    assert_eq!((kill.kind.as_str(), kill.pid), ("mem.oom_kill", 4242));
    assert_eq!(kill.comm, "python3");
    assert_eq!(kill.seq, 1);
    assert_eq!(e.next_cursor, 1);
    assert!(e.epoch > 0);
}

// ── Reclaim and compaction stalls (#256) ─────────────────────────────────────

use spark_pulse_helper::ebpf::reclaim::{self, HistCell, StallSource};
use spark_pulse_helper::proto::ReadStallSummaries;

/// A host that also has the vmscan and compaction tracepoints.
fn stall_host() -> (tempfile::TempDir, ProbeEnv) {
    let (dir, env) = ebpf_host(true);
    for (category, name) in [reclaim::RECLAIM_BEGIN, reclaim::RECLAIM_END] {
        let d = dir.path().join("tracing/events").join(category).join(name);
        std::fs::create_dir_all(&d).unwrap();
        std::fs::write(
            d.join("format"),
            "\tfield:int order;\toffset:8;\tsize:4;\tsigned:1;\n",
        )
        .unwrap();
    }
    (dir, env)
}

struct Stalls(Vec<HistCell>);

impl RingSource for Stalls {
    fn next_record(&mut self) -> Option<Vec<u8>> {
        None
    }
}

impl StallSource for Stalls {
    fn set_threshold_ns(&mut self, _: u64) -> Result<(), String> {
        Ok(())
    }

    fn take_histograms(&mut self) -> Vec<HistCell> {
        std::mem::take(&mut self.0)
    }
}

struct StallLoader(Vec<HistCell>);

impl Loader for StallLoader {
    fn load_oom(
        &self,
        _: Option<&spark_pulse_helper::ebpf::btf::VictimOffsets>,
    ) -> Result<Box<dyn RingSource>, String> {
        Err("not under test".to_string())
    }

    fn load_reclaim(&self, _: &reclaim::Plan) -> Result<Box<dyn StallSource>, String> {
        Ok(Box::new(Stalls(self.0.clone())))
    }
}

fn read_stalls(s: &Running, stall_event_ms: u32) -> spark_pulse_helper::proto::StallSummaries {
    let reply = call(
        &s.socket,
        &request(Action::ReadStallSummaries(ReadStallSummaries {
            stall_event_ms,
        })),
    )
    .unwrap()
    .unwrap();
    match reply.outcome {
        Some(Outcome::Stalls(stalls)) => stalls,
        other => panic!("{other:?}"),
    }
}

fn reclaim_set(env: &ProbeEnv, cells: Vec<HistCell>) -> Arc<ProbeSet> {
    let probes: Vec<Box<dyn spark_pulse_helper::ebpf::Probe>> =
        vec![Box::new(reclaim::ReclaimProbe {
            shared: reclaim::StallShared::new(),
        })];
    ProbeSet::attach(&probes, env, &StallLoader(cells), 200)
}

#[test]
fn a_helper_without_the_reclaim_probe_answers_no_summaries_and_the_reason() {
    // The probe is not attached: no BTF.
    let (_dir, env) = ebpf_host(false);
    let s = start_with(Unit::Serve, me(), Some(reclaim_set(&env, vec![])));
    let answer = read_stalls(&s, 0);
    assert!(answer.summaries.is_empty());
    assert!(
        answer.unavailable.contains("no BTF"),
        "{}",
        answer.unavailable
    );
    assert_eq!(answer.window_seconds, 0);
    // A set that has no such probe says so rather than answering zero.
    let none = start_with(Unit::Serve, me(), None);
    assert!(read_stalls(&none, 0).unavailable.contains("ebpf.reclaim"));
}

#[test]
fn an_attached_probe_answers_its_summaries_per_container_and_an_idle_node_none() {
    let (dir, env) = stall_host();
    let id = "a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6e7f8a9b0c1d2e3f4a5b6c7d8e9f0a1b2";
    let scope = dir
        .path()
        .join("cg/system.slice")
        .join(format!("docker-{id}.scope"));
    std::fs::create_dir_all(&scope).unwrap();
    let cgroup = std::fs::metadata(&scope).unwrap().ino();
    let cells = vec![
        HistCell {
            cgroup_id: cgroup,
            kind: spark_pulse_ebpf_common::STALL_RECLAIM,
            bucket: 12,
            value: 3,
        },
        HistCell {
            cgroup_id: cgroup,
            kind: spark_pulse_ebpf_common::STALL_RECLAIM,
            bucket: spark_pulse_ebpf_common::BUCKET_TOTAL_NS,
            value: 9_000_000,
        },
    ];
    let set = reclaim_set(&env, cells);
    let s = start_with(Unit::Serve, me(), Some(set.clone()));
    // Attached, nothing read yet: an empty answer that is not an unavailable one.
    let before = read_stalls(&s, 0);
    assert!(before.summaries.is_empty() && before.unavailable.is_empty());
    let mut resolver = Resolver::new(dir.path().join("cg"), dir.path().join("proc"));
    set.drain_once(&mut resolver, wall_clock());
    let after = read_stalls(&s, 250);
    assert!(after.unavailable.is_empty());
    assert_eq!(after.window_seconds, 60);
    assert_eq!(after.summaries.len(), 1);
    let one = &after.summaries[0];
    assert_eq!(
        (one.container_id.as_str(), one.kind.as_str()),
        (id, "reclaim")
    );
    assert_eq!((one.count, one.total_ns), (3, 9_000_000));
    assert_eq!(one.buckets[12], 3);
    assert_eq!(one.buckets.len(), 32);
    // The action is the serve unit's: the one that writes refuses it.
    let actions = start(Unit::Actions, me());
    let refused = call(
        &actions.socket,
        &request(Action::ReadStallSummaries(ReadStallSummaries::default())),
    )
    .unwrap()
    .unwrap();
    assert!(
        matches!(refused.outcome, Some(Outcome::Failure(f)) if f.kind == FailureKind::Unsupported as i32)
    );
}

#[test]
fn a_probe_that_does_not_apply_is_absent_from_hello_not_listed_as_a_fault() {
    use spark_pulse_helper::ebpf::rdma::RdmaProbe;
    // Capabilities and BTF are there, the node has no RoCE links.
    let (_dir, env) = ebpf_host(true);
    let probes: Vec<Box<dyn spark_pulse_helper::ebpf::Probe>> = vec![Box::new(RdmaProbe)];
    let set = ProbeSet::attach(&probes, &env, &StallLoader(vec![]), 200);
    assert!(set.report()[0]
        .1
        .clone()
        .unwrap_err()
        .starts_with("not applicable:"));
    let s = start_with(Unit::Serve, me(), Some(set));
    let hello = call(&s.socket, &request(Action::Hello(Hello {})))
        .unwrap()
        .unwrap();
    let Some(Outcome::Hello(h)) = hello.outcome else {
        panic!("{hello:?}")
    };
    assert!(!h.unavailable.iter().any(|u| u.capability == "ebpf.rdma"));
    assert!(!h.capabilities.contains(&"ebpf.rdma".to_string()));
    // A fault still is one: without BTF the oom probe says why.
    let (_dir2, set2) = probes_for(false, vec![]);
    let s2 = start_with(Unit::Serve, me(), Some(set2));
    let hello = call(&s2.socket, &request(Action::Hello(Hello {})))
        .unwrap()
        .unwrap();
    let Some(Outcome::Hello(h)) = hello.outcome else {
        panic!("{hello:?}")
    };
    assert!(h.unavailable.iter().any(|u| u.capability == "ebpf.oom"));
}

#[test]
fn a_helper_that_is_restarting_takes_no_new_action_but_still_answers_reads() {
    let gid = spark_pulse_helper::server::primary_gid(me()).unwrap();
    let dir = tempfile::tempdir().unwrap();
    let vm = tempfile::tempdir().unwrap();
    for knob in ["drop_caches", "compact_memory"] {
        std::fs::write(vm.path().join(knob), "").unwrap();
    }
    let env = Env {
        vm_dir: vm.path().to_path_buf(),
        ..Env::default()
    };
    let draining = env.draining.clone();
    let server = Server::bind_with_group(Unit::Actions, dir.path(), me(), gid, env).unwrap();
    let socket = server.socket_path().unwrap().to_path_buf();
    std::thread::spawn(move || server.run());
    let write = || {
        call(
            &socket,
            &request(Action::WriteKernelKnobs(WriteKernelKnobs {
                drop_caches: 3,
                compact_memory: false,
            })),
        )
        .unwrap()
        .unwrap()
    };
    assert!(matches!(write().outcome, Some(Outcome::Knobs(_))));
    draining.store(true, std::sync::atomic::Ordering::SeqCst);
    assert_eq!(failure_kind(write()), FailureKind::Refused);
    // A Hello is not an action: the client's probe still gets its answer.
    let hello = call(&socket, &request(Action::Hello(Hello {})))
        .unwrap()
        .unwrap();
    assert!(matches!(hello.outcome, Some(Outcome::Hello(_))));
}

#[test]
fn a_request_waits_for_its_own_actions_time_and_plumbing_for_the_longest() {
    use spark_pulse_helper::client::{read_timeout, read_timeout_for};
    let encode = |a| request(a).encode_to_vec();
    let linger = read_timeout_for(&encode(Action::EnableLinger(Default::default())));
    let kernel = read_timeout_for(&encode(Action::SetKernelCmdlineSnippet(Default::default())));
    assert!(linger < kernel && kernel <= read_timeout());
    assert_eq!(
        read_timeout_for(&encode(Action::Hello(Hello {}))),
        read_timeout()
    );
    assert_eq!(read_timeout_for(b"\xff\xff"), read_timeout());
}
