//! The helper's systemd units, in one place (#374).
//!
//! Everything that has to walk "every unit" reads [`UNITS`]: the restart an
//! update schedules, the digests it reads to know a unit is behind, the
//! runtime directory and socket each binds, and the message a unit prints when
//! systemd started it without its socket. The next unit is one row here.
//! (The control plane's list is `spark_pulse.tools.helper.UNITS`, held to this
//! one by `tests/test_helper_units.py`.)

use crate::proto::Unit;
use std::path::PathBuf;

/// One helper unit.
#[derive(Debug, Clone, Copy)]
pub struct UnitDef {
    pub unit: Unit,
    /// The `.service` name without its suffix; the `.socket` is the same.
    pub service: &'static str,
    pub runtime_dir: &'static str,
    pub socket: &'static str,
    /// The file the unit publishes its digest in (`serve.digest` is the name an
    /// older serve process still writes during an upgrade, so it is spelled out).
    pub digest_file: &'static str,
    /// Whether the unit publishes its own digest for the update action to read
    /// (the update runs in `actions`, which cannot read another process's
    /// `/proc/<pid>/exe`). `actions` reads its own.
    pub publishes_digest: bool,
}

/// Every unit. `serve` is first: it is the default for an unnamed unit.
pub const UNITS: [UnitDef; 3] = [
    UnitDef {
        unit: Unit::Serve,
        service: "spark-pulse-helper",
        runtime_dir: "/run/spark-pulse-helper",
        socket: "helper.sock",
        digest_file: "serve.digest",
        publishes_digest: true,
    },
    UnitDef {
        unit: Unit::Actions,
        service: "spark-pulse-actions",
        runtime_dir: "/run/spark-pulse-actions",
        socket: "actions.sock",
        digest_file: "actions.digest",
        publishes_digest: false,
    },
    UnitDef {
        unit: Unit::Caches,
        service: "spark-pulse-caches",
        runtime_dir: "/run/spark-pulse-caches",
        socket: "caches.sock",
        digest_file: "caches.digest",
        publishes_digest: true,
    },
];

/// The units a node of this build's platform runs: a Mac has only `actions`
/// (#532), which holds every root action it has.
pub fn on_host() -> &'static [UnitDef] {
    const _: () = assert!(UNITS[1].unit as i32 == Unit::Actions as i32);
    if cfg!(target_os = "macos") {
        &UNITS[1..2] // `actions`, as the assertion above holds
    } else {
        &UNITS
    }
}

/// The unit an update runs in: it is restarted last, so the reply and the
/// restarts of the others are not cut off.
pub const UPDATER: Unit = Unit::Actions;

/// The row for `unit`; an unspecified unit is `serve`, as it always was.
pub fn def(unit: Unit) -> &'static UnitDef {
    UNITS.iter().find(|d| d.unit == unit).unwrap_or(&UNITS[0])
}

/// A Mac has no `/run`: its runtime directories are under `/var/run`.
pub fn runtime_dir(unit: Unit) -> PathBuf {
    let dir = def(unit).runtime_dir;
    if cfg!(target_os = "macos") {
        PathBuf::from("/var").join(dir.trim_start_matches('/'))
    } else {
        PathBuf::from(dir)
    }
}

/// The services to restart, in order: every one but the unit running the
/// update, then that one last. Never a socket.
pub fn restart_order(updater: Unit) -> Vec<&'static str> {
    UNITS
        .iter()
        .filter(|d| d.unit != updater)
        .chain(UNITS.iter().filter(|d| d.unit == updater))
        .map(|d| d.service)
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_registry_covers_every_unit_the_proto_names() {
        for name in ["SERVE", "ACTIONS", "CACHES"] {
            let unit = Unit::from_str_name(name).unwrap();
            assert!(UNITS.iter().any(|d| d.unit == unit), "{name}");
        }
        assert_eq!(UNITS.len(), 3);
        let mut services: Vec<_> = UNITS.iter().map(|d| d.service).collect();
        services.sort();
        services.dedup();
        assert_eq!(services.len(), UNITS.len());
    }

    #[test]
    fn the_updater_is_restarted_last_and_every_unit_is_in_the_order() {
        let order = restart_order(UPDATER);
        assert_eq!(order.len(), UNITS.len());
        assert_eq!(order.last(), Some(&def(UPDATER).service));
        for d in UNITS {
            assert!(order.contains(&d.service));
        }
    }

    #[test]
    fn a_mac_runs_the_actions_unit_alone_under_var_run() {
        let names: Vec<_> = on_host().iter().map(|d| d.unit).collect();
        if cfg!(target_os = "macos") {
            assert_eq!(names, [Unit::Actions]);
            assert_eq!(
                runtime_dir(Unit::Actions),
                PathBuf::from("/var/run/spark-pulse-actions")
            );
        } else {
            assert_eq!(names.len(), UNITS.len());
            assert_eq!(
                runtime_dir(Unit::Actions),
                PathBuf::from("/run/spark-pulse-actions")
            );
        }
    }

    #[test]
    fn every_unit_but_the_updater_publishes_a_digest() {
        for d in UNITS {
            assert_eq!(d.publishes_digest, d.unit != UPDATER, "{}", d.service);
        }
    }
}
