//! The helper install, against a scratch root that stands for `/`.
//!
//! The uid and gid that stand for root are the test's own, so ownership is
//! really set and really read back without being root.

use super::*;
use std::sync::Mutex;

fn me() -> (u32, u32) {
    // SAFETY: neither call can fail.
    unsafe { (libc::geteuid(), libc::getegid()) }
}

fn account() -> Account {
    Account {
        user: "spark".into(),
        group: "spark".into(),
        uid: me().0,
        home: "/home/spark".into(),
        platform: Default::default(),
    }
}

const UNITS: [&str; 6] = [
    "spark-pulse-helper.socket",
    "spark-pulse-helper.service",
    "spark-pulse-actions.socket",
    "spark-pulse-actions.service",
    "spark-pulse-caches.socket",
    "spark-pulse-caches.service",
];

fn archive(files: Vec<(String, Vec<u8>)>) -> Vec<u8> {
    let mut builder = tar::Builder::new(flate2::write::GzEncoder::new(
        Vec::new(),
        flate2::Compression::fast(),
    ));
    for (name, data) in files {
        let mut header = tar::Header::new_gnu();
        header.set_size(data.len() as u64);
        header.set_mode(0o644);
        header.set_cksum();
        builder
            .append_data(&mut header, name, data.as_slice())
            .unwrap();
    }
    builder.into_inner().unwrap().finish().unwrap()
}

/// A bundle as the build leaves one: the helper, a manifest naming its digest
/// and version, and the templates with their sentinels.
fn bundle(version: &str, helper: &[u8]) -> Vec<u8> {
    let digest = hex(&Sha256::digest(helper));
    let manifest = format!(
        "{{\"version\": \"1.0.0\", \"helper_sha256\": \"{digest}\", \"helper_version\": \"{version}\"}}"
    );
    let mut files: Vec<(String, Vec<u8>)> = vec![
        ("BUNDLE.json".into(), manifest.into_bytes()),
        ("bin/spark-pulse-helper".into(), helper.to_vec()),
        (
            "helper/helper.toml.in".into(),
            format!("[helper]\nuid = {SENTINEL_UID}\nallow_unsigned_updates = true\n").into_bytes(),
        ),
    ];
    for unit in UNITS {
        files.push((
            format!("helper/{unit}.in"),
            format!("[Unit]\nDescription={unit} for {SENTINEL_UID}\n[Service]\nGroup={SENTINEL_GROUP}\nReadWritePaths={SENTINEL_HOME}/.cache\n")
                .into_bytes(),
        ));
    }
    archive(files)
}

fn plan_of(version: &str, helper: &[u8]) -> Plan {
    let parts = read_parts(&bundle(version, helper)).unwrap();
    plan(&parts, &account(), me().1).unwrap()
}

/// A fake `systemctl`: records every command and answers `is-active` from a
/// queue per unit.
struct Machine {
    calls: Mutex<Vec<String>>,
    active: Mutex<BTreeMap<String, Vec<&'static str>>>,
}

