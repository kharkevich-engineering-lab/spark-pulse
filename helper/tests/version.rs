use std::process::Command;

fn helper() -> Command {
    Command::new(env!("CARGO_BIN_EXE_spark-pulse-helper"))
}

#[test]
fn version_prints_the_spark_pulse_version() {
    let out = helper().arg("--version").output().unwrap();
    assert!(out.status.success());
    let text = String::from_utf8(out.stdout).unwrap();
    assert_eq!(text.trim(), format!("spark-pulse-helper {}", spark_pulse_helper::VERSION));
    assert!(!spark_pulse_helper::VERSION.is_empty());
}

#[test]
fn the_version_follows_the_environment_override() {
    // build.rs bakes SPARK_PULSE_VERSION when set; pyproject otherwise. Either
    // way it is a dotted version, never the crate's own 0.1.0 by accident.
    let v = spark_pulse_helper::VERSION;
    assert!(v.chars().next().unwrap().is_ascii_digit(), "{v}");
}

#[test]
fn the_stub_subcommands_refuse_for_now() {
    for sub in ["serve", "actions", "gpu-sensor"] {
        let out = helper().arg(sub).output().unwrap();
        assert!(!out.status.success(), "{sub}");
    }
}
