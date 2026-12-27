//! A wait that a cancel can end.
//!
//! A pull or a download waits on a peer that may go quiet for minutes. A
//! cancel is a flag, checked between chunks; a wait that only wakes on a chunk
//! or its own timeout never looks at it, so a teardown sits behind a registry
//! that has stopped sending. This wakes on a short tick as well.

use std::future::Future;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::Duration;

/// How often a quiet wait looks at the cancel flag.
const CANCEL_TICK: Duration = Duration::from_millis(250);

/// How a wait ended.
#[derive(Debug, PartialEq, Eq)]
pub enum Waited<T> {
    Done(T),
    TimedOut,
    Cancelled,
}

/// Wait for `work`, for at most `limit` (forever when `None`), and give up the
/// moment `cancel` is set.
pub async fn until<T>(
    cancel: &AtomicBool,
    limit: Option<Duration>,
    work: impl Future<Output = T>,
) -> Waited<T> {
    tokio::pin!(work);
    let deadline = async {
        match limit {
            Some(limit) => tokio::time::sleep(limit).await,
            None => std::future::pending().await,
        }
    };
    tokio::pin!(deadline);
    let mut tick = tokio::time::interval(CANCEL_TICK);
    loop {
        tokio::select! {
            out = &mut work => return Waited::Done(out),
            _ = &mut deadline => return Waited::TimedOut,
            _ = tick.tick() => {
                if cancel.load(Ordering::SeqCst) {
                    return Waited::Cancelled;
                }
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::Arc;

    #[tokio::test]
    async fn a_quiet_wait_ends_when_the_cancel_is_set_not_when_the_peer_speaks() {
        let cancel = Arc::new(AtomicBool::new(false));
        let setter = cancel.clone();
        tokio::spawn(async move {
            tokio::time::sleep(Duration::from_millis(100)).await;
            setter.store(true, Ordering::SeqCst);
        });
        let started = std::time::Instant::now();
        let out = until(
            &cancel,
            Some(Duration::from_secs(60)),
            std::future::pending::<()>(),
        )
        .await;
        assert_eq!(out, Waited::Cancelled);
        assert!(started.elapsed() < Duration::from_secs(2));
    }

    #[tokio::test]
    async fn it_still_times_out_and_still_returns_an_answer() {
        let cancel = AtomicBool::new(false);
        let out = until(
            &cancel,
            Some(Duration::from_millis(50)),
            std::future::pending::<()>(),
        )
        .await;
        assert_eq!(out, Waited::TimedOut);
        let out = until(&cancel, None, async { 7 }).await;
        assert_eq!(out, Waited::Done(7));
    }
}
