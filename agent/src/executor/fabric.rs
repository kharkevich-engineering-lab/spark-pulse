//! Configuring this node's ConnectX fabric, through NetworkManager.
//!
//! DGX OS manages the ConnectX ports with NetworkManager (the `90-NM-*.yaml`
//! files under `/etc/netplan` are its backend representation), so this drives
//! `nmcli` rather than writing a netplan file. A raw netplan file makes
//! `netplan generate` parse those NM files, and one malformed sibling then
//! blocks an otherwise-valid apply — which is exactly what a field node hit.
//!
//! The control plane computes the addresses (`tools/fabric_plan.py`) and hands
//! each port its final `cidr`, `mtu` and connection name. This is the part
//! that runs on the node: it needs root, and it has exactly one way to get it
//! — `sudo -n nmcli`, the single command the bootstrap sudoers rule grants
//! the agent user. Nothing here runs an arbitrary command; every privileged
//! call is an `nmcli` invocation built here from typed fields.
//!
//! **Verification is not "the command returned".** After the connection is up,
//! the address and MTU are read back from the port and every peer the plan put
//! on the same subnet is pinged over it. A cable that does not go where the
//! plan assumed is a failed ping with the link named, not a success.

use std::process::Command;
use std::time::Duration;

use prost::Message;
use spark_pulse_helper::proto as hp;

use super::bounded;
use super::helper;
use super::OpError;
use crate::proto::{
    unit_status::State, ConfigureFabric, FabricPing, FabricPortState, FabricResult, InvokeHelper,
    UnitStatus,
};
use crate::render;

/// The helper capability that says the `actions` unit can configure a port.
const HELPER_CAPABILITY: &str = "action.configure_fabric_port";

/// `FabricResult.via` values.
const VIA_HELPER: &str = "helper";
const VIA_SUDO: &str = "sudo";

/// The one privileged program the agent runs, matching the sudoers grant.
const NMCLI: &str = "nmcli";

/// How long any `nmcli` invocation may run. A NetworkManager stuck mid-D-Bus
/// transaction can leave `nmcli` waiting on a reply that never arrives; the
/// `-n` on `sudo` already refuses to *prompt*, but nothing else bounds the
/// call, so it runs through the timed runner. Bringing a connection up is the
/// slowest thing here, so the window is generous.
const NMCLI_TIMEOUT: Duration = Duration::from_secs(30);

/// How long the read-back helpers (`ip`, `ping`) may run. `ping` bounds itself
/// with `-c 2 -W 2`, but a hung `ip` or a pathological kernel path should not
/// hold the executor, so both go through the timed runner too.
const READBACK_TIMEOUT: Duration = Duration::from_secs(10);

/// Run `nmcli` as root via `sudo -n`. The `-n` never prompts: if the sudoers
/// rule is missing the call fails fast rather than hanging on a password.
fn sudo_nmcli(args: &[&str]) -> Result<String, OpError> {
    let mut command = Command::new("sudo");
    command.arg("-n").arg(NMCLI).args(args);
    let output = bounded::run(command, NMCLI_TIMEOUT).map_err(|error| {
        OpError::new(
            "NativeRuntimeError",
            format!("could not run sudo nmcli ({error})"),
        )
    })?;
    if output.timed_out() {
        return Err(OpError::new(
            "NativeRuntimeError",
            format!(
                "sudo nmcli {} timed out after {}s",
                args.first().copied().unwrap_or(""),
                NMCLI_TIMEOUT.as_secs()
            ),
        ));
    }
    if !output.status.map(|s| s.success()).unwrap_or(false) {
        let stderr = String::from_utf8_lossy(&output.stderr);
        let stdout = String::from_utf8_lossy(&output.stdout);
        let text = if stderr.trim().is_empty() {
            stdout.trim()
        } else {
            stderr.trim()
        };
        return Err(OpError::new(
            "NativeRuntimeError",
            format!("nmcli {}: {}", args.first().copied().unwrap_or(""), text),
        ));
    }
    Ok(String::from_utf8_lossy(&output.stdout).into_owned())
}

/// Read-only `nmcli`, no privilege — listing connections needs none.
fn nmcli(args: &[&str]) -> Result<String, String> {
    let mut command = Command::new(NMCLI);
    command.args(args);
    let output = bounded::run(command, NMCLI_TIMEOUT)
        .map_err(|error| format!("could not run nmcli ({error})"))?;
    if output.timed_out() {
        return Err(format!(
            "nmcli {} timed out after {}s",
            args.first().copied().unwrap_or(""),
            NMCLI_TIMEOUT.as_secs()
        ));
    }
    if !output.status.map(|s| s.success()).unwrap_or(false) {
        return Err(format!(
            "nmcli {}: {}",
            args.first().copied().unwrap_or(""),
            String::from_utf8_lossy(&output.stderr).trim()
        ));
    }
    Ok(String::from_utf8_lossy(&output.stdout).into_owned())
}

/// One NetworkManager connection profile.
#[derive(Debug, Clone, PartialEq, Eq)]
struct Profile {
    name: String,
    uuid: String,
    /// The device it is active on; empty when it is not active.
    device: String,
    /// `connection.interface-name`: `Some("")` is bound to no interface, `None`
    /// is a binding that could not be read.
    interface: Option<String>,
}

