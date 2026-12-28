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

/// The values an `nmcli` rule lets through, as sudoers regular expressions, and
/// the same shapes as plain checks the agent applies before it runs the command
/// (`valid_*`), so a value the rule would refuse is refused with a reason
/// before `sudo` is asked. The two are held together by a test and, against a
/// real sudo, by `tests/test_sudoers_real_sudo.py`.
///
/// No pattern holds a space, so a value is one word and cannot carry a further
/// `nmcli` property; none holds `,`, `:`, `=` or `\`, which sudoers would need
/// escaped. A dot is written `[.]`.
const UUID_RE: &str = "[0-9a-fA-F-]{36}";
const IFACE_RE: &str = "[A-Za-z0-9][A-Za-z0-9._-]*";
const CONNECTION_RE: &str = "spark-pulse-[A-Za-z0-9][A-Za-z0-9._-]*";
const CIDR_RE: &str = "[0-9]+[.][0-9]+[.][0-9]+[.][0-9]+/[0-9]+";
const MTU_RE: &str = "[0-9]+";

/// A NetworkManager connection uuid: 36 hex digits and dashes.
pub fn valid_uuid(value: &str) -> bool {
    value.len() == 36 && value.chars().all(|c| c.is_ascii_hexdigit() || c == '-')
}

/// An interface name: starts with a letter or digit, then letters, digits and
/// `. _ -`. (The kernel's own limit of 15 is the kernel's to enforce.)
pub fn valid_interface(value: &str) -> bool {
    let mut chars = value.chars();
    chars.next().is_some_and(|c| c.is_ascii_alphanumeric())
        && chars.all(|c| c.is_ascii_alphanumeric() || matches!(c, '.' | '_' | '-'))
}

/// The connection a fabric port gets: `spark-pulse-` and an interface-shaped name.
pub fn valid_connection(value: &str) -> bool {
    value
        .strip_prefix("spark-pulse-")
        .is_some_and(valid_interface)
}

/// `a.b.c.d/n` in decimal. (Whether the octets and the prefix are in range is
/// the control plane's plan and `nmcli`'s to judge; the rule pins the shape.)
pub fn valid_cidr(value: &str) -> bool {
    let Some((address, prefix)) = value.split_once('/') else {
        return false;
    };
    let octets: Vec<&str> = address.split('.').collect();
    octets.len() == 4
        && octets
            .iter()
            .all(|o| !o.is_empty() && o.chars().all(|c| c.is_ascii_digit()))
        && !prefix.is_empty()
        && prefix.chars().all(|c| c.is_ascii_digit())
}

/// An MTU: decimal digits.
pub fn valid_mtu(value: &str) -> bool {
    !value.is_empty() && value.chars().all(|c| c.is_ascii_digit())
}

/// The five `nmcli` commands `agent/src/executor/fabric.rs` runs under
/// `sudo -n`, as the exact argument lists sudo has to allow. Each is a sudoers
/// regular expression (`^...$`, sudo 1.9.10 and later) over the whole argument
/// string, with every value pinned to its shape and every property named.
fn nmcli_regex_commands() -> Vec<String> {
    let nmcli = "/usr/bin/nmcli";
    let static_ip = format!(
        "ipv4[.]method manual ipv4[.]addresses {CIDR_RE} ipv6[.]method disabled 802-3-ethernet[.]mtu {MTU_RE} connection[.]autoconnect yes"
    );
    vec![
        format!("{nmcli} ^connection modify uuid {UUID_RE} connection[.]autoconnect no$"),
        format!("{nmcli} ^connection down uuid {UUID_RE}$"),
        format!("{nmcli} ^connection modify {CONNECTION_RE} {static_ip}$"),
        format!(
            "{nmcli} ^connection add type ethernet con-name {CONNECTION_RE} ifname {IFACE_RE} {static_ip}$"
        ),
        format!("{nmcli} ^connection up {CONNECTION_RE}$"),
    ]
}

/// What the `nmcli` drop-in granted before it was pinned: each of the five
/// commands ended in `*`. The doctor recognises a node that still holds these
/// as out of date, and the repair writes the drop-in again.
const LEGACY_NMCLI_COMMANDS: [&str; 5] = [
    "/usr/bin/nmcli connection modify uuid * connection.autoconnect no",
    "/usr/bin/nmcli connection down uuid *",
    "/usr/bin/nmcli connection modify * ipv4.method manual ipv4.addresses * ipv6.method disabled 802-3-ethernet.mtu * connection.autoconnect yes",
    "/usr/bin/nmcli connection add type ethernet con-name * ifname * ipv4.method manual ipv4.addresses * ipv6.method disabled 802-3-ethernet.mtu * connection.autoconnect yes",
    "/usr/bin/nmcli connection up *",
];

