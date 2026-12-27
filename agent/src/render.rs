//! The texts the installer writes, rendered in one place (#359).
//!
//! The user unit and the three sudoers drop-ins used to be rendered by
//! `bootstrap.py` and again, as templates run through `sed`, by the join
//! script. They are rendered here now, and `spark-pulse-agent render` prints
//! them, so the doctor compares a node's drop-ins with what the shipped binary
//! says they should be rather than with a second copy of the rules.
//!
//! Every function is pure. The fixtures under `tests/fixtures/` were generated
//! from the Python renderers this replaces, and a test holds each text equal to
//! its fixture byte for byte.

use anyhow::{bail, Result};

/// The unit's file name.
pub const UNIT_NAME: &str = "spark-pulse-agent.service";

/// The launchd job's label on a Mac, and its plist's name without `.plist`.
pub const LAUNCHD_LABEL: &str = "com.sparkpulse.agent";

/// What starts and keeps the agent on this machine. A value and not a `cfg`, so
/// both sides are compiled and tested on either system.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum Platform {
    #[default]
    Linux,
    Mac,
}

impl Platform {
    pub fn current() -> Self {
        if cfg!(target_os = "macos") {
            Self::Mac
        } else {
            Self::Linux
        }
    }
    /// The name an operator looks the agent up by.
    pub fn service_name(self) -> &'static str {
        match self {
            Self::Linux => UNIT_NAME,
            Self::Mac => LAUNCHD_LABEL,
        }
    }
}

/// The sudoers drop-ins: `(kind, file name under /etc/sudoers.d)`.
pub const DROPINS: [(&str, &str); 3] = [
    ("nmcli", "spark-pulse-agent-nmcli"),
    ("memory", "spark-pulse-agent-memory"),
    ("tuning", "spark-pulse-agent-tuning"),
];

/// The two kernel knobs `CompactMemory` writes. Exact paths, never a glob.
const MEMORY_SYSCTL_PATHS: [&str; 2] = ["/proc/sys/vm/drop_caches", "/proc/sys/vm/compact_memory"];

/// Every command the doctor's node clean-ups can run, exactly: the tuning rule
/// pins one literal argv per line, so nothing here is a pattern. Kept in step
/// with `spark_pulse/agent/node_tuning.py`'s catalogue by a Python test that
/// holds that catalogue to `render sudoers tuning`.
///
/// No `tee` of a `/etc/sysctl.d` file is here: sudoers cannot pin what `tee`
/// is fed, so a grant on it is a grant to write any content into a file the
/// kernel reads as root. The persistent half of a sysctl tuning goes through
/// the helper's fixed action, or the operator's own sudo over SSH.
const TUNING_COMMANDS: [&str; 35] = [
    "/usr/bin/systemctl set-default multi-user.target",
    "/usr/bin/systemctl disable --now gdm3.service",
    "/usr/bin/systemctl set-default graphical.target",
    "/usr/bin/systemctl enable --now gdm3.service",
    "/usr/bin/systemctl disable --now bluetooth.service",
    "/usr/bin/systemctl enable --now bluetooth.service",
    "/usr/bin/systemctl disable --now cups.socket",
    "/usr/bin/systemctl disable --now cups.path",
    "/usr/bin/systemctl disable --now cups-browsed.service",
    "/usr/bin/systemctl disable --now cups.service",
    "/usr/bin/systemctl enable --now cups.service",
    "/usr/bin/systemctl enable --now cups-browsed.service",
    "/usr/bin/systemctl enable --now cups.path",
    "/usr/bin/systemctl enable --now cups.socket",
    "/usr/bin/systemctl disable --now snapd.socket",
    "/usr/bin/systemctl disable --now snapd.seeded.service",
    "/usr/bin/systemctl disable --now snapd.snap-repair.timer",
    "/usr/bin/systemctl disable --now snapd.service",
    "/usr/bin/systemctl enable --now snapd.service",
    "/usr/bin/systemctl enable --now snapd.snap-repair.timer",
    "/usr/bin/systemctl enable --now snapd.seeded.service",
    "/usr/bin/systemctl enable --now snapd.socket",
    "/usr/bin/systemctl disable --now dgx-dashboard.service",
    "/usr/bin/systemctl disable --now dgx-dashboard-admin.service",
    "/usr/bin/systemctl enable --now dgx-dashboard-admin.service",
    "/usr/bin/systemctl enable --now dgx-dashboard.service",
    "/usr/bin/systemctl disable --now fwupd-refresh.timer",
    "/usr/bin/systemctl stop fwupd.service",
    "/usr/bin/systemctl enable --now fwupd-refresh.timer",
    "/usr/sbin/sysctl -w vm.watermark_boost_factor=0",
    "/usr/bin/rm -f /etc/sysctl.d/90-watermark-boost.conf",
    "/usr/sbin/sysctl -w vm.watermark_boost_factor=15000",
    "/usr/sbin/sysctl -w vm.swappiness=10",
    "/usr/bin/rm -f /etc/sysctl.d/90-swappiness.conf",
    "/usr/sbin/sysctl -w vm.swappiness=60",
];

