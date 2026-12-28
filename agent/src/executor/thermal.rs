//! The hottest temperature sensor the node publishes, with its name.
//!
//! The GPU's own reading is not the whole story: on a GB10 it is said to sit 7 to
//! 17 C below the hottest ACPI zone, so the number shown for the GPU can hide a
//! node that is slowing down. Everything here is readable without root.
//!
//! A value outside 0 (exclusive) to 125 C is a misread, not a temperature: it is
//! left out, never shown, and never counted as 0.

use std::fs;
use std::path::Path;

/// Above this a sensor is lying (a disconnected probe reads 127 or more).
const MAX_PLAUSIBLE_C: f64 = 125.0;

/// The `hwmon` drivers that read a CPU package or core. NVMe and GPU drivers
/// have their own readings elsewhere.
const CPU_HWMON: [&str; 5] = [
    "coretemp",
    "k10temp",
    "zenpower",
    "cpu_thermal",
    "cpu-thermal",
];

#[derive(Clone, Debug, PartialEq)]
pub struct Hottest {
    pub celsius: f64,
    pub name: String,
}

/// Zone types that are not a sensor of this machine's chips: a wireless card
/// or a battery has its own temperature, and a virtual or fixed zone is a
/// constant or a policy. Matched as a lowercase prefix. Unknown types stay:
/// leaving a real sensor out would hide the very heat this is for.
const NOT_THIS_MACHINE: [&str; 9] = [
    "iwlwifi", "wifi", "wlan", "battery", "bat0", "bat1", "ucsi", "int3400", "virtual",
];

fn is_a_sensor_of_this_machine(kind: &str) -> bool {
    let kind = kind.to_ascii_lowercase();
    !NOT_THIS_MACHINE.iter().any(|p| kind.starts_with(p)) && kind != "fixed" && kind != "dummy"
}

fn text(path: &Path) -> Option<String> {
    Some(fs::read_to_string(path).ok()?.trim().to_string())
}

/// Millidegrees in a sysfs file, as degrees, when plausible.
fn degrees(path: &Path) -> Option<f64> {
    let c = text(path)?.parse::<f64>().ok()? / 1000.0;
    (c > 0.0 && c <= MAX_PLAUSIBLE_C).then_some(c)
}

fn consider(best: &mut Option<Hottest>, celsius: Option<f64>, name: impl FnOnce() -> String) {
    if let Some(c) = celsius {
        if best.as_ref().is_none_or(|b| c > b.celsius) {
            *best = Some(Hottest {
                celsius: c,
                name: name(),
            });
        }
    }
}

fn entries(dir: &Path, prefix: &str) -> Vec<String> {
    let mut names: Vec<String> = fs::read_dir(dir)
        .into_iter()
        .flatten()
        .flatten()
        .filter_map(|e| e.file_name().into_string().ok())
        .filter(|n| n.starts_with(prefix))
        .collect();
    names.sort();
    names
}

/// The highest of the thermal zones under `thermal` and the CPU sensors under
/// `hwmon`. `None` when there are none or none is plausible.
pub fn hottest(thermal: &Path, hwmon: &Path) -> Option<Hottest> {
    let mut best = None;
    for zone in entries(thermal, "thermal_zone") {
        let dir = thermal.join(&zone);
        let kind = text(&dir.join("type")).filter(|t| !t.is_empty());
        if kind
            .as_deref()
            .is_some_and(|k| !is_a_sensor_of_this_machine(k))
        {
            continue;
        }
        consider(&mut best, degrees(&dir.join("temp")), || match kind {
            Some(kind) => format!("{kind} ({zone})"),
            None => zone.clone(),
        });
    }
    for chip in entries(hwmon, "hwmon") {
        let dir = hwmon.join(&chip);
        let Some(driver) = text(&dir.join("name")).filter(|n| CPU_HWMON.contains(&n.as_str()))
        else {
            continue;
        };
        for input in entries(&dir, "temp")
            .into_iter()
            .filter(|n| n.ends_with("_input"))
        {
            let label = text(&dir.join(input.replace("_input", "_label")));
            consider(&mut best, degrees(&dir.join(&input)), || match label {
                Some(l) if !l.is_empty() => format!("{driver} {l}"),
                _ => format!("{driver} {}", input.trim_end_matches("_input")),
            });
        }
    }
    best
}

