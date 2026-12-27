//! Bake spark-pulse's version into the helper, exactly as the agent's
//! `build.rs` does: `SPARK_PULSE_VERSION` wins (the release workflow works the
//! next version out before building), else `[project] version` in the
//! repository's `pyproject.toml`. One product, one version number.

fn main() -> Result<(), Box<dyn std::error::Error>> {
    println!("cargo:rerun-if-changed=build.rs");
    println!("cargo:rerun-if-changed=../pyproject.toml");
    println!("cargo:rerun-if-env-changed=SPARK_PULSE_VERSION");
    let version = match std::env::var("SPARK_PULSE_VERSION") {
        Ok(value) if !value.trim().is_empty() => value.trim().to_string(),
        _ => spark_pulse_version()?,
    };
    println!("cargo:rustc-env=SPARK_PULSE_VERSION={version}");
    // The triple this helper is built for: what a signed bundle names.
    println!(
        "cargo:rustc-env=SPARK_PULSE_TARGET={}",
        std::env::var("TARGET")?
    );
    trust_roots()?;
    bpf_objects()?;
    tunings()?;
    protocol()
}

/// Embed the node-tuning catalogue (#308). `catalogue/tunings.json` is exported
/// from the control plane's `node_tuning.py` by
/// `scripts/export-tuning-catalogue.py`; a pytest fails when it is stale. The
/// helper holds no second copy of the commands: this turns each step into a
/// static the `SetTuning` actions run. Anything that is not a plain
/// systemctl, sysctl, tee or rm step fails the build.
fn tunings() -> Result<(), Box<dyn std::error::Error>> {
    use std::fmt::Write as _;
    let path = "catalogue/tunings.json";
    println!("cargo:rerun-if-changed={path}");
    let document: serde_json::Value = serde_json::from_str(&std::fs::read_to_string(path)?)?;
    let list = document["tunings"]
        .as_array()
        .ok_or("tunings.json has no `tunings` list")?;
    let text = |v: &serde_json::Value| -> Result<String, Box<dyn std::error::Error>> {
        Ok(v.as_str().ok_or("expected a string")?.to_string())
    };
    let steps = |v: &serde_json::Value| -> Result<String, Box<dyn std::error::Error>> {
        let mut out = String::from("&[");
        for step in v.as_array().ok_or("expected a list of steps")? {
            let argv: Vec<String> = step["argv"]
                .as_array()
                .ok_or("a step has no argv")?
                .iter()
                .map(text)
                .collect::<Result<_, _>>()?;
            let program = argv.first().ok_or("an empty argv")?;
            if ![
                "/usr/bin/systemctl",
                "/usr/sbin/sysctl",
                "/usr/bin/tee",
                "/usr/bin/rm",
            ]
            .contains(&program.as_str())
            {
                return Err(
                    format!("tunings.json runs {program}: not a program the helper runs").into(),
                );
            }
            let option = |v: &serde_json::Value| -> Result<String, Box<dyn std::error::Error>> {
                Ok(match v {
                    serde_json::Value::Null => "None".to_string(),
                    other => format!("Some({:?})", text(other)?),
                })
            };
            write!(
                out,
                "crate::tunings::Step {{ argv: &[{}], unit: {}, stdin: {} }}, ",
                argv.iter()
                    .map(|a| format!("{a:?}"))
                    .collect::<Vec<_>>()
                    .join(", "),
                option(&step["unit"])?,
                option(&step["stdin"])?,
            )?;
        }
        out.push(']');
        Ok(out)
    };
    let mut generated = String::from("pub const TUNINGS: &[crate::tunings::TuningSpec] = &[\n");
    for tuning in list {
        writeln!(
            generated,
            "    crate::tunings::TuningSpec {{ id: {:?}, consequential: {}, advisory: {}, apply: {}, restore: {} }},",
            text(&tuning["id"])?,
            tuning["consequential"].as_bool().ok_or("no `consequential`")?,
            tuning["advisory"].as_bool().ok_or("no `advisory`")?,
            steps(&tuning["apply"])?,
            steps(&tuning["restore"])?,
        )?;
    }
    generated.push_str("];\n");
    let out = std::path::PathBuf::from(std::env::var("OUT_DIR")?);
    std::fs::write(out.join("tunings_gen.rs"), generated)?;
    Ok(())
}

