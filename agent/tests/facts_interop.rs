//! The two pure functions in `facts` that nothing else would catch getting wrong.
//!
//! **Interface classification** has a live twin in Python:
//! `spark_pulse.tools.discovery._classify_interface`, which the control plane
//! uses to fill a node's record. The fixture here is generated from *that*
//! function, and `tests/test_agent_facts_interop.py` asserts the same fixture
//! from the other side, so neither can drift alone. It matters beyond
//! tidiness because the hardware fingerprint excludes docker interfaces: two
//! implementations that disagree about which are docker produce different
//! fingerprints, and a node whose fingerprint moves reports a reimage on every
//! heartbeat.
//!
//! **The fingerprint itself** is tested for its properties rather than against
//! a golden value. There is no Python twin left to agree with — the Python
//! agent never reached `main`, so no node in the field carries a
//! Python-computed fingerprint — and a golden hash would only assert that the
//! algorithm is the algorithm. What has to hold is what the control plane
//! relies on: stable across reboots and across anything that is configuration
//! rather than hardware, and different when the machine is.

use std::collections::BTreeMap;
use std::path::PathBuf;

use spark_pulse_agent::facts::{
    classify_interface, composite_fingerprint, fingerprint, identifying_names,
    legacy_composite_fingerprint, port_is_active, roce_links,
};
use spark_pulse_agent::proto::NetworkInterface;

fn interface(name: &str) -> NetworkInterface {
    NetworkInterface {
        name: name.to_string(),
        r#type: classify_interface(name).to_string(),
        ..Default::default()
    }
}

/// The fingerprint of a machine described by these names, through the *pure*
/// half.
///
/// Not through `fingerprint`, deliberately. That one reads this machine's
/// board serial first, and every cloud VM publishes one — so a property test
/// routed through it passes on a laptop and asserts nothing on a CI runner,
/// which is exactly what happened before this was split.
fn print(names: &[&str], machine_id: &str, cpus: u32) -> String {
    let interfaces: Vec<NetworkInterface> = names.iter().map(|n| interface(n)).collect();
    let identifying = identifying_names(&interfaces);
    composite_fingerprint(&identifying, machine_id, cpus)
}

// ── Classification, against Python's own answers ────────────────────────────

#[test]
fn every_interface_is_classified_the_way_python_classifies_it() {
    let path =
        PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("tests/fixtures/interface-classes.json");
    let raw = std::fs::read(&path).unwrap_or_else(|e| panic!("reading {}: {e}", path.display()));
    let fixture: serde_json::Value = serde_json::from_slice(&raw).expect("fixture json");
    let expected: BTreeMap<String, String> =
        serde_json::from_value(fixture["classes"].clone()).expect("classes");

    assert!(expected.len() > 20, "the fixture must cover every branch");
    for (name, kind) in &expected {
        assert_eq!(
            classify_interface(name),
            kind,
            "{name:?} is {kind:?} to the control plane but not to the agent; the \
             fingerprint excludes docker interfaces, so this changes it"
        );
    }
}

// ── The fingerprint's properties ────────────────────────────────────────────

#[test]
fn the_same_machine_prints_the_same_every_time() {
    // Compared against what enrolment recorded on *every* heartbeat. An
    // unstable print is a node that reports a reimage several times a minute.
    let first = print(&["enp1s0", "ib0"], "machine-1", 20);
    for _ in 0..50 {
        assert_eq!(print(&["enp1s0", "ib0"], "machine-1", 20), first);
    }
}

#[test]
fn the_order_the_kernel_enumerates_interfaces_in_does_not_matter() {
    // `/sys/class/net` has no guaranteed order, so a print that depended on it
    // would change when nothing about the machine had.
    assert_eq!(
        print(&["enp1s0", "ib0", "ib1"], "m", 20),
        print(&["ib1", "enp1s0", "ib0"], "m", 20)
    );
}