/// A user name a sudoers rule may be written for: the POSIX portable set, with
/// the optional trailing `$` of a machine account.
pub fn valid_username(user: &str) -> bool {
    let body = user.strip_suffix('$').unwrap_or(user);
    let mut chars = body.chars();
    let Some(first) = chars.next() else {
        return false;
    };
    (first.is_ascii_alphanumeric() || first == '_')
        && body.len() <= 32
        && chars.all(|c| c.is_ascii_alphanumeric() || matches!(c, '_' | '.' | '-'))
}

fn checked_user(user: &str) -> Result<&str> {
    if !valid_username(user) {
        bail!(
            "{user:?} is not a username this can write a sudoers rule for; \
             expected letters, digits, and any of '_', '-', '.', '$'"
        );
    }
    Ok(user)
}

/// A value that is about to become one line of a unit: a newline would be a
/// second directive.
fn single_line<'a>(value: &'a str, what: &str) -> Result<&'a str> {
    if value.contains(['\r', '\n', '\0']) {
        bail!("{what} may not contain a newline or a null byte: {value:?}");
    }
    Ok(value)
}

/// Where a user-scope install lives, from the account's home directory.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct UserLayout {
    pub home: String,
    pub platform: Platform,
}

impl UserLayout {
    /// The systemd layout of a Linux node.
    pub fn new(home: &str) -> Self {
        Self::on(Platform::Linux, home)
    }
    pub fn on(platform: Platform, home: &str) -> Self {
        Self {
            home: home.to_string(),
            platform,
        }
    }
    fn data_dir(&self) -> String {
        match self.platform {
            Platform::Linux => format!("{}/.local/share/spark-pulse", self.home),
            Platform::Mac => format!("{}/Library/Application Support/spark-pulse", self.home),
        }
    }
    pub fn install_root(&self) -> String {
        format!("{}/agent", self.data_dir())
    }
    pub fn identity_dir(&self) -> String {
        format!("{}/agent-identity", self.data_dir())
    }
    pub fn unit_dir(&self) -> String {
        match self.platform {
            Platform::Linux => format!("{}/.config/systemd/user", self.home),
            Platform::Mac => format!("{}/Library/LaunchAgents", self.home),
        }
    }
    pub fn unit_path(&self) -> String {
        match self.platform {
            Platform::Linux => format!("{}/{UNIT_NAME}", self.unit_dir()),
            Platform::Mac => format!("{}/{LAUNCHD_LABEL}.plist", self.unit_dir()),
        }
    }
    /// Where a Mac's job writes its output; Linux has the journal.
    pub fn log_dir(&self) -> Option<String> {
        (self.platform == Platform::Mac).then(|| format!("{}/Library/Logs/spark-pulse", self.home))
    }
    /// The drop-ins this installer wrote, one kind per line: the agent's own
    /// record, since `/etc/sudoers.d` is not readable by the account that
    /// removes them.
    pub fn dropins_state_path(&self) -> String {
        format!("{}/sudoers-dropins", self.data_dir())
    }
    pub fn launcher(&self) -> String {
        format!("{}/current/bin/spark-pulse-agent", self.install_root())
    }
}