impl Machine {
    fn new() -> Self {
        Self {
            calls: Mutex::new(Vec::new()),
            active: Mutex::new(BTreeMap::new()),
        }
    }
    /// What `is-active unit` says on its next calls.
    fn says(self, unit: &str, replies: &[&'static str]) -> Self {
        self.active
            .lock()
            .unwrap()
            .insert(unit.to_string(), replies.iter().rev().copied().collect());
        self
    }
    fn calls(&self) -> Vec<String> {
        self.calls.lock().unwrap().clone()
    }
}

impl Runner for Machine {
    fn run(&self, command: &[String]) -> Result<Outcome> {
        self.calls.lock().unwrap().push(command.join(" "));
        let mut stdout = String::new();
        match command.get(1).map(String::as_str) {
            Some("is-enabled") => stdout = "enabled\n".into(),
            Some("is-active") => {
                let unit = command[2].clone();
                let queued = self
                    .active
                    .lock()
                    .unwrap()
                    .get_mut(&unit)
                    .and_then(|queue| queue.pop());
                stdout = queued
                    .unwrap_or(if unit.ends_with(".socket") {
                        "active"
                    } else {
                        "inactive"
                    })
                    .to_string();
            }
            _ => {}
        }
        Ok(Outcome {
            code: 0,
            stdout,
            stderr: String::new(),
        })
    }
    fn interactive(&self, _: &[String]) -> Result<bool> {
        Ok(false)
    }
}

/// Every unit answers, or the named ones do not.
struct Hello {
    silent: Vec<&'static str>,
}

impl Answers for Hello {
    fn ask(&self, _: &Plan) -> Result<BTreeMap<String, (bool, String)>> {
        Ok(["SERVE", "ACTIONS", "CACHES"]
            .into_iter()
            .map(|unit| {
                let silent = self.silent.contains(&unit);
                (
                    unit.to_string(),
                    (
                        !silent,
                        if silent {
                            "refused".into()
                        } else {
                            String::new()
                        },
                    ),
                )
            })
            .collect())
    }
}

const ALL_ANSWER: Hello = Hello { silent: Vec::new() };

struct Node {
    _dir: tempfile::TempDir,
    layout: Layout,
}

impl Node {
    fn new() -> Self {
        let dir = tempfile::tempdir().unwrap();
        let (uid, gid) = me();
        let layout = Layout::scratch(dir.path(), uid, gid);
        let node = Self { _dir: dir, layout };
        node.dir("/", 0o755);
        node.dir("/etc/systemd/system", 0o755);
        node
    }
    fn dir(&self, path: &str, mode: u32) {
        let at = self.layout.at(path);
        std::fs::create_dir_all(&at).unwrap();
        std::fs::set_permissions(at, std::fs::Permissions::from_mode(mode)).unwrap();
    }
    fn read(&self, path: &str) -> String {
        std::fs::read_to_string(self.layout.at(path)).unwrap()
    }
    fn mode(&self, path: &str) -> u32 {
        std::fs::metadata(self.layout.at(path)).unwrap().mode() & 0o7777
    }
    fn exists(&self, path: &str) -> bool {
        std::fs::symlink_metadata(self.layout.at(path)).is_ok()
    }
    fn link(&self) -> String {
        std::fs::read_link(self.layout.at(BINARY))
            .map(|t| t.display().to_string())
            .unwrap_or_default()
    }
    fn install(&self, plan: &Plan, force: bool, machine: &Machine) -> HelperReport {
        self.install_with(plan, force, false, machine, &ALL_ANSWER, None)
    }
    fn install_with(
        &self,
        plan: &Plan,
        force: bool,
        dry_run: bool,
        machine: &dyn Runner,
        answers: &dyn Answers,
        tamper: Option<&dyn Fn(&Layout)>,
    ) -> HelperReport {
        let mut installer = Installer::new(self.layout.clone(), machine, answers);
        installer.pace = Duration::ZERO;
        installer.tamper = tamper;
        let mut report = HelperReport::default();
        let outcome = installer.run(plan.clone(), force, dry_run, &mut report);
        report.steps = std::mem::take(&mut installer.steps);
        if let Err(error) = outcome {
            finish(&mut report, error);
        }
        report
    }
}

fn unit_dir_becomes_writable(layout: &Layout) {
    std::fs::set_permissions(layout.at(UNIT_DIR), std::fs::Permissions::from_mode(0o777)).unwrap();
}

// ── What is written, and who owns it ────────────────────────────────────────

#[test]
fn every_helper_file_is_written_root_owned_with_its_mode() {
    let node = Node::new();
    let plan = plan_of("1.2.0", b"helper-one");
    let report = node.install(&plan, false, &Machine::new());
    assert!(report.ok, "{report:?}");
    assert_eq!(report.status, "installed");
    let (uid, gid) = me();
    let owned = |path: &str| {
        let meta = std::fs::metadata(node.layout.at(path)).unwrap();
        assert_eq!((meta.uid(), meta.gid()), (uid, gid), "{path}");
    };
    assert_eq!(node.mode(&plan.versioned_path()), 0o755);
    owned(&plan.versioned_path());
    assert_eq!(node.link(), plan.versioned_name());
    for path in [CONFIG_PATH, VERSION_PATH] {
        assert_eq!(node.mode(path), 0o644, "{path}");
        owned(path);
    }
    assert_eq!(node.read(VERSION_PATH), "1.2.0\n");
    for name in UNITS {
        let path = format!("{UNIT_DIR}/{name}");
        assert_eq!(node.mode(&path), 0o644, "{path}");
        owned(&path);
        let text = node.read(&path);
        assert!(
            !text.contains("SPARKPULSE") && !text.contains("4294967294"),
            "{text}"
        );
        assert!(text.contains("Group=spark") && text.contains("/home/spark/.cache"));
    }
    assert_eq!(node.mode(STAGE_DIR), 0o700);
    assert_eq!(node.mode(STATE_DIR), 0o755);
    assert_eq!(node.mode(Plan::binary_dir()), 0o755);
    assert_eq!(node.mode(Plan::config_dir()), 0o755);
    // No temporary name is left behind.
    assert!(!node.exists(&format!("{BINARY}.new")));
    assert!(!node.exists(&format!("{CONFIG_PATH}.new")));
}

#[test]
fn the_binary_is_written_before_the_config_that_may_name_a_new_key() {
    let node = Node::new();
    let report = node.install(&plan_of("1.0.0", b"h"), false, &Machine::new());
    let at = |why: &str| report.steps.iter().position(|s| s == why).unwrap();
    assert!(at("install the helper binary") < at("point the helper path at it"));
    assert!(at("point the helper path at it") < at("write helper.toml"));
    assert!(at("write helper.toml") < at("enable and start the helper sockets"));
}

#[test]
fn a_write_never_goes_through_a_planted_link() {
    let node = Node::new();
    node.dir(Plan::config_dir(), 0o755);
    let victim = node.layout.at("/victim");
    std::fs::write(&victim, "mine").unwrap();
    std::os::unix::fs::symlink(&victim, node.layout.at(&format!("{CONFIG_PATH}.new"))).unwrap();
    let report = node.install(&plan_of("1.0.0", b"h"), false, &Machine::new());
    assert!(report.ok, "{report:?}");
    assert_eq!(std::fs::read_to_string(victim).unwrap(), "mine");
    assert!(node.read(CONFIG_PATH).contains("allow_unsigned_updates"));
}

#[test]
fn a_second_install_changes_nothing() {
    let node = Node::new();
    let plan = plan_of("1.2.0", b"helper-one");
    assert!(node.install(&plan, false, &Machine::new()).ok);
    let machine = Machine::new();
    let again = node.install(&plan, false, &machine);
    assert_eq!(again.status, "unchanged", "{again:?}");
    assert!(again.steps.is_empty());
    assert!(machine
        .calls()
        .iter()
        .all(|c| !c.contains("stop") && !c.contains("start")));
}

#[test]
fn a_dry_run_says_why_and_writes_nothing() {
    let node = Node::new();
    let plan = plan_of("1.2.0", b"helper-one");
    let report = node.install_with(&plan, false, true, &Machine::new(), &ALL_ANSWER, None);
    assert!(report.ok);
    assert_eq!(
        (report.status.as_str(), report.action.as_str()),
        ("dry_run", "install")
    );
    assert_eq!(report.reasons, ["the helper is not installed"]);
    assert!(!node.exists(BINARY) && !node.exists(CONFIG_PATH) && !node.exists(STAGE_DIR));
}

#[test]
fn force_reinstalls_an_identical_helper() {
    let node = Node::new();
    let plan = plan_of("1.2.0", b"helper-one");
    assert!(node.install(&plan, false, &Machine::new()).ok);
    let forced = node.install(&plan, true, &Machine::new());
    assert_eq!(forced.status, "installed");
    assert_eq!(
        forced.reasons,
        ["--force: reinstalling with no checks of the old one"]
    );
}

// ── Repair, replacement and the version rule ────────────────────────────────

#[test]
fn an_unhealthy_helper_is_repaired_not_left_alone() {
    let node = Node::new();
    let plan = plan_of("1.2.0", b"helper-one");
    assert!(node.install(&plan, false, &Machine::new()).ok);
    // The socket was disabled by hand.
    struct Disabled(Machine);
    impl Runner for Disabled {
        fn run(&self, c: &[String]) -> Result<Outcome> {
            if c.get(1).map(String::as_str) == Some("is-enabled") {
                return Ok(Outcome {
                    code: 1,
                    stdout: "disabled\n".into(),
                    stderr: String::new(),
                });
            }
            self.0.run(c)
        }
        fn interactive(&self, _: &[String]) -> Result<bool> {
            Ok(false)
        }
    }
    let report = node.install_with(
        &plan,
        false,
        false,
        &Disabled(Machine::new()),
        &ALL_ANSWER,
        None,
    );
    assert_eq!(report.status, "installed");
    assert!(
        report
            .reasons
            .iter()
            .any(|r| r.contains("is not enabled and active")),
        "{:?}",
        report.reasons
    );
}

#[test]
fn a_missing_versioned_binary_is_repaired() {
    let node = Node::new();
    let plan = plan_of("1.2.0", b"helper-one");
    assert!(node.install(&plan, false, &Machine::new()).ok);
    std::fs::remove_file(node.layout.at(&plan.versioned_path())).unwrap();
    let report = node.install(&plan, false, &Machine::new());
    assert_eq!(report.status, "installed");
    assert!(node.exists(&plan.versioned_path()));
}

#[test]
fn a_new_binary_replaces_the_old_and_every_unit_restarts() {
    let node = Node::new();
    assert!(
        node.install(&plan_of("1.0.0", b"old"), false, &Machine::new())
            .ok
    );
    let new = plan_of("1.1.0", b"new");
    let machine = Machine::new();
    let report = node.install(&new, false, &machine);
    assert_eq!(report.status, "installed", "{report:?}");
    assert_eq!(node.link(), new.versioned_name());
    assert_eq!(node.read(VERSION_PATH), "1.1.0\n");
    let calls = machine.calls();
    let stop = calls
        .iter()
        .position(|c| c.starts_with("systemctl stop "))
        .unwrap();
    let start = calls
        .iter()
        .position(|c| c.starts_with("systemctl start "))
        .unwrap();
    assert!(stop < start, "{calls:?}");
    for unit in UNITS {
        assert!(
            calls[stop].contains(unit),
            "{unit} is stopped: {}",
            calls[stop]
        );
    }
    for socket in new.sockets() {
        assert!(calls[start].contains(&socket));
    }
    for service in new.services() {
        assert!(!calls[start].contains(&service), "only the sockets start");
    }
    assert!(
        calls.iter().all(|c| !c.contains(" restart ")),
        "never restarted directly: {calls:?}"
    );
    assert!(report.answers.iter().all(|a| a.answered) && report.answers.len() == 3);
}

#[test]
fn a_socket_is_not_started_while_its_service_is_still_stopping() {
    let node = Node::new();
    let plan = plan_of("1.0.0", b"h");
    let machine = Machine::new().says(
        "spark-pulse-actions.service",
        &["deactivating", "deactivating", "inactive"],
    );
    let report = node.install(&plan, false, &machine);
    assert!(report.ok, "{report:?}");
    let calls = machine.calls();
    let polls = calls
        .iter()
        .filter(|c| c.as_str() == "systemctl is-active spark-pulse-actions.service")
        .count();
    // Once to read the facts is for sockets only: the service is polled here.
    assert_eq!(polls, 3);
    let last_poll = calls
        .iter()
        .rposition(|c| c.starts_with("systemctl is-active spark-pulse-"))
        .unwrap();
    let start = calls
        .iter()
        .position(|c| c.starts_with("systemctl start "))
        .unwrap();
    assert!(last_poll < start, "{calls:?}");
}

#[test]
fn a_service_that_will_not_stop_is_named_and_its_socket_is_not_started() {
    let node = Node::new();
    let plan = plan_of("1.0.0", b"h");
    let machine = Machine::new().says("spark-pulse-caches.service", &["deactivating"; 200]);
    let report = node.install(&plan, false, &machine);
    assert_eq!(report.status, "failed");
    assert!(
        report
            .reason
            .contains("spark-pulse-caches.service did not stop"),
        "{}",
        report.reason
    );
    assert!(machine
        .calls()
        .iter()
        .all(|c| !c.starts_with("systemctl start ")));
}

#[test]
fn a_unit_that_does_not_answer_a_hello_fails_the_install_by_name() {
    let node = Node::new();
    let plan = plan_of("1.0.0", b"h");
    let silent = Hello {
        silent: vec!["ACTIONS"],
    };
    let report = node.install_with(&plan, false, false, &Machine::new(), &silent, None);
    assert_eq!(report.status, "failed");
    assert!(
        report
            .reason
            .contains("spark-pulse-actions.service (refused)"),
        "{}",
        report.reason
    );
    assert!(!report.reason.contains("spark-pulse-helper.service"));
}

#[test]
fn a_newer_installed_helper_is_not_downgraded_unless_forced() {
    let node = Node::new();
    assert!(
        node.install(&plan_of("2.5.0", b"new"), false, &Machine::new())
            .ok
    );
    let older = plan_of("2.4.0", b"old");
    let machine = Machine::new();
    let report = node.install(&older, false, &machine);
    assert_eq!(report.status, "skipped");
    assert_eq!(report.refused.as_deref(), Some("downgrade"));
    assert!(
        report.reason.contains("2.5.0") && report.reason.contains("--force"),
        "{}",
        report.reason
    );
    assert_eq!(node.read(VERSION_PATH), "2.5.0\n");
    assert!(machine.calls().iter().all(|c| !c.contains("stop")));
    let forced = node.install(&older, true, &Machine::new());
    assert_eq!(forced.status, "installed");
    assert_eq!(node.read(VERSION_PATH), "2.4.0\n");
}

#[test]
fn an_unrecorded_installed_version_proceeds_and_says_so() {
    let node = Node::new();
    assert!(
        node.install(&plan_of("1.0.0", b"old"), false, &Machine::new())
            .ok
    );
    std::fs::remove_file(node.layout.at(VERSION_PATH)).unwrap();
    let report = node.install(&plan_of("1.1.0", b"new"), false, &Machine::new());
    assert_eq!(report.status, "installed");
    assert_eq!(
        report.note.as_deref(),
        Some("downgrade check skipped: no recorded version on the node")
    );
}

#[test]
fn an_unparsable_recorded_version_is_reported_by_the_decision() {
    let plan = plan_of("1.0.0", b"h");
    let facts = Facts {
        link: "x".into(),
        recorded_version: "banana".into(),
        ..Default::default()
    };
    let decision = assess(&plan, &facts, false, 0).unwrap();
    assert!(
        decision.notes[0].contains("is not a version"),
        "{decision:?}"
    );
}

#[test]
fn a_changed_agent_uid_is_a_change() {
    let node = Node::new();
    let plan = plan_of("1.0.0", b"h");
    assert!(node.install(&plan, false, &Machine::new()).ok);
    let facts = gather(&node.layout, &plan, &Machine::new());
    let mut other = plan.clone();
    other.config = other.config.replace(&me().0.to_string(), "424242");
    let decision = assess(&other, &facts, false, me().0).unwrap();
    assert_eq!(decision.action, "install");
    assert!(decision
        .reasons
        .iter()
        .any(|r| r.contains("helper.toml differs")));
}

#[test]
fn superseded_binaries_are_pruned_keeping_current_and_previous() {
    let node = Node::new();
    assert!(
        node.install(&plan_of("1.0.0", b"one"), false, &Machine::new())
            .ok
    );
    let first = node.link();
    assert!(
        node.install(&plan_of("1.1.0", b"two"), false, &Machine::new())
            .ok
    );
    let second = node.link();
    assert!(
        node.install(&plan_of("1.2.0", b"three"), false, &Machine::new())
            .ok
    );
    let third = node.link();
    let at = |name: &str| node.exists(&format!("{}/{name}", Plan::binary_dir()));
    assert!(!at(&first), "the oldest is pruned");
    assert!(at(&second), "the previous is kept");
    assert!(at(&third));
}

#[test]
fn stale_binaries_are_chosen_purely() {
    let plan = plan_of("1.0.0", b"h");
    let current = plan.versioned_name();
    let names: Vec<String> = [
        "spark-pulse-helper",
        "spark-pulse-helper.new",
        "spark-pulse-helper-aaaaaaaaaaaa",
        "spark-pulse-helper-bbbbbbbbbbbb",
        "spark-pulse-helper-notahexdigest",
        "spark-pulse-helper-AAAAAAAAAAAA",
        &current,
    ]
    .iter()
    .map(|s| s.to_string())
    .collect();
    assert_eq!(
        plan.stale_binaries(&names, "spark-pulse-helper-aaaaaaaaaaaa"),
        [format!(
            "{}/spark-pulse-helper-bbbbbbbbbbbb",
            Plan::binary_dir()
        )]
    );
}

// ── The switch ──────────────────────────────────────────────────────────────

#[test]
fn a_fresh_install_writes_the_switch_true_and_says_updates_are_unsigned() {
    let node = Node::new();
    let report = node.install(&plan_of("1.0.0", b"h"), false, &Machine::new());
    assert!(node
        .read(CONFIG_PATH)
        .contains("allow_unsigned_updates = true"));
    assert_eq!(report.notices, [UNSIGNED_NOTICE]);
}

#[test]
fn a_reinstall_keeps_an_explicit_false_for_unsigned_updates() {
    let node = Node::new();
    assert!(
        node.install(&plan_of("1.0.0", b"one"), false, &Machine::new())
            .ok
    );
    let config = node.read(CONFIG_PATH).replace("= true", "= false # mine");
    std::fs::write(node.layout.at(CONFIG_PATH), config).unwrap();
    let report = node.install(&plan_of("1.1.0", b"two"), false, &Machine::new());
    assert_eq!(report.status, "installed", "{report:?}");
    assert!(node
        .read(CONFIG_PATH)
        .contains("allow_unsigned_updates = false"));
    assert!(
        report.notices.is_empty(),
        "false installs nothing to warn about"
    );
    // And a forced reinstall keeps it too: only root turns the switch back on.
    assert!(
        node.install(&plan_of("1.1.0", b"two"), true, &Machine::new())
            .ok
    );
    assert!(node
        .read(CONFIG_PATH)
        .contains("allow_unsigned_updates = false"));
}

#[test]
fn an_unparseable_switch_is_refused_never_rewritten_to_true() {
    let node = Node::new();
    assert!(
        node.install(&plan_of("1.0.0", b"one"), false, &Machine::new())
            .ok
    );
    let config = node.read(CONFIG_PATH).replace("= true", "= maybe");
    std::fs::write(node.layout.at(CONFIG_PATH), &config).unwrap();
    let machine = Machine::new();
    let report = node.install(&plan_of("1.1.0", b"two"), true, &machine);
    assert_eq!(report.refused.as_deref(), Some("invalid_switch"));
    assert_eq!(report.status, "skipped");
    assert_eq!(node.read(CONFIG_PATH), config);
    assert!(machine.calls().iter().all(|c| !c.contains("stop")));
}

// ── The safety check ────────────────────────────────────────────────────────

#[test]
fn a_replaceable_parent_directory_writes_nothing() {
    let node = Node::new();
    node.dir("/usr/local/lib", 0o777);
    let machine = Machine::new();
    let report = node.install(&plan_of("1.0.0", b"h"), false, &machine);
    assert_eq!(report.status, "failed");
    assert_eq!(report.refused.as_deref(), Some("unsafe"));
    assert!(
        report.reason.contains("nothing was written")
            && report.reason.contains("/usr/local/lib is other-writable"),
        "{}",
        report.reason
    );
    assert!(!node.exists(BINARY) && !node.exists(CONFIG_PATH));
    assert!(machine
        .calls()
        .iter()
        .all(|c| !c.starts_with("systemctl stop") && !c.starts_with("systemctl enable")));
}

fn safe_stats(plan: &Plan) -> Stats {
    let mut stats = Stats::new();
    for path in plan.stat_targets() {
        stats.insert(path, Some((0o755, 0, 0)));
    }
    stats.insert(STAGE_DIR.into(), Some((0o700, plan.uid, 0)));
    stats
}

#[test]
fn a_group_writable_parent_blocks_only_if_the_agent_is_in_the_group() {
    let plan = plan_of("1.0.0", b"h");
    let mut stats = safe_stats(&plan);
    stats.insert("/usr/local/lib".into(), Some((0o775, 0, 50)));
    assert!(unsafe_paths(&plan, &stats, &BTreeSet::from([20]), 0).is_empty());
    let found = unsafe_paths(&plan, &stats, &BTreeSet::from([20, 50]), 0);
    assert_eq!(found.len(), 1);
    assert!(found[0].contains("writable by group 50") && found[0].contains("spark is in"));
}

#[test]
fn a_path_that_could_not_be_read_is_a_failure_naming_it_and_a_foreign_owner_is_too() {
    let plan = plan_of("1.0.0", b"h");
    let mut stats = safe_stats(&plan);
    stats.insert(CONFIG_PATH.into(), None);
    stats.insert(UNIT_DIR.into(), Some((0o755, 1000, 0)));
    let found = unsafe_paths(&plan, &stats, &BTreeSet::new(), 0);
    assert!(found.contains(&format!(
        "{CONFIG_PATH} is missing or could not be inspected"
    )));
    assert!(found.contains(&format!("{UNIT_DIR} is owned by uid 1000, not root")));
    stats.insert(STAGE_DIR.into(), Some((0o755, plan.uid, 0)));
    assert!(unsafe_paths(&plan, &stats, &BTreeSet::new(), 0)
        .iter()
        .any(|p| p.contains("not the agent's own at mode 0700")));
}

#[test]
fn the_directories_checked_before_writing_are_the_ones_the_install_does_not_make() {
    let plan = plan_of("1.0.0", b"h");
    let paths = plan.preflight_paths();
    for expected in [
        "/usr/local/lib",
        "/usr/local",
        "/etc",
        "/var/lib",
        "/var",
        "/",
        UNIT_DIR,
        "/etc/systemd",
    ] {
        assert!(
            paths.iter().any(|p| p == expected),
            "{expected} in {paths:?}"
        );
    }
    for repaired in [Plan::binary_dir(), Plan::config_dir(), STATE_DIR] {
        assert!(
            !paths.iter().any(|p| p == repaired),
            "{repaired} is made as root"
        );
    }
}

#[test]
fn an_operator_owned_state_directory_is_repaired_and_passes() {
    let node = Node::new();
    node.dir(STATE_DIR, 0o777);
    let report = node.install(&plan_of("1.0.0", b"h"), false, &Machine::new());
    assert_eq!(report.status, "installed", "{report:?}");
    assert_eq!(node.mode(STATE_DIR), 0o755);
}

#[test]
fn a_failed_post_check_restores_the_previous_files_and_link_then_stops() {
    let node = Node::new();
    let old = plan_of("1.0.0", b"old");
    assert!(node.install(&old, false, &Machine::new()).ok);
    let before = node.read(CONFIG_PATH);
    let machine = Machine::new();
    let new = plan_of("1.1.0", b"new");
    // Something makes the unit directory writable between the writes and the check.
    let report = node.install_with(
        &new,
        false,
        false,
        &machine,
        &ALL_ANSWER,
        Some(&unit_dir_becomes_writable),
    );
    assert_eq!(report.status, "failed");
    assert_eq!(report.refused.as_deref(), Some("unsafe"));
    assert!(
        report
            .reason
            .contains("were restored and the helper left disabled"),
        "{}",
        report.reason
    );
    assert_eq!(
        node.link(),
        old.versioned_name(),
        "the link is back on the previous binary"
    );
    assert_eq!(node.read(CONFIG_PATH), before);
    assert_eq!(node.read(VERSION_PATH), "1.0.0\n");
    let calls = machine.calls();
    assert!(calls
        .iter()
        .any(|c| c.starts_with("systemctl disable --now ")
            && c.contains("spark-pulse-helper.socket")));
    assert!(calls
        .iter()
        .any(|c| c.starts_with("systemctl stop spark-pulse-")));
    assert!(
        calls.iter().all(|c| !c.starts_with("systemctl enable")),
        "never enabled over unchecked files"
    );
}

#[test]
fn a_failed_post_check_on_a_fresh_install_leaves_the_files_and_disables_the_helper() {
    let node = Node::new();
    let machine = Machine::new();
    let report = node.install_with(
        &plan_of("1.0.0", b"h"),
        false,
        false,
        &machine,
        &ALL_ANSWER,
        Some(&unit_dir_becomes_writable),
    );
    assert_eq!(report.status, "failed");
    assert!(report
        .reason
        .contains("the files were left in place, with the helper disabled"));
    assert!(node.exists(BINARY));
    assert!(machine
        .calls()
        .iter()
        .any(|c| c.starts_with("systemctl disable --now")));
}

// ── The bundle and the plan ─────────────────────────────────────────────────

#[test]
fn the_plan_names_no_sentinel() {
    let plan = plan_of("1.0.0", b"h");
    let everything = format!("{:?}{:?}", plan.units, plan.config);
    for sentinel in [SENTINEL_UID, SENTINEL_GROUP, SENTINEL_HOME] {
        assert!(!everything.contains(sentinel), "{sentinel}");
    }
    assert!(plan.config.contains(&format!("uid = {}", me().0)));
    assert_eq!(plan.sockets().len(), 3);
    assert_eq!(plan.services().len(), 3);
}

#[test]
fn a_home_or_group_a_unit_cannot_hold_is_refused() {
    let parts = read_parts(&bundle("1.0.0", b"h")).unwrap();
    for home in [
        "/home/a b",
        "/home/a:b",
        "/home/a%b",
        "/home/$x",
        "/home/\"q",
        "relative",
    ] {
        let who = Account {
            home: home.into(),
            ..account()
        };
        assert!(plan(&parts, &who, 1).is_err(), "{home}");
    }
    for group in ["a:b", "a b", "", "a\nb"] {
        let who = Account {
            group: group.into(),
            ..account()
        };
        assert!(plan(&parts, &who, 1).is_err(), "{group:?}");
    }
    let who = Account {
        user: "bad user".into(),
        ..account()
    };
    assert!(plan(&parts, &who, 1).is_err());
}

#[test]
fn a_bundle_without_the_helper_or_with_one_that_does_not_match_is_refused() {
    let no_helper = archive(vec![("BUNDLE.json".into(), b"{}".to_vec())]);
    assert!(read_parts(&no_helper)
        .unwrap_err()
        .to_string()
        .contains("carries no helper"));
    let manifest = format!(
        "{{\"version\": \"1.0.0\", \"helper_sha256\": \"{}\"}}",
        "0".repeat(64)
    );
    let lying = archive(vec![
        ("BUNDLE.json".into(), manifest.into_bytes()),
        ("bin/spark-pulse-helper".into(), b"x".to_vec()),
    ]);
    assert!(read_parts(&lying)
        .unwrap_err()
        .to_string()
        .contains("does not match the digest"));
}

#[test]
fn a_bundle_is_held_to_the_digest_it_was_sent_with() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("bundle.tar.gz");
    let data = bundle("1.0.0", b"h");
    std::fs::write(&path, &data).unwrap();
    let args = |digest: Option<String>| InstallHelperArgs {
        bundle: Some(path.clone()),
        bundle_sha256: digest,
        ..Default::default()
    };
    assert_eq!(
        load_bundle(&args(Some(hex(&Sha256::digest(&data))))).unwrap(),
        data
    );
    let error = load_bundle(&args(Some("0".repeat(64))))
        .unwrap_err()
        .to_string();
    assert!(
        error.contains("does not match the digest it was sent with"),
        "{error}"
    );
    assert!(load_bundle(&args(None))
        .unwrap_err()
        .to_string()
        .contains("--bundle-sha256"));
    assert!(load_bundle(&InstallHelperArgs::default())
        .unwrap_err()
        .to_string()
        .contains("--bundle"));
}

