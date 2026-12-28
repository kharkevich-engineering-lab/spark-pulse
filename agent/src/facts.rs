//! What this machine says about itself.
//!
//! Two of these fields are interop surface rather than telemetry, and the
//! reasons are worth keeping next to the code:
//!
//! * `machine_id` is **diagnostic only**. DGX Sparks ship duplicates, so it
//!   may never be identity; it is collected so the control plane can warn that
//!   two nodes claim one.
//! * `stable_fingerprint` is compared against what enrolment recorded on
//!   every connection, so a reimage is *detected* rather than inferred. It
//!   must therefore hash only what a reboot cannot move. Memory is not one of
//!   those: `sysconf(_SC_PHYS_PAGES)` is what the kernel has left after its own
//!   reservations, and on a DGX Spark it moved by one 4 KiB page across a
//!   reboot — inside a hash, indistinguishable from different hardware, so a
//!   peer was denied as reimaged. `hardware_fingerprint`, which did hash it, is
//!   still sent unchanged for control planes that know no other field.
//!
//! * `fingerprint_v2` (with `fingerprint_version`) is the versioned print the
//!   ledger migrates to: the permanent MAC addresses of physical NICs plus the
//!   board serial. Interface names are not hardware, so a renamed interface or
//!   Podman's bridges no longer move it. `stable_fingerprint` is still sent
//!   unchanged for a control plane that knows only that.
//!
//! Nothing here may fail. An agent that cannot describe its GPUs must still
//! connect and say so; a probe that needs `nvidia-smi` must never be able to
//! stop a node reporting in.

use std::collections::BTreeSet;
use std::fs;
use std::path::Path;
use std::sync::OnceLock;

use sha2::{Digest, Sha256};

use crate::proto::{FabricPortStat, FabricStats, NetworkInterface, NodeFacts, RoceLink};

/// The agent's version, which is *spark-pulse's* version, stamped in at build
/// time from `pyproject.toml`.
///
/// One product, one version. The doctor compares what a node reports against
/// what the control plane is, and reports a difference as needing a reinstall
/// — so an agent versioned independently would make that warning fire on every
/// node for ever and mean nothing.
pub const AGENT_VERSION: &str = env!("SPARK_PULSE_VERSION");

/// Places a board serial shows up, most specific first.
///
/// The device-tree entry is where an ARM64 DGX Spark carries it; the DMI ones
/// cover x86 development boxes. `product_uuid` is root-only, so an agent
/// running unprivileged simply falls through to the composite fingerprint.
const SERIAL_PATHS: &[&str] = &[
    "/proc/device-tree/serial-number",
    "/sys/class/dmi/id/product_uuid",
    "/sys/class/dmi/id/board_serial",
    "/sys/class/dmi/id/product_serial",
];

const SERIAL_PLACEHOLDERS: &[&str] = &["none", "unknown", "to be filled by o.e.m."];

fn read_trimmed(path: impl AsRef<Path>) -> Option<String> {
    let raw = fs::read(path).ok()?;
    let text = String::from_utf8_lossy(&raw);
    let value = text.trim().trim_matches('\0').trim().to_string();
    (!value.is_empty()).then_some(value)
}

/// `/etc/machine-id` (a Mac's hardware UUID), or empty. Diagnostic only — see
/// the module docs.
pub fn read_machine_id() -> String {
    #[cfg(target_os = "macos")]
    {
        crate::macos::platform_uuid()
    }
    #[cfg(not(target_os = "macos"))]
    {
        linux_machine_id()
    }
}

#[cfg(not(target_os = "macos"))]
fn linux_machine_id() -> String {
    for candidate in ["/etc/machine-id", "/var/lib/dbus/machine-id"] {
        if let Some(value) = read_trimmed(candidate) {
            return value;
        }
    }
    String::new()
}

/// The kernel's boot id, or empty. Changes on every reboot.
pub fn read_boot_id() -> String {
    #[cfg(target_os = "macos")]
    {
        crate::macos::boot_id()
    }
    #[cfg(not(target_os = "macos"))]
    {
        read_trimmed("/proc/sys/kernel/random/boot_id").unwrap_or_default()
    }
}

/// `uname(2)`, which is what Python's `platform.uname()` and
/// `socket.gethostname()` read underneath.
///
/// Read through `uname` rather than out of `/proc`, even though a node is
/// always Linux: `/proc/sys/kernel/hostname` does not exist on a developer's
/// machine, so a `/proc`-only reader reports an empty hostname there and an
/// empty hostname *feeds the fingerprint's neighbours in the facts an operator
/// reads*. A fact that is right on the node and wrong everywhere else is a
/// fact nobody can test.
fn uname() -> Option<libc::utsname> {
    // SAFETY: uname fills a struct we own; it cannot fail for a valid pointer
    // other than by returning non-zero, which is checked.
    let mut info: libc::utsname = unsafe { std::mem::zeroed() };
    (unsafe { libc::uname(&mut info) } == 0).then_some(info)
}

fn from_c(field: &[libc::c_char]) -> String {
    let bytes: Vec<u8> = field
        .iter()
        .take_while(|c| **c != 0)
        .map(|c| *c as u8)
        .collect();
    String::from_utf8_lossy(&bytes).to_string()
}

fn hostname() -> String {
    match uname() {
        Some(info) => from_c(&info.nodename),
        None => std::env::var("HOSTNAME").unwrap_or_default(),
    }
}

/// The platform name for a `uname` system and machine: Linux on `x86_64` is
/// `linux/amd64` and on `aarch64` is `linux/arm64`, the names an image index
/// uses; an Apple Silicon Mac is `darwin/arm64`. Another machine is returned
/// as itself, so a new architecture is reported rather than lost. Either one
/// empty is unknown, and so is the platform. Pure.
pub fn oci_platform(system: &str, machine: &str) -> String {
    if system.is_empty() {
        return String::new();
    }
    let arch = match machine {
        "" => return String::new(),
        "x86_64" | "amd64" => "amd64",
        "aarch64" | "arm64" => "arm64",
        other => other,
    };
    format!("{}/{arch}", system.to_ascii_lowercase())
}

fn platform() -> String {
    match uname() {
        Some(info) => oci_platform(&from_c(&info.sysname), &from_c(&info.machine)),
        None => String::new(),
    }
}