/// Parse `nmcli -t -e no -f NAME,UUID,DEVICE connection show`. With `-e no`
/// nothing is escaped, so the name is everything before the last two colons (a
/// UUID and a device hold none). The same parser is in the helper
/// (`helper/src/catalogue.rs`); both read
/// `spark_pulse/agent/nmcli_listing_vectors.tsv` in their tests.
fn parse_connections(listing: &str) -> Vec<Profile> {
    listing
        .lines()
        .filter(|line| !line.trim().is_empty())
        .filter_map(|line| {
            let mut parts = line.rsplitn(3, ':');
            let device = parts.next()?;
            let uuid = parts.next()?;
            let name = parts.next()?;
            Some(Profile {
                name: name.to_string(),
                uuid: uuid.to_string(),
                device: device.to_string(),
                interface: None,
            })
        })
        .collect()
}

/// Every profile with where it is bound, and notes for what could not be read:
/// one listing, then the interface-name of each *inactive* profile by uuid. A
/// lookup that fails leaves that profile's binding unknown (never "bound to
/// nothing").
fn read_profiles() -> (Vec<Profile>, Vec<String>) {
    let Ok(listing) = nmcli(&[
        "-t",
        "-e",
        "no",
        "-f",
        "NAME,UUID,DEVICE",
        "connection",
        "show",
    ]) else {
        return (Vec::new(), Vec::new());
    };
    let mut profiles = parse_connections(&listing);
    let mut notes = Vec::new();
    for profile in &mut profiles {
        if !profile.device.is_empty() {
            continue;
        }
        match nmcli(&[
            "-g",
            "connection.interface-name",
            "connection",
            "show",
            "uuid",
            &profile.uuid,
        ]) {
            Ok(text) => profile.interface = Some(text.trim().to_string()),
            Err(why) => notes.push(format!(
                "could not read which port the profile {:?} is bound to ({why}); left alone",
                profile.name
            )),
        }
    }
    (profiles, notes)
}

/// The device a profile is bound to: where it is active, else the interface it
/// autoconnects on; `None` when that is not known.
fn bound_device(profile: &Profile) -> Option<&str> {
    if profile.device.is_empty() {
        profile.interface.as_deref()
    } else {
        Some(profile.device.as_str())
    }
}

/// The IPv4 address currently on a device, `<ip>/<prefix>`, or empty.
fn address_of(netdev: &str) -> String {
    let mut command = Command::new("ip");
    command.args(["-o", "-f", "inet", "addr", "show", "dev", netdev]);
    let text = match bounded::run(command, READBACK_TIMEOUT) {
        Ok(o) if o.status.map(|s| s.success()).unwrap_or(false) => {
            String::from_utf8_lossy(&o.stdout).into_owned()
        }
        _ => return String::new(),
    };
    // `2: enp1s0f1np1    inet 192.168.177.11/24 brd ... scope global ...`
    let mut fields = text.split_whitespace();
    while let Some(token) = fields.next() {
        if token == "inet" {
            return fields.next().unwrap_or("").to_string();
        }
    }
    String::new()
}

/// The MTU on a device, or 0 when it cannot be read.
fn mtu_of(netdev: &str) -> u32 {
    std::fs::read_to_string(format!("/sys/class/net/{netdev}/mtu"))
        .ok()
        .and_then(|text| text.trim().parse().ok())
        .unwrap_or(0)
}

/// Ping `address` from `netdev`; two packets, a short deadline.
fn ping(netdev: &str, address: &str) -> bool {
    let mut command = Command::new("ping");
    command.args(["-c", "2", "-W", "2", "-I", netdev, address]);
    // `-c 2 -W 2` already bounds ping to a few seconds; the outer timeout is a
    // backstop so a wedged ping can never hold the executor open.
    bounded::run(command, READBACK_TIMEOUT)
        .map(|o| o.status.map(|s| s.success()).unwrap_or(false))
        .unwrap_or(false)
}

/// Apply the fabric config: one NetworkManager connection per port, the
/// competing profiles on those ports quieted, then read back and ping.
///
/// The privileged part goes through the helper's `actions` unit when it is
/// RUNNING and offers the action (one `ConfigureFabricPort` per port), and
/// through `sudo -n nmcli` otherwise (#306). The read-back and the pings are
/// the agent's own either way, and `via` says which path ran.
///
/// * Every port is validated by the helper before any is changed.
/// * Validation that fails for any reason but `INVALID_ARGUMENT` (the helper
///   cannot work here, is busy, or could not be reached) falls back to sudo;
///   `INVALID_ARGUMENT` is final and never retried over sudo. After validation,
///   only a request that provably never reached the helper, or one it failed
///   before changing anything, with nothing changed anywhere, falls back.
/// * Any failure after validation (a refusal, a timeout, a lost reply, even on
///   the first port) is not an error return: the port may be half-configured,
///   so the result is read back as it now stands, `changed` names the ports
///   done plus the one that failed, and `error` carries the failure.
pub fn configure(
    request: &ConfigureFabric,
    helper_paths: &helper::Paths,
) -> Result<FabricResult, OpError> {
    if !helper_offers_fabric(&helper::probe(helper_paths, hp::Unit::Actions)) {
        let steps = configure_through_sudo(request)?;
        return read_back(request, steps, VIA_SUDO, String::new(), Vec::new());
    }
    match configure_through_helper(request, helper_paths) {
        HelperRun::Done(steps) => read_back(request, steps, VIA_HELPER, String::new(), Vec::new()),
        HelperRun::Refused(error) => Err(error),
        HelperRun::Unavailable(why) => {
            let mut steps = vec![format!(
                "the helper could not be used ({why}); nothing was changed, so sudo nmcli ran instead"
            )];
            steps.extend(configure_through_sudo(request)?);
            read_back(request, steps, VIA_SUDO, String::new(), Vec::new())
        }
        HelperRun::Partial {
            steps,
            changed,
            error,
        } => read_back(request, steps, VIA_HELPER, error, changed),
    }
}