// ── Versions ────────────────────────────────────────────────────────────────

#[test]
fn versions_are_compared_padded_and_prereleases_sit_below_their_release() {
    assert!(!refuses_downgrade("2.9", "2.9.0"));
    assert!(!refuses_downgrade("2.9.0", "2.9"));
    assert!(refuses_downgrade("2.10.0", "2.9.9"));
    assert!(refuses_downgrade("2.6.0", "2.6.0.dev3"));
    assert!(!refuses_downgrade("2.6.0.dev3", "2.6.0"));
    assert!(refuses_downgrade("2.6.0", "2.6.0-rc.1"));
    assert!(refuses_downgrade("2.6.0rc2", "2.6.0rc1"));
    assert!(
        !refuses_downgrade("2.6.0-rc.1", "2.6.0rc1"),
        "semver and PEP 440 spell one release"
    );
    assert!(!refuses_downgrade("", "1.0.0") && !refuses_downgrade("1.0.0", ""));
    assert!(!refuses_downgrade("banana", "1.0.0"));
}

#[test]
fn dev_and_prerelease_versions_order_as_pep_440() {
    let order = [
        "2.6.0.dev1",
        "2.6.0.dev3",
        "2.6.0a1",
        "2.6.0b2",
        "2.6.0rc1",
        "2.6.0",
    ];
    for pair in order.windows(2) {
        assert!(
            !refuses_downgrade(pair[0], pair[1]),
            "{} then {}",
            pair[0],
            pair[1]
        );
        assert!(
            refuses_downgrade(pair[1], pair[0]),
            "{} over {}",
            pair[1],
            pair[0]
        );
    }
}