/// `"<system> <release>"`, matching Python's `platform.uname()` pair.
fn kernel() -> String {
    match uname() {
        Some(info) => format!("{} {}", from_c(&info.sysname), from_c(&info.release)),
        None => String::new(),
    }
}

fn os_release() -> String {
    #[cfg(target_os = "macos")]
    {
        let release = crate::macos::os_release();
        if !release.is_empty() {
            return release;
        }
    }
    if let Ok(text) = fs::read_to_string("/etc/os-release") {
        for line in text.lines() {
            if let Some(value) = line.strip_prefix("PRETTY_NAME=") {
                return value.trim().trim_matches('"').to_string();
            }
        }
    }
    kernel()
}

/// Total physical memory, via `sysconf`. Reported; only the legacy print hashes it.
fn memory_bytes() -> u64 {
    #[cfg(target_os = "macos")]
    {
        crate::macos::memory_bytes()
    }
    #[cfg(not(target_os = "macos"))]
    {
        linux_memory_bytes()
    }
}

#[cfg(not(target_os = "macos"))]
fn linux_memory_bytes() -> u64 {
    // SAFETY: sysconf takes an int and returns a long; both names are POSIX
    // and neither can trap. A negative return means "unlimited or unknown".
    let page = unsafe { libc::sysconf(libc::_SC_PAGE_SIZE) };
    let pages = unsafe { libc::sysconf(libc::_SC_PHYS_PAGES) };
    if page <= 0 || pages <= 0 {
        return 0;
    }
    (page as u64).saturating_mul(pages as u64)
}

fn cpu_count() -> u32 {
    std::thread::available_parallelism()
        .map(|n| n.get() as u32)
        .unwrap_or(0)
}

/// Classify an interface by name. Same rules, same order, as
/// `spark_pulse.tools.discovery._classify_interface` — a second classification
/// that disagreed would change the fingerprint, which is why
/// `tests/facts.rs` walks the same table.
pub fn classify_interface(name: &str) -> &'static str {
    if name == "lo" {
        return "loopback";
    }
    // `veth*` is the host end of a container's cable. It is docker, and it
    // has to be: the fingerprint excludes docker interfaces precisely so a
    // container starting or stopping does not change it, and a veth counted
    // as hardware made exactly that happen.
    // Podman's bridges are the same thing under its own names: `podman*`
    // (netavark) and `cni-podman*` (CNI), each made when a network first gets
    // a container. The class stays "docker": it means a container runtime's.
    const CONTAINER_PREFIXES: &[&str] = &["docker", "br-", "veth", "podman", "cni-podman"];
    if CONTAINER_PREFIXES
        .iter()
        .any(|prefix| name.starts_with(prefix))
    {
        return "docker";
    }
    if name.starts_with("ib") || name.starts_with("mlx5") {
        return "infiniband";
    }
    if name.starts_with("eth") || name.starts_with("en") {
        return "ethernet";
    }
    "other"
}

/// The interfaces the kernel enumerates, and the RoCE device names beside them.
///
/// Names come from `getifaddrs`, which every unix has, and the details that
/// only Linux publishes — MTU and link state, under `/sys/class/net` — are
/// read on top when they are there. Enumerating from `/sys` alone would mean
/// an agent that reports no interfaces at all anywhere but Linux, and
/// therefore an empty hardware fingerprint on a control plane that is a
/// developer's machine. A fact that is right on a node and absent everywhere
/// it can be tested is a fact nobody can test.
pub fn interfaces() -> (Vec<NetworkInterface>, Vec<String>) {
    let mut found: Vec<NetworkInterface> = Vec::new();
    #[cfg(target_os = "macos")]
    let links = crate::macos::links();
    for name in interface_names() {
        #[cfg(target_os = "macos")]
        let (mtu, is_up) = links
            .get(&name)
            .map(|link| (link.mtu, link.is_up))
            .unwrap_or_default();
        #[cfg(not(target_os = "macos"))]
        let (mtu, is_up) = sysfs_link(&name);
        #[cfg(target_os = "macos")]
        let kind = crate::macos::interface_kind(&name).unwrap_or_else(|| classify_interface(&name));
        #[cfg(not(target_os = "macos"))]
        let kind = classify_interface(&name);
        let (ip, prefix_length) = ipv4_for(&name).unwrap_or_default();
        found.push(NetworkInterface {
            ip,
            prefix_length,
            mtu,
            is_up,
            r#type: kind.to_string(),
            name,
        });
    }
    found.sort_by(|a, b| a.name.cmp(&b.name));

    let mut hcas: BTreeSet<String> = BTreeSet::new();
    if let Ok(entries) = fs::read_dir("/sys/class/infiniband") {
        for entry in entries.flatten() {
            hcas.insert(entry.file_name().to_string_lossy().to_string());
        }
    }
    (found, hcas.into_iter().collect())
}

/// An interface's MTU and whether its link is up, from sysfs.
#[cfg(not(target_os = "macos"))]
fn sysfs_link(name: &str) -> (u32, bool) {
    let base = Path::new("/sys/class/net").join(name);
    let mtu = read_trimmed(base.join("mtu"))
        .and_then(|v| v.parse::<u32>().ok())
        .unwrap_or(0);
    // `operstate` is "up", "down", "unknown"… Loopback reports "unknown"
    // while being perfectly up, so carrier is consulted too.
    let operstate = read_trimmed(base.join("operstate")).unwrap_or_default();
    let is_up = operstate == "up"
        || (operstate == "unknown" && read_trimmed(base.join("carrier")).as_deref() == Some("1"));
    (mtu, is_up)
}

/// Every interface name this machine has, once each.
fn interface_names() -> Vec<String> {
    use std::ffi::CStr;

    let mut names: BTreeSet<String> = BTreeSet::new();
    let mut head: *mut libc::ifaddrs = std::ptr::null_mut();
    // SAFETY: getifaddrs allocates a list freed below; each pointer is
    // null-checked before it is read and none is retained.
    if unsafe { libc::getifaddrs(&mut head) } == 0 {
        let mut cursor = head;
        while !cursor.is_null() {
            let entry = unsafe { &*cursor };
            cursor = entry.ifa_next;
            if !entry.ifa_name.is_null() {
                names.insert(
                    unsafe { CStr::from_ptr(entry.ifa_name) }
                        .to_string_lossy()
                        .into_owned(),
                );
            }
        }
        unsafe { libc::freeifaddrs(head) };
    }
    // `/sys` can list an interface `getifaddrs` does not — one that is down
    // and has no address at all — and those still describe the hardware.
    if let Ok(entries) = fs::read_dir("/sys/class/net") {
        for entry in entries.flatten() {
            names.insert(entry.file_name().to_string_lossy().into_owned());
        }
    }
    names.into_iter().collect()
}