/// The rules an older release wrote for drop-in `kind` and a node may still
/// hold: what a `sudo -l` listing is compared with to say "out of date".
pub fn legacy_commands(kind: &str) -> Vec<String> {
    match kind {
        "nmcli" => LEGACY_NMCLI_COMMANDS
            .iter()
            .map(|c| c.to_string())
            .collect(),
        _ => Vec::new(),
    }
}

/// What a machine's sudo can pin in a command's arguments.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SudoSupport {
    /// Regular expressions in arguments: sudo 1.9.10 and later.
    Regex,
    /// An older sudo, whose `*` also matches spaces and which cannot pin a
    /// value: no `nmcli` drop-in is written for it.
    NoRegex,
    /// sudo-rs (the default sudo from Ubuntu 25.10). Run in containers, 0.2.8
    /// takes the file and allows none of its commands, and 0.2.13 rejects it:
    /// it does not read these rules.
    SudoRs,
    /// `sudo -V` printed nothing this could read: the node cannot be judged.
    Unknown,
}

/// The first release whose sudoers takes `^...$` regular expressions as arguments.
const REGEX_SINCE: (u32, u32, u32) = (1, 9, 10);

/// Read `sudo -V`'s first line (`Sudo version 1.9.15p5`, or `sudo-rs 0.2.8`).
pub fn sudo_support(version_output: &str) -> SudoSupport {
    let first = version_output
        .lines()
        .map(str::trim)
        .find(|l| !l.is_empty())
        .unwrap_or("");
    let lower = first.to_ascii_lowercase();
    if lower.starts_with("sudo-rs") {
        return SudoSupport::SudoRs;
    }
    if !lower.starts_with("sudo version") {
        return SudoSupport::Unknown;
    }
    let number = first.rsplit(' ').next().unwrap_or("");
    let mut parts = number.split('.').map(|part| {
        part.chars()
            .take_while(char::is_ascii_digit)
            .collect::<String>()
            .parse::<u32>()
    });
    match (parts.next(), parts.next(), parts.next()) {
        (Some(Ok(major)), Some(Ok(minor)), patch) => {
            let patch = patch.and_then(Result::ok).unwrap_or(0);
            if (major, minor, patch) >= REGEX_SINCE {
                SudoSupport::Regex
            } else {
                SudoSupport::NoRegex
            }
        }
        _ => SudoSupport::Unknown,
    }
}

/// The one way a machine's sudo is asked its version, for the installer and the
/// doctor alike: `run` runs a program with arguments and returns what it
/// printed on stdout, `None` when it could not be run. The language is forced
/// to C so the line is the one `sudo_support` reads.
pub fn detect_sudo(run: &dyn Fn(&str, &[&str]) -> Option<String>) -> SudoSupport {
    run("env", &["LC_ALL=C", "sudo", "-V"])
        .map(|out| sudo_support(&out))
        .unwrap_or(SudoSupport::Unknown)
}

/// This machine's sudo.
pub fn local_sudo_support() -> SudoSupport {
    detect_sudo(&|program, args| {
        std::process::Command::new(program)
            .args(args)
            .output()
            .ok()
            .map(|out| String::from_utf8_lossy(&out.stdout).into_owned())
    })
}

/// A drop-in this machine cannot take, and why. Not a failure of the install or
/// of a repair: the others are written, and this one is said, once.
#[derive(Debug)]
pub struct NotWritable(pub String);

impl std::fmt::Display for NotWritable {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(&self.0)
    }
}

impl std::error::Error for NotWritable {}