#[test]
fn unrecognised_text_after_the_numbers_is_not_a_version() {
    for text in [
        "2.6.0foo",
        "2.6.0.",
        "2.6.0-",
        "abc",
        "",
        "2.6.0+",
        "2.6.0-rc.x",
        "2..6",
    ] {
        assert!(parse_version(text).is_none(), "{text:?}");
    }
}

#[test]
fn trailing_text_after_a_whole_version_is_ignored() {
    assert_eq!(
        parse_version("spark-pulse-helper 2.9.1 (build abc)"),
        Some((vec![2, 9, 1], (4, 0)))
    );
    assert_eq!(
        parse_version("v2.9.1+local.7"),
        Some((vec![2, 9, 1], (4, 0)))
    );
    assert_eq!(parse_version("2.6.0-rc.1"), Some((vec![2, 6, 0], (3, 1))));
    assert_eq!(parse_version("2.6.0rc1"), Some((vec![2, 6, 0], (3, 1))));
    assert_eq!(parse_version("2.6.0.dev3"), Some((vec![2, 6, 0], (0, 3))));
    assert_eq!(parse_version("2.6.0-alpha"), Some((vec![2, 6, 0], (1, 0))));
}

// ── Review round 1 ──────────────────────────────────────────────────────────

/// A probe that could not run at all, a few times and then for good.
struct Unaskable {
    until: usize,
    asked: Mutex<usize>,
}

impl Answers for Unaskable {
    fn ask(&self, plan: &Plan) -> Result<BTreeMap<String, (bool, String)>> {
        let mut asked = self.asked.lock().unwrap();
        *asked += 1;
        if *asked <= self.until {
            bail!("exec format error");
        }
        ALL_ANSWER.ask(plan)
    }
}

#[test]
fn a_probe_that_cannot_run_is_one_failed_poll_and_is_tried_again() {
    let node = Node::new();
    let flaky = Unaskable {
        until: 2,
        asked: Mutex::new(0),
    };
    let report = node.install_with(
        &plan_of("1.0.0", b"h"),
        false,
        false,
        &Machine::new(),
        &flaky,
        None,
    );
    assert!(report.ok, "{report:?}");
    assert_eq!(*flaky.asked.lock().unwrap(), 3);
}

