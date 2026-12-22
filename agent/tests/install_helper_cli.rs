//! `spark-pulse-agent install-helper` as the binary a node runs: the arguments,
//! the JSON an installer reads and the refusals that need no root.
//!
//! What the install does to a machine is tested against a scratch root in
//! `src/helper_install/tests.rs`; this is the part that is only true of the
//! compiled command.

use std::process::{Command, Output};

use sha2::{Digest, Sha256};

fn archive(files: Vec<(&str, Vec<u8>)>) -> Vec<u8> {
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

fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

struct Case {
    dir: tempfile::TempDir,
    bundle: std::path::PathBuf,
    digest: String,
}

fn case() -> Case {
    let helper = b"helper-bytes".to_vec();
    let manifest = format!(
        "{{\"version\": \"1.0.0\", \"helper_sha256\": \"{}\", \"helper_version\": \"3.1.4\"}}",
        hex(&Sha256::digest(&helper))
    );
    let mut files = vec![
        ("BUNDLE.json", manifest.into_bytes()),
        ("bin/spark-pulse-helper", helper),
        (
            "helper/helper.toml.in",
            b"[helper]\nuid = 4294967294\nallow_unsigned_updates = true\n".to_vec(),
        ),
    ];
    for unit in ["a.socket", "a.service"] {
        files.push((
            if unit.ends_with("socket") {
                "helper/spark-pulse-helper.socket.in"
            } else {
                "helper/spark-pulse-helper.service.in"
            },
            b"[Unit]\n".to_vec(),
        ));
    }
    let data = archive(files);
    let dir = tempfile::tempdir().unwrap();
    let bundle = dir.path().join("bundle.tar.gz");
    std::fs::write(&bundle, &data).unwrap();
    Case {
        dir,
        bundle,
        digest: hex(&Sha256::digest(&data)),
    }
}

/// Run as whoever runs the tests: as root (a container) the account must be
/// named, and root is only allowed when asked for by name.
fn run(args: &[&str]) -> Output {
    let mut command = Command::new(env!("CARGO_BIN_EXE_spark-pulse-agent"));
    command.arg("install-helper").args(args);
    // SAFETY: geteuid never fails.
    if unsafe { libc::geteuid() } == 0 {
        command.args(["--agent-user", "root"]);
    }
    command.output().unwrap()
}

fn report(output: &Output) -> serde_json::Value {
    serde_json::from_slice(&output.stdout)
        .unwrap_or_else(|e| panic!("{e}: {}", String::from_utf8_lossy(&output.stdout)))
}

#[test]
fn a_dry_run_reports_what_would_be_installed_and_writes_nothing() {
    let c = case();
    let output = run(&[
        "--dry-run",
        "--json",
        "--bundle",
        c.bundle.to_str().unwrap(),
        "--bundle-sha256",
        &c.digest,
    ]);
    let json = report(&output);
    // A machine this suite runs on has no helper installed, or has it healthy:
    // either way the answer is a decision and nothing was written.
    assert!(output.status.success(), "{json}");
    assert_eq!(json["ok"], true);
    assert_eq!(json["dry_run"], true);
    assert_eq!(json["status"], "dry_run");
    assert_eq!(json["version"], "3.1.4");
    assert_eq!(json["sha256"].as_str().unwrap().len(), 64);
    assert!(json["action"] == "install" || json["action"] == "unchanged");
    assert_eq!(json["steps"].as_array().unwrap().len(), 0);
}

#[test]
fn a_bundle_that_is_not_the_one_it_was_sent_as_is_refused_with_a_report() {
    let c = case();
    let output = run(&[
        "--dry-run",
        "--json",
        "--bundle",
        c.bundle.to_str().unwrap(),
        "--bundle-sha256",
        &"0".repeat(64),
    ]);
    assert!(!output.status.success());
    let json = report(&output);
    assert_eq!(json["ok"], false);
    assert_eq!(json["status"], "failed");
    assert!(json["reason"]
        .as_str()
        .unwrap()
        .contains("does not match the digest it was sent with"));
}

#[test]
fn a_command_with_no_bundle_says_what_it_needs() {
    let output = run(&["--dry-run", "--json"]);
    assert!(!output.status.success());
    let json = report(&output);
    assert_eq!(json["status"], "failed");
    assert!(json["reason"].as_str().unwrap().contains("--bundle"));
}

#[test]
fn a_missing_file_is_a_failed_report_not_a_crash() {
    let c = case();
    let missing = c.dir.path().join("nope.tar.gz");
    let output = run(&[
        "--dry-run",
        "--json",
        "--bundle",
        missing.to_str().unwrap(),
        "--bundle-sha256",
        &c.digest,
    ]);
    assert!(!output.status.success());
    assert_eq!(report(&output)["status"], "failed");
}

#[test]
fn the_unit_probe_prints_an_answer_for_each_helper_unit() {
    let output = run(&["--answer-check"]);
    assert!(output.status.success());
    let json: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
    // A Mac's helper is its `actions` unit alone.
    let units: &[&str] = if cfg!(target_os = "macos") {
        &["ACTIONS"]
    } else {
        &["ACTIONS", "CACHES", "SERVE"]
    };
    let answers = json.as_object().unwrap();
    assert_eq!(answers.keys().collect::<Vec<_>>(), units, "{json}");
    assert!(answers.values().all(|a| a.is_array()), "{json}");
}