/// The first non-loopback IPv4 address on an interface, with its prefix length.
///
/// Read from the kernel rather than by shelling out to `ip`: a fact-gathering
/// path that forks is a fact-gathering path that can hang.
fn ipv4_for(name: &str) -> Option<(String, u32)> {
    ipv4_via_getifaddrs(name)
}

fn ipv4_via_getifaddrs(want: &str) -> Option<(String, u32)> {
    use std::ffi::CStr;
    let mut head: *mut libc::ifaddrs = std::ptr::null_mut();
    // SAFETY: getifaddrs allocates a list we free below; we only read fields
    // after null-checking each pointer, and never retain any of them.
    if unsafe { libc::getifaddrs(&mut head) } != 0 {
        return None;
    }
    let mut answer = None;
    let mut cursor = head;
    while !cursor.is_null() {
        let entry = unsafe { &*cursor };
        cursor = entry.ifa_next;
        if entry.ifa_name.is_null() || entry.ifa_addr.is_null() {
            continue;
        }
        let name = unsafe { CStr::from_ptr(entry.ifa_name) }.to_string_lossy();
        if name != want {
            continue;
        }
        let addr = unsafe { &*entry.ifa_addr };
        if addr.sa_family as i32 != libc::AF_INET {
            continue;
        }
        let sin = unsafe { &*(entry.ifa_addr as *const libc::sockaddr_in) };
        let octets = u32::from_be(sin.sin_addr.s_addr).to_be_bytes();
        let text = format!("{}.{}.{}.{}", octets[0], octets[1], octets[2], octets[3]);
        if text != "127.0.0.1" {
            let prefix = if entry.ifa_netmask.is_null() {
                0
            } else {
                // SAFETY: for an AF_INET address the netmask is a sockaddr_in
                // of the same family, and it was null-checked above.
                let mask = unsafe { &*(entry.ifa_netmask as *const libc::sockaddr_in) };
                u32::from_be(mask.sin_addr.s_addr).count_ones()
            };
            answer = Some((text, prefix));
            break;
        }
    }
    // SAFETY: `head` came from getifaddrs and is freed exactly once.
    unsafe { libc::freeifaddrs(head) };
    answer
}

/// Every IPv4 address a netdev holds as `address/prefix`, in the order the
/// kernel lists them (a link-local one may come first). Unlike [`interfaces`],
/// nothing is filtered: the doctor wants what is really there.
pub fn ipv4_cidrs(want: &str) -> Vec<String> {
    use std::ffi::CStr;
    let mut found = Vec::new();
    let mut head: *mut libc::ifaddrs = std::ptr::null_mut();
    // SAFETY: as in `ipv4_via_getifaddrs`: the list is freed below and every
    // pointer is null-checked before it is read.
    if unsafe { libc::getifaddrs(&mut head) } != 0 {
        return found;
    }
    let mut cursor = head;
    while !cursor.is_null() {
        let entry = unsafe { &*cursor };
        cursor = entry.ifa_next;
        if entry.ifa_name.is_null() || entry.ifa_addr.is_null() {
            continue;
        }
        if unsafe { CStr::from_ptr(entry.ifa_name) }.to_string_lossy() != want {
            continue;
        }
        if unsafe { &*entry.ifa_addr }.sa_family as i32 != libc::AF_INET {
            continue;
        }
        let sin = unsafe { &*(entry.ifa_addr as *const libc::sockaddr_in) };
        let o = u32::from_be(sin.sin_addr.s_addr).to_be_bytes();
        let prefix = if entry.ifa_netmask.is_null() {
            0
        } else {
            let mask = unsafe { &*(entry.ifa_netmask as *const libc::sockaddr_in) };
            u32::from_be(mask.sin_addr.s_addr).count_ones()
        };
        found.push(format!("{}.{}.{}.{}/{}", o[0], o[1], o[2], o[3], prefix));
    }
    // SAFETY: `head` came from getifaddrs and is freed exactly once.
    unsafe { libc::freeifaddrs(head) };
    found
}

fn board_serial() -> String {
    for candidate in SERIAL_PATHS {
        if let Some(value) = read_trimmed(candidate) {
            if !SERIAL_PLACEHOLDERS.contains(&value.to_lowercase().as_str()) {
                return value;
            }
        }
    }
    String::new()
}

/// A stable-across-reboots, unstable-across-reimage hardware fingerprint.
///
/// A board serial when the hardware exposes one, otherwise a composite of the
/// things that describe the machine rather than its configuration.
///
/// **This consults the machine**, which is why the composite half is a
/// separate function: on hardware that publishes a serial — including every
/// cloud VM, which is where tests run — the serial wins and the arguments are
/// never read. A test of the composite that went through here would pass on a
/// laptop and assert nothing on a CI runner.
pub fn fingerprint(interfaces: &[NetworkInterface], machine_id: &str, cpu_count: u32) -> String {
    let serial = serial_fingerprint();
    if !serial.is_empty() {
        return serial;
    }
    composite_fingerprint(&identifying_names(interfaces), machine_id, cpu_count)
}

/// The fingerprint control planes before `stable_fingerprint` compare.
///
/// The same serial branch, and a composite that also hashes the memory size —
/// which is exactly what made it unstable. Kept only so a rollback to such a
/// control plane, which reads nothing else, finds what it recorded.
pub fn legacy_fingerprint(
    interfaces: &[NetworkInterface],
    machine_id: &str,
    cpu_count: u32,
    memory_bytes: u64,
) -> String {
    let serial = serial_fingerprint();
    if !serial.is_empty() {
        return serial;
    }
    legacy_composite_fingerprint(
        &identifying_names(interfaces),
        machine_id,
        cpu_count,
        memory_bytes,
    )
}

fn serial_fingerprint() -> String {
    let serial = board_serial();
    if serial.is_empty() {
        return serial;
    }
    hex(Sha256::digest(format!("serial:{serial}").as_bytes()))
}