/// A drop-in granting those five `nmcli connection` commands and nothing else.
fn nmcli_sudoers(user: &str, support: SudoSupport) -> Result<String> {
    let why = match support {
        SudoSupport::Regex => None,
        SudoSupport::NoRegex => Some(
            "this machine's sudo is older than 1.9.10 and cannot pin the values of an nmcli \
             command, so no nmcli sudoers rule is written (a wildcard rule would also allow \
             further nmcli properties)",
        ),
        SudoSupport::SudoRs => Some(
            "this machine's sudo is sudo-rs, which does not read the regular expressions the \
             nmcli rule needs, so no nmcli sudoers rule is written",
        ),
        SudoSupport::Unknown => Some(
            "could not tell this machine's sudo version (sudo -V), so no nmcli sudoers rule is \
             written",
        ),
    };
    if let Some(why) = why {
        return Err(NotWritable(format!(
            "{why}; the fabric is configured through the helper's ConfigureFabricPort when it \
             runs, and otherwise by hand"
        ))
        .into());
    }
    let commands = nmcli_regex_commands().join(", ");
    Ok(format!(
        "# Installed by spark-pulse. Covers the five nmcli connection commands\n\
         # that agent/src/executor/fabric.rs issues under sudo -n, and only these:\n\
         # each names every property and pins every value (connection, interface,\n\
         # address, MTU) to one word, as a sudoers regular expression (sudo 1.9.10\n\
         # or later). No other nmcli object or property, no shell, no other command.\n\
         {user} ALL=(root) NOPASSWD: {commands}\n"
    ))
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

/// The drop-in `kind` (`nmcli`, `memory` or `tuning`) for `user`, written for
/// the sudo on this machine: the `nmcli` rules need its regular expressions
/// and are refused where it has none.
pub fn sudoers(kind: &str, user: &str) -> Result<String> {
    let support = if kind == "nmcli" {
        local_sudo_support()
    } else {
        SudoSupport::Regex
    };
    sudoers_for(kind, user, support)
}

/// The drop-in `kind` for `user` on a machine whose sudo is `support`.
pub fn sudoers_for(kind: &str, user: &str, support: SudoSupport) -> Result<String> {
    let user = checked_user(user)?;
    match kind {
        "nmcli" => nmcli_sudoers(user, support),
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
    fn each_sudoers_drop_in_equals_its_fixture() {
        for kind in ["nmcli", "memory", "tuning"] {
            assert_eq!(
                sudoers_for(kind, "spark", SudoSupport::Regex).unwrap(),
                fixture(&format!("sudoers-{kind}")),
                "{kind}"
            );
        }
    }

    #[test]
    fn the_nmcli_grant_is_exactly_these_five_pinned_commands() {
        let commands = nmcli_regex_commands();
        assert_eq!(
            commands,
            [
                "/usr/bin/nmcli ^connection modify uuid [0-9a-fA-F-]{36} connection[.]autoconnect no$",
                "/usr/bin/nmcli ^connection down uuid [0-9a-fA-F-]{36}$",
                "/usr/bin/nmcli ^connection modify spark-pulse-[A-Za-z0-9][A-Za-z0-9._-]* ipv4[.]method manual ipv4[.]addresses [0-9]+[.][0-9]+[.][0-9]+[.][0-9]+/[0-9]+ ipv6[.]method disabled 802-3-ethernet[.]mtu [0-9]+ connection[.]autoconnect yes$",
                "/usr/bin/nmcli ^connection add type ethernet con-name spark-pulse-[A-Za-z0-9][A-Za-z0-9._-]* ifname [A-Za-z0-9][A-Za-z0-9._-]* ipv4[.]method manual ipv4[.]addresses [0-9]+[.][0-9]+[.][0-9]+[.][0-9]+/[0-9]+ ipv6[.]method disabled 802-3-ethernet[.]mtu [0-9]+ connection[.]autoconnect yes$",
                "/usr/bin/nmcli ^connection up spark-pulse-[A-Za-z0-9][A-Za-z0-9._-]*$",
            ]
        );
        for command in &commands {
            // No sudoers wildcard, and nothing sudoers would read as a separator.
            assert!(
                !command.contains(" * ") && !command.ends_with(" *"),
                "{command}"
            );
            assert!(!command.contains(['\\', ':', '=']), "{command}");
            assert!(!command.contains(", "), "{command}");
        }
        let granted: Vec<String> = sudoers_for("nmcli", "spark", SudoSupport::Regex)
            .unwrap()
            .lines()
            .filter(|line| !line.starts_with('#'))
            .map(str::to_string)
            .collect();
        assert_eq!(
            granted,
            vec![format!(
                "spark ALL=(root) NOPASSWD: {}",
                commands.join(", ")
            )]
        );
        assert!(!sudoers("tuning", "spark").unwrap().contains("/usr/bin/tee"));
        // The rules of the other two drop-ins carry no wildcard either.
        for kind in ["memory", "tuning"] {
            let text = sudoers(kind, "spark").unwrap();
            let rules: Vec<&str> = text.lines().filter(|l| !l.starts_with('#')).collect();
            assert!(rules.iter().all(|l| !l.contains('*')), "{kind}");
        }
    }

    #[test]
    fn an_older_sudo_gets_no_nmcli_rule_and_is_told_why() {
        for (output, support) in [
            (
                "Sudo version 1.9.9\nSudoers policy plugin",
                SudoSupport::NoRegex,
            ),
            ("Sudo version 1.9.5p2", SudoSupport::NoRegex),
            ("Sudo version 1.8.31", SudoSupport::NoRegex),
            ("Sudo version 1.9.10", SudoSupport::Regex),
            ("Sudo version 1.9.15p5\n", SudoSupport::Regex),
            ("Sudo version 1.9.16", SudoSupport::Regex),
            ("Sudo version 2.0.0", SudoSupport::Regex),
            ("sudo-rs 0.2.8\n", SudoSupport::SudoRs),
            ("sudo-rs 0.2.13-0ubuntu1.3", SudoSupport::SudoRs),
            ("", SudoSupport::Unknown),
            ("not sudo at all", SudoSupport::Unknown),
            ("Sudo version x.y", SudoSupport::Unknown),
        ] {
            assert_eq!(sudo_support(output), support, "{output:?}");
        }
        for support in [
            SudoSupport::NoRegex,
            SudoSupport::SudoRs,
            SudoSupport::Unknown,
        ] {
            let error = sudoers_for("nmcli", "spark", support).unwrap_err();
            assert!(error.downcast_ref::<NotWritable>().is_some());
            let refused = error.to_string();
            assert!(
                refused.contains("helper") && refused.contains("by hand"),
                "{refused}"
            );
        }
        // The other two do not need regular expressions.
        assert!(sudoers_for("memory", "spark", SudoSupport::NoRegex).is_ok());
        assert!(sudoers_for("tuning", "spark", SudoSupport::NoRegex).is_ok());
    }

    #[test]
    fn the_installer_and_the_doctor_ask_sudo_the_same_way() {
        use std::cell::RefCell;
        let asked = RefCell::new(Vec::new());
        let answer = |out: Option<&str>| {
            let out = out.map(str::to_string);
            let asked = &asked;
            move |program: &str, args: &[&str]| {
                asked
                    .borrow_mut()
                    .push(format!("{program} {}", args.join(" ")));
                out.clone()
            }
        };
        assert_eq!(
            detect_sudo(&answer(Some("Sudo version 1.9.15p5\n"))),
            SudoSupport::Regex
        );
        assert_eq!(
            detect_sudo(&answer(Some("sudo-rs 0.2.8"))),
            SudoSupport::SudoRs
        );
        // A sudo that could not be run, or said nothing, is "cannot tell".
        assert_eq!(detect_sudo(&answer(None)), SudoSupport::Unknown);
        assert_eq!(detect_sudo(&answer(Some(""))), SudoSupport::Unknown);
        assert!(asked
            .borrow()
            .iter()
            .all(|line| line == "env LC_ALL=C sudo -V"));
    }

    #[test]
    fn the_checks_the_agent_runs_are_the_shapes_the_rules_pin() {
        let uuid = "0123abcd-4567-89ef-0123-456789abcdef";
        assert!(valid_uuid(uuid) && valid_uuid(&uuid.to_uppercase()));
        for bad in [
            "",
            "x",
            &format!("{uuid} extra"),
            &format!("{uuid}*"),
            "../../x",
        ] {
            assert!(!valid_uuid(bad), "{bad:?}");
        }
        for good in ["enp1s0f0np0", "eth0", "eth0.100", "a-b_c"] {
            assert!(valid_interface(good), "{good}");
        }
        for bad in [
            "", "-x", ".x", "a b", "a;b", "a*b", "a\nb", "a,b", "a=b", "a:b",
        ] {
            assert!(!valid_interface(bad), "{bad:?}");
        }
        assert!(valid_connection("spark-pulse-enp1s0f0np0"));
        for bad in [
            "spark-pulse-",
            "spark-pulse-a b",
            "Wired connection 1",
            "spark-pulse--x",
            "spark-pulse-a=b",
        ] {
            assert!(!valid_connection(bad), "{bad:?}");
        }
        assert!(valid_cidr("10.0.0.2/24") && valid_cidr("192.168.100.11/31"));
        for bad in [
            "10.0.0.2",
            "10.0.0/24",
            "10.0.0.2/",
            "10.0.0.2/24,10.0.0.3/24",
            "a.b.c.d/24",
            "10.0.0.2/24 x",
            "10.0.0.2/2*",
        ] {
            assert!(!valid_cidr(bad), "{bad:?}");
        }
        assert!(valid_mtu("9000") && !valid_mtu("") && !valid_mtu("9000 x") && !valid_mtu("-1"));
    }

    #[test]
    fn what_the_old_rules_granted_is_still_recognised_as_out_of_date() {
        assert_eq!(legacy_commands("nmcli").len(), 5);
        assert!(legacy_commands("nmcli").iter().all(|c| c.contains('*')));
        assert!(legacy_commands("memory").is_empty());
        let current = nmcli_regex_commands();
        assert!(legacy_commands("nmcli")
            .iter()
            .all(|c| !current.contains(c)));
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
            assert!(
                sudoers_for("nmcli", hostile, SudoSupport::Regex).is_err(),
                "{hostile:?}"
            );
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