/// Is the `actions` unit RUNNING and offering the action? Anything else
/// (absent, stopped, refused, unknown, or a helper without this action) keeps
/// the sudo path, which is what runs on a node without a helper.
fn helper_offers_fabric(actions: &UnitStatus) -> bool {
    actions.state == State::Running as i32
        && actions.capabilities.iter().any(|c| c == HELPER_CAPABILITY)
}

/// How the helper's turn at the fabric ended.
#[derive(Debug)]
enum HelperRun {
    /// Every port configured.
    Done(Vec<String>),
    /// The helper could not be spoken to and no port had changed.
    Unavailable(String),
    /// The helper said no and no port had changed.
    Refused(OpError),
    /// Some ports changed and a later one failed.
    Partial {
        steps: Vec<String>,
        changed: Vec<String>,
        error: String,
    },
}

/// One call to the helper.
enum Call {
    Done(hp::FabricPortConfigured),
    /// The helper understood and said no, with the kind of failure it gave.
    Refused {
        kind: i32,
        message: String,
    },
    /// The request provably never reached the helper (the connect failed).
    NotReached(String),
    /// The request may have reached the helper and no usable answer came back
    /// (a timeout, a close with no reply, an answer that is not one): what it
    /// was doing may have been done.
    Transport(String),
}

fn call_helper(
    paths: &helper::Paths,
    id: u64,
    interface: &crate::proto::FabricInterface,
    validate_only: bool,
) -> Call {
    let envelope = hp::HelperRequest {
        id,
        action: Some(hp::helper_request::Action::ConfigureFabricPort(
            hp::ConfigureFabricPort {
                netdev: interface.netdev.clone(),
                cidr: interface.cidr.clone(),
                mtu: interface.mtu,
                validate_only,
            },
        )),
    };
    let answer = match helper::invoke(
        paths,
        &InvokeHelper {
            unit: hp::Unit::Actions as i32,
            request: envelope.encode_to_vec(),
        },
    ) {
        Ok(answer) => answer,
        Err(e) if helper::never_reached(&e) => return Call::NotReached(e.message),
        Err(e) => return Call::Transport(e.message),
    };
    match hp::HelperReply::decode(answer.reply.as_slice()) {
        Err(e) => Call::Transport(format!("the helper's reply does not decode: {e}")),
        Ok(reply) => match reply.outcome {
            Some(hp::helper_reply::Outcome::FabricPort(done)) => Call::Done(done),
            Some(hp::helper_reply::Outcome::Failure(failure)) => {
                let name = hp::FailureKind::try_from(failure.kind)
                    .map(|k| k.as_str_name())
                    .unwrap_or("FAILED");
                Call::Refused {
                    kind: failure.kind,
                    message: format!(
                        "the helper refused {} ({name}): {}",
                        interface.netdev, failure.detail
                    ),
                }
            }
            other => Call::Transport(format!(
                "the helper answered ConfigureFabricPort with {other:?}"
            )),
        },
    }
}

