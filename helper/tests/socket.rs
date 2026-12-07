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

struct Running {
    socket: PathBuf,
    vm: tempfile::TempDir,
    _dir: tempfile::TempDir,
}

fn me() -> u32 {
    unsafe { libc::geteuid() }
}

fn start(unit: Unit, agent_uid: u32) -> Running {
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
    let server = Server::bind_with_group(unit, dir.path(), agent_uid, gid, env).unwrap();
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
            // Answered, but reported unavailable until a probe registers.
            assert!(!h.capabilities.contains(&"events.poll".to_string()));
            assert!(h
                .unavailable
                .iter()
                .any(|u| u.capability == "events.poll" && u.reason == "no probes registered"));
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
fn unknown_fields_and_oneof_members_are_invalid_argument() {
    let s = start(Unit::Actions, me());
    let valid = request(Action::Ping(Ping {})).encode_to_vec();

    // An unknown top-level field (number 99, varint 1).
    let mut unknown_field = valid.clone();
    unknown_field.extend_from_slice(&[0x98, 0x06, 0x01]);
    // An unknown oneof member: field 9 as an empty message.
    let unknown_member = vec![0x08, 0x07, 0x4a, 0x00];
    // An unknown field inside a known message (field 5, the knobs request).
    let nested = {
        let mut inner = WriteKernelKnobs {
            drop_caches: 1,
            compact_memory: false,
        }
        .encode_to_vec();
        inner.extend_from_slice(&[0x98, 0x06, 0x01]);
        let mut outer = vec![0x2a, inner.len() as u8];
        outer.extend(inner);
        outer
    };
    for body in [
        unknown_field,
        unknown_member,
        nested,
        vec![0xff, 0xff, 0xff],
    ] {
        let reply = call_raw(&s.socket, &body).unwrap().unwrap();
        assert_eq!(
            failure_kind(reply),
            FailureKind::InvalidArgument,
            "{body:?}"
        );
    }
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

#[test]
fn each_units_runtime_directory_is_its_own() {
    use spark_pulse_helper::server::{default_runtime_dir, socket_name};
    assert_ne!(
        default_runtime_dir(Unit::Serve),
        default_runtime_dir(Unit::Actions)
    );
    assert_eq!(
        default_runtime_dir(Unit::Serve).join(socket_name(Unit::Serve)),
        PathBuf::from("/run/spark-pulse-helper/helper.sock")
    );
    assert_eq!(
        default_runtime_dir(Unit::Actions).join(socket_name(Unit::Actions)),
        PathBuf::from("/run/spark-pulse-actions/actions.sock")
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
