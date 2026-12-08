//! The node-local checks, read and judged on the node (#364, #365).
//!
//! The pre-flight and the runtime checks used to send shell text to the agent
//! (`RunHostProbe`) and parse what came back in Python: `ss`, `df -Pk`,
//! `getconf`, `docker info --format`, `ls`, `sed` and a `systemctl` call. Each
//! of those is a reading the agent can take itself, from `/proc`, `/sys`,
//! `statvfs`, the daemon it already talks to and a direct `exec` with an argv
//! (never a shell). So the agent reads them and **judges** them, and answers
//! with typed findings: a check, a status, a `reason_code` and the readings the
//! verdict rests on. The control plane puts the reason into the operator's
//! language; nothing English is produced here.
//!
//! What the control plane keeps is what only it can know: the fleet checks, the
//! memory budget across co-tenants, the model's presence against its manifest,
//! the verdict that combines them. What it sends is what the deploy needs on
//! this node and the policy a verdict depends on (the disk headroom, the memory
//! shape's threshold), so no product policy is silently duplicated here.
//!
//! * [`host`] reads and judges the machine: the GPU, memory, listening ports,
//!   interfaces and free disk.
//! * [`diagnose`] takes the doctor's reads (#366): the agent's unit, linger, the
//!   Docker socket, the sudoers drop-ins, the fabric, the engine caches' ownership
//!   and the node clean-ups, as typed readings.
//! * [`runtime`] judges the node's container runtime: the Docker, Podman and
//!   unknown sets.
//!
//! Every reader takes a [`host::Host`] naming where the files are, so the tests
//! run the real readers over fixture trees (a GB10's `/proc`, a workstation's).

pub mod diagnose;
pub mod host;
pub mod runtime;

use crate::proto::{reading, CheckFinding, CheckNode, GpuReading, NodeChecks, Reading, StringList};

/// A finding's statuses. `unknown` is "could not ask", never a pass.
pub const OK: &str = "ok";
pub const WARN: &str = "warn";
pub const BROKEN: &str = "broken";
pub const UNKNOWN: &str = "unknown";

/// An integer reading.
pub fn int(name: &str, value: impl TryInto<i64>) -> Reading {
    Reading {
        name: name.to_string(),
        value: Some(reading::Value::Integer(
            value.try_into().unwrap_or(i64::MAX),
        )),
    }
}

/// A fractional reading.
pub fn num(name: &str, value: f64) -> Reading {
    Reading {
        name: name.to_string(),
        value: Some(reading::Value::Number(value)),
    }
}

/// A text reading.
pub fn text(name: &str, value: impl Into<String>) -> Reading {
    Reading {
        name: name.to_string(),
        value: Some(reading::Value::Text(value.into())),
    }
}

/// A yes/no reading.
pub fn flag(name: &str, value: bool) -> Reading {
    Reading {
        name: name.to_string(),
        value: Some(reading::Value::Flag(value)),
    }
}

/// A list of strings.
pub fn list<S: AsRef<str>>(name: &str, values: &[S]) -> Reading {
    Reading {
        name: name.to_string(),
        value: Some(reading::Value::List(StringList {
            values: values.iter().map(|v| v.as_ref().to_string()).collect(),
        })),
    }
}

/// One finding.
pub fn finding(
    check: &str,
    kind: &str,
    status: &str,
    reason_code: &str,
    subject: &str,
    readings: Vec<Reading>,
) -> CheckFinding {
    CheckFinding {
        check: check.to_string(),
        kind: kind.to_string(),
        status: status.to_string(),
        reason_code: reason_code.to_string(),
        subject: subject.to_string(),
        readings,
    }
}

/// Answer a `Diagnose` request on this machine (#366).
pub fn diagnose_node(req: &crate::proto::Diagnose) -> crate::proto::Diagnosis {
    let host = host::Host::real();
    let identity = diagnose::Identity::real(&host);
    diagnose::run(
        req,
        &diagnose::Env {
            host: &host,
            exec: &diagnose::RealExec,
            identity: &identity,
            addresses: &diagnose::RealAddresses,
        },
    )
}