/// The interface names that describe the *hardware*, sorted.
///
/// Docker's interfaces are excluded because they appear and vanish with
/// workloads: a fingerprint that changed when a container started would be
/// useless for detecting a reimage.
///
/// **Which names those are is frozen here, not read from
/// [`classify_interface`].** The ledger compares this print exactly, so a
/// rule that changed under it would deny every enrolled node it newly
/// excludes as reimaged on upgrade. Podman's bridges (#169) are container
/// interfaces to the classifier and still count here. That is why this print
/// is the v1 and stays as it is: the versioned print ([`fingerprint_v2`],
/// from permanent MAC addresses) is what the ledger migrates to, the way
/// `stable_fingerprint` replaced the memory-hashing one.
pub fn identifying_names(interfaces: &[NetworkInterface]) -> Vec<&str> {
    let mut names: Vec<&str> = interfaces
        .iter()
        .filter(|i| !i.name.is_empty() && !excluded_from_print(&i.name))
        .map(|i| i.name.as_str())
        .collect();
    names.sort_unstable();
    names
}

/// The container interfaces the stable print has always excluded. Frozen.
fn excluded_from_print(name: &str) -> bool {
    ["docker", "br-", "veth"]
        .iter()
        .any(|prefix| name.starts_with(prefix))
}

/// The fingerprint of a machine with no board serial. Pure.
///
/// Deliberately not built from the hostname or an IP address. Both change
/// under DHCP and under a rename, and a fingerprint that moved when a node was
/// renamed would deny a node for being renamed — the failure §3.1 says every
/// name-keyed system in the survey documented. Nor from the memory size, which
/// the kernel reports net of reservations that differ from one boot to the
/// next.
pub fn composite_fingerprint(names: &[&str], machine_id: &str, cpu_count: u32) -> String {
    // Nothing that *identifies* this machine: no interface names and no
    // machine-id. The CPU count is not identifying on its own — every Spark
    // has the same one — so a fingerprint built from it alone would be
    // identical on every node, and the control plane would read two different
    // machines as one. Better to say we do not know.
    if names.is_empty() && machine_id.is_empty() {
        return String::new();
    }
    let mut parts: Vec<String> = names.iter().map(|n| n.to_string()).collect();
    parts.push(cpu_count.to_string());
    parts.push(machine_id.to_string());
    hex(Sha256::digest(parts.join("|").as_bytes()))
}

/// The first composite, memory size included. Pure; see [`legacy_fingerprint`].
pub fn legacy_composite_fingerprint(
    names: &[&str],
    machine_id: &str,
    cpu_count: u32,
    memory_bytes: u64,
) -> String {
    if names.is_empty() && machine_id.is_empty() {
        return String::new();
    }
    let mut parts: Vec<String> = names.iter().map(|n| n.to_string()).collect();
    parts.push(cpu_count.to_string());
    parts.push(memory_bytes.to_string());
    parts.push(machine_id.to_string());
    hex(Sha256::digest(parts.join("|").as_bytes()))
}

/// The version of the print in `fingerprint_v2`.
pub const FINGERPRINT_VERSION: u32 = 2;

/// The v2 print: the permanent MAC addresses of this machine's physical NICs,
/// and the board serial when there is one. Reads this machine.
///
/// A Mac is its serial number alone: its Thunderbolt ports carry addresses the
/// system made up, and its Wi-Fi one can be private. A serial that could not be
/// read is an empty print, which the control plane does not compare.
pub fn fingerprint_v2() -> String {
    #[cfg(target_os = "macos")]
    {
        composite_fingerprint_v2(&[], &crate::macos::serial_number())
    }
    #[cfg(not(target_os = "macos"))]
    {
        composite_fingerprint_v2(&physical_permanent_macs(Path::new("/sys")), &board_serial())
    }
}

/// The permanent MAC addresses of the physical NICs under `<sys>/class/net`,
/// lowercase, sorted, once each. Pure over a directory tree, so a test builds
/// a fake sysfs.
///
/// **Physical** is `<if>/device` existing: a NIC sitting on a bus (PCI, USB,
/// platform) has one, while bridges, veth pairs, bonds, VLANs, tunnels and
/// loopback have none. That is what excludes Podman's and Docker's
/// interfaces, by being virtual rather than by name. ConnectX ports have it.
///
/// **Permanent** is `<if>/addr_assign_type` reading `0` (`NET_ADDR_PERM`),
/// with the address in `<if>/address`: the kernel is saying the address is
/// the one burned into the hardware. `1` (random), `2` (stolen) and `3` (set
/// by userspace, as a udev rule or netplan `macaddress:` does) are not
/// hardware, so such a NIC is left out rather than hashed under an address
/// it could lose. A slave of a bond is the exception that has its true
/// address elsewhere: the bond rewrites the slave's `address`, but the kernel
/// keeps the original in `<if>/bonding_slave/perm_hwaddr`, which is preferred
/// when present. A rename changes none of this, since nothing here reads a
/// name. An all-zero address is no address.
pub fn physical_permanent_macs(sys: &Path) -> Vec<String> {
    let mut macs: BTreeSet<String> = BTreeSet::new();
    let Ok(entries) = fs::read_dir(sys.join("class/net")) else {
        return Vec::new();
    };
    for entry in entries.flatten() {
        let dir = entry.path();
        if !dir.join("device").exists() {
            continue;
        }
        let mac = match read_trimmed(dir.join("bonding_slave/perm_hwaddr")) {
            Some(perm) => perm,
            None => {
                if read_trimmed(dir.join("addr_assign_type")).as_deref() != Some("0") {
                    continue;
                }
                match read_trimmed(dir.join("address")) {
                    Some(address) => address,
                    None => continue,
                }
            }
        };
        let mac = mac.to_lowercase();
        if mac.chars().all(|c| c == '0' || c == ':') {
            continue;
        }
        macs.insert(mac);
    }
    macs.into_iter().collect()
}

/// The v2 print from already-gathered parts. Pure. Empty when nothing
/// identifies the machine: no MAC and no serial, so the control plane
/// compares nothing rather than a constant.
pub fn composite_fingerprint_v2(macs: &[String], serial: &str) -> String {
    if macs.is_empty() && serial.is_empty() {
        return String::new();
    }
    let mut sorted: Vec<&str> = macs.iter().map(String::as_str).collect();
    sorted.sort_unstable();
    sorted.dedup();
    let text = format!("v2|macs:{}|serial:{serial}", sorted.join(","));
    hex(Sha256::digest(text.as_bytes()))
}

