//! `UpdateHelper` (#302): every refusal, the swap-after-copy case, the ratchet
//! and the dry run. Keys are the public test keys of `scripts/helper-trust.py`
//! (the seed is the hash of a label); nothing here is a real root.

use sha2::{Digest, Sha256};
use spark_pulse_helper::catalogue::{self, Env};
use spark_pulse_helper::trust::{self, Certificate};
use spark_pulse_helper::update::{self, UpdateEnv};
use std::os::unix::fs::{MetadataExt, PermissionsExt};
use std::path::Path;

const TARGET: &str = "aarch64-unknown-linux-gnu";

mod support;
use support::key;

fn script(version: &str) -> Vec<u8> {
    format!("#!/bin/sh\necho 'spark-pulse-helper {version}'\n").into_bytes()
}

struct Fixture {
    dir: tempfile::TempDir,
    env: UpdateEnv,
}

struct Offer<'a> {
    version: &'a str,
    serial: u64,
    ratchet: u64,
    root: &'a str,
    meta_target: &'a str,
    meta_protocol: u32,
    sign_target: &'a str,
    /// What the staged binary prints for `--version`; empty means `version`.
    prints: &'a str,
}

impl Default for Offer<'_> {
    fn default() -> Self {
        Offer {
            version: "9.9.9",
            serial: 5,
            ratchet: 4,
            root: "root-a",
            meta_target: TARGET,
            meta_protocol: 1,
            sign_target: TARGET,
            prints: "",
        }
    }
}

fn fixture(offer: Offer) -> Fixture {
    let dir = tempfile::tempdir().unwrap();
    let p = |n: &str| dir.path().join(n);
    for d in ["stage", "install", "state", "etc"] {
        std::fs::create_dir(p(d)).unwrap();
    }
    let binary = script(if offer.prints.is_empty() {
        offer.version
    } else {
        offer.prints
    });
    let release = key("release");
    let digest: [u8; 32] = Sha256::digest(&binary).into();
    let sig = release.sign(
        trust::BUNDLE_CONTEXT,
        &trust::bundle_message(offer.sign_target, offer.version, 1, &digest),
    );
    let cert = Certificate {
        serial: offer.serial,
        public_key: release.public(),
        scope: trust::SCOPE.into(),
        issued_unix: 1_800_000_000,
        min_serial_ratchet: offer.ratchet,
    }
    .encode();
    let mut cert_file = cert.clone();
    cert_file.extend_from_slice(&key(offer.root).sign(trust::CERT_CONTEXT, &cert));
    let stage = p("stage");
    std::fs::write(stage.join(update::BINARY_NAME), &binary).unwrap();
    std::fs::write(stage.join(update::SIG_NAME), sig).unwrap();
    std::fs::write(stage.join(update::CERT_NAME), cert_file).unwrap();
    std::fs::write(
        stage.join(update::META_NAME),
        format!(
            "version={}\nprotocol={}\ntarget={}\n",
            offer.version, offer.meta_protocol, offer.meta_target
        ),
    )
    .unwrap();
    // The running helper: an old binary the link points at.
    std::fs::write(p("install/spark-pulse-helper-000000000000"), b"old").unwrap();
    std::os::unix::fs::symlink("spark-pulse-helper-000000000000", p("install/link")).unwrap();
    let roots = trust::parse_roots(include_str!("../trust/test-roots.pub")).unwrap();
    let env = UpdateEnv {
        stage_dir: stage,
        min_serial_path: p("state/min-serial"),
        install_dir: p("install"),
        link: p("install/link"),
        version_file: p("etc/helper.version"),
        roots,
        target: TARGET.into(),
        protocol: 1,
        running_version: "1.0.0".into(),
        restart: false,
        after_copy: None,
        running_digests: Vec::new,
        state_uid: std::fs::metadata(dir.path()).unwrap().uid(),
        allow_unsigned: false,
    };
    Fixture { dir, env }
}

