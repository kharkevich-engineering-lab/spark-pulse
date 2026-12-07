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