#[test]
fn a_probe_that_never_runs_names_why_on_every_unit() {
    let node = Node::new();
    let dead = Unaskable {
        until: usize::MAX,
        asked: Mutex::new(0),
    };
    let report = node.install_with(
        &plan_of("1.0.0", b"h"),
        false,
        false,
        &Machine::new(),
        &dead,
        None,
    );
    assert_eq!(report.status, "failed");
    assert_eq!(report.answers.len(), 3);
    assert!(report
        .answers
        .iter()
        .all(|a| !a.answered && a.detail.contains("could not ask: exec format error")));
}

#[test]
fn a_restore_that_fails_is_reported_as_failed_not_as_restored() {
    let node = Node::new();
    assert!(
        node.install(&plan_of("1.0.0", b"old"), false, &Machine::new())
            .ok
    );
    let sabotage = |layout: &Layout| {
        unit_dir_becomes_writable(layout);
        // The name the restore writes through is taken by a directory.
        std::fs::create_dir(layout.at(&format!("{CONFIG_PATH}.new"))).unwrap();
    };
    let report = node.install_with(
        &plan_of("1.1.0", b"new"),
        false,
        false,
        &Machine::new(),
        &ALL_ANSWER,
        Some(&sabotage),
    );
    assert_eq!(report.status, "failed");
    assert!(report.reason.contains("FAILED"), "{}", report.reason);
    assert!(
        !report.reason.contains("were restored"),
        "{}",
        report.reason
    );
    assert!(report.reason.contains("left disabled"), "{}", report.reason);
}

#[test]
fn a_restore_that_fails_on_one_file_still_reloads_systemd_and_points_the_link_back() {
    let node = Node::new();
    let old = plan_of("1.0.0", b"old");
    assert!(node.install(&old, false, &Machine::new()).ok);
    let sabotage = |layout: &Layout| {
        unit_dir_becomes_writable(layout);
        std::fs::create_dir(layout.at(&format!("{CONFIG_PATH}.new"))).unwrap();
    };
    let machine = Machine::new();
    let report = node.install_with(
        &plan_of("1.1.0", b"new"),
        false,
        false,
        &machine,
        &ALL_ANSWER,
        Some(&sabotage),
    );
    assert!(report.reason.contains("FAILED"), "{}", report.reason);
    // The config could not go back, but nothing after it was skipped.
    assert_eq!(node.link(), old.versioned_name());
    assert_eq!(node.read(VERSION_PATH), "1.0.0\n");
    let calls = machine.calls();
    let reloads = calls
        .iter()
        .filter(|c| c.as_str() == "systemctl daemon-reload")
        .count();
    assert_eq!(
        reloads, 2,
        "once after the writes, once after the restore: {calls:?}"
    );
}

/// Silent for the first `bad` asks, then answering: the new helper fails its
/// check and the restored one passes it.
struct SilentFirst {
    bad: usize,
    asked: Mutex<usize>,
}

impl Answers for SilentFirst {
    fn ask(&self, plan: &Plan) -> Result<BTreeMap<String, (bool, String)>> {
        let mut asked = self.asked.lock().unwrap();
        *asked += 1;
        if *asked <= self.bad {
            return Hello {
                silent: vec!["ACTIONS"],
            }
            .ask(plan);
        }
        ALL_ANSWER.ask(plan)
    }
}

/// The polls `check_answers` makes before it gives up.
const CHECK_POLLS: usize = 40;

#[test]
fn a_failed_activation_restores_the_previous_helper_and_asks_it_a_hello() {
    let node = Node::new();
    let old = plan_of("1.0.0", b"old");
    assert!(node.install(&old, false, &Machine::new()).ok);
    let config = node.read(CONFIG_PATH);
    let machine = Machine::new();
    let new = plan_of("1.1.0", b"new");
    let answers = SilentFirst {
        bad: CHECK_POLLS,
        asked: Mutex::new(0),
    };
    let report = node.install_with(&new, false, false, &machine, &answers, None);
    assert_eq!(report.status, "failed");
    assert_eq!(report.refused.as_deref(), Some("activation_failed"));
    assert!(
        report.reason.contains("spark-pulse-actions.service"),
        "{}",
        report.reason
    );
    assert!(
        report
            .reason
            .contains("were restored and its units answered a hello again"),
        "{}",
        report.reason
    );
    assert_eq!(node.link(), old.versioned_name());
    assert_eq!(node.read(VERSION_PATH), "1.0.0\n");
    assert_eq!(node.read(CONFIG_PATH), config);
    let calls = machine.calls();
    let last_reload = calls
        .iter()
        .rposition(|c| c == "systemctl daemon-reload")
        .unwrap();
    let enable = calls
        .iter()
        .rposition(|c| c.starts_with("systemctl enable --now "))
        .unwrap();
    assert!(
        enable > last_reload,
        "the sockets come back after the reload: {calls:?}"
    );
    // The previous binary is kept to run; the failed version's is pruned.
    assert!(node.exists(&old.versioned_path()));
    assert!(!node.exists(&new.versioned_path()));
}

#[test]
fn a_rollback_whose_restored_helper_stays_silent_says_so_and_leaves_it_disabled() {
    let node = Node::new();
    let old = plan_of("1.0.0", b"old");
    assert!(node.install(&old, false, &Machine::new()).ok);
    let machine = Machine::new();
    let silent = Hello {
        silent: vec!["ACTIONS"],
    };
    let report = node.install_with(
        &plan_of("1.1.0", b"new"),
        false,
        false,
        &machine,
        &silent,
        None,
    );
    assert_eq!(report.refused.as_deref(), Some("activation_failed"));
    assert!(
        report.reason.contains("did not come back up"),
        "{}",
        report.reason
    );
    assert!(!report.reason.contains("answered a hello again"));
    assert_eq!(node.link(), old.versioned_name());
    let calls = machine.calls();
    assert!(
        calls
            .last()
            .unwrap()
            .starts_with("systemctl stop spark-pulse-"),
        "{calls:?}"
    );
}

#[test]
fn a_failed_activation_on_a_fresh_install_disables_the_helper() {
    let node = Node::new();
    let machine = Machine::new();
    let silent = Hello {
        silent: vec!["SERVE"],
    };
    let report = node.install_with(
        &plan_of("1.0.0", b"h"),
        false,
        false,
        &machine,
        &silent,
        None,
    );
    assert_eq!(report.refused.as_deref(), Some("activation_failed"));
    assert!(report
        .reason
        .contains("the files were left in place, with the helper disabled"));
    assert!(machine
        .calls()
        .iter()
        .any(|c| c.starts_with("systemctl disable --now ")));
}

#[test]
fn an_unmapped_service_or_no_service_fails_the_answer_check() {
    let node = Node::new();
    let mut plan = plan_of("1.0.0", b"h");
    let machine = Machine::new();
    let mut report = HelperReport::default();
    plan.units
        .insert("spark-pulse-mystery.service".into(), String::new());
    let hello = Hello { silent: Vec::new() };
    let mut installer = Installer::new(node.layout.clone(), &machine, &hello);
    installer.pace = Duration::ZERO;
    let error = installer.check_answers(&plan, &mut report).unwrap_err();
    assert!(
        format!("{error:#}").contains("spark-pulse-mystery.service"),
        "{error:#}"
    );
    plan.units.retain(|name, _| name.ends_with(".socket"));
    let error = installer.check_answers(&plan, &mut report).unwrap_err();
    assert!(
        format!("{error:#}").contains("no helper service"),
        "{error:#}"
    );
}

#[test]
fn a_bundle_with_no_version_never_wipes_a_recorded_one() {
    let node = Node::new();
    assert!(
        node.install(&plan_of("2.5.0", b"same"), false, &Machine::new())
            .ok
    );
    let machine = Machine::new();
    let report = node.install(&plan_of("", b"same"), false, &machine);
    assert_eq!(report.status, "skipped", "{report:?}");
    assert_eq!(report.refused.as_deref(), Some("unversioned"));
    assert!(report.reason.contains("2.5.0"), "{}", report.reason);
    assert_eq!(node.read(VERSION_PATH), "2.5.0\n", "the record is kept");
    assert!(machine.calls().iter().all(|c| !c.contains("stop")));
    // A different, unversioned binary is refused the same way.
    let other = node.install(&plan_of("", b"other"), false, &Machine::new());
    assert_eq!(other.refused.as_deref(), Some("unversioned"));
    assert_eq!(node.read(VERSION_PATH), "2.5.0\n");
    // Only --force replaces it, and that is the one path that forgets the record.
    let forced = node.install(&plan_of("", b"other"), true, &Machine::new());
    assert_eq!(forced.status, "installed", "{forced:?}");
    assert!(!node.exists(VERSION_PATH));
}

/// Counts how many times the probe was told the polling was over.
struct Counting {
    finished: Mutex<u32>,
}

impl Answers for Counting {
    fn ask(&self, plan: &Plan) -> Result<BTreeMap<String, (bool, String)>> {
        ALL_ANSWER.ask(plan)
    }
    fn finish(&self) {
        *self.finished.lock().unwrap() += 1;
    }
}

#[test]
fn the_probe_is_told_once_the_polling_is_over() {
    let node = Node::new();
    let counting = Counting {
        finished: Mutex::new(0),
    };
    let report = node.install_with(
        &plan_of("1.0.0", b"h"),
        false,
        false,
        &Machine::new(),
        &counting,
        None,
    );
    assert!(report.ok, "{report:?}");
    assert_eq!(*counting.finished.lock().unwrap(), 1);
}