#[test]
fn starting_a_container_does_not_change_the_machine() {
    // The whole reason docker interfaces are excluded: `docker0` and every
    // `br-*` appear and vanish with workloads, and a fingerprint that moved
    // when a container started would be useless for detecting a reimage.
    let bare = print(&["enp1s0"], "m", 20);
    assert_eq!(print(&["enp1s0", "docker0"], "m", 20), bare);
    assert_eq!(print(&["enp1s0", "docker0", "br-1a2b3c"], "m", 20), bare);
    assert_eq!(
        print(&["enp1s0", "docker0", "br-1a2b3c", "veth1a2b3c"], "m", 20),
        bare
    );
}

#[test]
fn different_hardware_prints_differently() {
    let base = print(&["enp1s0"], "m", 20);
    assert_ne!(print(&["enp1s0", "ib0"], "m", 20), base, "an added NIC");
    assert_ne!(print(&["enp2s0"], "m", 20), base, "a renamed NIC");
    assert_ne!(print(&["enp1s0"], "m", 40), base, "twice the CPUs");
    assert_ne!(print(&["enp1s0"], "other", 20), base, "a new machine-id");
}

#[test]
fn a_machine_with_nothing_identifying_prints_nothing() {
    // A CPU count is not an identity: every Spark has the same one. A fingerprint built from those alone would be *identical on
    // every node*, and the control plane would read two machines as one —
    // which is worse than admitting we do not know.
    assert_eq!(print(&[], "", 0), "");
    assert_eq!(
        print(&[], "", 20),
        "",
        "a cpu count alone is not an identity"
    );
    assert_eq!(
        print(&["docker0"], "", 20),
        "",
        "and docker interfaces are not either"
    );

    // Either an interface name or a machine-id is enough to be worth printing.
    assert_ne!(print(&[], "machine-1", 0), "");
    assert_ne!(print(&["enp1s0"], "", 0), "");
}

#[test]
fn a_print_is_a_sha256_in_hex() {
    let value = print(&["enp1s0"], "m", 20);
    assert_eq!(value.len(), 64);
    assert!(value
        .chars()
        .all(|c| c.is_ascii_hexdigit() && !c.is_uppercase()));
}

#[test]
fn a_containers_veth_is_docker_and_does_not_count() {
    // A `veth*` is the host end of a container's cable and it comes and goes
    // with the container. It was once classified "other" and therefore
    // counted, and the consequence was observed on a control node: stopping a
    // container that had been running since before enrolment changed the
    // fingerprint, the ledger denied the node as reimaged, and the control
    // plane could not start.
    let bare = print(&["enp1s0"], "m", 20);
    assert_eq!(print(&["enp1s0", "veth1a2b3c"], "m", 20), bare);
    assert_eq!(
        print(&["enp1s0", "veth8bf252c", "br-1a2b3c"], "m", 20),
        bare
    );
}

#[test]
fn other_virtual_interfaces_still_count() {
    // `tun0`, `tailscale0` and the like classify as "other", so they *are*
    // counted. The exclusion mirrors the control plane's classification
    // exactly, and widening it here alone would be the two implementations
    // disagreeing again — the fixture test above is what keeps them together.
    let bare = print(&["enp1s0"], "m", 20);
    assert_ne!(print(&["enp1s0", "tun0"], "m", 20), bare);
}

// ── The legacy print, and why it is not the one compared ────────────────────

/// What `gx10-b90f` reported, as a DGX Spark with no readable board serial.
const B90F: [&str; 7] = [
    "enP2p1s0f0np0",
    "enP2p1s0f1np1",
    "enP7s7",
    "enp1s0f0np0",
    "enp1s0f1np1",
    "lo",
    "wlP9s9",
];
const B90F_MACHINE_ID: &str = "d103edc98a4b40419003c632707f59b6";