/// Answer a `CheckNode` request.
///
/// `observed` is what the executor learned from the daemon (the part that
/// needs the async client); everything else is read here from `host`. Checks
/// not named in the request are not run.
pub fn run(req: &CheckNode, observed: &runtime::Observed, host: &host::Host) -> NodeChecks {
    let wants = |name: &str| req.checks.iter().any(|c| c == name);
    let mut reply = NodeChecks::default();

    // Only the runtime check asks about the runtime. Where it keeps images is
    // reported with it, and the control plane sends that root back as the
    // image-store path of a later disk request: nothing here guesses one.
    if wants("runtime") {
        let judged = runtime::judge(observed, host);
        reply.runtime = judged.runtime.to_string();
        reply.findings.extend(judged.findings);
        reply.storage_root = judged.storage_root;
    }

    // `gpu` and `memory_shape` each need the other's reading (a GPU that
    // reports its own memory makes the host pool's shape beside the point), so
    // the GPU is read whenever either is asked for.
    let gpu_read = if wants("gpu") || wants("memory_shape") {
        Some(host::read_gpus())
    } else {
        None
    };
    let meminfo = if wants("gpu") || wants("memory") || wants("memory_shape") {
        host.meminfo()
    } else {
        None
    };
    if wants("memory") || wants("gpu") {
        reply.mem_total_bytes = meminfo.as_ref().map(|m| m.total);
        reply.mem_available_bytes = meminfo.as_ref().and_then(|m| m.available);
    }
    if wants("gpu") {
        if let Some(read) = gpu_read.as_ref() {
            reply.findings.push(host::judge_gpu(
                read,
                meminfo.as_ref().and_then(|m| m.available),
            ));
            reply.gpus = read
                .gpus
                .iter()
                .map(|g| GpuReading {
                    index: g.index,
                    name: g.name.clone(),
                    memory_total_mib: g.memory_total_mib,
                    memory_free_mib: g.memory_free_mib,
                })
                .collect();
        }
    }

    if wants("ports") {
        let listening = host.listening_ports();
        reply.listening_read = listening.is_some();
        reply.listening = listening
            .as_ref()
            .map(|set| set.iter().map(|p| u32::from(*p)).collect())
            .unwrap_or_default();
        reply
            .findings
            .extend(host::judge_ports(&req.ports, listening.as_ref()));
    }

    if wants("interfaces") && (!req.netdevs.is_empty() || !req.ibdevs.is_empty()) {
        reply.findings.extend(host::judge_interfaces(
            &req.netdevs,
            &req.ibdevs,
            host.net_devices(),
            host.ib_devices(),
        ));
    }

    if wants("fabric") {
        // The same reads the heartbeat carries, for a node whose heartbeat has
        // none: the RoCE devices under /sys/class/infiniband with their netdev
        // and port state, and the addresses. No shell.
        reply.roce_links = crate::facts::roce_links();
        reply.interfaces = crate::facts::interfaces().0;
    }

    if wants("disk") {
        reply
            .findings
            .extend(host::judge_disk(host, &req.paths, req.disk_headroom));
    }

    if wants("memory_shape") {
        let gpu_reports_memory = gpu_read
            .as_ref()
            .is_some_and(|read| read.gpus.iter().any(|g| g.memory_free_mib.is_some()));
        if !gpu_reports_memory {
            if let Some(shape) = host.memory_shape() {
                reply.findings.push(host::judge_memory_shape(
                    &shape,
                    host::ShapePolicy::from_request(req),
                ));
            }
        }
    }

    reply
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn it_runs_only_the_checks_it_was_asked_for() {
        let host = host::Host::for_tests(std::path::Path::new("/nonexistent-root"));
        let reply = run(&CheckNode::default(), &runtime::Observed::default(), &host);
        assert!(reply.findings.is_empty());
        assert!(reply.gpus.is_empty());
        assert!(reply.mem_available_bytes.is_none());
        assert!(!reply.listening_read);
    }
}