/// Hand the real trust roots (`trust/roots.pub`, created by the key ceremony,
/// #297) to the crate, or an empty set while the file is absent. The test roots
/// are never read here: they are `include_str!`ed under `cfg(test)` only.
fn trust_roots() -> Result<(), Box<dyn std::error::Error>> {
    let roots = std::path::Path::new("trust/roots.pub");
    // The directory, so a roots file created later is noticed; the file
    // itself only when it is there.
    println!("cargo:rerun-if-changed=trust");
    if roots.exists() {
        println!("cargo:rerun-if-changed=trust/roots.pub");
    }
    let text = if roots.exists() {
        std::fs::read_to_string(roots)?
    } else {
        String::new()
    };
    // A malformed roots file fails the build: shipping a helper that trusts
    // nothing by accident is worse than not shipping one.
    // An Ed25519 key (32 bytes) then an ML-DSA-65 key (1952), as hex (#349).
    const KEY_HEX_DIGITS: usize = (32 + 1952) * 2;
    for (n, raw) in text.lines().enumerate() {
        let line = raw.split('#').next().unwrap_or("").trim();
        if !line.is_empty()
            && !(line.len() == KEY_HEX_DIGITS && line.bytes().all(|b| b.is_ascii_hexdigit()))
        {
            return Err(format!(
                "trust/roots.pub line {}: not a {KEY_HEX_DIGITS}-digit hex public key: {:?}...",
                n + 1,
                raw.chars().take(16).collect::<String>()
            )
            .into());
        }
    }
    // The Ed25519 half of every root must be a usable point (decodable, not
    // small-order). That is all a build can check of a real root: it cannot
    // prove the key verifies, because the private half is offline by design.
    // `scripts/helper-trust.py selftest` proves the test roots do verify.
    for (n, raw) in text.lines().enumerate() {
        let line = raw.split('#').next().unwrap_or("").trim();
        if line.is_empty() {
            continue;
        }
        let key: Vec<u8> = (0..32 * 2)
            .step_by(2)
            .map(|i| u8::from_str_radix(&line[i..i + 2], 16))
            .collect::<Result<_, _>>()?;
        let key: [u8; 32] = key.try_into().map_err(|_| "short key")?;
        match ed25519_dalek::VerifyingKey::from_bytes(&key) {
            Ok(k) if !k.is_weak() => {}
            _ => {
                return Err(format!(
                    "trust/roots.pub line {}: the Ed25519 half is not a valid public key",
                    n + 1
                )
                .into())
            }
        }
    }
    let out = std::path::PathBuf::from(std::env::var("OUT_DIR")?);
    std::fs::write(out.join("roots.pub"), text)?;
    Ok(())
}