/// The same stage as an unsigned release leaves it (#356): the binary and a
/// `.meta` with its digest, no signature, no roots, root's switch on.
fn unsigned(offer: Offer) -> Fixture {
    let mut f = fixture(offer);
    f.env.roots.clear();
    f.env.allow_unsigned = true;
    let stage = f.env.stage_dir.clone();
    std::fs::remove_file(stage.join(update::SIG_NAME)).unwrap();
    std::fs::remove_file(stage.join(update::CERT_NAME)).unwrap();
    record_digest(&f);
    f
}

fn record_digest(f: &Fixture) {
    let stage = &f.env.stage_dir;
    let digest: String = Sha256::digest(std::fs::read(stage.join(update::BINARY_NAME)).unwrap())
        .iter()
        .map(|b| format!("{b:02x}"))
        .collect();
    let meta = stage.join(update::META_NAME);
    let mut text = std::fs::read_to_string(&meta).unwrap();
    text.push_str(&format!("sha256={digest}\n"));
    std::fs::write(meta, text).unwrap();
}

fn assert_untouched(f: &Fixture) {
    let link = std::fs::read_link(&f.env.link).unwrap();
    assert_eq!(link.to_str().unwrap(), "spark-pulse-helper-000000000000");
    assert!(!f.env.version_file.exists());
    assert!(!f.env.min_serial_path.exists());
}

fn refusal(f: &Fixture, expected: &str) {
    let err = update::apply(&f.env).err().expect("should be refused");
    assert!(
        err.detail.starts_with(expected),
        "expected {expected:?}, got {:?}",
        err.detail
    );
    assert_untouched(f);
}

fn min_serial(f: &Fixture) -> String {
    std::fs::read_to_string(&f.env.min_serial_path)
        .unwrap()
        .trim()
        .to_string()
}

#[test]
fn a_good_update_installs_repoints_and_ratchets() {
    let f = fixture(Offer::default());
    let done = update::apply(&f.env).unwrap();
    assert_eq!(
        (done.version.as_str(), done.serial, done.min_serial),
        ("9.9.9", 5, 4)
    );
    let target = std::fs::read_link(&f.env.link).unwrap();
    let installed = f.env.install_dir.join(&target);
    assert_eq!(std::fs::read(&installed).unwrap(), script("9.9.9"));
    assert_eq!(
        installed.metadata().unwrap().permissions().mode() & 0o777,
        0o755
    );
    assert_eq!(
        std::fs::read_to_string(&f.env.version_file).unwrap(),
        "9.9.9\n"
    );
    assert_eq!(min_serial(&f), "4");
}

#[test]
fn a_certificate_under_no_compiled_in_root_is_refused() {
    refusal(
        &fixture(Offer {
            root: "stranger",
            ..Offer::default()
        }),
        "wrong root",
    );
}

#[test]
fn a_tampered_binary_is_refused() {
    let f = fixture(Offer::default());
    let mut tampered = script("9.9.9");
    tampered.push(b'#');
    std::fs::write(f.env.stage_dir.join(update::BINARY_NAME), tampered).unwrap();
    refusal(&f, "bad signature");
}

#[test]
fn a_wrong_target_is_refused_by_name() {
    refusal(
        &fixture(Offer {
            meta_target: "x86_64-unknown-linux-gnu",
            ..Offer::default()
        }),
        "wrong target",
    );
    // A signature made for another target fails the signature, not the meta.
    refusal(
        &fixture(Offer {
            sign_target: "x86_64-unknown-linux-gnu",
            ..Offer::default()
        }),
        "bad signature",
    );
}

#[test]
fn a_protocol_mismatch_is_refused() {
    refusal(
        &fixture(Offer {
            meta_protocol: 2,
            ..Offer::default()
        }),
        "protocol mismatch",
    );
}

#[test]
fn a_lower_version_is_refused() {
    refusal(
        &fixture(Offer {
            version: "0.9.0",
            ..Offer::default()
        }),
        "lower version",
    );
}

#[test]
fn a_revoked_serial_is_refused() {
    let f = fixture(Offer::default());
    std::fs::write(&f.env.min_serial_path, "6\n").unwrap();
    let err = update::apply(&f.env).err().unwrap();
    assert!(err.detail.starts_with("revoked serial"), "{}", err.detail);
    assert_eq!(min_serial(&f), "6");
    assert!(!f.env.version_file.exists());
}