#[test]
fn a_reboot_that_moves_memory_by_a_page_does_not_move_the_stable_print() {
    // Observed: `sysconf` said 130594021376 bytes at enrolment and
    // 130594025472 after a reboot, one 4 KiB page more. The legacy print
    // moved with it and the ledger denied the node as reimaged; the stable
    // print takes no memory size at all, so there is nothing to move.
    let before = legacy_composite_fingerprint(&B90F, B90F_MACHINE_ID, 20, 130_594_021_376);
    let after = legacy_composite_fingerprint(&B90F, B90F_MACHINE_ID, 20, 130_594_025_472);
    assert_ne!(before, after, "the legacy print is the one that broke");
    assert_eq!(
        composite_fingerprint(&B90F, B90F_MACHINE_ID, 20),
        composite_fingerprint(&B90F, B90F_MACHINE_ID, 20)
    );
}

#[test]
fn the_legacy_print_is_still_exactly_the_old_algorithm() {
    // The one golden value here, and deliberately: a control plane from
    // before `stable_fingerprint` compares this field against what it
    // recorded at enrolment, so it has to be the old bytes, not an
    // improvement. This is the value that node's ledger entry held.
    assert_eq!(
        legacy_composite_fingerprint(&B90F, B90F_MACHINE_ID, 20, 130_594_021_376),
        "bb5826adaac9fe690a388a37f111080e5c986218d33728eccf919d0787404fa9"
    );
}

#[test]
fn the_two_prints_never_coincide() {
    // A control plane must not be able to mistake one for the other.
    assert_ne!(
        composite_fingerprint(&B90F, B90F_MACHINE_ID, 20),
        legacy_composite_fingerprint(&B90F, B90F_MACHINE_ID, 20, 130_594_021_376)
    );
    assert_eq!(legacy_composite_fingerprint(&[], "", 20, 1), "");
}

// ── And the branch above it ─────────────────────────────────────────────────

#[test]
fn the_whole_fingerprint_is_stable_whichever_branch_this_machine_takes() {
    // `fingerprint` reads a board serial when the hardware has one and falls
    // through to the composite when it does not. Which branch runs depends on
    // the machine, so what can be asserted everywhere is the property the
    // control plane actually depends on: ask twice, get the same answer.
    let interfaces = [interface("enp1s0"), interface("docker0")];
    let first = fingerprint(&interfaces, "machine-1", 20);
    for _ in 0..20 {
        assert_eq!(fingerprint(&interfaces, "machine-1", 20), first);
    }
    assert!(first.is_empty() || first.len() == 64);
}

#[test]
fn docker_interfaces_are_not_identifying() {
    // The filter `fingerprint` applies before hashing, asserted on its own so
    // it is covered on hardware whose serial short-circuits the rest.
    let interfaces = [
        interface("enp1s0"),
        interface("docker0"),
        interface("br-1a2b3c"),
        interface("ib0"),
    ];
    assert_eq!(identifying_names(&interfaces), vec!["enp1s0", "ib0"]);
}

#[test]
fn podman_bridges_still_count_in_the_print() {
    // The classifier calls them container interfaces (#169), but the ledger
    // compares the print exactly: excluding them here would deny, on
    // upgrade, every enrolled node that has one. Frozen until the print is
    // versioned and migrated.
    assert_eq!(classify_interface("podman0"), "docker");
    let interfaces = [
        interface("enp1s0"),
        interface("podman0"),
        interface("cni-podman0"),
        interface("veth1"),
    ];
    assert_eq!(
        identifying_names(&interfaces),
        vec!["cni-podman0", "enp1s0", "podman0"]
    );
}

// ── RoCE links, what ibdev2netdev prints ────────────────────────────────────

#[test]
fn a_port_is_up_when_sysfs_says_active() {
    // `/sys/class/infiniband/<hca>/ports/1/state` on a Spark with one cable:
    // `4: ACTIVE` on the cabled port, `1: DOWN` on the other.
    assert!(port_is_active("4: ACTIVE"));
    assert!(port_is_active("4: ACTIVE\n"));
    assert!(!port_is_active("1: DOWN"));
    assert!(!port_is_active("2: INIT"));
    assert!(!port_is_active(""));
}

#[test]
fn reading_the_links_never_fails() {
    // A developer's machine has no /sys/class/infiniband; a Spark has four
    // devices. Either way this is a list, never a panic.
    let links = roce_links();
    for link in &links {
        assert!(!link.hca.is_empty());
    }
}

