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
            // Scoped to `[project]`, exactly as build.rs reads it.
            let mut in_project = false;
            let mut found = None;
            for line in text.lines() {
                let line = line.trim();
                if line.starts_with('[') {
                    in_project = line == "[project]";
                } else if in_project && line.starts_with("version") {
                    found = line.split('"').nth(1).map(str::to_string);
                    break;
                }
            }
            found.unwrap()
        }
    };
    assert_eq!(spark_pulse_helper::VERSION, expected);
}

#[test]
fn the_root_services_refuse_without_a_socket_or_config() {
    for sub in ["serve", "actions"] {
        let out = helper().arg(sub).output().unwrap();
        assert!(!out.status.success(), "{sub}");
    }
}

#[test]
fn the_gpu_sensor_exits_cleanly_when_its_input_closes() {
    // `output()` gives it no stdin: a clean end of stream, nothing to answer.
    let out = helper().arg("gpu-sensor").output().unwrap();
    assert!(out.status.success());
    assert!(out.stdout.is_empty());
}

#[test]
fn serve_and_actions_exit_2_when_the_config_is_missing() {
    // The test build has `dev-overrides`, so the environment can name the file.
    let units: &[&str] = if cfg!(target_os = "macos") {
        &["actions"]
    } else {
        &["serve", "actions"]
    };
    for sub in units {
        let out = helper()
            .arg(sub)
            .env(
                "SPARK_PULSE_HELPER_CONFIG",
                "/nonexistent/spark-pulse/helper.toml",
            )
            .output()
            .unwrap();
        assert_eq!(out.status.code(), Some(2), "{sub}");
        let err = String::from_utf8_lossy(&out.stderr);
        assert!(err.contains("helper.toml"), "{sub}: {err}");
    }
}
