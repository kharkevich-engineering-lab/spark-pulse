//! The time an action has left, for the commands it runs.
//!
//! The server gives every action a timeout and, past it, answers on the
//! action's behalf while its thread keeps its slot until it ends. A child with
//! no limit of its own (`systemctl`, `loginctl`) would pin that slot for as
//! long as it hangs, and four such actions would leave the unit "busy" for
//! good. The server therefore stamps the action's thread with its deadline, and
//! the bounded runner never lets a child outlive it.

use std::cell::Cell;
use std::time::{Duration, Instant};

thread_local! {
    static DEADLINE: Cell<Option<Instant>> = const { Cell::new(None) };
}

/// Stamp this thread with a deadline `timeout` from now.
pub fn start(timeout: Duration) {
    DEADLINE.with(|d| d.set(Some(Instant::now() + timeout)));
}

/// What is left for this thread, `None` when it has no deadline (a test, or a
/// thread the server did not start).
pub fn left() -> Option<Duration> {
    DEADLINE
        .with(|d| d.get())
        .map(|at| at.saturating_duration_since(Instant::now()))
}

/// `limit`, cut to what the action has left.
pub fn clamp(limit: Duration) -> Duration {
    left().map_or(limit, |left| left.min(limit))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_limit_is_cut_to_the_time_the_action_has_left() {
        assert_eq!(clamp(Duration::from_secs(30)), Duration::from_secs(30));
        start(Duration::from_millis(500));
        assert!(clamp(Duration::from_secs(30)) <= Duration::from_millis(500));
        assert_eq!(clamp(Duration::from_millis(10)), Duration::from_millis(10));
        start(Duration::ZERO);
        assert!(clamp(Duration::from_secs(30)).is_zero());
        DEADLINE.with(|d| d.set(None));
    }
}