// ── The v2 print: permanent MACs of physical NICs ───────────────────────────

mod v2 {
    use spark_pulse_agent::facts::{composite_fingerprint_v2, physical_permanent_macs};
    use std::fs;
    use std::path::Path;

    /// One interface under a fake `/sys/class/net`. `physical` adds the
    /// `device` link; `assign` is `addr_assign_type`.
    fn nic(sys: &Path, name: &str, mac: &str, physical: bool, assign: &str) {
        let dir = sys.join("class/net").join(name);
        fs::create_dir_all(&dir).unwrap();
        fs::write(dir.join("address"), format!("{mac}\n")).unwrap();
        fs::write(dir.join("addr_assign_type"), format!("{assign}\n")).unwrap();
        if physical {
            fs::create_dir_all(dir.join("device")).unwrap();
        }
    }

    fn print(sys: &Path) -> String {
        composite_fingerprint_v2(&physical_permanent_macs(sys), "")
    }

    fn spark() -> tempfile::TempDir {
        let t = tempfile::tempdir().unwrap();
        nic(t.path(), "lo", "00:00:00:00:00:00", false, "0");
        nic(t.path(), "enP7s7", "aa:00:00:00:00:01", true, "0");
        nic(t.path(), "enp1s0f0np0", "aa:00:00:00:00:02", true, "0");
        nic(t.path(), "enp1s0f1np1", "aa:00:00:00:00:03", true, "0");
        t
    }

    #[test]
    fn it_ignores_podman_docker_veth_and_bridges() {
        let t = spark();
        let before = print(t.path());
        for (name, mac) in [
            ("podman0", "02:00:00:00:00:10"),
            ("cni-podman0", "02:00:00:00:00:11"),
            ("docker0", "02:00:00:00:00:12"),
            ("br-1a2b3c", "02:00:00:00:00:13"),
            ("veth9f", "02:00:00:00:00:14"),
        ] {
            nic(t.path(), name, mac, false, "0");
        }
        assert_eq!(print(t.path()), before);
    }

    #[test]
    fn it_is_stable_across_an_interface_rename() {
        let t = spark();
        let before = print(t.path());
        fs::rename(
            t.path().join("class/net/enP7s7"),
            t.path().join("class/net/lan0"),
        )
        .unwrap();
        assert_eq!(print(t.path()), before);
    }

    #[test]
    fn it_changes_when_a_nic_is_swapped() {
        let t = spark();
        let before = print(t.path());
        nic(t.path(), "enp1s0f1np1", "bb:00:00:00:00:99", true, "0");
        assert_ne!(print(t.path()), before);
    }

    #[test]
    fn it_is_stable_across_reboot_like_noise() {
        let t = spark();
        let before = print(t.path());
        // A reboot brings a different set of container interfaces up; none
        // of that is hardware.
        nic(t.path(), "veth1", "02:aa:00:00:00:01", false, "1");
        nic(t.path(), "podman1", "02:aa:00:00:00:02", false, "1");
        assert_eq!(print(t.path()), before);
        assert_eq!(physical_permanent_macs(t.path()).len(), 3);
    }

    #[test]
    fn a_mac_set_by_userspace_or_random_is_not_hardware() {
        let t = spark();
        let before = print(t.path());
        nic(t.path(), "wlan0", "02:11:22:33:44:55", true, "1");
        nic(t.path(), "usb0", "02:11:22:33:44:56", true, "3");
        assert_eq!(print(t.path()), before);
    }

    #[test]
    fn a_bond_slave_is_read_by_its_permanent_address() {
        let t = tempfile::tempdir().unwrap();
        nic(t.path(), "eno1", "aa:00:00:00:00:05", true, "0");
        let dir = t.path().join("class/net/eno1/bonding_slave");
        fs::create_dir_all(&dir).unwrap();
        fs::write(dir.join("perm_hwaddr"), "AA:00:00:00:00:07\n").unwrap();
        nic(t.path(), "bond0", "aa:00:00:00:00:05", false, "0");
        assert_eq!(physical_permanent_macs(t.path()), vec!["aa:00:00:00:00:07"]);
    }

