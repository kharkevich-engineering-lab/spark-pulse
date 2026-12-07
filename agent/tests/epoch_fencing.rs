//! The fencing epoch survives a restart, and nothing older than it is obeyed.

use spark_pulse_agent::executor::{CommandContext, Executor, STALE_EPOCH};
use spark_pulse_agent::identity::{clear_epoch, load_epoch, store_epoch};
use spark_pulse_agent::proto::{command, command_result, Command, GetFacts};

fn command_at(epoch: u64) -> Command {
    Command {
        command_id: "c".into(),
        epoch,
        op: Some(command::Op::GetFacts(GetFacts {})),
        ..Default::default()
    }
}

async fn refused(executor: &Executor, epoch: u64) -> bool {
    let result = executor
        .execute(command_at(epoch), CommandContext::detached())
        .await;
    matches!(
        result.outcome,
        Some(command_result::Outcome::Failure(f)) if f.r#type == STALE_EPOCH
    )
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
    let first = Executor::connect().await.with_epoch_dir(dir.path());
    first.note_epoch(3);
    drop(first);

    let second = Executor::connect().await.with_epoch_dir(dir.path());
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
    executor.note_epoch(1);
    assert!(refused(&executor, 0).await);
}

#[tokio::test]
async fn a_stale_welcome_is_refused_and_the_mark_kept() {
    let dir = tempfile::tempdir().unwrap();
    let executor = Executor::connect().await.with_epoch_dir(dir.path());
    executor.accept_welcome(5).unwrap();
    let error = executor.accept_welcome(4).unwrap_err();
    assert!(error.starts_with(STALE_EPOCH), "{error}");
    assert_eq!(executor.epoch(), 5);
    assert_eq!(load_epoch(dir.path()).unwrap(), 5);
    executor.accept_welcome(5).unwrap();
}