#[test]
fn the_probe_copy_is_placed_once_for_every_poll_and_removed_at_the_end() {
    let dir = tempfile::tempdir().unwrap();
    let agent = AsAgent::new(dir.path().to_path_buf());
    let first = agent.probe_path().unwrap();
    let second = agent.probe_path().unwrap();
    assert_eq!(first, second);
    assert_eq!(std::fs::read_dir(dir.path()).unwrap().count(), 1);
    agent.finish();
    assert_eq!(std::fs::read_dir(dir.path()).unwrap().count(), 0);
}

#[test]
fn a_version_part_above_u64_is_not_a_version_so_the_downgrade_check_is_skipped() {
    let huge = "99999999999999999999.0.0";
    assert!(parse_version(huge).is_none());
    assert!(parse_version("1.0.0-rc.99999999999999999999").is_none());
    assert!(!refuses_downgrade(huge, "1.0.0"));
    assert!(parse_version("18446744073709551615.0.0").is_some());
}

// ── Running from a root-owned copy ──────────────────────────────────────────

type Calls = std::sync::Arc<Mutex<Vec<String>>>;

/// `sudo` as a node answers it: the directory root made, the digest of the
/// copy, and nothing else.
fn root_script(
    copy_digest: String,
    mktemp_ok: bool,
) -> (Calls, impl FnMut(&[&str]) -> Result<Outcome>) {
    let calls: Calls = Default::default();
    let seen = calls.clone();
    let run = move |parts: &[&str]| -> Result<Outcome> {
        let text = parts.join(" ");
        seen.lock().unwrap().push(text.clone());
        let (code, stdout) = if text.starts_with("mktemp") {
            if mktemp_ok {
                (0, "/var/lib/spark-pulse-installer.k3\n".to_string())
            } else {
                (1, String::new())
            }
        } else if text.starts_with("sha256sum") {
            (0, format!("{copy_digest}  copy\n"))
        } else {
            (0, String::new())
        };
        Ok(Outcome {
            code,
            stdout,
            stderr: String::new(),
        })
    };
    (calls, run)
}

fn agent_file(dir: &Path) -> PathBuf {
    let exe = dir.join("agent");
    std::fs::write(&exe, b"binary").unwrap();
    exe
}

#[test]
fn root_runs_a_checked_copy_of_the_installer_and_removes_it() {
    let dir = tempfile::tempdir().unwrap();
    let exe = agent_file(dir.path());
    let (calls, mut run) = root_script(hex(&Sha256::digest(b"binary")), true);
    let copied = run_from_root_copy(Platform::Linux, &exe, &mut run, &|copy| {
        vec![copy.to_string(), "install-helper".into()]
    })
    .unwrap();
    assert!(copied.outcome.ok());
    assert!(copied.left.is_none(), "{:?}", copied.left);
    let calls = calls.lock().unwrap().clone();
    assert!(calls[0].starts_with("mktemp -d /var/lib/spark-pulse-installer."));
    assert!(calls[1].starts_with("install -m 0755 -o root -g root "));
    assert!(calls[1].ends_with("/var/lib/spark-pulse-installer.k3/spark-pulse-agent"));
    assert!(calls[2].starts_with("sha256sum "));
    assert_eq!(
        calls[3],
        "/var/lib/spark-pulse-installer.k3/spark-pulse-agent install-helper"
    );
    assert_eq!(calls[4], "rm -rf /var/lib/spark-pulse-installer.k3");
}

#[test]
fn a_copy_that_does_not_match_is_never_run_and_is_still_removed() {
    let dir = tempfile::tempdir().unwrap();
    let exe = agent_file(dir.path());
    let (calls, mut run) = root_script("0".repeat(64), true);
    let error = run_from_root_copy(Platform::Linux, &exe, &mut run, &|copy| {
        vec![copy.to_string(), "install-helper".into()]
    })
    .unwrap_err();
    assert!(format!("{error:#}").contains("changed"), "{error:#}");
    let calls = calls.lock().unwrap().clone();
    assert!(
        !calls.iter().any(|c| c.contains("install-helper")),
        "{calls:?}"
    );
    assert_eq!(
        calls.last().unwrap(),
        "rm -rf /var/lib/spark-pulse-installer.k3"
    );
}

#[test]
fn no_root_directory_means_nothing_is_copied_or_run() {
    let dir = tempfile::tempdir().unwrap();
    let exe = agent_file(dir.path());
    let (calls, mut run) = root_script(String::new(), false);
    let error = run_from_root_copy(Platform::Linux, &exe, &mut run, &|copy| {
        vec![copy.to_string()]
    })
    .unwrap_err();
    assert!(
        format!("{error:#}").contains("root-owned directory"),
        "{error:#}"
    );
    assert_eq!(calls.lock().unwrap().len(), 1);
}

#[test]
fn a_planted_staging_directory_link_is_refused_and_not_followed() {
    let node = Node::new();
    node.dir(STATE_DIR, 0o755);
    let victim = node.layout.at("/victim");
    std::fs::create_dir(&victim).unwrap();
    std::fs::set_permissions(&victim, std::fs::Permissions::from_mode(0o755)).unwrap();
    std::os::unix::fs::symlink(&victim, node.layout.at(STAGE_DIR)).unwrap();
    let report = node.install(&plan_of("1.0.0", b"h"), false, &Machine::new());
    assert_eq!(report.status, "failed", "{report:?}");
    assert_eq!(report.refused.as_deref(), Some("unsafe"));
    assert!(report.reason.contains("symbolic link"), "{}", report.reason);
    let mode = std::fs::metadata(&victim).unwrap().mode() & 0o7777;
    assert_eq!(mode, 0o755, "the target of the link was not chmodded");
}

#[test]
fn a_planted_link_where_a_root_directory_belongs_is_refused_too() {
    let node = Node::new();
    let victim = node.layout.at("/victim");
    std::fs::create_dir(&victim).unwrap();
    std::fs::set_permissions(&victim, std::fs::Permissions::from_mode(0o700)).unwrap();
    node.dir("/etc", 0o755);
    std::os::unix::fs::symlink(&victim, node.layout.at(Plan::config_dir())).unwrap();
    let report = node.install(&plan_of("1.0.0", b"h"), false, &Machine::new());
    assert_eq!(report.status, "failed", "{report:?}");
    assert_eq!(
        std::fs::metadata(&victim).unwrap().mode() & 0o7777,
        0o700,
        "the link's target was left alone"
    );
}

// ── Who the installer runs as, and who the probe runs as ───────────────────

#[test]
fn the_install_command_names_the_account_the_caller_named() {
    let named = InstallHelperArgs {
        agent_user: Some("agent".into()),
        bundle: Some(PathBuf::from("/b.tar.gz")),
        bundle_sha256: Some("ab".repeat(32)),
        ..Default::default()
    };
    let apply = install_parts(&named, "/root/copy", "login");
    assert_eq!(apply[0], "/root/copy");
    let account = apply
        .iter()
        .position(|a| a == "--agent-user")
        .map(|i| apply[i + 1].clone());
    // The plan (`--dry-run`) was made for the named account; so is the apply.
    assert_eq!(account, named.agent_user, "{apply:?}");
    assert!(!apply.contains(&"login".to_string()));
    let unnamed = InstallHelperArgs {
        agent_user: None,
        ..named
    };
    let apply = install_parts(&unnamed, "/root/copy", "login");
    assert!(apply.windows(2).any(|w| w == ["--agent-user", "login"]));
}

/// Records every command and what it was fed on stdin.
struct Recording {
    calls: Mutex<Vec<(String, Option<String>)>>,
    digest: String,
}

impl Recording {
    fn record(&self, command: &[String], input: Option<String>) -> Result<Outcome> {
        let text = command.join(" ");
        self.calls.lock().unwrap().push((text.clone(), input));
        let stdout = if text.contains("mktemp") {
            "/var/lib/spark-pulse-installer.k3\n".to_string()
        } else if text.contains("sha256sum") {
            format!("{}  copy\n", self.digest)
        } else {
            String::new()
        };
        Ok(Outcome {
            code: 0,
            stdout,
            stderr: String::new(),
        })
    }
}

impl Runner for Recording {
    fn run(&self, command: &[String]) -> Result<Outcome> {
        self.record(command, None)
    }
    fn interactive(&self, _: &[String]) -> Result<bool> {
        Ok(false)
    }
    fn run_with_input(&self, command: &[String], input: &str) -> Result<Outcome> {
        self.record(command, Some(input.to_string()))
    }
}