/// The definition the platform's service manager reads: a systemd unit or a
/// launchd property list.
pub fn service(layout: &UserLayout, control: &str, node_name: &str) -> Result<String> {
    match layout.platform {
        Platform::Linux => unit(layout, control, node_name),
        Platform::Mac => launchd_plist(layout, control),
    }
}

/// `value` as the text of a property list's element. A control character has no
/// place in XML, escaped or not, and is refused.
pub fn plist_text(what: &str, value: &str) -> Result<String> {
    if value.chars().any(char::is_control) {
        bail!("{what} holds a control character: {value:?}");
    }
    Ok(value
        .replace('&', "&amp;")
        .replace('<', "&lt;")
        .replace('>', "&gt;"))
}

/// The launchd job. `Background` is what lets it load into `user/<uid>`, the
/// domain that exists with nobody logged in; without it `bootstrap` fails.
/// `SuccessfulExit` false restarts a crash and leaves a clean exit alone, which
/// is how the agent stops on a configuration error (launchd has no
/// `RestartPreventExitStatus`).
fn launchd_plist(layout: &UserLayout, control: &str) -> Result<String> {
    let log = format!("{}/agent.log", layout.log_dir().unwrap_or_default());
    Ok(format!(
        r#"<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
	<key>Label</key>
	<string>{LAUNCHD_LABEL}</string>
	<key>ProgramArguments</key>
	<array>
		<string>{launcher}</string>
		<string>--control</string>
		<string>{control}</string>
	</array>
	<key>EnvironmentVariables</key>
	<dict>
		<key>SPARK_PULSE_AGENT_DIR</key>
		<string>{identity}</string>
	</dict>
	<key>LimitLoadToSessionType</key>
	<string>Background</string>
	<key>RunAtLoad</key>
	<true/>
	<key>KeepAlive</key>
	<dict>
		<key>SuccessfulExit</key>
		<false/>
	</dict>
	<key>ExitTimeOut</key>
	<integer>30</integer>
	<key>StandardOutPath</key>
	<string>{log}</string>
	<key>StandardErrorPath</key>
	<string>{log}</string>
</dict>
</plist>
"#,
        launcher = plist_text("a launcher path", &layout.launcher())?,
        control = plist_text("a control target", control)?,
        identity = plist_text("an identity directory", &layout.identity_dir())?,
        log = plist_text("a log path", &log)?,
    ))
}

/// The daemon that loads the user's job at boot. `UserName` makes it the user's
/// process: nothing of the agent runs as root.
pub const BOOT_JOB: &str = "/Library/LaunchDaemons/com.sparkpulse.agent.boot.plist";

pub fn boot_plist(layout: &UserLayout, user: &str) -> Result<String> {
    Ok(format!(
        r#"<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
	<key>Label</key>
	<string>{LAUNCHD_LABEL}.boot</string>
	<key>UserName</key>
	<string>{user}</string>
	<key>ProgramArguments</key>
	<array>
		<string>{launcher}</string>
		<string>load-job</string>
	</array>
	<key>RunAtLoad</key>
	<true/>
</dict>
</plist>
"#,
        user = plist_text("a user name", user)?,
        launcher = plist_text("a launcher path", &layout.launcher())?,
    ))
}

