//! Compact this node's free memory before a run starts.
//!
//! After days of use a node's free memory is mostly small fragments, and a
//! launch that wants large contiguous mappings can fail with gigabytes "free".
//! Dropping the page cache and asking the kernel to compact folds them back.
//! The two writes are `echo 3 > /proc/sys/vm/drop_caches` and
//! `echo 1 > /proc/sys/vm/compact_memory`, which need root; the agent does not
//! run as root, so each goes through `sudo -n /usr/bin/tee <fixed path>` with
//! the value on stdin. The sudoers drop-in the installer writes names exactly
//! those two argvs, so the rule cannot become "write any file as root".
//!
//! Since #259 the helper's `actions` unit does those two writes when it is
//! running (`WriteKernelKnobs`), and the sudo path below is the fallback for a
//! node without one, kept until every node has it (#301).
//!
//! A Mac has no such knobs and no sudo rule: its helper's `PurgeCaches` drops the
//! file cache, and there is nothing to compact (#532).
//!
//! Nothing here fails the operation: the caller wants the numbers and a reason,
//! never an error, because a refused compaction must not stop a deploy.

use std::fs;
use std::process::Command;
use std::time::Duration;

use prost::Message;
use spark_pulse_helper::proto as hp;

use crate::proto::{BuddyInfo, CompactMemory, InvokeHelper, MemoryCompaction};

use super::bounded;
use super::helper::{self, Paths};
use super::stats::{buddy_blocks, page_size};

const DROP_CACHES: &str = "/proc/sys/vm/drop_caches";
const COMPACT_MEMORY: &str = "/proc/sys/vm/compact_memory";
const TEE: &str = "/usr/bin/tee";

/// `MemoryCompaction.via`.
pub const VIA_HELPER: &str = "helper";
pub const VIA_SUDO: &str = "sudo";
pub const VIA_NONE: &str = "none";
/// The helper took the request and never answered: it may have written.
pub const VIA_UNKNOWN: &str = "unknown";

/// Compaction walks every zone and can take seconds on a node holding 100 GiB.
const WRITE_TIMEOUT: Duration = Duration::from_secs(60);

/// What one privileged write came to.
#[derive(Debug, PartialEq, Eq)]
pub(crate) enum Write {
    Done,
    /// sudo refused: the node has no rule for this command.
    NoSudoRule,
    Failed(String),
}

/// Classify a failed `sudo -n tee` from what it printed.
pub(crate) fn classify_failure(stderr: &str) -> Write {
    let lowered = stderr.to_lowercase();
    if lowered.contains("a password is required")
        || lowered.contains("not allowed to execute")
        || lowered.contains("may not run sudo")
        || lowered.contains("no tty present")
    {
        return Write::NoSudoRule;
    }
    let text = stderr.trim();
    Write::Failed(if text.is_empty() {
        "the write failed".to_string()
    } else {
        text.to_string()
    })
}

fn read_buddy() -> Option<BuddyInfo> {
    let text = fs::read_to_string("/proc/buddyinfo").ok()?;
    Some(BuddyInfo {
        page_size_bytes: page_size(),
        free_blocks: buddy_blocks(&text),
    })
}

/// `echo <value> | sudo -n /usr/bin/tee <path> > /dev/null`, bounded. The shell
/// line is built from constants only, so nothing a caller sent reaches it.
fn privileged_write(value: &str, path: &str) -> Write {
    let line = format!("echo {value} | sudo -n {TEE} {path} > /dev/null");
    let mut command = Command::new("sh");
    command.arg("-c").arg(line);
    let output = match bounded::run(command, WRITE_TIMEOUT) {
        Ok(output) => output,
        Err(error) => return Write::Failed(format!("could not run sudo ({error})")),
    };
    if output.timed_out() {
        return Write::Failed(format!("timed out after {}s", WRITE_TIMEOUT.as_secs()));
    }
    if output.status.map(|s| s.success()).unwrap_or(false) {
        return Write::Done;
    }
    classify_failure(&String::from_utf8_lossy(&output.stderr))
}