#[test]
fn no_trust_roots_refuses_everything_by_name() {
    let mut f = fixture(Offer::default());
    f.env.roots.clear();
    refusal(&f, "no trust roots compiled in");
}

#[test]
fn nothing_staged_and_a_symlinked_stage_file_are_refused() {
    let f = fixture(Offer::default());
    std::fs::remove_file(f.env.stage_dir.join(update::SIG_NAME)).unwrap();
    refusal(&f, "nothing staged");
    let f = fixture(Offer::default());
    let sig = f.env.stage_dir.join(update::SIG_NAME);
    std::fs::remove_file(&sig).unwrap();
    std::os::unix::fs::symlink("/etc/passwd", &sig).unwrap();
    refusal(&f, "staged file unreadable");
}

#[test]
fn swapping_the_staged_binary_after_the_copy_changes_nothing() {
    let mut f = fixture(Offer::default());
    fn swap(stage: &Path) {
        std::fs::write(stage.join(update::BINARY_NAME), b"#!/bin/sh\necho evil\n").unwrap();
    }
    f.env.after_copy = Some(swap);
    update::apply(&f.env).unwrap();
    let target = std::fs::read_link(&f.env.link).unwrap();
    assert_eq!(
        std::fs::read(f.env.install_dir.join(target)).unwrap(),
        script("9.9.9")
    );
}

#[test]
fn the_ratchet_only_ever_rises() {
    let f = fixture(Offer::default());
    std::fs::write(&f.env.min_serial_path, "4\n").unwrap();
    update::apply(&f.env).unwrap();
    assert_eq!(min_serial(&f), "4");
    // A certificate whose ratchet is below what is recorded leaves it alone.
    let f = fixture(Offer {
        serial: 9,
        ratchet: 2,
        ..Offer::default()
    });
    std::fs::write(&f.env.min_serial_path, "7\n").unwrap();
    update::apply(&f.env).unwrap();
    assert_eq!(min_serial(&f), "7");
    // A higher one raises it.
    let f = fixture(Offer {
        serial: 9,
        ratchet: 8,
        ..Offer::default()
    });
    std::fs::write(&f.env.min_serial_path, "7\n").unwrap();
    update::apply(&f.env).unwrap();
    assert_eq!(min_serial(&f), "8");
}

#[test]
fn dry_run_writes_nothing_that_stays() {
    let f = fixture(Offer::default());
    let env = Env {
        update: f.env.clone(),
        ..Env::default()
    };
    assert_eq!(
        spark_pulse_helper::dry_run("UpdateHelper", &catalogue::registry(), &env),
        0
    );
    assert_eq!(std::fs::read_dir(&f.env.install_dir).unwrap().count(), 2);
    assert!(f.dir.path().exists());
}

#[test]
fn a_staged_binary_equal_to_the_installed_one_succeeds_without_a_restart() {
    let f = fixture(Offer::default());
    // The installed helper already is the staged one.
    std::fs::write(
        f.env.install_dir.join("spark-pulse-helper-000000000000"),
        script("9.9.9"),
    )
    .unwrap();
    let done = update::apply(&f.env).unwrap();
    assert!(!done.changed);
    assert!(!f.env.version_file.exists());
    // Through the action: restarting is false, so nothing is scheduled.
    let env = Env {
        update: UpdateEnv {
            restart: true,
            ..f.env.clone()
        },
        ..Env::default()
    };
    let reg = catalogue::registry();
    let invoke = reg
        .iter()
        .find(|r| r.name == "UpdateHelper")
        .unwrap()
        .invoke;
    let action = spark_pulse_helper::proto::helper_request::Action::UpdateHelper(
        spark_pulse_helper::proto::UpdateHelper {},
    );
    match invoke(&action, &env).unwrap().unwrap() {
        spark_pulse_helper::proto::helper_reply::Outcome::Updated(u) => assert!(!u.restarting),
        other => panic!("{other:?}"),
    }
}