pub(crate) fn hex(bytes: impl AsRef<[u8]>) -> String {
    bytes.as_ref().iter().map(|b| format!("{b:02x}")).collect()
}

/// What `ibdev2netdev` prints, read from sysfs rather than by running it.
///
/// Every RoCE device under `/sys/class/infiniband` names the netdev it
/// drives under `device/net/`, and its first port's `state` reads
/// `4: ACTIVE` when the cable is up. That is the whole of what the fabric
/// logic on the control plane needs, and a fact read from sysfs cannot hang
/// a heartbeat the way a forked `ibdev2netdev` could.
pub fn roce_links() -> Vec<RoceLink> {
    let mut links: Vec<RoceLink> = Vec::new();
    let Ok(devices) = fs::read_dir("/sys/class/infiniband") else {
        return links;
    };
    let mut names: Vec<String> = devices
        .flatten()
        .map(|e| e.file_name().to_string_lossy().into_owned())
        .collect();
    names.sort();
    for hca in names {
        let base = Path::new("/sys/class/infiniband").join(&hca);
        let netdev = netdev_of(&base);
        let state = read_trimmed(base.join("ports/1/state")).unwrap_or_default();
        links.push(RoceLink {
            hca,
            netdev,
            is_up: port_is_active(&state),
        });
    }
    links
}

/// The interface a RoCE device drives, or empty.
fn netdev_of(hca: &Path) -> String {
    fs::read_dir(hca.join("device/net"))
        .ok()
        .and_then(|mut entries| entries.next())
        .and_then(|entry| entry.ok())
        .map(|entry| entry.file_name().to_string_lossy().into_owned())
        .unwrap_or_default()
}

/// What every RoCE port has carried, from sysfs under `class` (`/sys/class`).
///
/// The HCA counts RDMA in 4-byte words (`port_xmit_data`), and the interface's
/// own counters see only what went through the network stack, so both are read.
pub fn fabric_stats(class: &Path, uptime: &Path) -> FabricStats {
    let count = |path: std::path::PathBuf| read_trimmed(path).and_then(|t| t.parse::<u64>().ok());
    let mut names: Vec<String> = fs::read_dir(class.join("infiniband"))
        .map(|devices| {
            devices
                .flatten()
                .map(|e| e.file_name().to_string_lossy().into_owned())
                .collect()
        })
        .unwrap_or_default();
    names.sort();
    // "12345.67 54321.00": seconds since boot, then idle time.
    let uptime_ms = read_trimmed(uptime)
        .and_then(|t| t.split_whitespace().next()?.parse::<f64>().ok())
        .map_or(0, |seconds| (seconds * 1000.0) as u64);
    let ports = names
        .into_iter()
        .map(|hca| {
            let base = class.join("infiniband").join(&hca);
            let netdev = netdev_of(&base);
            let words = |name: &str| {
                count(base.join("ports/1/counters").join(name)).and_then(|n| n.checked_mul(4))
            };
            let net = class.join("net").join(&netdev);
            // An interface that has no name has no counters to read.
            let bytes = |name: &str| {
                (!netdev.is_empty())
                    .then(|| count(net.join("statistics").join(name)))
                    .flatten()
            };
            FabricPortStat {
                is_up: port_is_active(
                    &read_trimmed(base.join("ports/1/state")).unwrap_or_default(),
                ),
                // `-1` on a port with no link, which is not a speed.
                speed_mbps: (!netdev.is_empty())
                    .then(|| read_trimmed(net.join("speed")))
                    .flatten()
                    .and_then(|t| t.parse().ok())
                    .filter(|speed| *speed > 0),
                rdma_tx_bytes: words("port_xmit_data"),
                rdma_rx_bytes: words("port_rcv_data"),
                net_tx_bytes: bytes("tx_bytes"),
                net_rx_bytes: bytes("rx_bytes"),
                hca,
                netdev,
            }
        })
        .collect();
    FabricStats { ports, uptime_ms }
}

/// `4: ACTIVE` is up; everything else (`1: DOWN`, `2: INIT`, empty) is not.
pub fn port_is_active(state: &str) -> bool {
    state.to_ascii_uppercase().contains("ACTIVE")
}

/// SHA-256 of the running binary, read once.
///
/// The control plane packages one agent per target and knows each one's
/// digest; comparing bytes is how it says "this node runs what I ship"
/// without trusting a version string somebody baked in. Empty when the
/// executable cannot be read, which is a fact too.
pub fn binary_sha256() -> String {
    static DIGEST: OnceLock<String> = OnceLock::new();
    DIGEST
        .get_or_init(|| {
            std::env::current_exe()
                .ok()
                .and_then(|path| fs::read(path).ok())
                .map(|bytes| hex(Sha256::digest(&bytes)))
                .unwrap_or_default()
        })
        .clone()
}

/// The helper in the stage directory, whether it runs, and why there is none:
/// `(sha256, runs, reason)`.
///
/// What `UpdateHelper` would install, not what runs as root; the running helper
/// reports its own digest. Computed **once, off the heartbeat path**: the first
/// call starts a background thread (reading the file and running `--version`
/// can take seconds) and answers `("", false)`; the next heartbeat has the
/// result. A self-update restarts the agent, which is when it is read again.
pub fn helper_staged() -> (String, bool, String) {
    use std::os::unix::fs::MetadataExt;
    use std::sync::Mutex;

    type Stamp = Vec<(u64, i64, i64)>;
    struct Cache {
        stamp: Stamp,
        value: Option<(String, bool)>,
        computing: bool,
    }
    static CACHE: Mutex<Cache> = Mutex::new(Cache {
        stamp: Vec::new(),
        value: None,
        computing: false,
    });

    let exe = std::env::current_exe().unwrap_or_default();
    let stage = Path::new(HELPER_STAGE_DIR);
    // The cheap part, read every time: a stage directory created (or a set
    // completed) after the agent started is seen on the next heartbeat.
    if let Err(reason) = stage_problem(stage, &exe) {
        return (String::new(), false, reason);
    }
    let stamp: Stamp = [HELPER_NAME.to_string(), format!("{HELPER_NAME}.meta")]
        .iter()
        .filter_map(|n| stage.join(n).metadata().ok())
        .map(|m| (m.len(), m.mtime(), m.mtime_nsec()))
        .collect();
    let mut cache = CACHE.lock().unwrap_or_else(|e| e.into_inner());
    if cache.stamp == stamp {
        if let Some((sha, runs)) = &cache.value {
            return (sha.clone(), *runs, String::new());
        }
    }
    if !cache.computing {
        // Hashing the binary and running `--version` can take seconds, so it
        // stays off the heartbeat path and reruns only when the files change.
        cache.computing = true;
        cache.stamp = stamp.clone();
        cache.value = None;
        let binary = stage.join(HELPER_NAME);
        std::thread::spawn(move || {
            // A panic must not leave `computing` set for the life of the
            // process: it would stop the stage ever being read again.
            let found = std::panic::catch_unwind(|| inspect_helper(&binary))
                .unwrap_or((String::new(), false));
            let mut cache = CACHE.lock().unwrap_or_else(|e| e.into_inner());
            if cache.stamp == stamp {
                cache.value = Some(found);
            }
            cache.computing = false;
        });
    }
    (String::new(), false, STAGE_BEING_CHECKED.to_string())
}

