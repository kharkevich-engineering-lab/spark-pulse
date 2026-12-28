//! Fixtures for the tests.

use std::io::Write;
use std::os::unix::fs::OpenOptionsExt;
use std::path::Path;

/// Write an executable script a test is about to run.
///
/// Tests run on parallel threads, and another thread's `fork` holds every
/// descriptor open until its child `exec`s: a script this thread has just
/// written can still be open for writing in that child, and executing it
/// fails with ETXTBSY ("Text file busy"). The file is written under a temp
/// name, closed and renamed, and then run once with the probe variable set
/// (the script's first line exits when it is) until the exec is accepted,
/// so by the time the test runs it, no writer is left.
pub fn write_executable(path: &Path, script: impl AsRef<str>) {
    let script = script.as_ref();
    assert!(
        script.starts_with("#!"),
        "a fixture script starts with its interpreter, so the probe never runs its body"
    );
    // Appended to the whole file name: `a.sh` and `a.py` must not share one.
    let mut temp_name = path.file_name().expect("a file name").to_os_string();
    temp_name.push(".tmp-write");
    let temp = path.with_file_name(temp_name);
    let body = match script.split_once('\n') {
        Some((shebang, rest)) if shebang.starts_with("#!") => {
            format!("{shebang}\n[ -z \"$SPARK_FIXTURE_PROBE\" ] || exit 0\n{rest}")
        }
        _ => script.to_string(),
    };
    let mut file = std::fs::OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(0o755)
        .open(&temp)
        .unwrap();
    file.write_all(body.as_bytes()).unwrap();
    file.sync_all().unwrap();
    drop(file);
    std::fs::rename(&temp, path).unwrap();
    // Bounded: a descriptor that never closes is a failure, not a hang.
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(10);
    loop {
        match std::process::Command::new(path)
            .env("SPARK_FIXTURE_PROBE", "1")
            .output()
        {
            Err(e) if e.kind() == std::io::ErrorKind::ExecutableFileBusy => {
                assert!(
                    std::time::Instant::now() < deadline,
                    "{} is still busy after 10s",
                    path.display()
                );
                std::thread::sleep(std::time::Duration::from_millis(5))
            }
            _ => break,
        }
    }
}
