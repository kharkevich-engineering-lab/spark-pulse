//! The sandbox harness's contract: `dry-run` fails for an action whose
//! `dry_run` needs something its unit does not grant.

use spark_pulse_helper::catalogue::{self, registered, Action, Env};
use spark_pulse_helper::proto::{helper_reply::Outcome, helper_request, Failure, FailureKind};
use std::time::Duration;

/// A deliberately under-granted action: it declares no capability and needs
/// `CAP_CHOWN` (handing a file to root).
struct UnderGranted;

impl Action for UnderGranted {
    type Req = ();
    type Rep = ();
    const NAME: &'static str = "UnderGranted";
    const TIMEOUT: Duration = Duration::from_secs(1);
    fn available(_: &Env) -> Result<(), String> {
        Ok(())
    }
    fn validate(_: &()) -> Result<(), String> {
        Ok(())
    }
    fn run(_: &(), _: &Env) -> Result<(), Failure> {
        Err(Failure::new(FailureKind::Failed, "not run"))
    }
    fn sample() {}
    fn dry_run(_: &(), env: &Env) -> Result<(), String> {
        let path = env.vm_dir.join("probe");
        std::fs::write(&path, "x").map_err(|e| e.to_string())?;
        let c = std::ffi::CString::new(path.as_os_str().as_encoded_bytes()).unwrap();
        // Needs CAP_CHOWN unless the file is already root's.
        if unsafe { libc::chown(c.as_ptr(), 0, 0) } != 0 {
            return Err(format!(
                "chown needs CAP_CHOWN, which this unit does not grant: {}",
                std::io::Error::last_os_error()
            ));
        }
        Ok(())
    }
    fn pick(_: &helper_request::Action) -> Option<&()> {
        None
    }
    fn outcome(_: ()) -> Outcome {
        Outcome::Pong(Default::default())
    }
}

#[test]
fn dry_run_fails_for_an_action_that_needs_a_capability_its_unit_lacks() {
    if unsafe { libc::geteuid() } == 0 {
        return; // root holds CAP_CHOWN here; the sandbox is what removes it
    }
    let dir = tempfile::tempdir().unwrap();
    let env = Env {
        vm_dir: dir.path().to_path_buf(),
        ..Env::default()
    };
    let registry = vec![registered::<UnderGranted>()];
    assert_eq!(
        spark_pulse_helper::dry_run("UnderGranted", &registry, &env),
        1
    );
    assert_eq!(spark_pulse_helper::dry_run("Missing", &registry, &env), 2);
}

#[test]
fn dry_run_passes_for_write_kernel_knobs_over_files_it_can_open() {
    let dir = tempfile::tempdir().unwrap();
    for knob in ["drop_caches", "compact_memory"] {
        std::fs::write(dir.path().join(knob), "").unwrap();
    }
    let env = Env {
        vm_dir: dir.path().to_path_buf(),
        ..Env::default()
    };
    assert_eq!(
        spark_pulse_helper::dry_run("WriteKernelKnobs", &catalogue::registry(), &env),
        0
    );
    // A dry run writes nothing.
    assert_eq!(
        std::fs::read_to_string(dir.path().join("drop_caches")).unwrap(),
        ""
    );
}

#[test]
fn the_repair_actions_pass_the_dry_run_harness_over_a_scratch_host() {
    use spark_pulse_helper::catalogue::AgentUser;
    let dir = tempfile::tempdir().unwrap();
    std::fs::create_dir_all(dir.path().join(".cache/vllm")).unwrap();
    let group = dir.path().join("group");
    std::fs::write(&group, "docker:x:998:\n").unwrap();
    std::fs::write(dir.path().join(".pwd.lock"), "").unwrap();
    let loginctl = dir.path().join("loginctl");
    // `true` itself, not a script written here: a file this thread has just
    // written can be exec'd while another thread's fork still holds it open
    // (ETXTBSY).
    std::os::unix::fs::symlink("/usr/bin/true", &loginctl).unwrap();
    let env = Env {
        agent: Some(AgentUser {
            uid: unsafe { libc::geteuid() },
            gid: unsafe { libc::getegid() },
            name: "spark".to_string(),
            home: dir.path().to_path_buf(),
        }),
        group_file: group.clone(),
        loginctl,
        ..Env::default()
    };
    for name in ["ChownEngineCaches", "EnableLinger", "AddAgentUserToGroup"] {
        assert_eq!(
            spark_pulse_helper::dry_run(name, &catalogue::registry(), &env),
            0,
            "{name}"
        );
    }
    assert_eq!(std::fs::read_to_string(&group).unwrap(), "docker:x:998:\n");
}