#[test]
fn modes_hold_under_a_0077_umask() {
    // The units run with UMask=0077; the installed binary must still be 0755
    // and the state 0644, so the mode is set on the descriptor.
    let f = fixture(Offer::default());
    let before = unsafe { libc::umask(0o077) };
    let result = update::apply(&f.env);
    unsafe { libc::umask(before) };
    result.unwrap();
    let target = std::fs::read_link(&f.env.link).unwrap();
    let mode = |p: &Path| p.metadata().unwrap().permissions().mode() & 0o777;
    assert_eq!(mode(&f.env.install_dir.join(target)), 0o755);
    assert_eq!(mode(&f.env.version_file), 0o644);
    assert_eq!(mode(&f.env.min_serial_path), 0o644);
}

#[test]
fn a_failure_after_the_repoint_rolls_the_link_back() {
    let mut f = fixture(Offer::default());
    // The version file cannot be written: its directory does not exist.
    f.env.version_file = f.dir.path().join("nowhere/helper.version");
    let err = update::apply(&f.env).err().unwrap();
    assert!(err.detail.contains("rolled back"), "{}", err.detail);
    let link = std::fs::read_link(&f.env.link).unwrap();
    assert_eq!(link.to_str().unwrap(), "spark-pulse-helper-000000000000");
    // The ratchet was raised first and stays: it can only make the next
    // update stricter.
    assert_eq!(min_serial(&f), "4");
}

#[test]
fn a_fifo_in_the_stage_is_refused_and_does_not_block() {
    let f = fixture(Offer::default());
    let sig = f.env.stage_dir.join(update::SIG_NAME);
    std::fs::remove_file(&sig).unwrap();
    let c = std::ffi::CString::new(sig.to_str().unwrap()).unwrap();
    assert_eq!(unsafe { libc::mkfifo(c.as_ptr(), 0o600) }, 0);
    // Without O_NONBLOCK the open would wait for a writer forever.
    refusal(&f, "staged file unreadable");
}

#[test]
fn pre_releases_order_by_semver() {
    use spark_pulse_helper::update::version_at_least as at_least;
    assert!(at_least("1.2.3-rc.2", "1.2.3-rc.1"));
    assert!(!at_least("1.2.3-rc.1", "1.2.3-rc.2"));
    assert!(at_least("1.2.3-rc.10", "1.2.3-rc.2"));
    assert!(at_least("1.2.3-rc.1", "1.2.3-alpha.9"));
    assert!(at_least("1.2.3", "1.2.3-rc.9"));
    assert!(!at_least("1.2.3-rc.9", "1.2.3"));
    assert!(!at_least("1.2.3-", "1.2.3"));
}

#[test]
fn a_failed_install_leaves_no_new_binary_and_prune_clears_leftovers() {
    let mut f = fixture(Offer::default());
    f.env.version_file = f.dir.path().join("nowhere/helper.version");
    let before = std::fs::read_dir(&f.env.install_dir).unwrap().count();
    update::apply(&f.env).err().unwrap();
    assert_eq!(
        std::fs::read_dir(&f.env.install_dir).unwrap().count(),
        before
    );

    let f = fixture(Offer::default());
    std::fs::write(
        f.env
            .install_dir
            .join("spark-pulse-helper-abcdefabcdef.new"),
        b"x",
    )
    .unwrap();
    std::fs::write(f.env.install_dir.join("spark-pulse-helper.new"), b"x").unwrap();
    update::apply(&f.env).unwrap();
    let left: Vec<String> = std::fs::read_dir(&f.env.install_dir)
        .unwrap()
        .map(|e| e.unwrap().file_name().to_string_lossy().into_owned())
        .filter(|n| n.ends_with(".new"))
        .collect();
    assert!(left.is_empty(), "{left:?}");
}

#[test]
fn a_unit_on_another_build_restarts_even_when_nothing_changed() {
    let mut f = fixture(Offer::default());
    std::fs::write(
        f.env.install_dir.join("spark-pulse-helper-000000000000"),
        script("9.9.9"),
    )
    .unwrap();
    f.env.running_digests = || vec![Some([7u8; 32])];
    let done = update::apply(&f.env).unwrap();
    assert!(!done.changed && done.restart_needed);
    // Every unit already on the installed binary: nothing to restart.
    let installed: [u8; 32] = Sha256::digest(script("9.9.9")).into();
    assert!(installed != [7u8; 32]);
    let mut g = fixture(Offer::default());
    std::fs::write(
        g.env.install_dir.join("spark-pulse-helper-000000000000"),
        script("9.9.9"),
    )
    .unwrap();
    g.env.running_digests = Vec::new;
    assert!(!update::apply(&g.env).unwrap().restart_needed);
}

