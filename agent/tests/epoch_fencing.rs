//! The fencing epoch survives a restart, and nothing older than it is obeyed.

use spark_pulse_agent::executor::{CommandContext, Executor, EPOCH_PERSIST, STALE_EPOCH};
use spark_pulse_agent::identity::{clear_epoch, load_epoch, reset_epoch, store_epoch};
use spark_pulse_agent::proto::{command, command_result, Command, GetFacts};

fn command_at(epoch: u64) -> Command {
    Command {
        command_id: "c".into(),
        epoch,
        op: Some(command::Op::GetFacts(GetFacts {})),
        ..Default::default()
    }
}

async fn failed_with(executor: &Executor, epoch: u64) -> Option<String> {
    let result = executor
        .execute(command_at(epoch), CommandContext::detached())
        .await;
    match result.outcome {
        Some(command_result::Outcome::Failure(f)) => Some(f.r#type),
        _ => None,
    }
}

async fn refused(executor: &Executor, epoch: u64) -> bool {
    failed_with(executor, epoch).await.as_deref() == Some(STALE_EPOCH)
}

#[test]
fn the_epoch_file_round_trips_and_is_private() {
    let dir = tempfile::tempdir().unwrap();
    assert_eq!(load_epoch(dir.path()).unwrap(), 0);
    store_epoch(dir.path(), 7).unwrap();
    assert_eq!(load_epoch(dir.path()).unwrap(), 7);
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let mode = std::fs::metadata(dir.path().join("epoch"))
            .unwrap()
            .permissions()
            .mode();
        assert_eq!(mode & 0o777, 0o600);
    }
    clear_epoch(dir.path()).unwrap();
    assert_eq!(load_epoch(dir.path()).unwrap(), 0);
}

#[tokio::test]
async fn a_restarted_agent_refuses_an_older_command() {
    let dir = tempfile::tempdir().unwrap();
    let first = Executor::connect()
        .await
        .with_epoch_dir(dir.path())
        .unwrap();
    first.note_epoch(3).await.unwrap();
    drop(first);

    let second = Executor::connect()
        .await
        .with_epoch_dir(dir.path())
        .unwrap();
    assert_eq!(second.epoch(), 3);
    assert!(refused(&second, 2).await);
    assert!(!refused(&second, 3).await);
    assert!(!refused(&second, 4).await);
    assert_eq!(load_epoch(dir.path()).unwrap(), 4);
}

#[tokio::test]
async fn epoch_zero_is_refused_once_a_real_epoch_is_known() {
    let executor = Executor::connect().await;
    assert!(!refused(&executor, 0).await, "nothing known yet");
    executor.note_epoch(1).await.unwrap();
    assert!(refused(&executor, 0).await);
}

#[tokio::test]
async fn a_stale_welcome_is_refused_and_the_mark_kept() {
    let dir = tempfile::tempdir().unwrap();
    let executor = Executor::connect()
        .await
        .with_epoch_dir(dir.path())
        .unwrap();
    executor.accept_welcome(5).await.unwrap();
    let error = executor.accept_welcome(4).await.unwrap_err();
    assert!(error.starts_with(STALE_EPOCH), "{error}");
    assert_eq!(executor.epoch(), 5);
    assert_eq!(load_epoch(dir.path()).unwrap(), 5);
    executor.accept_welcome(5).await.unwrap();
}

#[test]
fn an_unreadable_epoch_file_is_an_error_not_zero() {
    let dir = tempfile::tempdir().unwrap();
    std::fs::write(dir.path().join("epoch"), "not a number").unwrap();
    let error = load_epoch(dir.path()).unwrap_err();
    let text = format!("{error:#}");
    assert!(
        text.contains("epoch") && text.contains("--reset-epoch"),
        "{text}"
    );
}

#[tokio::test]
async fn a_damaged_file_stops_the_executor_starting() {
    let dir = tempfile::tempdir().unwrap();
    std::fs::write(dir.path().join("epoch"), "").unwrap();
    assert!(Executor::connect()
        .await
        .with_epoch_dir(dir.path())
        .is_err());
}