/// What a write that the sudoers drop-in does not allow says. The control
/// plane reads it to name the remedy (`compaction.py`): changing it changes
/// that, and `the_words_the_control_plane_reads_are_pinned` says so.
pub const SUDO_RULE_MISSING: &str = "sudo rule missing";

fn describe(what: &str, outcome: &Write) -> Option<String> {
    match outcome {
        Write::Done => None,
        Write::NoSudoRule => Some(format!(
            "{what}: {SUDO_RULE_MISSING}; reinstall the agent to add it"
        )),
        Write::Failed(reason) => Some(format!("{what}: {reason}")),
    }
}

/// The helper's `actions` unit, when it is there to ask: `RUNNING` by a
/// `Hello`, the same reading the status uses, so a stopped, refusing or
/// wrong-protocol unit is simply not the path.
fn helper_running(paths: &Paths) -> bool {
    use crate::proto::unit_status::State;
    let status = helper::probe(paths, hp::Unit::Actions);
    State::try_from(status.state).ok() == Some(State::Running)
}

/// What the helper's `WriteKernelKnobs` came to.
enum ViaHelper {
    Written(hp::KnobsWritten),
    /// The unit refused on policy (`REFUSED`): final. The helper is the
    /// authority on who may write, so sudo is not tried behind its back.
    Refused(String),
    /// The unit took the request and went quiet: the write may have happened,
    /// so nothing is claimed either way.
    Silent(String),
    /// The helper could not do the write (unreachable, an action or protocol it
    /// does not know, a failure that is not a refusal, or it wrote nothing):
    /// nothing was done, so sudo may be tried. The words travel with it.
    Unavailable(String),
}

impl ViaHelper {
    /// A request that did not come back with a reply: written and unanswered
    /// is unknown, not written and not failed; anything else never reached it.
    fn from_error(error: &super::OpError) -> Self {
        match error.kind.as_str() {
            kind if helper::is_unavailable(kind) => {
                ViaHelper::Unavailable(format!("helper: {}", error.message))
            }
            helper::TIMEOUT => ViaHelper::Silent(format!("helper: {}", error.message)),
            _ => ViaHelper::Unavailable(format!("helper: {}", error.message)),
        }
    }
}

/// Ask the `actions` unit for one action: what it answered, or why not.
fn ask_actions(
    paths: &Paths,
    action: hp::helper_request::Action,
) -> Result<hp::helper_reply::Outcome, ViaHelper> {
    let request = hp::HelperRequest {
        id: 1,
        action: Some(action),
    }
    .encode_to_vec();
    let invoke = InvokeHelper {
        unit: hp::Unit::Actions as i32,
        request,
    };
    let answer = helper::invoke(paths, &invoke).map_err(|e| ViaHelper::from_error(&e))?;
    match hp::HelperReply::decode(answer.reply.as_slice()).map(|reply| reply.outcome) {
        Ok(Some(hp::helper_reply::Outcome::Failure(failure))) => {
            Err(if failure.kind == hp::FailureKind::Refused as i32 {
                ViaHelper::Refused(format!("helper refused: {}", failure.detail))
            } else {
                ViaHelper::Unavailable(format!("helper: {}", failure.detail))
            })
        }
        Ok(Some(outcome)) => Ok(outcome),
        _ => Err(not_understood()),
    }
}

/// A Mac's GPU clock and its maximum, in MHz, or why the helper gave none.
#[cfg_attr(not(target_os = "macos"), allow(dead_code))]
pub(crate) fn gpu_clock(paths: &Paths) -> Result<(Option<u32>, Option<u32>), String> {
    let asked = hp::helper_request::Action::SamplePowermetrics(hp::SamplePowermetrics {});
    match ask_actions(paths, asked) {
        Ok(hp::helper_reply::Outcome::PowermetricsSample(s)) => Ok((s.gpu_mhz, s.gpu_max_mhz)),
        Ok(_) => Err("helper: an answer this agent does not understand".into()),
        Err(ViaHelper::Refused(why) | ViaHelper::Silent(why) | ViaHelper::Unavailable(why)) => {
            Err(why)
        }
        Err(ViaHelper::Written(_)) => Err("helper: an answer to something else".into()),
    }
}

fn not_understood() -> ViaHelper {
    ViaHelper::Unavailable("helper: an answer this agent does not understand".into())
}