/// Compile the one protocol file, which lives with the control plane (a second
/// copy of a contract drifts), then read each request message's `action`
/// option from it and emit the registry constants. The option is the single
/// declaration of an action's unit, capabilities, write paths and
/// disruptiveness; nothing about an action is written twice.
fn protocol() -> Result<(), Box<dyn std::error::Error>> {
    use prost_reflect::{DescriptorPool, Value};
    use std::fmt::Write as _;

    let proto = "../spark_pulse/agent/helper.proto";
    println!("cargo:rerun-if-changed={proto}");
    let out = std::path::PathBuf::from(std::env::var("OUT_DIR")?);
    let fds_path = out.join("helper_descriptor.bin");
    prost_build::Config::new()
        // The sensor's messages (#251) use proto3 `optional`; an older protoc
        // (the release image's) refuses it without this.
        .protoc_arg("--experimental_allow_proto3_optional")
        .file_descriptor_set_path(&fds_path)
        .compile_protos(&[proto], &["../spark_pulse/agent"])?;

    let pool = DescriptorPool::decode(std::fs::read(&fds_path)?.as_slice())?;
    let ext = pool
        .get_extension_by_name("sparkpulse.helper.v1.action")
        .ok_or("helper.proto declares no `action` option")?;
    let request = pool
        .get_message_by_name("sparkpulse.helper.v1.HelperRequest")
        .ok_or("no HelperRequest")?;
    let mut specs = String::from("pub const SPECS: &[crate::catalogue::Spec] = &[\n");
    for field in request.fields().filter(|f| f.containing_oneof().is_some()) {
        let message = match field.kind() {
            prost_reflect::Kind::Message(m) => m,
            _ => return Err(format!("{} is not a message", field.name()).into()),
        };
        let options = message.options();
        if !options.has_extension(&ext) {
            return Err(format!("{} carries no `action` option", message.name()).into());
        }
        let spec = match options.get_extension(&ext).into_owned() {
            Value::Message(m) => m,
            _ => return Err("the action option is not a message".into()),
        };
        let text = |name: &str| -> String {
            spec.get_field_by_name(name)
                .and_then(|v| v.as_str().map(str::to_string))
                .unwrap_or_default()
        };
        let list = |name: &str| -> Vec<String> {
            spec.get_field_by_name(name)
                .and_then(|v| {
                    v.as_list().map(|l| {
                        l.iter()
                            .filter_map(|x| x.as_str().map(str::to_string))
                            .collect()
                    })
                })
                .unwrap_or_default()
        };
        let unit = spec
            .get_field_by_name("unit")
            .and_then(|v| v.as_enum_number())
            .unwrap_or(0);
        let platform = spec
            .get_field_by_name("platform")
            .and_then(|v| v.as_enum_number())
            .unwrap_or(0);
        let disruptive = spec
            .get_field_by_name("disruptive")
            .and_then(|v| v.as_bool())
            .unwrap_or(false);
        let timeout_seconds = spec
            .get_field_by_name("timeout_seconds")
            .and_then(|v| v.as_u32())
            .unwrap_or(0);
        let capability = text("capability");
        if capability.is_empty() {
            return Err(format!("{} declares no capability name", message.name()).into());
        }
        let quoted = |items: Vec<String>| {
            items
                .iter()
                .map(|i| format!("{i:?}"))
                .collect::<Vec<_>>()
                .join(", ")
        };
        writeln!(
            specs,
            "    crate::catalogue::Spec {{ name: {:?}, field: {:?}, capability: {capability:?}, unit: {unit}, capabilities: &[{}], write_paths: &[{}], disruptive: {disruptive}, platform: {platform}, timeout_seconds: {timeout_seconds} }},",
            message.name(),
            field.name(),
            quoted(list("capabilities")),
            quoted(list("write_paths")),
        )?;
    }
    specs.push_str("];\n");
    std::fs::write(out.join("registry_gen.rs"), specs)?;
    Ok(())
}

fn spark_pulse_version() -> Result<String, Box<dyn std::error::Error>> {
    let text = std::fs::read_to_string("../pyproject.toml")?;
    let mut in_project = false;
    for line in text.lines() {
        let line = line.trim();
        if line.starts_with('[') {
            in_project = line == "[project]";
            continue;
        }
        if in_project {
            if let Some(rest) = line.strip_prefix("version") {
                if let Some(value) = rest.trim_start().strip_prefix('=') {
                    return Ok(value.trim().trim_matches('"').to_string());
                }
            }
        }
    }
    Err("no version under [project] in ../pyproject.toml".into())
}

/// Hand the prebuilt BPF objects (`ebpf/prebuilt/<name>.bpf.o`, built by
/// `scripts/build-helper-ebpf.sh` in CI) to the crate, or an empty file for each
/// one that is absent: a build with no object still builds, and every probe then
/// reports "built without its BPF object" instead of attaching.
fn bpf_objects() -> Result<(), Box<dyn std::error::Error>> {
    let out = std::path::PathBuf::from(std::env::var("OUT_DIR")?);
    // The directory only when it is there (cargo treats a missing path as
    // always changed), and each object itself when it is.
    if std::path::Path::new("ebpf/prebuilt").exists() {
        println!("cargo:rerun-if-changed=ebpf/prebuilt");
    }
    for name in ["oom", "reclaim", "rdma"] {
        let source = std::path::PathBuf::from(format!("ebpf/prebuilt/{name}.bpf.o"));
        let target = out.join(format!("{name}.bpf.o"));
        if source.exists() {
            println!("cargo:rerun-if-changed=ebpf/prebuilt/{name}.bpf.o");
            std::fs::copy(&source, &target)?;
        } else if std::fs::metadata(&target)
            .map(|m| m.len() != 0)
            .unwrap_or(true)
        {
            // Absent: an empty object, written only if it is not already one.
            std::fs::write(&target, [])?;
        }
    }
    Ok(())
}