/// Whether `path` can be written into a unit: ASCII letters, digits, and
/// `. _ / - @ + , = ~ :` and the space (which the unit quotes). Anything else
/// (a control character, `%` which systemd expands, `$`, quotes, backslash) is
/// refused rather than escaped, so no path can change what a line means.
pub fn unit_path_safe(path: &str) -> bool {
    path.bytes()
        .all(|b| b.is_ascii_alphanumeric() || b"._/-@+,=~: ".contains(&b))
}

/// `value` as one systemd word: bare when it needs nothing, double-quoted when
/// it holds a space. (`unit_path_safe` has already refused the characters that
/// would need escaping inside the quotes.)
fn word(value: &str) -> String {
    if value.contains(' ') {
        format!("\"{value}\"")
    } else {
        value.to_string()
    }
}

/// The systemd user unit. `Restart=` is a backstop, not the mechanism: the
/// agent redials on its own. `RestartPreventExitStatus=2` is the important
/// line: exit 2 is a configuration error a restart cannot fix.
pub fn unit(layout: &UserLayout, control: &str, node_name: &str) -> Result<String> {
    let mut description = String::from("spark-pulse node agent");
    if !node_name.is_empty() {
        description.push_str(&format!(" ({})", single_line(node_name, "a node name")?));
    }
    single_line(control, "a control target")?;
    let identity = layout.identity_dir();
    single_line(&identity, "an identity directory")?;
    let launcher = layout.launcher();
    single_line(&launcher, "a launcher path")?;
    if !unit_path_safe(&layout.home) {
        anyhow::bail!(
            "the home directory holds characters this installer will not write into a unit"
        );
    }
    let environment = word(&format!("SPARK_PULSE_AGENT_DIR={identity}"));
    let launcher = word(&launcher);
    Ok(format!(
        "[Unit]
Description={description}
Documentation=https://github.com/kharkevich-engineering-lab/spark-pulse
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
Environment={environment}
ExecStart={launcher} --control {control}
# A backstop, not the reconnection mechanism: the agent redials on its own.
Restart=on-failure
RestartSec=5
# Exit 2 is a configuration error the agent has already explained. Looping on
# it would replace that explanation with a unit stuck in 'activating'.
RestartPreventExitStatus=2
KillSignal=SIGTERM
TimeoutStopSec=30

[Install]
WantedBy=default.target
"
    ))
}

/// The five `nmcli` shapes `agent/src/executor/fabric.rs` issues under
/// `sudo -n`. What sudoers enforces: the command, the verb and the words that
/// follow each `*` (so every line ends in its fixed tail). A `*` stands for a
/// value (a connection name or uuid, an interface, an address, an MTU) but a
/// sudoers `*` also matches spaces, so a value may carry further `nmcli`
/// properties. Sudoers regular expressions would pin that, but they need sudo
/// 1.9.10 and a drop-in an older sudo rejects would break `sudo` for the user,
/// so they are not used.
const NMCLI_COMMANDS: [&str; 5] = [
    "/usr/bin/nmcli connection modify uuid * connection.autoconnect no",
    "/usr/bin/nmcli connection down uuid *",
    "/usr/bin/nmcli connection modify * ipv4.method manual ipv4.addresses * ipv6.method disabled 802-3-ethernet.mtu * connection.autoconnect yes",
    "/usr/bin/nmcli connection add type ethernet con-name * ifname * ipv4.method manual ipv4.addresses * ipv6.method disabled 802-3-ethernet.mtu * connection.autoconnect yes",
    "/usr/bin/nmcli connection up *",
];

/// A drop-in granting those five `nmcli connection` commands and nothing else.
fn nmcli_sudoers(user: &str) -> String {
    let commands = NMCLI_COMMANDS.join(", ");
    format!(
        "# Installed by spark-pulse. Covers the five nmcli connection commands\n\
         # that agent/src/executor/fabric.rs issues under sudo -n. Each pins the\n\
         # verb and the words after its wildcards; a wildcard also matches\n\
         # spaces, so a name may carry more nmcli properties. No other nmcli\n\
         # object, no shell, no other command.\n\
         {user} ALL=(root) NOPASSWD: {commands}\n"
    )
}