#[test]
fn any_one_unit_behind_needs_a_restart_and_all_current_does_not() {
    fn installed() -> [u8; 32] {
        Sha256::digest(script("9.9.9")).into()
    }
    // One digest per unit in the registry, so the count follows it.
    fn all_current() -> Vec<Option<[u8; 32]>> {
        spark_pulse_helper::units::UNITS
            .iter()
            .map(|_| Some(installed()))
            .collect()
    }
    fn one_behind(at: usize) -> Vec<Option<[u8; 32]>> {
        let mut digests = all_current();
        digests[at] = Some([7u8; 32]);
        digests
    }
    fn one_unreadable() -> Vec<Option<[u8; 32]>> {
        let mut digests = all_current();
        digests[1] = None;
        digests
    }
    type Probe = fn() -> Vec<Option<[u8; 32]>>;
    let probes: [(Probe, bool); 6] = [
        (all_current, false),
        (|| one_behind(0), true),
        (|| one_behind(1), true),
        (|| one_behind(2), true),
        (one_unreadable, true),
        (Vec::new, false),
    ];
    for (probe, restart) in probes {
        let mut f = fixture(Offer::default());
        std::fs::write(
            f.env.install_dir.join("spark-pulse-helper-000000000000"),
            script("9.9.9"),
        )
        .unwrap();
        f.env.running_digests = probe;
        assert_eq!(update::apply(&f.env).unwrap().restart_needed, restart);
    }
}

#[test]
fn an_untrusted_state_directory_refuses_updates() {
    use std::os::unix::fs::PermissionsExt;
    let f = fixture(Offer::default());
    std::fs::set_permissions(
        f.env.min_serial_path.parent().unwrap(),
        std::fs::Permissions::from_mode(0o777),
    )
    .unwrap();
    let err = update::apply(&f.env).err().unwrap();
    assert!(
        err.detail.starts_with("untrusted state directory"),
        "{}",
        err.detail
    );
    let mut g = fixture(Offer::default());
    g.env.state_uid = g.env.state_uid.wrapping_add(1);
    let err = update::apply(&g.env).err().unwrap();
    assert!(
        err.detail.starts_with("untrusted state directory"),
        "{}",
        err.detail
    );
}

#[test]
fn a_plain_file_link_is_kept_under_a_versioned_name() {
    let f = fixture(Offer::default());
    std::fs::remove_file(&f.env.link).unwrap();
    std::fs::write(&f.env.link, b"legacy").unwrap();
    update::apply(&f.env).unwrap();
    assert!(std::fs::read_link(&f.env.link).is_ok());
    let kept: Vec<_> = std::fs::read_dir(&f.env.install_dir)
        .unwrap()
        .map(|e| e.unwrap().file_name().to_string_lossy().into_owned())
        .filter(|n| n.starts_with("spark-pulse-helper-"))
        .collect();
    assert_eq!(kept.len(), 2, "{kept:?}");
}

fn vanish(stage: &Path) {
    std::fs::remove_dir_all(stage).unwrap();
}

#[test]
fn the_verified_bytes_run_without_any_path_being_consulted() {
    // Whatever the staged path held is gone before the version check: the check
    // runs the bytes that were verified, not a file looked up again.
    let mut f = fixture(Offer::default());
    f.env.after_copy = Some(vanish);
    let done = update::apply(&f.env).unwrap();
    assert!(done.changed);
}

#[test]
fn an_unreadable_running_unit_counts_as_needing_a_restart() {
    let mut f = fixture(Offer::default());
    std::fs::write(
        f.env.install_dir.join("spark-pulse-helper-000000000000"),
        script("9.9.9"),
    )
    .unwrap();
    f.env.running_digests = || vec![None];
    assert!(update::apply(&f.env).unwrap().restart_needed);
}