#[tokio::test]
async fn a_command_is_refused_when_its_epoch_cannot_be_persisted() {
    let dir = tempfile::tempdir().unwrap();
    // A file where the directory should be: every write under it fails.
    let blocked = dir.path().join("blocked");
    let executor = Executor::connect().await.with_epoch_dir(&blocked).unwrap();
    std::fs::write(&blocked, "in the way").unwrap();
    assert!(executor.note_epoch(2).await.is_err());
    assert_eq!(
        executor.epoch(),
        0,
        "the mark is not raised on a failed write"
    );
    assert_eq!(
        failed_with(&executor, 2).await.as_deref(),
        Some(EPOCH_PERSIST),
        "the command is refused, as a persistence failure and not as staleness"
    );
}

#[test]
fn clearing_takes_overlapping_staging_files_too() {
    let dir = tempfile::tempdir().unwrap();
    store_epoch(dir.path(), 4).unwrap();
    std::fs::write(dir.path().join("epoch.tmp.123.deadbeef"), "9").unwrap();
    clear_epoch(dir.path()).unwrap();
    let left: Vec<_> = std::fs::read_dir(dir.path())
        .unwrap()
        .flatten()
        .map(|e| e.file_name().to_string_lossy().into_owned())
        .collect();
    assert_eq!(left, vec!["epoch.lock".to_string()]);
}

#[test]
fn a_value_not_above_the_stored_one_is_never_written() {
    let dir = tempfile::tempdir().unwrap();
    store_epoch(dir.path(), 5).unwrap();
    store_epoch(dir.path(), 3).unwrap();
    store_epoch(dir.path(), 5).unwrap();
    assert_eq!(load_epoch(dir.path()).unwrap(), 5);
}

#[test]
fn the_lock_file_is_private_and_never_unlinked() {
    let dir = tempfile::tempdir().unwrap();
    store_epoch(dir.path(), 2).unwrap();
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let mode = std::fs::metadata(dir.path().join("epoch.lock"))
            .unwrap()
            .permissions()
            .mode();
        assert_eq!(mode & 0o777, 0o600);
    }
    clear_epoch(dir.path()).unwrap();
    assert!(dir.path().join("epoch.lock").exists());
}

#[tokio::test]
async fn only_a_reset_marker_lets_the_mark_go_down() {
    let dir = tempfile::tempdir().unwrap();
    let executor = Executor::connect()
        .await
        .with_epoch_dir(dir.path())
        .unwrap();
    executor.note_epoch(4).await.unwrap();

    // The file vanishes with no marker: damage. The mark stays and is written back.
    std::fs::remove_file(dir.path().join("epoch")).unwrap();
    executor.reload_epoch().await;
    assert_eq!(executor.epoch(), 4);
    assert_eq!(load_epoch(dir.path()).unwrap(), 4);

    // `--reset-epoch` leaves the marker, and then it goes down, once.
    reset_epoch(dir.path()).unwrap();
    assert!(dir.path().join("epoch.reset").exists());
    executor.reload_epoch().await;
    assert_eq!(executor.epoch(), 0);
    assert!(!dir.path().join("epoch.reset").exists());
}

#[test]
fn only_an_unparseable_file_is_a_corruption() {
    use spark_pulse_agent::identity::EpochFileCorrupt;
    let dir = tempfile::tempdir().unwrap();
    std::fs::write(dir.path().join("epoch"), "x").unwrap();
    let error = load_epoch(dir.path()).unwrap_err();
    assert!(error.downcast_ref::<EpochFileCorrupt>().is_some());

    // A directory where the file should be is an I/O error, not corruption.
    let other = tempfile::tempdir().unwrap();
    std::fs::create_dir(other.path().join("epoch")).unwrap();
    let error = load_epoch(other.path()).unwrap_err();
    assert!(error.downcast_ref::<EpochFileCorrupt>().is_none());
}