/// A drop-in letting the agent write the two kernel memory knobs through
/// `tee`, on exactly those paths and with no wildcard.
fn memory_sudoers(user: &str) -> String {
    let commands = MEMORY_SYSCTL_PATHS
        .iter()
        .map(|path| format!("/usr/bin/tee {path}"))
        .collect::<Vec<_>>()
        .join(", ");
    format!(
        "# Installed by spark-pulse. Lets the agent compact memory before a run:\n\
         # tee on exactly these two /proc/sys/vm files, with no wildcard, so no\n\
         # other path, no shell and no other command.\n\
         {user} ALL=(root) NOPASSWD: {commands}\n"
    )
}

/// A drop-in letting the doctor apply and undo the node clean-ups unprompted:
/// one literal command per line, every argument pinned.
fn tuning_sudoers(user: &str) -> String {
    let lines: String = TUNING_COMMANDS
        .iter()
        .map(|command| format!("{user} ALL=(root) NOPASSWD: {command}\n"))
        .collect();
    format!(
        "# Installed by spark-pulse. Lets the doctor apply and undo the node\n\
         # clean-ups an operator asks for: one literal command per line, with no\n\
         # wildcard, so no other unit, no other file and no other sysctl.\n\
         {lines}"
    )
}

/// The drop-in `kind` (`nmcli`, `memory` or `tuning`) for `user`.
pub fn sudoers(kind: &str, user: &str) -> Result<String> {
    let user = checked_user(user)?;
    match kind {
        "nmcli" => Ok(nmcli_sudoers(user)),
        "memory" => Ok(memory_sudoers(user)),
        "tuning" => Ok(tuning_sudoers(user)),
        other => bail!("no sudoers drop-in named {other:?}; one of nmcli, memory, tuning"),
    }
}