    #[test]
    fn the_serial_is_part_of_the_print_and_nothing_at_all_is_empty() {
        let macs = vec!["aa:00:00:00:00:01".to_string()];
        assert_ne!(
            composite_fingerprint_v2(&macs, "serial-1"),
            composite_fingerprint_v2(&macs, "")
        );
        assert_eq!(composite_fingerprint_v2(&[], ""), "");
        // Order of discovery does not matter.
        let two = vec!["b".to_string(), "a".to_string()];
        let rev = vec!["a".to_string(), "b".to_string()];
        assert_eq!(
            composite_fingerprint_v2(&two, ""),
            composite_fingerprint_v2(&rev, "")
        );
    }
}

// ── What each system reports ────────────────────────────────────────────────

fn collected() -> spark_pulse_agent::proto::NodeFacts {
    spark_pulse_agent::facts::collect(String::new(), Default::default())
}

/// The Linux readings, against the files they come from: the Mac's own readings
/// (#517) must not have moved one of them.
#[cfg(target_os = "linux")]
#[test]
fn a_linux_node_still_reports_what_its_files_say() {
    let read = |path: &str| {
        std::fs::read_to_string(path)
            .map(|text| text.trim().to_string())
            .unwrap_or_default()
    };
    let facts = collected();
    assert!(facts.platform.starts_with("linux/"), "{}", facts.platform);
    assert_eq!(facts.boot_id, read("/proc/sys/kernel/random/boot_id"));
    let machine_id = match read("/etc/machine-id") {
        id if id.is_empty() => read("/var/lib/dbus/machine-id"),
        id => id,
    };
    assert_eq!(facts.machine_id, machine_id);
    assert_eq!(
        (
            facts.gpu_kind.as_str(),
            facts.gpu_model.as_str(),
            facts.gpu_cores
        ),
        ("", "", 0)
    );
    let loopback = facts.interfaces.iter().find(|i| i.name == "lo").unwrap();
    assert_eq!(loopback.mtu.to_string(), read("/sys/class/net/lo/mtu"));
    assert_eq!(loopback.r#type, "loopback");
    // The older prints still hash the machine id.
    assert_eq!(
        facts.stable_fingerprint,
        fingerprint(&facts.interfaces, &facts.machine_id, facts.cpu_count)
    );
}

#[cfg(target_os = "macos")]
#[test]
fn a_mac_reports_itself_and_nothing_of_linux() {
    let facts = collected();
    let arch = match std::env::consts::ARCH {
        "x86_64" => "amd64",
        _ => "arm64",
    };
    assert_eq!(facts.platform, format!("darwin/{arch}"));
    assert!(facts.os_release.starts_with("macOS "));
    assert!(!facts.boot_id.is_empty() && !facts.machine_id.is_empty());
    assert!(facts.memory_bytes >= 1 << 30);
    assert!(facts.roce_links.is_empty());
    assert!(facts.infiniband_interfaces.is_empty());
    assert_eq!(facts.gpu_count == 1, facts.gpu_kind == "metal");
    let loopback = facts.interfaces.iter().find(|i| i.name == "lo0").unwrap();
    assert_eq!(
        (loopback.r#type.as_str(), loopback.is_up),
        ("loopback", true)
    );
}

/// A Mac that already hosts a control plane has its older print in the ledger,
/// taken when no machine id was read. It must not move with the upgrade.
#[cfg(target_os = "macos")]
#[test]
fn an_enrolled_macs_older_print_does_not_move() {
    let facts = collected();
    let names = identifying_names(&facts.interfaces);
    assert_eq!(
        facts.stable_fingerprint,
        composite_fingerprint(&names, "", facts.cpu_count)
    );
    assert_eq!(facts.fingerprint_v2, collected().fingerprint_v2);
    // Empty only where the registry gives no serial number, as in a VM.
    assert_eq!(
        facts.fingerprint_v2.is_empty(),
        spark_pulse_agent::macos::serial_number().is_empty()
    );
}