/// Validate every port with the helper, then configure them one by one. The
/// helper names each connection itself (`spark-pulse-<netdev>`): the control
/// plane's `connection_name` is not sent, so it cannot be used to make the
/// helper touch another profile.
fn configure_through_helper(request: &ConfigureFabric, paths: &helper::Paths) -> HelperRun {
    let kind_is = |kind: i32, wanted: hp::FailureKind| kind == wanted as i32;
    // A validation call changes nothing, so whatever goes wrong with it, nothing
    // has changed. It also proves the helper can work here (its availability and
    // a read-only listing from NetworkManager): a helper that cannot run `nmcli`
    // fails (FAILED) or is unsupported, and that is not a verdict on the request,
    // so sudo is used. `REFUSED` is the helper's own policy (it is busy; the
    // peer check closes the connection without a reply instead), not a verdict
    // on the request either. Only `INVALID_ARGUMENT` is final.
    for (index, interface) in request.interfaces.iter().enumerate() {
        match call_helper(paths, index as u64 + 1, interface, true) {
            Call::Done(_) => {}
            // Only a verdict on the request itself is final.
            Call::Refused { kind, message } if kind_is(kind, hp::FailureKind::InvalidArgument) => {
                return HelperRun::Refused(OpError::new("HelperRefused", message))
            }
            Call::Refused { message, .. } => return HelperRun::Unavailable(message),
            Call::NotReached(why) | Call::Transport(why) => return HelperRun::Unavailable(why),
        }
    }
    let mut steps = Vec::new();
    let mut changed: Vec<String> = Vec::new();
    for (index, interface) in request.interfaces.iter().enumerate() {
        let id = (request.interfaces.len() + index) as u64 + 1;
        // The message, and whether this port may now be half-configured.
        let (message, half) = match call_helper(paths, id, interface, false) {
            Call::Done(done) => {
                steps.extend(done.steps);
                changed.push(interface.netdev.clone());
                continue;
            }
            // Nothing reached the helper and nothing had changed: do it
            // another way.
            Call::NotReached(why) if changed.is_empty() => return HelperRun::Unavailable(why),
            Call::NotReached(message) => (message, false),
            // PARTIAL is the helper saying it changed something and then failed.
            Call::Refused { kind, message } if kind_is(kind, hp::FailureKind::Partial) => {
                (message, true)
            }
            // Any other refusal came before the helper changed anything: say
            // so without marking the port. If nothing has changed anywhere,
            // only INVALID_ARGUMENT is final; the helper being unable (FAILED,
            // UNSUPPORTED, REFUSED while busy) leaves sudo to do it.
            Call::Refused { kind, message } if changed.is_empty() => {
                return if kind_is(kind, hp::FailureKind::InvalidArgument) {
                    HelperRun::Refused(OpError::new("HelperRefused", message))
                } else {
                    HelperRun::Unavailable(message)
                };
            }
            Call::Refused { message, .. } => (message, false),
            // Delivered, and no usable answer: it may have acted.
            Call::Transport(message) => (message, true),
        };
        let unattempted: Vec<&str> = request.interfaces[index + 1..]
            .iter()
            .map(|i| i.netdev.as_str())
            .collect();
        let mut error = format!(
            "{message}; ports changed before it: {}; not attempted: {}",
            if changed.is_empty() {
                "none".to_string()
            } else {
                changed.join(", ")
            },
            if unattempted.is_empty() {
                "none".to_string()
            } else {
                unattempted.join(", ")
            }
        );
        if half {
            error.push_str(&format!("; {} may be half-configured", interface.netdev));
            changed.push(interface.netdev.clone());
        }
        return HelperRun::Partial {
            steps,
            changed,
            error,
        };
    }
    HelperRun::Done(steps)
}

/// The values `sudo nmcli` is given, checked against the shapes the sudoers
/// rule pins (`render::valid_*`) before anything is changed. A value the rule
/// would refuse is refused here, with the reason, and nothing has run.
fn check_sudo_values(request: &ConfigureFabric) -> Result<(), OpError> {
    for interface in &request.interfaces {
        let refused = if !render::valid_interface(&interface.netdev) {
            Some(("an interface name", interface.netdev.as_str()))
        } else if !render::valid_connection(&interface.connection_name) {
            Some((
                "a connection name (spark-pulse-<interface>)",
                interface.connection_name.as_str(),
            ))
        } else if !render::valid_cidr(&interface.cidr) {
            Some((
                "an address with its prefix (a.b.c.d/n)",
                interface.cidr.as_str(),
            ))
        } else if interface.mtu == 0 {
            Some(("an MTU", "0"))
        } else {
            None
        };
        if let Some((what, value)) = refused {
            return Err(OpError::new(
                "InvalidArgument",
                format!("{value:?} is not {what}; nothing was changed"),
            ));
        }
    }
    Ok(())
}

fn configure_through_sudo(request: &ConfigureFabric) -> Result<Vec<String>, OpError> {
    check_sudo_values(request)?;
    let mut steps: Vec<String> = Vec::new();
    let (existing, notes) = read_profiles();
    steps.extend(notes);
    let ours: std::collections::BTreeSet<&str> = request
        .interfaces
        .iter()
        .map(|i| i.netdev.as_str())
        .collect();

    // Quiet any other profile that would autoconnect on a port we are about to
    // own, so a leftover DHCP profile does not fight the static one. A profile
    // counts by the device it is active on or, inactive, the interface it is
    // bound to.
    for profile in &existing {
        let name = &profile.name;
        if request
            .interfaces
            .iter()
            .any(|i| &i.connection_name == name)
        {
            continue; // our own profile, handled below
        }
        let Some(device) = bound_device(profile) else {
            continue; // its binding is unknown: left alone
        };
        if !ours.contains(device) {
            continue;
        }
        let uuid = profile.uuid.as_str();
        if !render::valid_uuid(uuid) {
            steps.push(format!(
                "left the profile {name:?} on {device} alone: its id is not a connection uuid"
            ));
            continue;
        }
        match sudo_nmcli(&[
            "connection",
            "modify",
            "uuid",
            uuid,
            "connection.autoconnect",
            "no",
        ]) {
            Ok(_) => match sudo_nmcli(&["connection", "down", "uuid", uuid]) {
                Ok(_) => steps.push(format!("quieted the profile {name:?} on {device}")),
                Err(why) => steps.push(format!(
                    "stopped the profile {name:?} on {device} autoconnecting, but could not take it down ({})",
                    why.message
                )),
            },
            Err(why) => steps.push(format!(
                "could not quiet the profile {name:?} on {device} ({}); it may fight the port's address",
                why.message
            )),
        }
    }

    for interface in &request.interfaces {
        let name = interface.connection_name.as_str();
        let mtu = interface.mtu.to_string();
        let known = existing.iter().any(|p| p.name == name);
        if known {
            sudo_nmcli(&[
                "connection",
                "modify",
                name,
                "ipv4.method",
                "manual",
                "ipv4.addresses",
                &interface.cidr,
                "ipv6.method",
                "disabled",
                "802-3-ethernet.mtu",
                &mtu,
                "connection.autoconnect",
                "yes",
            ])?;
            steps.push(format!("modified connection {name:?}"));
        } else {
            sudo_nmcli(&[
                "connection",
                "add",
                "type",
                "ethernet",
                "con-name",
                name,
                "ifname",
                &interface.netdev,
                "ipv4.method",
                "manual",
                "ipv4.addresses",
                &interface.cidr,
                "ipv6.method",
                "disabled",
                "802-3-ethernet.mtu",
                &mtu,
                "connection.autoconnect",
                "yes",
            ])?;
            steps.push(format!("added connection {name:?} on {}", interface.netdev));
        }
        sudo_nmcli(&["connection", "up", name])?;
        steps.push(format!("brought {name:?} up"));
    }
    Ok(steps)
}

