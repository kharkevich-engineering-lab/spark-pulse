use std::process::Command;

fn helper() -> Command {
    Command::new(env!("CARGO_BIN_EXE_spark-pulse-helper"))
}

#[test]
fn version_prints_the_spark_pulse_version() {
    let out = helper().arg("--version").output().unwrap();
    assert!(out.status.success());
    let text = String::from_utf8(out.stdout).unwrap();
    assert_eq!(
        text.trim(),
        format!("spark-pulse-helper {}", spark_pulse_helper::VERSION)
    );
    assert!(!spark_pulse_helper::VERSION.is_empty());
}

#[test]
fn the_baked_version_is_the_override_or_pyproject_never_the_crates_own() {
    // build.rs bakes SPARK_PULSE_VERSION when set, else pyproject's
    // `[project] version`. Releases pass the bare semantic-release version
    // (no leading `v`), so the value is compared exactly.
    let expected = match std::env::var("SPARK_PULSE_VERSION") {
        Ok(v) if !v.trim().is_empty() => v.trim().to_string(),
        _ => {
            let text = std::fs::read_to_string("../pyproject.toml").unwrap();
            let line = text
                .lines()
                .find(|l| l.trim_start().starts_with("version"))
                .unwrap();
            line.split('"').nth(1).unwrap().to_string()
        }
    };
    assert_eq!(spark_pulse_helper::VERSION, expected);
}

#[test]
fn the_stub_subcommands_refuse_for_now() {
    for sub in ["serve", "actions", "gpu-sensor"] {
        let out = helper().arg(sub).output().unwrap();
        assert!(!out.status.success(), "{sub}");
    }
}