/// This machine's. A Mac publishes none a program that is not root can read.
pub fn read() -> Option<Hottest> {
    if cfg!(target_os = "macos") {
        return None;
    }
    hottest(
        Path::new("/sys/class/thermal"),
        Path::new("/sys/class/hwmon"),
    )
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::PathBuf;

    fn tree() -> PathBuf {
        let dir = std::env::temp_dir().join(format!(
            "thermal-{}-{:?}",
            std::process::id(),
            std::thread::current().id()
        ));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(dir.join("thermal")).unwrap();
        fs::create_dir_all(dir.join("hwmon")).unwrap();
        dir
    }

    fn put(dir: &Path, rel: &str, body: &str) {
        let path = dir.join(rel);
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        fs::write(path, body).unwrap();
    }

    fn at(dir: &Path) -> Option<Hottest> {
        hottest(&dir.join("thermal"), &dir.join("hwmon"))
    }

    #[test]
    fn the_hottest_of_seven_acpi_zones_is_named_by_type_and_zone() {
        let dir = tree();
        for (i, milli) in [52000, 61000, 58000, 71000, 49000, 55000, 60000]
            .iter()
            .enumerate()
        {
            put(&dir, &format!("thermal/thermal_zone{i}/type"), "acpitz\n");
            put(
                &dir,
                &format!("thermal/thermal_zone{i}/temp"),
                &format!("{milli}\n"),
            );
        }
        assert_eq!(
            at(&dir),
            Some(Hottest {
                celsius: 71.0,
                name: "acpitz (thermal_zone3)".into()
            })
        );
    }

    #[test]
    fn an_implausible_value_is_left_out_not_shown_and_not_zero() {
        let dir = tree();
        for (i, milli) in ["0", "-5000", "127000", "125001", "junk", ""]
            .iter()
            .enumerate()
        {
            put(&dir, &format!("thermal/thermal_zone{i}/temp"), milli);
        }
        assert_eq!(at(&dir), None);
        put(&dir, "thermal/thermal_zone9/temp", "125000");
        assert_eq!(at(&dir).unwrap().celsius, 125.0);
    }

    #[test]
    fn a_zone_with_no_type_still_has_a_name() {
        let dir = tree();
        put(&dir, "thermal/thermal_zone0/temp", "40000");
        assert_eq!(at(&dir).unwrap().name, "thermal_zone0");
    }

    #[test]
    fn an_x86_pc_reads_its_cpu_package_from_hwmon_and_ignores_other_chips() {
        let dir = tree();
        put(&dir, "hwmon/hwmon1/name", "coretemp\n");
        put(&dir, "hwmon/hwmon1/temp1_input", "66000\n");
        put(&dir, "hwmon/hwmon1/temp1_label", "Package id 0\n");
        put(&dir, "hwmon/hwmon1/temp2_input", "60000\n");
        put(&dir, "hwmon/hwmon2/name", "nvme\n");
        put(&dir, "hwmon/hwmon2/temp1_input", "99000\n");
        assert_eq!(
            at(&dir),
            Some(Hottest {
                celsius: 66.0,
                name: "coretemp Package id 0".into()
            })
        );
    }

    #[test]
    fn a_zone_and_a_cpu_sensor_compete_and_the_hotter_wins() {
        let dir = tree();
        put(&dir, "thermal/thermal_zone0/type", "acpitz");
        put(&dir, "thermal/thermal_zone0/temp", "27800");
        put(&dir, "hwmon/hwmon0/name", "k10temp");
        put(&dir, "hwmon/hwmon0/temp1_input", "45000");
        assert_eq!(at(&dir).unwrap().name, "k10temp temp1");
    }

    #[test]
    fn a_wireless_battery_or_virtual_zone_cannot_win_but_an_unknown_type_can() {
        let dir = tree();
        put(&dir, "thermal/thermal_zone0/type", "acpitz");
        put(&dir, "thermal/thermal_zone0/temp", "55000");
        for (i, kind) in [
            "iwlwifi_1",
            "BAT0",
            "INT3400 Thermal",
            "virtual-zone",
            "fixed",
        ]
        .iter()
        .enumerate()
        {
            put(&dir, &format!("thermal/thermal_zone{}/type", i + 1), kind);
            put(
                &dir,
                &format!("thermal/thermal_zone{}/temp", i + 1),
                "99000",
            );
        }
        assert_eq!(at(&dir).unwrap().name, "acpitz (thermal_zone0)");
        put(&dir, "thermal/thermal_zone7/type", "x86_pkg_temp");
        put(&dir, "thermal/thermal_zone7/temp", "80000");
        assert_eq!(at(&dir).unwrap().name, "x86_pkg_temp (thermal_zone7)");
    }

    #[test]
    fn a_machine_with_neither_has_nothing() {
        let dir = tree();
        assert_eq!(at(&dir), None);
        assert_eq!(hottest(Path::new("/no/such"), Path::new("/no/such")), None);
    }
}
