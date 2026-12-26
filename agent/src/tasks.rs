//! What a panic means, for a task that runs on its own.
//!
//! The release build unwinds, so a panic ends the task it happened in and not
//! the agent: a command that panics is a failed command, and a peer's broken
//! connection is only that connection. But a task nobody waits for would then
//! stop without a word, and an agent whose heartbeat had stopped looks like a
//! node that went away. Such a task is started with [`vital`], which ends the
//! process instead, and the service manager starts it again.

use std::any::Any;
use std::future::Future;
use std::panic::AssertUnwindSafe;

use futures_util::FutureExt;
use tokio::task::JoinHandle;

/// Run `task` on its own; a panic in it ends the agent.
pub fn vital(
    name: &'static str,
    task: impl Future<Output = ()> + Send + 'static,
) -> JoinHandle<()> {
    tokio::spawn(async move {
        if caught(task).await.is_err() {
            tracing::error!(task = name, "a task the agent needs panicked; restarting");
            std::process::abort();
        }
    })
}

/// Run `work` here, with a panic answered as its message. The message and the
/// place are also on stderr, from the panic hook.
pub async fn caught<T>(work: impl Future<Output = T>) -> Result<T, String> {
    // What a panic could leave half done is behind a mutex that recovers from
    // poisoning or a guard that resets on drop, so nothing is seen torn.
    AssertUnwindSafe(work)
        .catch_unwind()
        .await
        .map_err(|panic| message_of(panic.as_ref()))
}

fn message_of(panic: &(dyn Any + Send)) -> String {
    panic
        .downcast_ref::<&str>()
        .map(|text| text.to_string())
        .or_else(|| panic.downcast_ref::<String>().cloned())
        .unwrap_or_else(|| "no message".to_string())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn a_panic_is_answered_with_what_it_said() {
        assert_eq!(caught(async { 7 }).await, Ok(7));
        assert_eq!(
            caught(async { panic!("plain") }).await,
            Err::<(), _>("plain".to_string())
        );
        let n = 3;
        assert_eq!(
            caught(async { panic!("formatted {n}") }).await,
            Err::<(), _>("formatted 3".to_string())
        );
    }

    /// Run in a process of its own, because the point is that it dies.
    #[test]
    fn a_panic_in_a_vital_task_ends_the_process() {
        const CHILD: &str = "SPARK_PULSE_TEST_VITAL_CHILD";
        if std::env::var_os(CHILD).is_some() {
            let runtime = tokio::runtime::Runtime::new().unwrap();
            runtime.block_on(async {
                let _ = vital("test", async { panic!("on purpose") }).await;
            });
            return;
        }
        let ended = std::process::Command::new(std::env::current_exe().unwrap())
            .args([
                "--exact",
                "tasks::tests::a_panic_in_a_vital_task_ends_the_process",
            ])
            .env(CHILD, "1")
            .output()
            .unwrap()
            .status;
        use std::os::unix::process::ExitStatusExt;
        assert_eq!(ended.signal(), Some(libc::SIGABRT), "{ended}");
    }

    #[tokio::test]
    async fn a_vital_task_that_ends_ends_quietly() {
        vital("test", async {}).await.unwrap();
    }
}
