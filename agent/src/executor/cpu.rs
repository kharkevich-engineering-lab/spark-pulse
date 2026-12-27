//! How busy the CPUs are: all of them together, and the busiest one.
//!
//! The load average cannot say this. An engine's scheduler, tokenizer and image
//! or video pre-processing often sit on one core: that core at 100% while the GPU
//! waits is the bottleneck, and on a 20-core node the average then reads 5%.
//!
//! A percentage is work over the interval *between two reads*, so the agent keeps
//! the counters of the last one. Linux reads `/proc/stat` (no root); a Mac reads
//! `host_processor_info`. Unknown is never 0: the first read, a counter that went
//! backwards, and a core that appeared or vanished in between give no value.
//!
//! Waiting for I/O (`iowait`) is **not** busy: the core was idle and had nothing
//! to run, it only had a request outstanding. Counting it would make a node that
//! waits on a disk read as saturated.

use std::sync::Mutex;
use std::time::{Duration, Instant};

/// What one core has done since boot, in the kernel's ticks.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Ticks {
    pub busy: u64,
    pub total: u64,
}

/// A core's id (`cpuN`) and its counters. Ids are what tells a core that went
/// away from one that was never there.
pub type Cores = Vec<(u32, Ticks)>;

/// The two readings the control plane shows, each absent when unknown.
#[derive(Clone, Copy, Debug, Default, PartialEq)]
pub struct Use {
    pub total_percent: Option<f64>,
    pub busiest_core_percent: Option<f64>,
}

/// `/proc/stat`'s per-core lines. `None` when it has none (unreadable, or a
/// kernel with a different layout): then there is nothing to say.
pub fn parse_proc_stat(text: &str) -> Option<Cores> {
    let cores: Cores = text.lines().filter_map(core_line).collect();
    (!cores.is_empty()).then_some(cores)
}

fn core_line(line: &str) -> Option<(u32, Ticks)> {
    let mut words = line.split_whitespace();
    // `cpu` alone is the sum of the others, and is no core.
    let id: u32 = words.next()?.strip_prefix("cpu")?.parse().ok()?;
    let f: Vec<u64> = words.map(|w| w.parse().ok()).collect::<Option<_>>()?;
    // user nice system idle iowait irq softirq steal [guest guest_nice]. Guest
    // time is already in user and nice, so it is not added again. Steal is time
    // the hypervisor gave to someone else: the core was not free for us.
    if f.len() < 4 {
        return None;
    }
    let at = |i: usize| f.get(i).copied().unwrap_or(0);
    let busy = at(0) + at(1) + at(2) + at(5) + at(6) + at(7);
    let idle = at(3) + at(4);
    Some((
        id,
        Ticks {
            busy,
            total: busy + idle,
        },
    ))
}

/// The use between two reads, or nothing known.
pub fn between(before: &Cores, now: &Cores) -> Use {
    if before.len() != now.len() || before.iter().zip(now).any(|(a, b)| a.0 != b.0) {
        return Use::default();
    }
    let (mut busy, mut total, mut busiest) = (0u64, 0u64, 0f64);
    for ((_, a), (_, b)) in before.iter().zip(now) {
        let (Some(db), Some(dt)) = (b.busy.checked_sub(a.busy), b.total.checked_sub(a.total))
        else {
            return Use::default(); // a counter went backwards
        };
        if dt == 0 || db > dt {
            return Use::default(); // no time passed on it, or it cannot be read
        }
        busy += db;
        total += dt;
        busiest = busiest.max(db as f64 / dt as f64 * 100.0);
    }
    Use {
        total_percent: Some(busy as f64 / total as f64 * 100.0),
        busiest_core_percent: Some(busiest),
    }
}

/// Reads closer together than this are one reading: the live page and the
/// history sampler both ask, and two asks a few milliseconds apart would each
/// get a handful of ticks, which is noise.
const MIN_INTERVAL: Duration = Duration::from_secs(1);
/// A baseline older than this says nothing about now.
const STALE: Duration = Duration::from_secs(120);

#[derive(Default)]
pub struct Sampler {
    last: Option<(Instant, Cores, Use)>,
}

impl Sampler {
    /// Take a reading made at `at`, and answer for the interval since the last
    /// one that counted.
    pub fn advance(&mut self, at: Instant, cores: Cores) -> Use {
        if let Some((then, _, answer)) = &self.last {
            if at.saturating_duration_since(*then) < MIN_INTERVAL {
                return *answer;
            }
        }
        let answer = match &self.last {
            Some((then, before, _)) if at.saturating_duration_since(*then) <= STALE => {
                between(before, &cores)
            }
            _ => Use::default(),
        };
        self.last = Some((at, cores, answer));
        answer
    }
}

static SAMPLER: Mutex<Option<Sampler>> = Mutex::new(None);

/// The use now. An unreadable source answers nothing.
pub fn read() -> Use {
    let Some(cores) = read_cores() else {
        return Use::default();
    };
    let mut guard = SAMPLER.lock().unwrap_or_else(|e| e.into_inner());
    guard
        .get_or_insert_with(Sampler::default)
        .advance(Instant::now(), cores)
}

#[cfg(not(target_os = "macos"))]
fn read_cores() -> Option<Cores> {
    parse_proc_stat(&std::fs::read_to_string("/proc/stat").ok()?)
}

