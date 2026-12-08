//! The resource guard: a probe that floods is dropped, and says so.
//!
//! A probe is dropped when it produces more than `limit` events in each of
//! `SUSTAIN` consecutive seconds (default 200 a second for 10 s). Counting is in
//! whole-second buckets on a clock the caller passes in, so a test drives it
//! without sleeping.

use std::time::{Duration, Instant};

/// The default rate, events a second.
pub const DEFAULT_LIMIT: u32 = 200;
/// How many consecutive seconds above the limit drop a probe.
pub const SUSTAIN: u32 = 10;

#[derive(Debug)]
pub struct RateGuard {
    limit: u32,
    bucket_start: Option<Instant>,
    count: u32,
    /// Consecutive finished buckets above the limit.
    over: u32,
}

impl RateGuard {
    pub fn new(limit: u32) -> RateGuard {
        RateGuard {
            limit,
            bucket_start: None,
            count: 0,
            over: 0,
        }
    }

    pub fn limit(&self) -> u32 {
        self.limit
    }

    /// Record `events` seen at `now`. `Err` carries the reason once the rate
    /// has stayed above the limit for [`SUSTAIN`] seconds.
    pub fn record(&mut self, now: Instant, events: u32) -> Result<(), String> {
        let start = *self.bucket_start.get_or_insert(now);
        let elapsed = now.saturating_duration_since(start);
        if elapsed >= Duration::from_secs(1) {
            // The bucket in hand is finished. Whole seconds that passed with
            // nothing in them are buckets at zero: the run is broken.
            if self.count > self.limit {
                self.over += 1;
            } else {
                self.over = 0;
            }
            if elapsed >= Duration::from_secs(2) {
                self.over = 0;
            }
            self.bucket_start = Some(now);
            self.count = 0;
        }
        self.count = self.count.saturating_add(events);
        // A bucket still filling already over the limit counts as the next
        // second above it, so the verdict does not wait for a quiet moment.
        let projected = self.over + u32::from(self.count > self.limit);
        if projected >= SUSTAIN {
            return Err(format!(
                "dropped: more than {} events a second for {SUSTAIN} s",
                self.limit
            ));
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_steady_flood_is_dropped_after_ten_seconds() {
        let t0 = Instant::now();
        let mut guard = RateGuard::new(200);
        let mut verdict = Ok(());
        let mut at = 0;
        for second in 0..12u64 {
            // Several drains inside the second, 300 events in all.
            for tick in 0..3u64 {
                let now = t0 + Duration::from_millis(second * 1000 + tick * 300);
                verdict = guard.record(now, 100);
                at = second;
                if verdict.is_err() {
                    break;
                }
            }
            if verdict.is_err() {
                break;
            }
        }
        let reason = verdict.unwrap_err();
        assert!(reason.contains("200 events a second for 10 s"), "{reason}");
        assert!((9..=10).contains(&at), "dropped in second {at}");
    }

    #[test]
    fn a_burst_under_the_sustain_is_kept() {
        let t0 = Instant::now();
        let mut guard = RateGuard::new(200);
        for second in 0..30u64 {
            let events = if second % 5 == 4 { 50 } else { 1000 };
            // Four loud seconds, then a quiet one: never ten in a row.
            let now = t0 + Duration::from_millis(second * 1000);
            assert!(guard.record(now, events).is_ok(), "second {second}");
        }
    }

    #[test]
    fn a_steady_rate_at_the_limit_is_kept() {
        let t0 = Instant::now();
        let mut guard = RateGuard::new(200);
        for second in 0..60u64 {
            let now = t0 + Duration::from_millis(second * 1000);
            assert!(guard.record(now, 200).is_ok());
        }
    }

    #[test]
    fn a_silent_gap_resets_the_run() {
        let t0 = Instant::now();
        let mut guard = RateGuard::new(10);
        for second in 0..8u64 {
            guard
                .record(t0 + Duration::from_millis(second * 1000), 500)
                .unwrap();
        }
        // Five seconds of nothing, then flood again: the earlier run is gone.
        for second in 13..21u64 {
            assert!(guard
                .record(t0 + Duration::from_millis(second * 1000), 500)
                .is_ok());
        }
    }
}