/// What `helper_stage_reason` says while the stage is still being looked at.
/// The control plane waits on it (`agent_update.py`), by the words
/// `being checked`.
pub const STAGE_BEING_CHECKED: &str = "the staged helper is being checked";

/// Where `UpdateHelper` reads from (#250 creates it, owned by the agent user,
/// mode 0700). The fixed names inside are `helper/src/update.rs`'s.
pub const HELPER_STAGE_DIR: &str = "/var/lib/spark-pulse/helper-stage";

/// Why the stage cannot hold a usable set right now, or `Ok`: the directory is
/// missing or not writable by the agent, or the set is incomplete. `exe` is the
/// agent's own executable, whose bundle sibling tells "the bundle carries no
/// helper" from "the stage is broken". A set is the binary and its `.meta`: the
/// signature files beside them are the helper's business (an unsigned release
/// has none, #356).
pub fn stage_problem(stage: &Path, exe: &Path) -> Result<(), String> {
    let signed = bundle_has_helper(exe);
    let unsigned = || "the bundle carries no helper".to_string();
    if !stage.is_dir() {
        return Err(if signed {
            format!("the stage directory {} does not exist", stage.display())
        } else {
            unsigned()
        });
    }
    let writable = std::ffi::CString::new(stage.as_os_str().as_encoded_bytes())
        // SAFETY: a valid C string for the duration of the call.
        .map(|c| unsafe { libc::access(c.as_ptr(), libc::W_OK | libc::X_OK) } == 0)
        .unwrap_or(false);
    if !writable {
        return Err(format!(
            "the stage directory {} is not writable by the agent",
            stage.display()
        ));
    }
    let missing: Vec<String> = ["", ".meta"]
        .iter()
        .map(|ext| format!("{HELPER_NAME}{ext}"))
        .filter(|n| !stage.join(n).is_file())
        .collect();
    if missing.is_empty() {
        Ok(())
    } else if signed {
        Err(format!(
            "the stage is incomplete (missing {})",
            missing.join(", ")
        ))
    } else {
        Err(unsigned())
    }
}

/// Whether the stage holds a signature pair beside the helper (#356).
pub fn stage_signed(stage: &Path) -> bool {
    [".sig", ".cert"]
        .iter()
        .all(|ext| stage.join(format!("{HELPER_NAME}{ext}")).is_file())
}

/// What the stage directory holds: `(sha256, runs, reason)`, computed inline
/// (the heartbeat path uses [`helper_staged`], which caches the expensive
/// part). The digest is of the staged binary, reported only for a complete set.
pub fn stage_state(stage: &Path, exe: &Path) -> (String, bool, String) {
    match stage_problem(stage, exe) {
        Err(reason) => (String::new(), false, reason),
        Ok(()) => {
            let (sha, runs) = inspect_helper(&stage.join(HELPER_NAME));
            (sha, runs, String::new())
        }
    }
}

fn bundle_has_helper(exe: &Path) -> bool {
    let Some(dir) = exe.parent() else {
        return false;
    };
    // The bundle layout (`bin/spark-pulse-helper` beside the agent) and the
    // wheel's, which the control node's own agent runs from.
    dir.join(HELPER_NAME).is_file()
        || wheel_helper_target(exe)
            .is_some_and(|target| dir.join(format!("{HELPER_NAME}-{target}")).is_file())
}

/// The target of the helper that ships beside `exe` in the wheel, when `exe` is
/// an agent in the wheel's layout: `spark-pulse-agent-<arch>-unknown-linux-musl`
/// has `spark-pulse-helper-<arch>-unknown-linux-gnu`, and a Mac's agent the
/// helper of its own triple.
pub fn wheel_helper_target(exe: &Path) -> Option<String> {
    let target = exe
        .file_name()?
        .to_str()?
        .strip_prefix("spark-pulse-agent-")?;
    if let Some(arch) = target.strip_suffix("-unknown-linux-musl") {
        return Some(format!("{arch}-unknown-linux-gnu"));
    }
    target
        .ends_with("-apple-darwin")
        .then(|| target.to_string())
}

/// The file name the helper has in a bundle's `bin/`.
pub const HELPER_NAME: &str = "spark-pulse-helper";

/// `(sha256, runs)` for the helper at `path`; `("", false)` when it is absent.
/// `runs` is whether `--version` exits 0 (advisory: a helper that will not run
/// is reported, never an error). Public so the self-update checks the very
/// same thing.
pub fn inspect_helper(path: &Path) -> (String, bool) {
    let Ok(bytes) = fs::read(path) else {
        return (String::new(), false);
    };
    (hex(Sha256::digest(&bytes)), helper_runs(path))
}

/// How long a helper may take to answer `--version` before it counts as not
/// running. Facts are collected on the heartbeat path, so a wedged binary must
/// not hold it.
const HELPER_VERSION_TIMEOUT: std::time::Duration = std::time::Duration::from_secs(5);