fn write_via_helper(paths: &Paths, drop_caches: u32, compact_memory: bool) -> ViaHelper {
    let knobs = hp::WriteKernelKnobs {
        drop_caches,
        compact_memory,
    };
    match ask_actions(paths, hp::helper_request::Action::WriteKernelKnobs(knobs)) {
        Ok(hp::helper_reply::Outcome::Knobs(written)) => ViaHelper::Written(written),
        Ok(_) => not_understood(),
        Err(why) => why,
    }
}

/// A Mac's answer: `purge`, through the helper or not at all.
fn purge(request: &CompactMemory, paths: &Paths) -> MemoryCompaction {
    let answer = |dropped_caches: bool, via: &str, detail: String| MemoryCompaction {
        dropped_caches,
        via: via.to_string(),
        detail,
        ..Default::default()
    };
    if !request.drop_caches {
        return answer(false, VIA_NONE, "macOS compacts its own memory".into());
    }
    if !helper_running(paths) {
        let why = "only the privileged helper can drop a Mac's file cache, and it is not running";
        return answer(false, VIA_NONE, why.into());
    }
    let purge = hp::helper_request::Action::PurgeCaches(hp::PurgeCaches {});
    match ask_actions(paths, purge) {
        Ok(hp::helper_reply::Outcome::CachesPurged(_)) => answer(true, VIA_HELPER, String::new()),
        Err(ViaHelper::Silent(detail)) => answer(
            false,
            VIA_UNKNOWN,
            format!("{detail}; the cache may have been dropped"),
        ),
        Err(ViaHelper::Refused(detail) | ViaHelper::Unavailable(detail)) => {
            answer(false, VIA_NONE, detail)
        }
        Ok(_) | Err(ViaHelper::Written(_)) => answer(
            false,
            VIA_NONE,
            "helper: an answer this agent does not understand".into(),
        ),
    }
}

/// Drop the caches and compact, through the helper when its `actions` unit is
/// running, else through the sudo drop-in, else not at all (#259). `via` on the
/// answer says which; the sudo path is the one this function used to be, kept
/// whole until every node runs the helper (#301).
pub fn compact(request: &CompactMemory, paths: &Paths) -> MemoryCompaction {
    if cfg!(target_os = "macos") {
        return purge(request, paths);
    }
    compact_with(request, paths, &privileged_write)
}

/// [`compact`] with the sudo writer passed in, so a test never runs `sudo`.
fn compact_with(
    request: &CompactMemory,
    paths: &Paths,
    sudo_write: &dyn Fn(&str, &str) -> Write,
) -> MemoryCompaction {
    let before = read_buddy();
    // SAFETY: sync takes no arguments and has no preconditions.
    unsafe { libc::sync() };

    let want_compaction = !request.skip_compaction;
    let mut helper_note: Option<String> = None;
    if (request.drop_caches || want_compaction) && helper_running(paths) {
        match write_via_helper(
            paths,
            if request.drop_caches { 3 } else { 0 },
            want_compaction,
        ) {
            ViaHelper::Written(written) => {
                let dropped = request.drop_caches && written.drop_caches_written;
                let compacted = want_compaction && written.compact_memory_written;
                if dropped || compacted {
                    let mut notes = Vec::new();
                    if request.drop_caches && !written.drop_caches_written {
                        notes.push("drop_caches: the helper did not write it");
                    }
                    if want_compaction && !written.compact_memory_written {
                        notes.push("compact_memory: the helper did not write it");
                    }
                    return MemoryCompaction {
                        before,
                        after: read_buddy(),
                        dropped_caches: dropped,
                        compacted,
                        detail: notes.join("; "),
                        via: VIA_HELPER.to_string(),
                    };
                }
                // It answered and wrote nothing: it could not do the write,
                // which is not a refusal, so sudo is tried.
                helper_note = Some("helper: it did not write either knob".to_string());
            }
            ViaHelper::Refused(detail) => {
                return MemoryCompaction {
                    before,
                    after: read_buddy(),
                    dropped_caches: false,
                    compacted: false,
                    detail,
                    // An explicit refusal: nothing was written, and it is final.
                    via: VIA_NONE.to_string(),
                };
            }
            ViaHelper::Silent(detail) => {
                return MemoryCompaction {
                    before,
                    after: read_buddy(),
                    dropped_caches: false,
                    compacted: false,
                    detail: format!("{detail}; the write may have happened"),
                    via: VIA_UNKNOWN.to_string(),
                };
            }
            ViaHelper::Unavailable(why) => helper_note = Some(why),
        }
    }
    let mut result = compact_via_sudo(request, before, sudo_write);
    // When sudo wrote nothing either, the helper's reason is part of why.
    if let Some(why) = helper_note {
        if result.via == VIA_NONE {
            result.detail = if result.detail.is_empty() {
                why
            } else {
                format!("{why}; {}", result.detail)
            };
        }
    }
    result
}

