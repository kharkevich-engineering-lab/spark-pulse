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

/// `name -> device` for every NetworkManager connection profile.
fn connections() -> Vec<(String, String)> {
    let listing = match nmcli(&["-t", "-f", "NAME,DEVICE", "connection", "show"]) {
        Ok(text) => text,
        Err(_) => return Vec::new(),
    };
    parse_connections(&listing)
}

/// Split `nmcli -t -f NAME,DEVICE connection show` output into `(name, device)`.
///
/// The name may itself contain a colon (`-t` does not quote it), so the device
/// is taken from the *last* colon, not the first.
fn parse_connections(listing: &str) -> Vec<(String, String)> {
    listing
        .lines()
        .filter(|line| !line.trim().is_empty())
        .filter_map(|line| {
            let idx = line.rfind(':')?;
            Some((line[..idx].to_string(), line[idx + 1..].to_string()))
        })
        .collect()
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
/// the agent's own either way, and `via` says which path ran. A helper that
/// *refuses* is final: it is reported, never retried over sudo.
pub fn configure(
    request: &ConfigureFabric,
    helper_paths: &helper::Paths,
) -> Result<FabricResult, OpError> {
    let via_helper = helper_offers_fabric(&helper::probe(helper_paths, hp::Unit::Actions));
    let steps = if via_helper {
        configure_through_helper(request, helper_paths)?
    } else {
        configure_through_sudo(request)?
    };
    read_back(
        request,
        steps,
        if via_helper { VIA_HELPER } else { VIA_SUDO },
    )
}

/// Is the `actions` unit RUNNING and offering the action? Anything else
/// (absent, stopped, refused, unknown, or a helper without this action) keeps
/// the sudo path, which is what runs on a node without a helper.
fn helper_offers_fabric(actions: &UnitStatus) -> bool {
    actions.state == State::Running as i32
        && actions.capabilities.iter().any(|c| c == HELPER_CAPABILITY)
}

/// One `ConfigureFabricPort` per interface. The helper names the connection
/// itself (`spark-pulse-<netdev>`): the control plane's `connection_name` is not
/// sent, so it cannot be used to make the helper touch another profile.
fn configure_through_helper(
    request: &ConfigureFabric,
    paths: &helper::Paths,
) -> Result<Vec<String>, OpError> {
    let mut steps = Vec::new();
    for (index, interface) in request.interfaces.iter().enumerate() {
        let envelope = hp::HelperRequest {
            id: index as u64 + 1,
            action: Some(hp::helper_request::Action::ConfigureFabricPort(
                hp::ConfigureFabricPort {
                    netdev: interface.netdev.clone(),
                    cidr: interface.cidr.clone(),
                    mtu: interface.mtu,
                },
            )),
        };
        let answer = helper::invoke(
            paths,
            &InvokeHelper {
                unit: hp::Unit::Actions as i32,
                request: envelope.encode_to_vec(),
            },
        )?;
        let reply = hp::HelperReply::decode(answer.reply.as_slice()).map_err(|e| {
            OpError::new(
                "HelperProtocolError",
                format!("the helper's reply does not decode: {e}"),
            )
        })?;
        match reply.outcome {
            Some(hp::helper_reply::Outcome::FabricPort(done)) => steps.extend(done.steps),
            Some(hp::helper_reply::Outcome::Failure(failure)) => {
                let kind = hp::FailureKind::try_from(failure.kind)
                    .map(|k| k.as_str_name())
                    .unwrap_or("FAILED");
                // Nothing is retried over sudo: the helper understood and said no.
                return Err(OpError::new(
                    "HelperRefused",
                    format!(
                        "the helper refused {} ({kind}): {}",
                        interface.netdev, failure.detail
                    ),
                ));
            }
            other => {
                return Err(OpError::new(
                    "HelperProtocolError",
                    format!("the helper answered ConfigureFabricPort with {other:?}"),
                ));
            }
        }
    }
    Ok(steps)
}

fn configure_through_sudo(request: &ConfigureFabric) -> Result<Vec<String>, OpError> {
    let mut steps: Vec<String> = Vec::new();
    let existing = connections();
    let ours: std::collections::BTreeSet<&str> = request
        .interfaces
        .iter()
        .map(|i| i.netdev.as_str())
        .collect();

    // Quiet any other profile that would autoconnect on a port we are about to
    // own, so a leftover DHCP profile does not fight the static one.
    for (name, device) in &existing {
        if !ours.contains(device.as_str()) {
            continue;
        }
        if request
            .interfaces
            .iter()
            .any(|i| &i.connection_name == name)
        {
            continue; // our own profile, handled below
        }
        if sudo_nmcli(&["connection", "modify", name, "connection.autoconnect", "no"]).is_ok() {
            let _ = sudo_nmcli(&["connection", "down", name]);
            steps.push(format!("quieted the profile {name:?} on {device}"));
        }
    }

    for interface in &request.interfaces {
        let name = interface.connection_name.as_str();
        let mtu = interface.mtu.to_string();
        let known = existing.iter().any(|(n, _)| n == name);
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
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::proto::FabricInterface;
    use std::io::{Read, Write};
    use std::os::unix::net::UnixListener;
    use std::sync::{Arc, Mutex};

    #[test]
    fn a_connection_name_may_itself_contain_a_colon() {
        // `nmcli -t` does not quote the name, so the device is the last field.
        let listing = "Wired connection 1:enp1s0f1np1\nspark:pulse:enP2p1s0f1np1\n\n";
        assert_eq!(
            parse_connections(listing),
            vec![
                ("Wired connection 1".to_string(), "enp1s0f1np1".to_string()),
                ("spark:pulse".to_string(), "enP2p1s0f1np1".to_string()),
            ]
        );
    }

    #[test]
    fn a_profile_with_no_device_is_skipped_cleanly() {
        // A profile not bound to a device shows an empty last field, never a panic.
        assert_eq!(
            parse_connections("lo:lo\nunbound:\n"),
            vec![
                ("lo".to_string(), "lo".to_string()),
                ("unbound".to_string(), "".to_string()),
            ]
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

    /// A stand-in for the `actions` unit: answers a `Hello` with the fabric
    /// capability and every `ConfigureFabricPort` with `answer`, keeping the
    /// requests it was sent.
    fn fake_actions(
        socket: &std::path::Path,
        answer: hp::helper_reply::Outcome,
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
                        log.lock().unwrap().push(port);
                        answer.clone()
                    }
                    _ => hp::helper_reply::Outcome::Hello(hp::HelloReply {
                        protocol_version: spark_pulse_helper::PROTOCOL_VERSION,
                        helper_version: "t".into(),
                        binary_sha256: "t".into(),
                        unit: hp::Unit::Actions as i32,
                        capabilities: vec![HELPER_CAPABILITY.to_string()],
                        unavailable: vec![],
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
            binary: dir.join("spark-pulse-helper"),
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
        // Running, but an older helper that does not know the action.
        assert!(!helper_offers_fabric(&status(
            State::Running,
            vec!["action.write_kernel_knobs".into()]
        )));
    }

    #[test]
    fn each_port_goes_to_the_helper_without_a_connection_name() {
        let dir = tempfile::tempdir().unwrap();
        let paths = paths_in(dir.path());
        let seen = fake_actions(
            &paths.actions,
            hp::helper_reply::Outcome::FabricPort(hp::FabricPortConfigured {
                connection_name: "spark-pulse-x".into(),
                steps: vec!["brought it up".into()],
            }),
        );
        let request = ConfigureFabric {
            interfaces: vec![interface("enp1s0f0np0"), interface("enp1s0f1np1")],
            peers: vec![],
        };
        let steps = configure_through_helper(&request, &paths).unwrap();
        assert_eq!(steps, vec!["brought it up", "brought it up"]);
        let sent = seen.lock().unwrap();
        assert_eq!(sent.len(), 2);
        assert_eq!(sent[0].netdev, "enp1s0f0np0");
        assert_eq!(sent[1].cidr, "192.168.177.11/24");
        assert_eq!(sent[1].mtu, 9000);
    }

    #[test]
    fn a_helper_refusal_is_reported_and_the_next_port_is_not_tried() {
        let dir = tempfile::tempdir().unwrap();
        let paths = paths_in(dir.path());
        let seen = fake_actions(
            &paths.actions,
            hp::helper_reply::Outcome::Failure(hp::Failure {
                kind: hp::FailureKind::InvalidArgument as i32,
                detail: "enp1s0f0np0 is not behind an RDMA device".into(),
            }),
        );
        let request = ConfigureFabric {
            interfaces: vec![interface("enp1s0f0np0"), interface("enp1s0f1np1")],
            peers: vec![],
        };
        let error = configure_through_helper(&request, &paths).unwrap_err();
        assert_eq!(error.kind, "HelperRefused");
        assert!(
            error.message.contains("INVALID_ARGUMENT"),
            "{}",
            error.message
        );
        assert!(error.message.contains("not behind an RDMA device"));
        assert_eq!(seen.lock().unwrap().len(), 1);
    }
}