/// Whether the helper at `path` answers `--version` with success within
/// [`HELPER_VERSION_TIMEOUT`]; a timeout is "does not run".
pub fn helper_runs(path: &Path) -> bool {
    // ETXTBSY (26): a file still open for writing somewhere in this process
    // (a fork racing a just-written binary) cannot be exec'd yet; try again.
    for attempt in 0..5 {
        let mut command = std::process::Command::new(path);
        command.arg("--version");
        match crate::executor::bounded::run(command, HELPER_VERSION_TIMEOUT) {
            Ok(out) => return !out.timed_out() && out.status.map(|s| s.success()).unwrap_or(false),
            Err(e) if e.raw_os_error() == Some(26) && attempt < 4 => {
                std::thread::sleep(std::time::Duration::from_millis(100));
            }
            Err(_) => return false,
        }
    }
    false
}

/// What the container runtime on the agent's socket says about itself.
///
/// Asked of the daemon by the executor, which owns the connection; empty
/// (the default) when nothing answers, which is also what enrolment sends —
/// it runs before the agent has connected to anything.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct ContainerRuntime {
    /// `docker`, `podman`, or empty when no daemon answered.
    pub name: String,
    pub version: String,
    pub rootless: bool,
    /// Why detection did not answer this time; empty when it did. With an empty
    /// `name` the runtime is unknown, which is not "none installed".
    pub unknown: String,
}

/// Which runtime a `/version` answer came from, by its components' names.
///
/// Podman's Docker-compatible API answers `/version` with Docker's shape, and
/// the one place it says what it is is a component named `Podman Engine`.
/// Docker names its own `Engine`. A daemon that answered with no components
/// at all is still a daemon, and Docker is the one that predates the field.
/// Pure.
pub fn runtime_from_components(answered: bool, components: &[&str]) -> &'static str {
    if !answered {
        return "";
    }
    if components
        .iter()
        .any(|name| name.to_ascii_lowercase().contains("podman"))
    {
        return "podman";
    }
    "docker"
}

/// Whether `/info`'s SecurityOptions say the daemon runs rootless. Pure.
///
/// Rootless Docker and rootless Podman both say `name=rootless`.
pub fn rootless_from_security_options(options: &[&str]) -> bool {
    options
        .iter()
        .any(|option| option.split(',').any(|part| part.trim() == "name=rootless"))
}

/// Whether a Podman socket is a rootless one, by who owns it (#211).
///
/// Rootless Podman's socket belongs to the user who runs it; rootful
/// Podman's belongs to root. The owner is read *through* any symlink — an
/// operator who points `/var/run/docker.sock` at their own rootless socket
/// is talking to a rootless daemon, whatever the path says. Not the
/// daemon's own answer, which is `/info` and takes Podman seconds to give.
/// A socket that cannot be read is not called rootless.
pub fn podman_rootless(socket: &std::path::Path) -> bool {
    use std::os::unix::fs::MetadataExt;
    fs::metadata(socket).is_ok_and(|meta| rootless_owner(meta.uid()))
}

/// Whether a daemon socket owned by `uid` is a rootless daemon's. Pure.
pub fn rootless_owner(uid: u32) -> bool {
    uid != 0
}

/// Where CDI specs live: the static and the generated directory, as the CDI
/// spec defines them. `/var/run` is normally a link to `/run`, so a device
/// may be found twice; [`cdi_devices`] keeps each name once.
const CDI_SPEC_DIRS: &[&str] = &["/etc/cdi", "/var/run/cdi", "/run/cdi"];

/// Every CDI device this machine's spec directories name, sorted, once each.
///
/// Read on every heartbeat, so it reads files and never runs `nvidia-ctk`. A
/// directory or spec that cannot be read contributes nothing.
pub fn cdi_devices() -> Vec<String> {
    let mut found: BTreeSet<String> = BTreeSet::new();
    for dir in CDI_SPEC_DIRS {
        let Ok(entries) = fs::read_dir(dir) else {
            continue;
        };
        for entry in entries.flatten() {
            let path = entry.path();
            let extension = path
                .extension()
                .and_then(|e| e.to_str())
                .unwrap_or_default()
                .to_ascii_lowercase();
            let parsed = match extension.as_str() {
                "json" => fs::read_to_string(&path)
                    .map(|text| cdi_devices_from_json(&text))
                    .unwrap_or_default(),
                "yaml" | "yml" => fs::read_to_string(&path)
                    .map(|text| cdi_devices_from_yaml(&text))
                    .unwrap_or_default(),
                _ => Vec::new(),
            };
            found.extend(parsed);
        }
    }
    found.into_iter().collect()
}

/// The `kind=name` of every device in a CDI spec written as JSON. Pure.
pub fn cdi_devices_from_json(text: &str) -> Vec<String> {
    let Ok(spec) = serde_json::from_str::<serde_json::Value>(text) else {
        return Vec::new();
    };
    let Some(kind) = spec.get("kind").and_then(|k| k.as_str()) else {
        return Vec::new();
    };
    spec.get("devices")
        .and_then(|d| d.as_array())
        .map(|devices| {
            devices
                .iter()
                .filter_map(|d| d.get("name").and_then(|n| n.as_str()))
                .filter(|name| !name.is_empty())
                .map(|name| format!("{kind}={name}"))
                .collect()
        })
        .unwrap_or_default()
}

/// The `kind=name` of every device in a CDI spec written as YAML. Pure.
///
/// Not a YAML parser, and it does not need to be one: a spec has a top-level
/// `kind:` and a top-level `devices:` list whose items each start with
/// `- name:`, which is the shape `nvidia-ctk cdi generate` writes. Only the
/// items at the list's own indentation count, so a `name:` nested deeper
/// (a mount, a hook) is never read as a device. Pulling in a YAML crate for
/// two keys would add more to a static binary than this whole module.
pub fn cdi_devices_from_yaml(text: &str) -> Vec<String> {
    let mut kind = String::new();
    let mut names: Vec<String> = Vec::new();
    let mut in_devices = false;
    let mut item_indent: Option<usize> = None;
    for line in text.lines() {
        let trimmed = line.trim_start();
        if trimmed.is_empty() || trimmed.starts_with('#') {
            continue;
        }
        let indent = line.len() - trimmed.len();
        if indent == 0 {
            in_devices = trimmed.starts_with("devices:");
            if let Some(value) = trimmed.strip_prefix("kind:") {
                kind = unquote(value);
            }
            continue;
        }
        if !in_devices {
            continue;
        }
        let Some(item) = trimmed.strip_prefix("- ") else {
            continue;
        };
        let item_indent = *item_indent.get_or_insert(indent);
        if indent != item_indent {
            continue;
        }
        if let Some(value) = item.trim_start().strip_prefix("name:") {
            let name = unquote(value);
            if !name.is_empty() {
                names.push(name);
            }
        }
    }
    if kind.is_empty() {
        return Vec::new();
    }
    names
        .into_iter()
        .map(|name| format!("{kind}={name}"))
        .collect()
}