fn compact_via_sudo(
    request: &CompactMemory,
    before: Option<BuddyInfo>,
    sudo_write: &dyn Fn(&str, &str) -> Write,
) -> MemoryCompaction {
    let mut notes: Vec<String> = Vec::new();
    let mut dropped = false;
    let mut refused = false;
    if request.drop_caches {
        let outcome = sudo_write("3", DROP_CACHES);
        dropped = outcome == Write::Done;
        refused = outcome == Write::NoSudoRule;
        notes.extend(describe("drop_caches", &outcome));
    }
    // A node that refused the first write will refuse the second; a caller
    // that asked only for the caches (a launch beside a serving run) gets no
    // compaction, which would stall that run.
    let compacted = if refused || request.skip_compaction {
        false
    } else {
        let outcome = sudo_write("1", COMPACT_MEMORY);
        notes.extend(describe("compact_memory", &outcome));
        outcome == Write::Done
    };

    // What actually wrote: sudo when a sudo write landed, `none` otherwise
    // (nothing asked, or no helper and sudo refused or failed; the detail says
    // which). Never empty: an empty `via` is how an agent older than the field
    // reads, and the control plane takes that for sudo.
    let via = if dropped || compacted {
        VIA_SUDO
    } else {
        VIA_NONE
    };
    MemoryCompaction {
        before,
        after: read_buddy(),
        dropped_caches: dropped,
        compacted,
        detail: notes.join("; "),
        via: via.to_string(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_password_prompt_is_a_missing_rule() {
        assert_eq!(
            classify_failure("sudo: a password is required"),
            Write::NoSudoRule
        );
        assert_eq!(
            classify_failure("Sorry, user x is not allowed to execute '/usr/bin/tee' as root"),
            Write::NoSudoRule
        );
    }

    #[test]
    fn any_other_failure_keeps_its_own_words() {
        assert_eq!(
            classify_failure("tee: /proc/sys/vm/compact_memory: Read-only file system\n"),
            Write::Failed("tee: /proc/sys/vm/compact_memory: Read-only file system".into())
        );
        assert_eq!(
            classify_failure(""),
            Write::Failed("the write failed".into())
        );
    }

    #[test]
    fn a_missing_rule_names_the_remedy() {
        let text = describe("drop_caches", &Write::NoSudoRule).unwrap();
        assert!(text.contains("sudo rule missing"));
        assert!(describe("x", &Write::Done).is_none());
    }

    // ── The helper path (#259) ───────────────────────────────────────────

    use std::cell::RefCell;
    use std::io::{Read, Write as IoWrite};
    use std::os::unix::net::UnixListener;
    use std::sync::{Arc, Mutex};

    /// What a scratch `actions` unit does.
    #[derive(Clone, Copy)]
    enum Unit {
        /// A `Hello` as the right unit, then `KnobsWritten` as asked.
        Working,
        /// A `Hello` as the right unit, then a REFUSED failure.
        Refusing,
        /// A `Hello` that claims to be the `serve` unit.
        Mislabelled,
        /// Answers `KnobsWritten` with neither knob written.
        Nothing,
        /// A `Hello`, then an UNSUPPORTED failure for the write.
        Unsupported,
        /// A `Hello`, then hangs up on the write: the helper went away.
        Closing,
        /// A `Hello`, then its socket is gone before the write connects.
        Vanishing,
    }

    fn unit_for(socket: &std::path::Path, behaviour: Unit) -> Arc<Mutex<Vec<(u32, bool)>>> {
        let listener = UnixListener::bind(socket).unwrap();
        let writes = Arc::new(Mutex::new(Vec::new()));
        let kept = writes.clone();
        let path = socket.to_path_buf();
        std::thread::spawn(move || {
            for stream in listener.incoming() {
                let Ok(mut stream) = stream else { return };
                let mut len = [0u8; 4];
                if stream.read_exact(&mut len).is_err() {
                    continue;
                }
                let mut body = vec![0u8; u32::from_be_bytes(len) as usize];
                let _ = stream.read_exact(&mut body);
                let Ok(request) = hp::HelperRequest::decode(body.as_slice()) else {
                    continue;
                };
                let outcome = match request.action {
                    Some(hp::helper_request::Action::Hello(_)) => {
                        hp::helper_reply::Outcome::Hello(hp::HelloReply {
                            protocol_version: spark_pulse_helper::PROTOCOL_VERSION,
                            helper_version: "1".into(),
                            unit: match behaviour {
                                Unit::Mislabelled => hp::Unit::Serve as i32,
                                _ => hp::Unit::Actions as i32,
                            },
                            ..Default::default()
                        })
                    }
                    Some(hp::helper_request::Action::PurgeCaches(_)) => match behaviour {
                        Unit::Refusing => hp::helper_reply::Outcome::Failure(hp::Failure {
                            kind: hp::FailureKind::Refused as i32,
                            detail: "not for this user".into(),
                        }),
                        Unit::Closing => continue,
                        _ => hp::helper_reply::Outcome::CachesPurged(hp::CachesPurged {}),
                    },
                    Some(hp::helper_request::Action::WriteKernelKnobs(w)) => {
                        kept.lock().unwrap().push((w.drop_caches, w.compact_memory));
                        match behaviour {
                            Unit::Refusing => hp::helper_reply::Outcome::Failure(hp::Failure {
                                kind: hp::FailureKind::Refused as i32,
                                detail: "not for this user".into(),
                            }),
                            Unit::Unsupported => hp::helper_reply::Outcome::Failure(hp::Failure {
                                kind: hp::FailureKind::Unsupported as i32,
                                detail: "no such action".into(),
                            }),
                            Unit::Closing => continue,
                            Unit::Nothing => hp::helper_reply::Outcome::Knobs(hp::KnobsWritten {
                                drop_caches_written: false,
                                compact_memory_written: false,
                            }),
                            _ => hp::helper_reply::Outcome::Knobs(hp::KnobsWritten {
                                drop_caches_written: w.drop_caches != 0,
                                compact_memory_written: w.compact_memory,
                            }),
                        }
                    }
                    _ => continue,
                };
                let reply = hp::HelperReply {
                    id: request.id,
                    outcome: Some(outcome),
                }
                .encode_to_vec();
                if matches!(behaviour, Unit::Vanishing) {
                    // Gone before the probe's reply reaches the caller, so the
                    // write can only find no socket.
                    let _ = std::fs::remove_file(&path);
                }
                let _ = stream.write_all(&(reply.len() as u32).to_be_bytes());
                let _ = stream.write_all(&reply);
            }
        });
        writes
    }

    fn scratch() -> (tempfile::TempDir, Paths) {
        let dir = tempfile::tempdir().unwrap();
        let paths = Paths {
            serve: dir.path().join("helper.sock"),
            actions: dir.path().join("actions.sock"),
            caches: dir.path().join("caches.sock"),
            binary: dir.path().join("spark-pulse-helper"),
        };
        (dir, paths)
    }

    fn asked(drop_caches: bool, skip_compaction: bool) -> CompactMemory {
        CompactMemory {
            drop_caches,
            skip_compaction,
        }
    }

    #[test]
    fn a_running_helper_does_both_writes_and_sudo_is_not_asked() {
        let (_dir, paths) = scratch();
        let writes = unit_for(&paths.actions, Unit::Working);
        let calls = RefCell::new(0);
        let result = compact_with(&asked(true, false), &paths, &|_, _| {
            *calls.borrow_mut() += 1;
            Write::Done
        });
        assert_eq!(result.via, VIA_HELPER);
        assert!(
            result.dropped_caches && result.compacted,
            "{}",
            result.detail
        );
        assert_eq!(*writes.lock().unwrap(), vec![(3, true)]);
        assert_eq!(*calls.borrow(), 0);
    }

    #[test]
    fn caches_only_asks_the_helper_for_no_compaction() {
        let (_dir, paths) = scratch();
        let writes = unit_for(&paths.actions, Unit::Working);
        let result = compact_with(&asked(true, true), &paths, &|_, _| Write::Done);
        assert_eq!(result.via, VIA_HELPER);
        assert!(result.dropped_caches && !result.compacted);
        assert_eq!(*writes.lock().unwrap(), vec![(3, false)]);
    }

    #[test]
    fn no_helper_falls_back_to_sudo_and_says_so() {
        let (_dir, paths) = scratch();
        let result = compact_with(&asked(true, false), &paths, &|_, _| Write::Done);
        assert_eq!(result.via, VIA_SUDO);
        assert!(result.dropped_caches && result.compacted);
    }

    #[test]
    fn a_unit_that_answers_as_another_unit_is_not_the_path() {
        let (_dir, paths) = scratch();
        let writes = unit_for(&paths.actions, Unit::Mislabelled);
        let result = compact_with(&asked(true, false), &paths, &|_, _| Write::Done);
        assert_eq!(result.via, VIA_SUDO);
        assert!(writes.lock().unwrap().is_empty(), "nothing was sent to it");
    }

    #[test]
    fn a_helper_that_refuses_is_reported_and_sudo_is_not_used_behind_its_back() {
        let (_dir, paths) = scratch();
        unit_for(&paths.actions, Unit::Refusing);
        let calls = RefCell::new(0);
        let result = compact_with(&asked(true, false), &paths, &|_, _| {
            *calls.borrow_mut() += 1;
            Write::Done
        });
        assert_eq!(result.via, VIA_NONE, "nothing was written");
        assert!(!result.dropped_caches && !result.compacted);
        assert!(
            result.detail.contains("not for this user"),
            "{}",
            result.detail
        );
        assert_eq!(*calls.borrow(), 0);
    }

    #[test]
    fn a_mac_drops_its_file_cache_through_the_helper_alone() {
        let (_dir, paths) = scratch();
        let without = purge(&asked(true, false), &paths);
        assert_eq!(without.via, VIA_NONE);
        assert!(without.detail.contains("not running"), "{}", without.detail);
        unit_for(&paths.actions, Unit::Working);
        let with = purge(&asked(true, false), &paths);
        assert_eq!(with.via, VIA_HELPER);
        // macOS has no compaction to claim.
        assert!(with.dropped_caches && !with.compacted);
    }

    #[test]
    fn a_macs_helper_that_refuses_dropped_nothing() {
        let (_dir, paths) = scratch();
        unit_for(&paths.actions, Unit::Refusing);
        let result = purge(&asked(true, false), &paths);
        assert_eq!(result.via, VIA_NONE);
        assert!(!result.dropped_caches);
        assert!(result.detail.contains("not for this user"));
    }

    #[test]
    fn neither_path_is_none_with_the_old_words_for_the_missing_rule() {
        let (_dir, paths) = scratch();
        let result = compact_with(&asked(true, false), &paths, &|_, _| Write::NoSudoRule);
        assert_eq!(result.via, VIA_NONE);
        assert!(!result.dropped_caches && !result.compacted);
        assert!(result.detail.contains("sudo rule missing"));
    }

    #[test]
    fn a_failed_sudo_write_wrote_nothing_and_keeps_its_words() {
        let (_dir, paths) = scratch();
        let result = compact_with(&asked(true, true), &paths, &|_, _| {
            Write::Failed("Read-only file system".into())
        });
        assert_eq!(result.via, VIA_NONE);
        assert!(result.detail.contains("Read-only"));
    }

    #[test]
    fn a_sudo_write_that_landed_is_sudo_even_if_the_next_is_refused() {
        let (_dir, paths) = scratch();
        let result = compact_with(&asked(true, false), &paths, &|_, path| {
            if path.ends_with("drop_caches") {
                Write::Done
            } else {
                Write::NoSudoRule
            }
        });
        assert_eq!(result.via, VIA_SUDO);
        assert!(result.dropped_caches && !result.compacted);
    }

    #[test]
    fn a_helper_that_wrote_nothing_is_none_not_helper() {
        let (_dir, paths) = scratch();
        let writes = unit_for(&paths.actions, Unit::Nothing);
        let result = compact_with(&asked(true, false), &paths, &|_, _| {
            Write::Failed("Read-only file system".into())
        });
        assert_eq!(result.via, VIA_NONE);
        assert!(!writes.lock().unwrap().is_empty());
        assert!(result.detail.contains("did not write"), "{}", result.detail);
        assert!(result.detail.contains("Read-only"), "{}", result.detail);
    }

    #[test]
    fn a_helper_that_wrote_nothing_falls_back_to_a_working_sudo_rule() {
        let (_dir, paths) = scratch();
        unit_for(&paths.actions, Unit::Nothing);
        let result = compact_with(&asked(true, false), &paths, &|_, _| Write::Done);
        assert_eq!(result.via, VIA_SUDO);
        assert!(result.dropped_caches && result.compacted);
    }

    #[test]
    fn a_helper_that_hung_up_after_the_write_was_sent_is_unknown_not_sudo() {
        // It is alive (it answers a Hello) and dropped the connection with the
        // request written: the knobs may have been written, so nothing is
        // claimed and sudo does not write them a second time.
        let (_dir, paths) = scratch();
        let writes = unit_for(&paths.actions, Unit::Closing);
        let sudo = Arc::new(Mutex::new(0));
        let counted = sudo.clone();
        let result = compact_with(&asked(true, false), &paths, &move |_, _| {
            *counted.lock().unwrap() += 1;
            Write::Done
        });
        assert_eq!(result.via, VIA_UNKNOWN, "{}", result.detail);
        assert_eq!(
            *sudo.lock().unwrap(),
            0,
            "sudo wrote behind an unknown outcome"
        );
        assert_eq!(writes.lock().unwrap().len(), 1);
    }

    #[test]
    fn a_write_that_was_not_delivered_falls_back_to_sudo() {
        // The unit is running at the probe and gone at the write: the new
        // not-delivered kind from `invoke` is an unavailable helper here.
        let (_dir, paths) = scratch();
        unit_for(&paths.actions, Unit::Vanishing);
        let result = compact_with(&asked(true, false), &paths, &|_, _| Write::Done);
        assert_eq!(result.via, VIA_SUDO, "{}", result.detail);
        assert!(result.dropped_caches && result.compacted);
        let not_delivered = super::super::OpError::new(helper::NOT_DELIVERED, "STOPPED: gone");
        assert!(matches!(
            ViaHelper::from_error(&not_delivered),
            ViaHelper::Unavailable(_)
        ));
    }

    #[test]
    fn a_helper_that_does_not_know_the_action_falls_back_to_sudo() {
        let (_dir, paths) = scratch();
        unit_for(&paths.actions, Unit::Unsupported);
        let result = compact_with(&asked(true, false), &paths, &|_, _| Write::Done);
        assert_eq!(result.via, VIA_SUDO);
    }

    #[test]
    fn nothing_asked_names_no_path() {
        let (_dir, paths) = scratch();
        let result = compact_with(&asked(false, true), &paths, &|_, _| Write::Done);
        assert_eq!(
            result.via, VIA_NONE,
            "never empty: empty reads as an old agent"
        );
    }

    #[test]
    fn a_helper_that_timed_out_may_have_written_and_is_neither_none_nor_false() {
        let timed_out = super::super::OpError::new(helper::TIMEOUT, "no reply in 60s");
        match ViaHelper::from_error(&timed_out) {
            ViaHelper::Silent(detail) => assert!(detail.contains("no reply"), "{detail}"),
            _ => panic!("a timeout is silence"),
        }
        let refused = super::super::OpError::new(helper::UNAVAILABLE, "ABSENT: no socket");
        assert!(matches!(
            ViaHelper::from_error(&refused),
            ViaHelper::Unavailable(_)
        ));
    }
}