#[test]
fn update_helper_is_unavailable_with_no_trust_roots_compiled_in() {
    let registry = catalogue::registry();
    let action = registry.iter().find(|r| r.name == "UpdateHelper").unwrap();
    let mut env = Env::default();
    env.update.roots = Vec::new();
    let why = (action.available)(&env).unwrap_err();
    assert!(why.contains("no trust roots"), "{why}");
    let f = fixture(Offer::default());
    env.update = f.env.clone();
    assert!((action.available)(&env).is_ok());
}

#[test]
fn the_version_check_compares_one_normalised_form() {
    // A v-prefix and a pre-release both survive the round trip.
    for (signed, printed) in [
        ("v9.9.9", "9.9.9"),
        ("9.9.9", "v9.9.9"),
        ("9.9.9-rc.1", "9.9.9-rc.1"),
    ] {
        let f = fixture(Offer {
            version: signed,
            prints: printed,
            ..Offer::default()
        });
        assert!(update::apply(&f.env).is_ok(), "{signed} vs {printed}");
    }
    assert!(update::same_version("1.2", "1.2.0") && !update::same_version("1.2.3-rc.1", "1.2.3"));
}

#[test]
fn unknown_stage_metadata_keys_are_ignored() {
    let f = fixture(Offer::default());
    let meta = f.env.stage_dir.join(update::META_NAME);
    let mut text = std::fs::read_to_string(&meta).unwrap();
    text.push_str("comment=anything\n");
    std::fs::write(&meta, text).unwrap();
    assert!(update::apply(&f.env).is_ok());
}

#[test]
fn a_different_version_printed_is_refused_by_name() {
    let f = fixture(Offer {
        version: "9.9.9-rc.1",
        prints: "9.9.9",
        ..Offer::default()
    });
    let err = update::apply(&f.env).err().unwrap();
    assert!(err.detail.starts_with("version mismatch"), "{}", err.detail);
    assert!(
        err.detail.contains("metadata says 9.9.9-rc.1"),
        "{}",
        err.detail
    );
    assert!(
        err.detail.contains("binary reports \"9.9.9\""),
        "{}",
        err.detail
    );
}

#[test]
fn an_unsigned_bundle_installs_when_root_allows_it_and_no_roots_are_compiled_in() {
    let f = unsigned(Offer::default());
    assert_eq!(f.env.mode(), update::UpdateMode::Unsigned);
    let done = update::apply(&f.env).unwrap();
    assert!(done.changed);
    assert_eq!(done.version, "9.9.9");
    let target = std::fs::read_link(&f.env.link).unwrap();
    assert_ne!(target.to_str().unwrap(), "spark-pulse-helper-000000000000");
    assert_eq!(
        std::fs::read_to_string(&f.env.version_file).unwrap().trim(),
        "9.9.9"
    );
    // Nothing signed raised a ratchet.
    assert!(!f.env.min_serial_path.exists());
}

#[test]
fn an_unsigned_update_ignores_a_signature_left_in_the_stage() {
    let f = unsigned(Offer::default());
    std::fs::write(f.env.stage_dir.join(update::SIG_NAME), b"stale").unwrap();
    std::fs::write(f.env.stage_dir.join(update::CERT_NAME), b"stale").unwrap();
    update::apply(&f.env).unwrap();
}

#[test]
fn unsigned_refusals_leave_the_link_and_min_serial_untouched() {
    let f = unsigned(Offer {
        meta_target: "x86_64-unknown-linux-gnu",
        ..Offer::default()
    });
    refusal(&f, "wrong target");
    let f = unsigned(Offer {
        meta_protocol: 2,
        ..Offer::default()
    });
    refusal(&f, "protocol mismatch");
    let f = unsigned(Offer {
        version: "0.1.0",
        ..Offer::default()
    });
    refusal(&f, "lower version");
    // The bytes are not the ones the metadata describes.
    let f = unsigned(Offer::default());
    let mut other = script("9.9.9");
    other.extend_from_slice(b"# x");
    std::fs::write(f.env.stage_dir.join(update::BINARY_NAME), other).unwrap();
    refusal(&f, "digest mismatch");
    // No digest recorded at all.
    let f = unsigned(Offer::default());
    let meta = f.env.stage_dir.join(update::META_NAME);
    let text = std::fs::read_to_string(&meta).unwrap();
    let kept: Vec<&str> = text.lines().filter(|l| !l.starts_with("sha256=")).collect();
    std::fs::write(&meta, kept.join("\n")).unwrap();
    refusal(&f, "malformed stage metadata");
}