#[test]
fn via_sudo_runs_every_step_through_sudo_in_order_and_feeds_the_password_each_time() {
    let dir = tempfile::tempdir().unwrap();
    let exe = agent_file(dir.path());
    let recording = Recording {
        calls: Mutex::new(Vec::new()),
        digest: hex(&Sha256::digest(b"binary")),
    };
    let args = InstallHelperArgs {
        agent_user: Some("agent".into()),
        ..Default::default()
    };
    run_from_root_copy(
        Platform::Linux,
        &exe,
        &mut as_root(&recording, Some("hunter2")),
        &|copy| install_parts(&args, copy, "login"),
    )
    .unwrap();
    let calls = recording.calls.lock().unwrap().clone();
    let verbs: Vec<&str> = calls
        .iter()
        .map(|(c, _)| {
            c.strip_prefix("sudo -S -p  ")
                .unwrap_or_else(|| panic!("not through sudo -S: {c}"))
                .split_whitespace()
                .next()
                .unwrap()
        })
        .collect();
    assert_eq!(verbs[0], "mktemp");
    assert_eq!(verbs[1], "install");
    assert_eq!(verbs[2], "sha256sum");
    assert!(verbs[3].starts_with("/var/lib/spark-pulse-installer.k3/"));
    assert_eq!(verbs[4], "rm");
    assert!(calls
        .iter()
        .all(|(_, input)| input.as_deref() == Some("hunter2\n")));
    // Without a password it is `sudo -n`, and nothing is fed.
    let quiet = Recording {
        calls: Mutex::new(Vec::new()),
        digest: hex(&Sha256::digest(b"binary")),
    };
    run_from_root_copy(Platform::Linux, &exe, &mut as_root(&quiet, None), &|copy| {
        install_parts(&args, copy, "login")
    })
    .unwrap();
    let calls = quiet.calls.lock().unwrap().clone();
    assert!(calls
        .iter()
        .all(|(c, input)| c.starts_with("sudo -n ") && input.is_none()));
}

#[test]
fn the_probe_copy_is_root_owned_and_executable_by_anyone() {
    let dir = tempfile::tempdir().unwrap();
    let exe = dir.path().join("agent");
    std::fs::write(&exe, b"binary").unwrap();
    std::fs::set_permissions(&exe, std::fs::Permissions::from_mode(0o700)).unwrap();
    let copy = place_probe(dir.path(), &exe).unwrap();
    let meta = std::fs::metadata(&copy).unwrap();
    assert_eq!(meta.mode() & 0o7777, 0o755);
    assert_eq!(meta.uid(), me().0);
    assert_eq!(std::fs::read(&copy).unwrap(), b"binary");
}

/// Needs root: the probe has to become the agent user, groups and all. CI's
/// node agent job runs the `as_root_` tests again under sudo.
#[test]
fn as_root_the_probe_runs_with_the_agent_users_uid_gid_and_groups() {
    if me().0 != 0 {
        eprintln!("skipped: not running as root");
        return;
    }
    let Some((uid, gid, _)) = passwd_by_name("nobody") else {
        eprintln!("skipped: no `nobody` account");
        return;
    };
    let id = |flag: &str| -> String {
        let out = spawn_as(Path::new("/usr/bin/id"), &[flag], "nobody", uid, gid).unwrap();
        String::from_utf8_lossy(&out.stdout).trim().to_string()
    };
    assert_eq!(id("-u"), uid.to_string());
    assert_eq!(id("-g"), gid.to_string());
    let held: BTreeSet<u32> = id("-G")
        .split_whitespace()
        .map(|g| g.parse().unwrap())
        .collect();
    assert_eq!(held, groups_of("nobody", gid), "root's groups were dropped");
}

#[test]
fn the_directory_is_the_last_line_mktemp_printed_and_must_match_the_template() {
    let dir = tempfile::tempdir().unwrap();
    let exe = agent_file(dir.path());
    let seen: Calls = Default::default();
    let log = seen.clone();
    let digest = hex(&Sha256::digest(b"binary"));
    // A noisy sudo: a warning line before the path.
    let mut noisy = move |parts: &[&str]| -> Result<Outcome> {
        let text = parts.join(" ");
        log.lock().unwrap().push(text.clone());
        let stdout = if text.starts_with("mktemp") {
            "sudo: unable to resolve host\n/var/lib/spark-pulse-installer.k3\n".to_string()
        } else if text.starts_with("sha256sum") {
            format!("{digest}  copy\n")
        } else {
            String::new()
        };
        Ok(Outcome {
            code: 0,
            stdout,
            stderr: String::new(),
        })
    };
    run_from_root_copy(Platform::Linux, &exe, &mut noisy, &|copy| {
        vec![copy.to_string()]
    })
    .unwrap();
    assert_eq!(
        seen.lock().unwrap().last().unwrap(),
        "rm -rf /var/lib/spark-pulse-installer.k3"
    );
}

#[test]
fn a_path_off_the_template_is_refused_and_never_removed_or_used() {
    let dir = tempfile::tempdir().unwrap();
    let exe = agent_file(dir.path());
    for printed in [
        "/etc\n",
        "/var/lib/spark-pulse-installer.k3/../../etc\n",
        "\n",
    ] {
        let seen: Calls = Default::default();
        let log = seen.clone();
        let printed = printed.to_string();
        let mut run = move |parts: &[&str]| -> Result<Outcome> {
            log.lock().unwrap().push(parts.join(" "));
            Ok(Outcome {
                code: 0,
                stdout: printed.clone(),
                stderr: String::new(),
            })
        };
        let error = run_from_root_copy(Platform::Linux, &exe, &mut run, &|copy| {
            vec![copy.to_string()]
        })
        .unwrap_err();
        assert!(
            format!("{error:#}").contains("root-owned directory"),
            "{error:#}"
        );
        assert_eq!(seen.lock().unwrap().len(), 1, "nothing else ran");
    }
}

#[test]
fn a_failed_mktemp_that_still_made_its_directory_has_it_removed() {
    let dir = tempfile::tempdir().unwrap();
    let exe = agent_file(dir.path());
    let seen: Calls = Default::default();
    let log = seen.clone();
    let mut run = move |parts: &[&str]| -> Result<Outcome> {
        let text = parts.join(" ");
        log.lock().unwrap().push(text.clone());
        Ok(Outcome {
            code: if text.starts_with("mktemp") { 1 } else { 0 },
            stdout: "/var/lib/spark-pulse-installer.k3\n".into(),
            stderr: "boom".into(),
        })
    };
    assert!(run_from_root_copy(Platform::Linux, &exe, &mut run, &|c| vec![c.to_string()]).is_err());
    assert_eq!(
        seen.lock().unwrap().last().unwrap(),
        "rm -rf /var/lib/spark-pulse-installer.k3"
    );
}

#[test]
fn a_root_copy_that_cannot_be_removed_is_reported_with_the_command_that_removes_it() {
    let dir = tempfile::tempdir().unwrap();
    let exe = agent_file(dir.path());
    let digest = hex(&Sha256::digest(b"binary"));
    for refused in [true, false] {
        let mut run = |parts: &[&str]| -> Result<Outcome> {
            let text = parts.join(" ");
            if text.starts_with("rm -rf") {
                return if refused {
                    Err(anyhow!("sudo went away"))
                } else {
                    Ok(Outcome {
                        code: 1,
                        stdout: String::new(),
                        stderr: "busy".into(),
                    })
                };
            }
            Ok(Outcome {
                code: 0,
                stdout: if text.starts_with("mktemp") {
                    "/var/lib/spark-pulse-installer.k3\n".into()
                } else if text.starts_with("sha256sum") {
                    format!("{digest}  copy\n")
                } else {
                    String::new()
                },
                stderr: String::new(),
            })
        };
        let copied =
            run_from_root_copy(Platform::Linux, &exe, &mut run, &|c| vec![c.to_string()]).unwrap();
        assert!(copied.outcome.ok(), "the run itself succeeded");
        let left = copied.left.expect("the leftover is reported");
        assert!(left.contains("/var/lib/spark-pulse-installer.k3"), "{left}");
        assert!(
            left.contains("sudo rm -rf /var/lib/spark-pulse-installer.k3"),
            "{left}"
        );
    }
}

#[test]
fn a_leftover_root_copy_is_reported_when_the_helper_printed_no_json_too() {
    let left = "a root-owned directory was left on the node: /var/lib/x.k3".to_string();
    let garbled = Outcome {
        code: 3,
        stdout: "not json".into(),
        stderr: "oops\n".into(),
    };
    let said = format!("{:#}", report_of(garbled, Some(left.clone())).unwrap_err());
    assert!(said.contains("printed no report (exit 3): oops"), "{said}");
    assert!(said.contains(&left), "{said}");
    let fine = Outcome {
        code: 0,
        stdout: serde_json::to_string(&HelperReport::default()).unwrap(),
        stderr: String::new(),
    };
    let read = report_of(fine, Some(left.clone())).unwrap();
    assert_eq!(read.notices, vec![left]);
}

#[test]
fn a_failing_installer_and_a_failing_removal_are_both_reported() {
    let dir = tempfile::tempdir().unwrap();
    let exe = agent_file(dir.path());
    // The copy's digest never matches, and the directory cannot be removed.
    let (_, mut run) = root_script("0".repeat(64), true);
    let mut run = move |parts: &[&str]| -> Result<Outcome> {
        if parts.first() == Some(&"rm") {
            return Ok(Outcome {
                code: 1,
                stdout: String::new(),
                stderr: "busy".into(),
            });
        }
        run(parts)
    };
    let error =
        run_from_root_copy(Platform::Linux, &exe, &mut run, &|c| vec![c.to_string()]).unwrap_err();
    let said = format!("{error:#}");
    assert!(said.contains("changed between the check"), "{said}");
    assert!(
        said.contains("sudo rm -rf /var/lib/spark-pulse-installer.k3"),
        "{said}"
    );
}