#[test]
fn the_repair_declarations_match_what_the_doctor_relies_on() {
    let spec = |n: &str| catalogue::spec_named(n).unwrap();
    assert!(spec("AddAgentUserToGroup").disruptive);
    for name in ["RestartDocker", "RestartUserManager", "MoveAsideBuildkitDb"] {
        assert!(spec(name).disruptive, "{name}");
        assert!(spec(name).capabilities.is_empty(), "{name}");
        assert_eq!(
            spec(name).unit,
            spark_pulse_helper::proto::Unit::Actions as i32
        );
    }
    assert_eq!(
        spec("MoveAsideBuildkitDb").write_paths,
        &["/var/lib/docker"]
    );
    // The tunings (#308): the consequential class is the disruptive one.
    assert!(spec("SetConsequentialTuning").disruptive);
    assert!(!spec("SetTuning").disruptive);
    assert!(!spec("SetTimeSync").disruptive);
    for name in ["SetTuning", "SetConsequentialTuning", "SetTimeSync"] {
        assert!(spec(name).capabilities.is_empty(), "{name}");
        assert_eq!(
            spec(name).unit,
            spark_pulse_helper::proto::Unit::Actions as i32
        );
    }
    assert_eq!(
        spec("SetTuning").write_paths,
        &["/etc/systemd/system", "/etc/sysctl.d", "/proc/sys/vm"]
    );
    assert_eq!(
        spec("SetTuning").write_paths,
        spec("SetConsequentialTuning").write_paths
    );
    // GPU persistence (#406): a one-way switch that interrupts nothing.
    assert!(!spec("SetGpuPersistence").disruptive);
    assert!(spec("SetGpuPersistence").capabilities.is_empty());
    assert_eq!(
        spec("SetGpuPersistence").unit,
        spark_pulse_helper::proto::Unit::Actions as i32
    );
    assert_eq!(
        spec("SetGpuPersistence").write_paths,
        &["/etc/systemd/system"]
    );
    // The GPU clock limit (#664): a reversible setting, one unit file; its
    // read writes nothing.
    assert!(!spec("SetGpuClockLimit").disruptive);
    assert_eq!(
        spec("SetGpuClockLimit").write_paths,
        &["/etc/systemd/system"]
    );
    assert!(spec("GetGpuClockLimit").write_paths.is_empty());
    for name in ["SetGpuClockLimit", "GetGpuClockLimit"] {
        assert!(spec(name).capabilities.is_empty(), "{name}");
        assert_eq!(
            spec(name).unit,
            spark_pulse_helper::proto::Unit::Actions as i32
        );
    }
    // A kernel command-line snippet (#267): a boot-configuration change, so
    // disruptive; its write paths are the drop-in directory and `/boot`.
    assert!(spec("SetKernelCmdlineSnippet").disruptive);
    assert_eq!(
        spec("SetKernelCmdlineSnippet").unit,
        spark_pulse_helper::proto::Unit::Actions as i32
    );
    assert_eq!(
        spec("SetKernelCmdlineSnippet").write_paths,
        &["/etc/default/grub.d", "/boot/grub"]
    );
    assert!(!spec("ChownEngineCaches").disruptive);
    assert!(!spec("EnableLinger").disruptive);
    assert_eq!(
        spec("ChownEngineCaches").capabilities,
        &["CAP_CHOWN", "CAP_FOWNER", "CAP_DAC_READ_SEARCH"]
    );
}

#[test]
fn list_actions_json_names_every_declaration() {
    let json = spark_pulse_helper::registry_json();
    assert!(json.contains("\"WriteKernelKnobs\""));
    assert!(json.contains("\"/proc/sys/vm/drop_caches\""));
    assert!(json.contains("\"unit\":\"ACTIONS\""));
}

#[test]
fn json_strings_are_escaped_for_control_and_non_ascii_characters() {
    use spark_pulse_helper::json_string;
    assert_eq!(json_string("plain"), "\"plain\"");
    assert_eq!(json_string("a\"b\\c\n"), "\"a\\\"b\\\\c\\n\"");
    assert_eq!(json_string("\u{1}"), "\"\\u0001\"");
    assert_eq!(json_string("caf\u{e9}"), "\"caf\\u00e9\"");
    // Above the BMP: a surrogate pair.
    assert_eq!(json_string("\u{1F600}"), "\"\\ud83d\\ude00\"");
}

#[test]
fn dry_run_flags_point_a_dry_run_at_stand_ins_and_nothing_else() {
    let flags = |args: &[&str]| -> Vec<String> { args.iter().map(|a| a.to_string()).collect() };
    let env = spark_pulse_helper::dry_run_env(&flags(&[
        "--infiniband-dir",
        "/x/ib",
        "--nmcli",
        "/x/nmcli",
    ]))
    .unwrap();
    assert_eq!(env.infiniband_dir, std::path::PathBuf::from("/x/ib"));
    assert_eq!(env.nmcli, std::path::PathBuf::from("/x/nmcli"));
    assert_eq!(env.vm_dir, Env::default().vm_dir);
    assert!(spark_pulse_helper::dry_run_env(&flags(&["--vm-dir", "/x"])).is_err());
    assert!(spark_pulse_helper::dry_run_env(&flags(&["--nmcli"])).is_err());
}

#[test]
fn dry_run_still_fails_for_an_unavailable_action_without_the_opt_out() {
    // WriteKernelKnobs needs its knobs; nothing in the directory, so it fails.
    let dir = tempfile::tempdir().unwrap();
    let env = Env {
        vm_dir: dir.path().to_path_buf(),
        ..Env::default()
    };
    assert_eq!(
        spark_pulse_helper::dry_run("WriteKernelKnobs", &catalogue::registry(), &env),
        1
    );
}

#[test]
fn update_helper_dry_run_passes_with_no_roots_compiled_in() {
    let mut env = Env::default();
    env.update.roots = Vec::new();
    // Unavailable by build, not by node: the sandbox check still runs.
    let dir = tempfile::tempdir().unwrap();
    env.update.install_dir = dir.path().to_path_buf();
    env.update.version_file = dir.path().join("helper.version");
    env.update.min_serial_path = dir.path().join("helper-min-serial");
    assert_eq!(
        spark_pulse_helper::dry_run("UpdateHelper", &catalogue::registry(), &env),
        0
    );
}