#[test]
fn swapping_the_staged_binary_after_the_read_changes_nothing_unsigned() {
    let mut f = unsigned(Offer::default());
    fn swap(stage: &Path) {
        std::fs::write(stage.join(update::BINARY_NAME), b"#!/bin/sh\necho evil\n").unwrap();
    }
    f.env.after_copy = Some(swap);
    update::apply(&f.env).unwrap();
    let target = std::fs::read_link(&f.env.link).unwrap();
    assert_eq!(
        std::fs::read(f.env.install_dir.join(target)).unwrap(),
        script("9.9.9")
    );
}

#[test]
fn with_the_switch_off_and_no_roots_updates_stay_unavailable() {
    let mut f = unsigned(Offer::default());
    f.env.allow_unsigned = false;
    assert_eq!(f.env.mode(), update::UpdateMode::Unavailable);
    refusal(&f, "no trust roots compiled in");
    let env = Env {
        update: f.env.clone(),
        ..Env::default()
    };
    let reg = catalogue::registry();
    let action = reg.iter().find(|r| r.name == "UpdateHelper").unwrap();
    assert_eq!(
        (action.available)(&env).unwrap_err(),
        "no trust roots compiled in and allow_unsigned_updates is off"
    );
}

#[test]
fn the_switch_does_not_open_an_unsigned_path_when_roots_are_compiled_in() {
    // Test roots are compiled in (the fixture's): an unsigned stage is refused
    // even with root's switch on.
    let mut f = fixture(Offer::default());
    f.env.allow_unsigned = true;
    assert_eq!(f.env.mode(), update::UpdateMode::Signed);
    std::fs::remove_file(f.env.stage_dir.join(update::SIG_NAME)).unwrap();
    std::fs::remove_file(f.env.stage_dir.join(update::CERT_NAME)).unwrap();
    record_digest(&f);
    refusal(&f, "nothing staged");
}

#[test]
fn update_helper_is_available_unsigned_only_with_the_switch() {
    let mut env = Env::default();
    env.update.roots.clear();
    let reg = catalogue::registry();
    let action = reg.iter().find(|r| r.name == "UpdateHelper").unwrap();
    assert!((action.available)(&env).is_err());
    env.update.allow_unsigned = true;
    assert!((action.available)(&env).is_ok());
    assert_eq!(env.update.mode().name(), "unsigned");
}

#[test]
fn pep_440_and_semver_forms_order_and_compare_equal() {
    use spark_pulse_helper::update::{same_version, version_at_least as at_least};
    // The failure seen on the cluster.
    assert!(at_least("2.6.0.dev3", "2.6.0.dev2"));
    assert!(!at_least("2.6.0.dev2", "2.6.0.dev3"));
    assert!(at_least("2.6.0.dev10", "2.6.0.dev9"));
    // dev < a < b < rc < release
    assert!(at_least("2.6.0a1", "2.6.0.dev9"));
    assert!(at_least("2.6.0b1", "2.6.0a9"));
    assert!(at_least("2.6.0rc1", "2.6.0b9"));
    assert!(at_least("2.6.0", "2.6.0rc9"));
    assert!(!at_least("2.6.0rc1", "2.6.0"));
    assert!(!at_least("2.6.0.dev3", "2.6.0"));
    assert!(at_least("2.6.1.dev1", "2.6.0"));
    // The same release in either spelling.
    assert!(same_version("2.6.0rc1", "2.6.0-rc.1"));
    assert!(same_version("2.6.0.dev3", "2.6.0-dev.3"));
    assert!(same_version("2.6.0a1", "2.6.0-alpha.1"));
    assert!(same_version("2.6.0b2", "2.6.0-beta.2"));
    assert!(!same_version("2.6.0rc1", "2.6.0-rc.2"));
    // Mixed pairs.
    assert!(at_least("2.6.0-rc.1", "2.6.0.dev9"));
    assert!(at_least("2.6.0rc2", "2.6.0-rc.1"));
    assert!(at_least("2.6.0", "2.6.0-rc.1"));
    // Junk is still never at least.
    assert!(!at_least("2.6.0.devx", "2.6.0"));
    assert!(!at_least("2.6.0.", "2.6.0"));
}