#[cfg(target_os = "macos")]
fn read_cores() -> Option<Cores> {
    crate::macos::cpu_ticks()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn core(id: u32, busy: u64, total: u64) -> (u32, Ticks) {
        (id, Ticks { busy, total })
    }

    #[test]
    fn busy_leaves_out_iowait_and_counts_the_rest() {
        let text = "cpu  10 20 30 40 50 60 70 80 5 6\n\
                    cpu0 1 2 3 100 50 4 5 6 99 99\n\
                    intr 1 2 3\n";
        let cores = parse_proc_stat(text).unwrap();
        assert_eq!(cores.len(), 1);
        // user+nice+system+irq+softirq+steal; idle+iowait is idle.
        assert_eq!(cores[0].1.busy, 1 + 2 + 3 + 4 + 5 + 6);
        assert_eq!(cores[0].1.total, 21 + 150);
    }

    #[test]
    fn an_old_kernel_with_four_columns_reads() {
        let cores = parse_proc_stat("cpu0 4 0 6 90\n").unwrap();
        assert_eq!(
            cores[0].1,
            Ticks {
                busy: 10,
                total: 100
            }
        );
    }

    #[test]
    fn a_file_with_no_core_lines_or_a_garbled_one_has_nothing() {
        assert!(parse_proc_stat("").is_none());
        assert!(parse_proc_stat("cpu 1 2 3 4\n").is_none());
        assert!(parse_proc_stat("cpu0 1 2\n").is_none());
        assert!(parse_proc_stat("cpu0 a b c d\n").is_none());
    }

    #[test]
    fn one_busy_core_among_twenty_shows_in_the_busiest_and_barely_in_the_total() {
        let before: Cores = (0..20).map(|i| core(i, 0, 0)).collect();
        let now: Cores = (0..20)
            .map(|i| {
                if i == 3 {
                    core(i, 100, 100)
                } else {
                    core(i, 0, 100)
                }
            })
            .collect();
        let used = between(&before, &now);
        assert_eq!(used.busiest_core_percent, Some(100.0));
        assert_eq!(used.total_percent, Some(5.0));
    }

    #[test]
    fn a_counter_that_went_backwards_gives_nothing() {
        let before = vec![core(0, 50, 100), core(1, 10, 100)];
        for now in [
            vec![core(0, 40, 200), core(1, 20, 200)],
            vec![core(0, 60, 90), core(1, 20, 200)],
        ] {
            assert_eq!(between(&before, &now), Use::default());
        }
    }

    #[test]
    fn a_core_that_came_or_went_gives_nothing() {
        let before = vec![core(0, 0, 0), core(1, 0, 0)];
        assert_eq!(between(&before, &vec![core(0, 1, 10)]), Use::default());
        assert_eq!(
            between(&before, &vec![core(0, 1, 10), core(2, 1, 10)]),
            Use::default()
        );
    }

    #[test]
    fn no_time_on_a_core_is_not_zero_use() {
        let before = vec![core(0, 5, 10)];
        assert_eq!(between(&before, &vec![core(0, 5, 10)]), Use::default());
        // More busy ticks than ticks is a misread, not 120%.
        assert_eq!(between(&before, &vec![core(0, 25, 20)]), Use::default());
    }

    #[test]
    fn the_first_read_is_unknown_and_the_next_has_a_value() {
        let mut sampler = Sampler::default();
        let t0 = Instant::now();
        assert_eq!(sampler.advance(t0, vec![core(0, 0, 0)]), Use::default());
        let later = t0 + Duration::from_secs(5);
        let used = sampler.advance(later, vec![core(0, 50, 100)]);
        assert_eq!(used.total_percent, Some(50.0));
        assert_eq!(used.busiest_core_percent, Some(50.0));
    }

    #[test]
    fn a_second_ask_within_a_second_repeats_the_answer_without_moving_the_baseline() {
        let mut sampler = Sampler::default();
        let t0 = Instant::now();
        sampler.advance(t0, vec![core(0, 0, 0)]);
        let a = sampler.advance(t0 + Duration::from_secs(2), vec![core(0, 10, 100)]);
        let b = sampler.advance(t0 + Duration::from_millis(2300), vec![core(0, 99, 130)]);
        assert_eq!(a, b);
        // The next real interval runs from the 2 s read.
        let c = sampler.advance(t0 + Duration::from_secs(4), vec![core(0, 60, 200)]);
        assert_eq!(c.total_percent, Some(50.0));
    }

    #[test]
    fn a_baseline_gone_stale_answers_nothing_and_starts_again() {
        let mut sampler = Sampler::default();
        let t0 = Instant::now();
        sampler.advance(t0, vec![core(0, 0, 0)]);
        let late = t0 + STALE + Duration::from_secs(1);
        assert_eq!(sampler.advance(late, vec![core(0, 1, 100)]), Use::default());
        let used = sampler.advance(late + Duration::from_secs(5), vec![core(0, 51, 200)]);
        assert_eq!(used.total_percent, Some(50.0));
    }

    #[test]
    fn this_machine_has_cores_that_only_count_up() {
        let a = read_cores().expect("a node answers for its cores");
        let b = read_cores().expect("a node answers for its cores");
        assert!(!a.is_empty() && a.len() == b.len());
        assert!(a
            .iter()
            .zip(&b)
            .all(|(x, y)| x.0 == y.0 && x.1.total <= y.1.total));
        assert!(a.iter().all(|(_, t)| t.busy <= t.total));
    }
}