#[test]
fn a_rollback_keeps_the_binary_an_absolute_previous_link_points_at() {
    let node = Node::new();
    let plan = plan_of("1.0.0", b"same");
    assert!(node.install(&plan, false, &Machine::new()).ok);
    // A link as an older installer, or an operator, left it: absolute.
    let link = node.layout.at(BINARY);
    std::fs::remove_file(&link).unwrap();
    let absolute = node.layout.at(&plan.versioned_path());
    std::os::unix::fs::symlink(&absolute, &link).unwrap();
    let answers = SilentFirst {
        bad: CHECK_POLLS,
        asked: Mutex::new(0),
    };
    let report = node.install_with(&plan, true, false, &Machine::new(), &answers, None);
    assert_eq!(
        report.refused.as_deref(),
        Some("activation_failed"),
        "{report:?}"
    );
    assert!(
        node.exists(&plan.versioned_path()),
        "the file the restored link points at is still there"
    );
    assert_eq!(node.link(), absolute.display().to_string());
}

// ── A Mac ───────────────────────────────────────────────────────────────────

/// A fake launchd: whether the job is loaded and disabled, and what was asked.
#[derive(Default)]
struct Launchd {
    calls: Mutex<Vec<String>>,
    loaded: Mutex<bool>,
    disabled: Mutex<bool>,
    /// `bootout` is accepted and the job stays.
    stuck: bool,
}

impl Launchd {
    /// What was asked for, without the questions.
    fn changes(&self) -> Vec<String> {
        let calls = self.calls.lock().unwrap();
        let asks = |c: &&String| !c.starts_with("launchctl print");
        calls.iter().filter(asks).cloned().collect()
    }
}

impl Runner for Launchd {
    fn run(&self, command: &[String]) -> Result<Outcome> {
        self.calls.lock().unwrap().push(command.join(" "));
        let mut loaded = self.loaded.lock().unwrap();
        let mut disabled = self.disabled.lock().unwrap();
        let mut outcome = Outcome {
            code: 0,
            stdout: String::new(),
            stderr: String::new(),
        };
        let mut refuse = |why: &str| {
            outcome.code = 5;
            outcome.stderr = why.to_string();
        };
        match command[1].as_str() {
            "print" if !*loaded => refuse("Could not find service"),
            "print" => {}
            "print-disabled" => {
                let state = if *disabled { "disabled" } else { "enabled" };
                outcome.stdout =
                    format!("disabled services = {{\n\t\"{MAC_JOB}\" => {state}\n}}\n");
            }
            "bootout" => *loaded = *loaded && self.stuck,
            "enable" => *disabled = false,
            "disable" => *disabled = true,
            "bootstrap" if *loaded || *disabled => refuse("Bootstrap failed: 5"),
            "bootstrap" => *loaded = true,
            other => panic!("launchctl {other}"),
        }
        Ok(outcome)
    }
    fn interactive(&self, _: &[String]) -> Result<bool> {
        Ok(false)
    }
}

fn mac_node() -> Node {
    let node = Node::new();
    node.dir(MAC_UNIT_DIR, 0o755);
    node
}

fn mac_plan(version: &str, helper: &[u8]) -> Plan {
    let parts = read_parts(&bundle(version, helper)).unwrap();
    let account = Account {
        platform: Platform::Mac,
        ..account()
    };
    plan(&parts, &account, me().1).unwrap()
}

#[test]
fn a_mac_gets_one_daemon_whose_socket_is_the_agents_alone() {
    let node = mac_node();
    let launchd = Launchd::default();
    let plan = mac_plan("1.0.0", b"helper");
    let report = node.install_with(&plan, false, false, &launchd, &ALL_ANSWER, None);
    assert!(report.ok, "{}", report.reason);
    let path = format!("{MAC_UNIT_DIR}/{MAC_PLIST}");
    let text = node.read(&path);
    assert!(text.contains(&format!("<string>{BINARY}</string>")));
    assert!(text.contains(&format!("<string>{MAC_SOCKET}</string>")));
    assert!(text.contains(&format!(
        "<key>SockPathOwner</key>\n\t\t\t<integer>{}</integer>",
        me().0
    )));
    assert_eq!(node.mode(&path), 0o644);
    #[cfg(target_os = "macos")]
    assert!(Command::new("/usr/bin/plutil")
        .args(["-lint", "-s"])
        .arg(node.layout.at(&path))
        .status()
        .unwrap()
        .success());
    assert_eq!(node.link(), plan.versioned_name());
    // None of the bundle's systemd units, and no word about updates.
    assert!(!node.exists("/etc/systemd/system/spark-pulse-actions.service"));
    assert!(report.notices.is_empty());
    assert_eq!(
        launchd.changes(),
        [
            format!("launchctl bootout system/{MAC_JOB}"),
            format!("launchctl enable system/{MAC_JOB}"),
            format!("launchctl bootstrap system {path}"),
        ]
    );
    let answers: Vec<_> = report.answers.iter().map(|a| a.unit.as_str()).collect();
    assert_eq!(answers, [MAC_PLIST]);

    // The same again changes nothing; a job somebody disabled is repaired.
    let again = |launchd: &Launchd| {
        node.install_with(&plan, false, false, launchd, &ALL_ANSWER, None)
            .status
    };
    assert_eq!(again(&launchd), "unchanged");
    *launchd.disabled.lock().unwrap() = true;
    assert_eq!(again(&launchd), "installed");
    assert!(!*launchd.disabled.lock().unwrap());
}

#[test]
fn a_mac_helper_that_does_not_answer_gives_way_to_the_one_before() {
    let node = mac_node();
    let launchd = Launchd::default();
    let old = mac_plan("1.0.0", b"old");
    assert!(
        node.install_with(&old, false, false, &launchd, &ALL_ANSWER, None)
            .ok
    );
    let silent = Hello {
        silent: vec!["ACTIONS"],
    };
    let new = mac_plan("1.1.0", b"new");
    let report = node.install_with(&new, false, false, &launchd, &silent, None);
    assert_eq!(report.refused.as_deref(), Some("activation_failed"));
    assert_eq!(node.link(), old.versioned_name());
    assert_eq!(node.read(VERSION_PATH).trim(), "1.0.0");
    // The old one stays silent too here, so it is left off, reboot included.
    assert!(*launchd.disabled.lock().unwrap() && !*launchd.loaded.lock().unwrap());
    assert!(!launchd.changes().iter().any(|c| c.contains("systemctl")));
}

#[test]
fn a_mac_job_that_will_not_stop_is_not_loaded_over() {
    let node = mac_node();
    let launchd = Launchd {
        loaded: Mutex::new(true),
        stuck: true,
        ..Default::default()
    };
    let plan = mac_plan("1.0.0", b"helper");
    let report = node.install_with(&plan, false, false, &launchd, &ALL_ANSWER, None);
    assert!(report.reason.contains("did not stop"), "{}", report.reason);
    assert!(!launchd.changes().iter().any(|c| c.contains("bootstrap")));
}

#[test]
fn launchds_list_of_disabled_jobs_is_read_by_the_whole_label() {
    let line = |label: &str, state: &str| format!("\t\"{label}\" => {state}\n");
    assert!(lists_disabled(&line(MAC_JOB, "disabled")));
    assert!(lists_disabled(&line(MAC_JOB, "true")));
    assert!(!lists_disabled(&line(MAC_JOB, "enabled")));
    assert!(!lists_disabled(&line(
        &format!("{MAC_JOB}.other"),
        "disabled"
    )));
    assert!(!lists_disabled(""));
}

#[test]
fn a_macs_root_copy_uses_what_a_mac_has() {
    let dir = tempfile::tempdir().unwrap();
    let exe = agent_file(dir.path());
    let digest = hex(&Sha256::digest(std::fs::read(&exe).unwrap()));
    let mut calls = Vec::new();
    let mut run = |parts: &[&str]| {
        calls.push(parts.join(" "));
        let stdout = match parts[0] {
            "mktemp" => format!("{MAC_ROOT_COPY_DIR}.abc123\n"),
            "shasum" => format!("{digest}  {}\n", parts[3]),
            _ => String::new(),
        };
        Ok(Outcome {
            code: 0,
            stdout,
            stderr: String::new(),
        })
    };
    run_from_root_copy(Platform::Mac, &exe, &mut run, &|c| vec![c.to_string()]).unwrap();
    let copy = format!("{MAC_ROOT_COPY_DIR}.abc123/spark-pulse-agent");
    assert_eq!(calls[0], format!("mktemp -d {MAC_ROOT_COPY_DIR}.XXXXXX"));
    assert!(calls[1].starts_with("install -m 0755 -o root -g wheel "));
    assert_eq!(calls[2], format!("shasum -a 256 {copy}"));
    assert_eq!(calls[3], copy);
}