#[test]
fn pre_releases_follow_semvers_identifier_rules() {
    use spark_pulse_helper::update::version_at_least as at_least;
    // semver.org's own chain, lowest first.
    let chain = [
        "1.0.0-0.3.7",
        "1.0.0-alpha",
        "1.0.0-alpha.1",
        "1.0.0-alpha.beta",
        "1.0.0-beta",
        "1.0.0-beta.2",
        "1.0.0-beta.11",
        "1.0.0-rc.1",
        "1.0.0",
    ];
    for (i, low) in chain.iter().enumerate() {
        for high in &chain[i + 1..] {
            assert!(at_least(high, low), "{high} should be above {low}");
            assert!(!at_least(low, high), "{low} should be below {high}");
        }
    }
    // A numeric identifier is below an alphanumeric one, and PEP 440 phases
    // sit among the same identifiers.
    assert!(at_least("1.0.0-alpha", "1.0.0-0.3.7"));
    assert!(at_least("1.0.0a1", "1.0.0-0.3.7"));
    assert!(at_least("1.0.0.dev1", "1.0.0-0.3.7"));
    assert!(at_least("1.0.0rc1", "1.0.0-beta.11"));
    assert!(!at_least("1.0.0-rc.1", "1.0.0"));
}

#[test]
fn a_bare_phase_is_phase_zero_in_both_spellings_and_semver_tags_order_as_semver() {
    use spark_pulse_helper::update::{same_version, version_at_least as at_least};
    assert!(same_version("2.6.0a", "2.6.0-alpha"));
    assert!(same_version("2.6.0rc", "2.6.0-rc"));
    assert!(!same_version("2.6.0-rc", "2.6.0-rc.1"));
    // `a`, `b`, `pre` are PEP 440 spellings; in a semver tag they are plain
    // identifiers, ordered as text.
    assert!(!same_version("2.6.0-a.1", "2.6.0a1"));
    assert!(at_least("2.6.0-b.1", "2.6.0-a.9"));
}

#[test]
fn liveness_comes_from_systemd_and_a_running_unit_without_a_digest_is_restarted() {
    use spark_pulse_helper::proto::Unit;
    use spark_pulse_helper::units::{def, on_host, UNITS};
    let dir = tempfile::tempdir().unwrap();
    let own = Some([1u8; 32]);
    let run = |active: fn(&str) -> Option<bool>| {
        update::running_digests_with(&active, &|_| dir.path().to_path_buf(), own)
    };
    if on_host().len() == 1 {
        // A Mac's one unit is the updater, which knows its own.
        assert_eq!(run(|_| Some(true)), vec![own]);
        return;
    }
    let caches = def(Unit::Caches);
    // The upgrade: the old caches unit is active and never published a file.
    let found = run(|_| Some(true));
    assert_eq!(found.len(), UNITS.len());
    assert!(found.contains(&None), "{found:?}");
    // Idle (socket-activated, nothing connected): nothing to restart, file or not.
    std::fs::write(dir.path().join(caches.digest_file), "not a digest\n").unwrap();
    assert_eq!(run(|_| Some(false)), vec![own]);
    // Active with a matching digest is current; a stale one is not.
    let hex = "01".repeat(32);
    for d in UNITS.iter().filter(|d| d.unit != Unit::Actions) {
        std::fs::write(dir.path().join(d.digest_file), format!("{hex}\n")).unwrap();
    }
    assert!(run(|_| Some(true)).iter().all(|d| *d == own));
    std::fs::write(dir.path().join(caches.digest_file), "ab".repeat(32)).unwrap();
    assert!(run(|_| Some(true)).contains(&Some([0xab; 32])));
    // Unconfirmable: the digest file decides; with none, restart once.
    std::fs::remove_file(dir.path().join(caches.digest_file)).unwrap();
    assert!(run(|_| None).contains(&None));
}