/// Read each port back and ping each peer over it.
fn read_back(
    request: &ConfigureFabric,
    steps: Vec<String>,
    via: &str,
    error: String,
    changed: Vec<String>,
) -> Result<FabricResult, OpError> {
    let mut ports: Vec<FabricPortState> = Vec::new();
    for interface in &request.interfaces {
        let cidr = address_of(&interface.netdev);
        let mtu = mtu_of(&interface.netdev);
        ports.push(FabricPortState {
            address_ok: cidr == interface.cidr,
            cidr,
            mtu,
            mtu_ok: mtu == interface.mtu,
            netdev: interface.netdev.clone(),
        });
    }

    let pings = request
        .peers
        .iter()
        .map(|peer| FabricPing {
            reachable: ping(&peer.netdev, &peer.address),
            netdev: peer.netdev.clone(),
            address: peer.address.clone(),
        })
        .collect();

    Ok(FabricResult {
        ports,
        pings,
        steps,
        via: via.to_string(),
        error,
        changed,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::proto::FabricInterface;
    use std::io::{Read, Write};
    use std::os::unix::net::UnixListener;
    use std::sync::{Arc, Mutex};

    /// The vectors the helper's parser reads too.
    const VECTORS: &str = include_str!("../../../spark_pulse/agent/nmcli_listing_vectors.tsv");

    #[test]
    fn the_listing_parser_reads_the_shared_vectors() {
        let mut seen = 0;
        for line in VECTORS
            .lines()
            .filter(|l| !l.starts_with('#') && !l.is_empty())
        {
            let cols: Vec<&str> = line.split('\t').collect();
            let parsed = parse_connections(cols[0]);
            assert_eq!(parsed.len(), 1, "{line}");
            let device = if cols[3] == "<none>" { "" } else { cols[3] };
            assert_eq!(
                (
                    parsed[0].name.as_str(),
                    parsed[0].uuid.as_str(),
                    parsed[0].device.as_str()
                ),
                (cols[1], cols[2], device),
                "{line}"
            );
            assert_eq!(parsed[0].interface, None);
            seen += 1;
        }
        assert!(seen >= 4);
        assert_eq!(parse_connections("\n  \nx:u:d\n\n").len(), 1);
    }

    #[test]
    fn an_unknown_binding_is_not_a_binding_to_nothing() {
        let unknown = Profile {
            name: "x".into(),
            uuid: "u".into(),
            device: String::new(),
            interface: None,
        };
        assert_eq!(bound_device(&unknown), None);
        let unbound = Profile {
            interface: Some(String::new()),
            ..unknown.clone()
        };
        assert_eq!(bound_device(&unbound), Some(""));
        let active = Profile {
            device: "enp1".into(),
            ..unknown
        };
        assert_eq!(bound_device(&active), Some("enp1"));
    }

    #[test]
    fn the_agent_waits_for_the_helper_longer_than_the_helper_may_take() {
        let action = spark_pulse_helper::catalogue::registry()
            .into_iter()
            .find(|r| r.name == "ConfigureFabricPort")
            .unwrap();
        assert!(
            spark_pulse_helper::client::read_timeout() > action.timeout,
            "a reply the helper is about to send would be given up on"
        );
    }

    fn interface(netdev: &str) -> FabricInterface {
        FabricInterface {
            netdev: netdev.to_string(),
            // Whatever the caller says, the helper is not sent it.
            connection_name: "somebody-elses-profile".to_string(),
            cidr: "192.168.177.11/24".to_string(),
            mtu: 9000,
        }
    }

    /// What the fake unit does with one `ConfigureFabricPort`: `None` closes
    /// the connection with no reply (a unit that crashed).
    type Answer =
        Box<dyn Fn(&hp::ConfigureFabricPort, usize) -> Option<hp::helper_reply::Outcome> + Send>;

    fn done(steps: &[&str]) -> Option<hp::helper_reply::Outcome> {
        Some(hp::helper_reply::Outcome::FabricPort(
            hp::FabricPortConfigured {
                connection_name: "spark-pulse-x".into(),
                steps: steps.iter().map(|s| s.to_string()).collect(),
            },
        ))
    }

    fn refuse(detail: &str) -> Option<hp::helper_reply::Outcome> {
        fail(hp::FailureKind::InvalidArgument, detail)
    }

    fn fail(kind: hp::FailureKind, detail: &str) -> Option<hp::helper_reply::Outcome> {
        Some(hp::helper_reply::Outcome::Failure(hp::Failure {
            kind: kind as i32,
            detail: detail.into(),
        }))
    }

    /// A stand-in for the `actions` unit: answers a `Hello` with the fabric
    /// capability and each `ConfigureFabricPort` as `answer` says (given the
    /// request and its index), keeping the requests it was sent.
    fn fake_actions(
        socket: &std::path::Path,
        answer: Answer,
    ) -> Arc<Mutex<Vec<hp::ConfigureFabricPort>>> {
        let seen = Arc::new(Mutex::new(Vec::new()));
        let listener = UnixListener::bind(socket).unwrap();
        let log = seen.clone();
        std::thread::spawn(move || {
            for stream in listener.incoming() {
                let Ok(mut stream) = stream else { return };
                let mut len = [0u8; 4];
                stream.read_exact(&mut len).unwrap();
                let mut body = vec![0u8; u32::from_be_bytes(len) as usize];
                stream.read_exact(&mut body).unwrap();
                let request = hp::HelperRequest::decode(body.as_slice()).unwrap();
                let outcome = match request.action {
                    Some(hp::helper_request::Action::ConfigureFabricPort(port)) => {
                        let index = log.lock().unwrap().len();
                        let outcome = answer(&port, index);
                        log.lock().unwrap().push(port);
                        match outcome {
                            Some(outcome) => outcome,
                            None => continue, // dropped: no reply
                        }
                    }
                    _ => hp::helper_reply::Outcome::Hello(hp::HelloReply {
                        protocol_version: spark_pulse_helper::PROTOCOL_VERSION,
                        helper_version: "t".into(),
                        binary_sha256: "t".into(),
                        unit: hp::Unit::Actions as i32,
                        capabilities: vec![HELPER_CAPABILITY.to_string()],
                        unavailable: vec![],
                        update_mode: "unsigned".into(),
                    }),
                };
                let reply = hp::HelperReply {
                    id: request.id,
                    outcome: Some(outcome),
                }
                .encode_to_vec();
                let _ = stream.write_all(&(reply.len() as u32).to_be_bytes());
                let _ = stream.write_all(&reply);
            }
        });
        seen
    }

    fn paths_in(dir: &std::path::Path) -> helper::Paths {
        helper::Paths {
            serve: dir.join("helper.sock"),
            actions: dir.join("actions.sock"),
            caches: dir.join("caches.sock"),
            binary: dir.join("spark-pulse-helper"),
        }
    }

    fn two_ports() -> ConfigureFabric {
        ConfigureFabric {
            interfaces: vec![interface("enp1s0f0np0"), interface("enp1s0f1np1")],
            peers: vec![],
        }
    }

    #[test]
    fn a_running_actions_unit_that_offers_the_action_is_used_and_nothing_else_is() {
        let status = |state: State, capabilities: Vec<String>| UnitStatus {
            state: state as i32,
            capabilities,
            ..Default::default()
        };
        let offered = vec![HELPER_CAPABILITY.to_string()];
        assert!(helper_offers_fabric(&status(
            State::Running,
            offered.clone()
        )));
        for state in [
            State::Unknown,
            State::Absent,
            State::Stopped,
            State::Incompatible,
            State::Refused,
        ] {
            assert!(!helper_offers_fabric(&status(state, offered.clone())));
        }
        assert!(!helper_offers_fabric(&status(
            State::Running,
            vec!["action.write_kernel_knobs".into()]
        )));
    }

    #[test]
    fn values_the_sudoers_rule_would_refuse_are_refused_before_sudo_is_asked() {
        let port = |netdev: &str, name: &str, cidr: &str, mtu: u32| ConfigureFabric {
            interfaces: vec![crate::proto::FabricInterface {
                netdev: netdev.into(),
                connection_name: name.into(),
                cidr: cidr.into(),
                mtu,
            }],
            ..Default::default()
        };
        assert!(check_sudo_values(&port(
            "enp1s0f0np0",
            "spark-pulse-enp1s0f0np0",
            "10.0.0.2/24",
            9000
        ))
        .is_ok());
        for bad in [
            port("a b", "spark-pulse-a", "10.0.0.2/24", 9000),
            port("eth0", "Wired connection 1", "10.0.0.2/24", 9000),
            port(
                "eth0",
                "spark-pulse-eth0",
                "10.0.0.2/24 ipv4.dns 1.1.1.1",
                9000,
            ),
            port("eth0", "spark-pulse-eth0", "10.0.0.2/24", 0),
        ] {
            let refused = check_sudo_values(&bad).unwrap_err();
            assert!(
                refused.message.contains("nothing was changed"),
                "{}",
                refused.message
            );
        }
    }

    #[test]
    fn every_port_is_validated_before_any_is_changed() {
        let dir = tempfile::tempdir().unwrap();
        let paths = paths_in(dir.path());
        let seen = fake_actions(&paths.actions, Box::new(|_, _| done(&["brought it up"])));
        let run = configure_through_helper(&two_ports(), &paths);
        assert!(
            matches!(&run, HelperRun::Done(steps) if steps.len() == 2),
            "{run:?}"
        );
        let sent = seen.lock().unwrap();
        let order: Vec<(&str, bool)> = sent
            .iter()
            .map(|p| (p.netdev.as_str(), p.validate_only))
            .collect();
        assert_eq!(
            order,
            vec![
                ("enp1s0f0np0", true),
                ("enp1s0f1np1", true),
                ("enp1s0f0np0", false),
                ("enp1s0f1np1", false),
            ]
        );
        assert_eq!(sent[3].cidr, "192.168.177.11/24");
        assert_eq!(sent[3].mtu, 9000);
    }

    #[test]
    fn a_port_the_helper_refuses_to_validate_stops_everything_before_a_change() {
        let dir = tempfile::tempdir().unwrap();
        let paths = paths_in(dir.path());
        let seen = fake_actions(
            &paths.actions,
            Box::new(|port, _| {
                if port.netdev == "enp1s0f1np1" {
                    refuse("enp1s0f1np1 is not behind an RDMA device")
                } else {
                    done(&[])
                }
            }),
        );
        match configure_through_helper(&two_ports(), &paths) {
            HelperRun::Refused(e) => {
                assert_eq!(e.kind, "HelperRefused");
                assert!(
                    e.message.contains("not behind an RDMA device"),
                    "{}",
                    e.message
                );
            }
            other => panic!("{other:?}"),
        }
        assert!(seen.lock().unwrap().iter().all(|p| p.validate_only));
    }

    #[test]
    fn a_failure_after_a_port_changed_reports_what_changed() {
        let dir = tempfile::tempdir().unwrap();
        let paths = paths_in(dir.path());
        let seen = fake_actions(
            &paths.actions,
            Box::new(|port, _| {
                if !port.validate_only && port.netdev == "enp1s0f1np1" {
                    fail(hp::FailureKind::Partial, "nmcli connection up: timed out")
                } else {
                    done(&["brought it up"])
                }
            }),
        );
        match configure_through_helper(&two_ports(), &paths) {
            HelperRun::Partial {
                steps,
                changed,
                error,
            } => {
                // The finished port and the one that failed.
                assert_eq!(changed, vec!["enp1s0f0np0", "enp1s0f1np1"]);
                assert_eq!(steps, vec!["brought it up"]);
                assert!(error.contains("timed out"), "{error}");
                assert!(error.contains("enp1s0f0np0"), "{error}");
                assert!(
                    error.contains("enp1s0f1np1 may be half-configured"),
                    "{error}"
                );
            }
            other => panic!("{other:?}"),
        }
        assert_eq!(seen.lock().unwrap().len(), 4);
    }

    #[test]
    fn a_failure_partway_names_the_ports_never_attempted() {
        let dir = tempfile::tempdir().unwrap();
        let paths = paths_in(dir.path());
        fake_actions(
            &paths.actions,
            Box::new(|port, _| {
                if !port.validate_only && port.netdev == "enp1s0f1np1" {
                    fail(hp::FailureKind::Partial, "nmcli connection up: timed out")
                } else {
                    done(&["up"])
                }
            }),
        );
        let three = ConfigureFabric {
            interfaces: vec![
                interface("enp1s0f0np0"),
                interface("enp1s0f1np1"),
                interface("enP2p1s0f0np0"),
            ],
            peers: vec![],
        };
        match configure_through_helper(&three, &paths) {
            HelperRun::Partial { error, .. } => {
                assert!(error.contains("not attempted: enP2p1s0f0np0"), "{error}");
            }
            other => panic!("{other:?}"),
        }
    }

    #[test]
    fn is_unavailable_covers_a_connect_that_failed_and_a_close_with_no_reply() {
        assert!(helper::is_unavailable(helper::NOT_DELIVERED));
        assert!(helper::is_unavailable(helper::UNAVAILABLE));
        for kind in [helper::TIMEOUT, helper::PROTOCOL, "ValueError"] {
            assert!(!helper::is_unavailable(kind), "{kind}");
        }
    }

    #[test]
    fn only_a_partial_failure_marks_the_first_port_half_configured() {
        let dir = tempfile::tempdir().unwrap();
        let paths = paths_in(dir.path());
        fake_actions(
            &paths.actions,
            Box::new(|port, _| {
                if port.validate_only {
                    done(&[])
                } else {
                    fail(
                        hp::FailureKind::Partial,
                        "nmcli: no; done before it: quieted the profile \"old\"",
                    )
                }
            }),
        );
        match configure_through_helper(&two_ports(), &paths) {
            HelperRun::Partial { changed, error, .. } => {
                assert_eq!(changed, vec!["enp1s0f0np0"]);
                assert!(error.contains("quieted the profile"), "{error}");
                assert!(
                    error.contains("enp1s0f0np0 may be half-configured"),
                    "{error}"
                );
            }
            other => panic!("{other:?}"),
        }
    }

    #[test]
    fn a_failure_before_any_change_is_not_marked_and_sudo_does_a_failed_port() {
        // FAILED on the first port after validation: nothing changed, so the
        // helper was unable and sudo is used.
        let dir = tempfile::tempdir().unwrap();
        let paths = paths_in(dir.path());
        fake_actions(
            &paths.actions,
            Box::new(|port, _| {
                if port.validate_only {
                    done(&[])
                } else {
                    fail(hp::FailureKind::Failed, "cannot list profiles")
                }
            }),
        );
        assert!(matches!(
            configure_through_helper(&two_ports(), &paths),
            HelperRun::Unavailable(_)
        ));
        // INVALID_ARGUMENT with nothing changed: reported, final, no port marked.
        let dir = tempfile::tempdir().unwrap();
        let paths = paths_in(dir.path());
        fake_actions(
            &paths.actions,
            Box::new(|port, _| {
                if port.validate_only {
                    done(&[])
                } else {
                    refuse("no")
                }
            }),
        );
        assert!(matches!(
            configure_through_helper(&two_ports(), &paths),
            HelperRun::Refused(_)
        ));
        // FAILED on the second port, after the first changed: reported without
        // marking the second as changed, and no sudo.
        let dir = tempfile::tempdir().unwrap();
        let paths = paths_in(dir.path());
        fake_actions(
            &paths.actions,
            Box::new(|port, _| {
                if !port.validate_only && port.netdev == "enp1s0f1np1" {
                    fail(hp::FailureKind::Failed, "cannot list profiles")
                } else {
                    done(&["up"])
                }
            }),
        );
        match configure_through_helper(&two_ports(), &paths) {
            HelperRun::Partial { changed, error, .. } => {
                assert_eq!(changed, vec!["enp1s0f0np0"]);
                assert!(!error.contains("half-configured"), "{error}");
                assert!(error.contains("cannot list profiles"), "{error}");
            }
            other => panic!("{other:?}"),
        }
    }

    #[test]
    fn a_helper_that_cannot_run_nmcli_fails_validation_and_sudo_is_used() {
        // REFUSED is the helper's own policy (busy), not a verdict on the
        // request, so it falls back too.
        for kind in [
            hp::FailureKind::Failed,
            hp::FailureKind::Unsupported,
            hp::FailureKind::Refused,
        ] {
            let dir = tempfile::tempdir().unwrap();
            let paths = paths_in(dir.path());
            fake_actions(&paths.actions, Box::new(move |_, _| fail(kind, "no nmcli")));
            assert!(matches!(
                configure_through_helper(&two_ports(), &paths),
                HelperRun::Unavailable(_)
            ));
        }
        // But the request being refused outright is final.
        let dir = tempfile::tempdir().unwrap();
        let paths = paths_in(dir.path());
        fake_actions(&paths.actions, Box::new(|_, _| refuse("bad cidr")));
        assert!(matches!(
            configure_through_helper(&two_ports(), &paths),
            HelperRun::Refused(_)
        ));
    }

    #[test]
    fn a_unit_that_cannot_be_connected_to_falls_back_but_one_that_goes_quiet_does_not() {
        // Nobody listens: the connect fails, the request never reached anything.
        let dir = tempfile::tempdir().unwrap();
        let paths = paths_in(dir.path());
        assert!(matches!(
            configure_through_helper(&two_ports(), &paths),
            HelperRun::Unavailable(_)
        ));
        // Validation gets no reply: still nothing changed, so sudo is fine.
        let dir = tempfile::tempdir().unwrap();
        let paths = paths_in(dir.path());
        fake_actions(&paths.actions, Box::new(|_, _| None));
        assert!(matches!(
            configure_through_helper(&two_ports(), &paths),
            HelperRun::Unavailable(_)
        ));
        // Validation passes and the first change gets no reply: the helper may
        // have acted, so no sudo.
        let dir = tempfile::tempdir().unwrap();
        let paths = paths_in(dir.path());
        fake_actions(
            &paths.actions,
            Box::new(|port, _| if port.validate_only { done(&[]) } else { None }),
        );
        match configure_through_helper(&two_ports(), &paths) {
            HelperRun::Partial { changed, error, .. } => {
                assert_eq!(changed, vec!["enp1s0f0np0"]);
                assert!(error.contains("may be half-configured"), "{error}");
            }
            other => panic!("{other:?}"),
        }
    }

    #[test]
    fn a_unit_that_dies_after_a_port_changed_is_partial_and_does_not_fall_back() {
        let dir = tempfile::tempdir().unwrap();
        let paths = paths_in(dir.path());
        fake_actions(
            &paths.actions,
            Box::new(|port, _| {
                if !port.validate_only && port.netdev == "enp1s0f1np1" {
                    None
                } else {
                    done(&["up"])
                }
            }),
        );
        assert!(matches!(
            configure_through_helper(&two_ports(), &paths),
            HelperRun::Partial { .. }
        ));
    }
}