/// The file name of drop-in `kind` under `/etc/sudoers.d`.
pub fn dropin_file(kind: &str) -> Option<&'static str> {
    DROPINS
        .iter()
        .find(|(name, _)| *name == kind)
        .map(|(_, file)| *file)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn fixture(name: &str) -> String {
        std::fs::read_to_string(format!(
            "{}/tests/fixtures/{name}",
            env!("CARGO_MANIFEST_DIR")
        ))
        .expect("fixture")
    }

    #[test]
    fn the_unit_equals_the_python_rendering() {
        let layout = UserLayout::new("/home/spark");
        assert_eq!(
            unit(&layout, "10.0.0.1:8110", "").unwrap(),
            fixture("unit-user.service")
        );
        assert_eq!(
            unit(&layout, "10.0.0.1:8110", "spark-02").unwrap(),
            fixture("unit-user-named.service")
        );
    }

    #[test]
    fn each_sudoers_drop_in_equals_the_python_rendering() {
        for kind in ["nmcli", "memory", "tuning"] {
            assert_eq!(
                sudoers(kind, "spark").unwrap(),
                fixture(&format!("sudoers-{kind}")),
                "{kind}"
            );
        }
    }

    #[test]
    fn the_nmcli_and_tuning_grants_are_exactly_these() {
        assert_eq!(
            NMCLI_COMMANDS,
            [
                "/usr/bin/nmcli connection modify uuid * connection.autoconnect no",
                "/usr/bin/nmcli connection down uuid *",
                "/usr/bin/nmcli connection modify * ipv4.method manual ipv4.addresses * ipv6.method disabled 802-3-ethernet.mtu * connection.autoconnect yes",
                "/usr/bin/nmcli connection add type ethernet con-name * ifname * ipv4.method manual ipv4.addresses * ipv6.method disabled 802-3-ethernet.mtu * connection.autoconnect yes",
                "/usr/bin/nmcli connection up *",
            ]
        );
        let granted: Vec<String> = sudoers("nmcli", "spark")
            .unwrap()
            .lines()
            .filter(|line| !line.starts_with('#'))
            .map(str::to_string)
            .collect();
        assert_eq!(
            granted,
            vec![format!(
                "spark ALL=(root) NOPASSWD: {}",
                NMCLI_COMMANDS.join(", ")
            )]
        );
        assert!(!sudoers("tuning", "spark").unwrap().contains("/usr/bin/tee"));
    }

    #[test]
    fn a_hostile_value_cannot_become_a_second_directive() {
        for hostile in [
            "spark\nroot ALL=(ALL) NOPASSWD: ALL",
            "",
            "a b",
            "-x",
            "a;b",
        ] {
            assert!(sudoers("nmcli", hostile).is_err(), "{hostile:?}");
        }
        let layout = UserLayout::new("/home/spark");
        assert!(unit(&layout, "a:1\nExecStart=/bin/sh", "").is_err());
        assert!(unit(&layout, "a:1", "x\n[Service]").is_err());
        assert!(sudoers("shell", "spark").is_err());
        assert!(valid_username("svc$") && valid_username("a.b-c_d"));
    }

    #[test]
    fn a_home_with_an_at_sign_or_a_space_is_written_into_a_unit_safely() {
        let plain = unit(&UserLayout::new("/home/alice@corp.example"), "a:1", "").unwrap();
        assert!(plain.contains(
            "Environment=SPARK_PULSE_AGENT_DIR=/home/alice@corp.example/.local/share/spark-pulse/agent-identity\n"
        ));
        assert!(plain.contains("ExecStart=/home/alice@corp.example/.local/"));
        let spaced = unit(&UserLayout::new("/home/a b"), "a:1", "").unwrap();
        assert!(spaced.contains(
            "Environment=\"SPARK_PULSE_AGENT_DIR=/home/a b/.local/share/spark-pulse/agent-identity\"\n"
        ));
        assert!(spaced.contains("ExecStart=\"/home/a b/.local/share/spark-pulse/agent/current/bin/spark-pulse-agent\" --control a:1"));
        for hostile in [
            "/home/a%h",
            "/home/a$b",
            "/home/a\"b",
            "/home/a\\b",
            "/home/a\nb",
            "/home/a\tb",
        ] {
            assert!(
                unit(&UserLayout::new(hostile), "a:1", "").is_err(),
                "{hostile:?}"
            );
        }
    }

    #[test]
    fn a_macs_job_loads_without_a_login_and_is_restarted_only_after_a_failure() {
        let layout = UserLayout::on(Platform::Mac, "/Users/sp");
        let job = service(&layout, "10.0.0.1:8110,10.0.0.2:8110", "studio").unwrap();
        assert!(job.contains("<key>LimitLoadToSessionType</key>\n\t<string>Background</string>"));
        assert!(job.contains("<key>SuccessfulExit</key>\n\t\t<false/>"));
        assert!(job.contains(
            "<string>/Users/sp/Library/Application Support/spark-pulse/agent/current/bin/spark-pulse-agent</string>"
        ));
        assert!(job.contains("<string>10.0.0.1:8110,10.0.0.2:8110</string>"));
        assert!(job.contains("<string>/Users/sp/Library/Logs/spark-pulse/agent.log</string>"));
        assert!(service(&layout, "a:1\n<key>", "").is_err());
        assert!(service(&layout, "a<b", "").unwrap().contains("a&lt;b"));
        let odd = service(
            &UserLayout::on(Platform::Mac, "/Users/o'brien & josé"),
            "a:1",
            "",
        );
        assert!(odd
            .unwrap()
            .contains("<string>/Users/o'brien &amp; josé/Library/Logs/"));
        assert!(service(&UserLayout::on(Platform::Mac, "/Users/a\u{7}"), "a:1", "").is_err());
    }
}