fn unquote(value: &str) -> String {
    value
        .trim()
        .trim_matches(|c| c == '"' || c == '\'')
        .to_string()
}

/// Operations added after the first release that a control plane may want to
/// know this agent answers before it asks (#354). Older agents send none.
pub const CAPABILITIES: &[&str] = &[
    "probe_serve_process",
    "check_node",
    "diagnose",
    // `~/...` repo paths in the snapshot ops, and `hub` space in GetNodeStats (#287).
    "tilde_paths",
    "hub_space",
    // `DownloadSnapshot.peer`: pull a snapshot from another node's listener (#313).
    "peer_pull",
    // `PruneSnapshot`: cut one revision down to a list of kept files.
    "prune_snapshot",
    // `CompactMemory.skip_compaction`: drop the caches without compacting. An
    // agent without it ignores the field and compacts, which a node with a
    // co-tenant run must not have done to it.
    "compact_memory_skip",
    // `RunNative` and the ops beside it (#524).
    #[cfg(target_os = "macos")]
    "native_runs",
    // `FetchArtifact` and `GetArtifact` (#525).
    #[cfg(target_os = "macos")]
    "engine_artifacts",
    // The model macOS ships, as `GetArtifact` and `RunNative` know it (#562).
    #[cfg(target_os = "macos")]
    "apple_model",
];

/// Describe this machine. Never fails.
pub fn collect(docker_version: String, runtime: ContainerRuntime) -> NodeFacts {
    let machine_id = read_machine_id();
    let (interfaces, infiniband_interfaces) = interfaces();
    let cpus = cpu_count();
    let memory = memory_bytes();
    // The two older prints were taken on a Mac before it had a machine id, and
    // the ledger compares them exactly until it holds a v2 print. Feeding them
    // one now would read an enrolled Mac as reimaged.
    let printed_id = if cfg!(target_os = "macos") {
        ""
    } else {
        machine_id.as_str()
    };
    let (gpu_count, gpu_kind, gpu_model, gpu_cores) = gpu();
    let (helper_staged_sha256, helper_staged_runs, helper_stage_reason) = helper_staged();
    let rolled = crate::executor::selfupdate::rolled_back();
    NodeFacts {
        hostname: hostname(),
        boot_id: read_boot_id(),
        machine_id: machine_id.clone(),
        os_release: os_release(),
        kernel: kernel(),
        agent_version: AGENT_VERSION.to_string(),
        docker_version,
        cpu_count: cpus,
        memory_bytes: memory,
        gpu_count,
        gpu_kind,
        gpu_model,
        gpu_cores,
        hardware_fingerprint: legacy_fingerprint(&interfaces, printed_id, cpus, memory),
        stable_fingerprint: fingerprint(&interfaces, printed_id, cpus),
        fingerprint_version: FINGERPRINT_VERSION,
        fingerprint_v2: fingerprint_v2(),
        interfaces,
        infiniband_interfaces,
        roce_links: roce_links(),
        binary_sha256: binary_sha256(),
        container_runtime: runtime.name,
        runtime_version: runtime.version,
        rootless: runtime.rootless,
        container_runtime_unknown: runtime.unknown,
        rolled_back_sha256: rolled
            .as_ref()
            .map(|f| f.sha256.clone())
            .unwrap_or_default(),
        rolled_back_version: rolled.map(|f| f.version).unwrap_or_default(),
        cdi_devices: cdi_devices(),
        nofile_hard: nofile_hard(),
        platform: platform(),
        home: crate::executor::cache::home_dir()
            .map(|home| home.to_string_lossy().to_string())
            .unwrap_or_default(),
        // Set by the executor, which owns the last check (#295).
        outbound: None,
        helper_staged_sha256,
        helper_staged_runs,
        helper_stage_reason,
        helper_stage_signed: Some(stage_signed(Path::new(HELPER_STAGE_DIR))),
        capabilities: CAPABILITIES.iter().map(|c| c.to_string()).collect(),
        // Set by the executor, which owns the cached helper status (#249).
        helper_units: Vec::new(),
    }
}

/// The agent's own hard limit on open files, `None` when it is unlimited or
/// cannot be read. What a rootless runtime can give a container at most.
pub fn nofile_hard() -> Option<u64> {
    let mut limit = libc::rlimit {
        rlim_cur: 0,
        rlim_max: 0,
    };
    // SAFETY: `getrlimit` writes only into the struct passed to it.
    if unsafe { libc::getrlimit(libc::RLIMIT_NOFILE, &mut limit) } != 0 {
        return None;
    }
    // `rlim_t` is a `u64` on every target the agent ships for; the binding
    // says so, and fails to compile on one where it is not.
    let hard: u64 = limit.rlim_max;
    (hard != libc::RLIM_INFINITY).then_some(hard)
}

/// How many NVIDIA GPUs the driver reports.
///
/// Read from the driver's own proc entry rather than by running `nvidia-smi`:
/// this is called on every heartbeat, and a fact that forks a process on every
/// beat is a fact that can hang the beat.
#[cfg(not(target_os = "macos"))]
fn nvidia_gpu_count() -> u32 {
    let Ok(entries) = fs::read_dir("/proc/driver/nvidia/gpus") else {
        return 0;
    };
    entries.flatten().count() as u32
}

/// `(count, kind, model, cores)`, from one reading so they agree. The kind is
/// `metal` on a Mac, and empty for an NVIDIA GPU, which the stats describe.
fn gpu() -> (u32, String, String, u32) {
    #[cfg(target_os = "macos")]
    {
        crate::macos::gpu().map_or_else(Default::default, |gpu| {
            (1, "metal".to_string(), gpu.model, gpu.cores)
        })
    }
    #[cfg(not(target_os = "macos"))]
    {
        (nvidia_gpu_count(), String::new(), String::new(), 0)
    }
}
