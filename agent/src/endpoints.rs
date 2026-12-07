//! The control endpoints an agent may dial, and the order it tries them in.
//!
//! An agent used to dial exactly one address, so a second control plane (or a
//! moved one) stranded every node until someone reinstalled it. It now holds a
//! list, as k3s and Nomad agents do, and learns more from the server.
//!
//! **Trust, in one place.** The *list* (what is persisted in the identity)
//! grows only from an mTLS-verified `Welcome`: [`EndpointBook::welcomed`] is
//! the only way an address enters it besides the operator's own `--control`.
//! A `NotLeader` frame names an address to *dial*, never to keep:
//! [`EndpointBook::hint`] holds it in memory until a `Welcome` from that
//! address succeeds, and drops one whose term is older than the epoch the
//! agent already holds. A standby's TLS identity is still checked against the
//! CA like any other.
//!
//! **Order.** The last address that welcomed us, then a hinted leader, then
//! the list in order, then the operator's original targets. The book is a
//! plain value with no I/O so the order and the trust rules are unit-tested.

/// The most addresses the list will hold. A server that sends more is not
/// believed past this: the list is persisted, and its growth is bounded.
pub const MAX_ENDPOINTS: usize = 32;

/// Split a comma-separated list (`--control a:8110,b:8110`), dropping blanks
/// and addresses that cannot be dialled, keeping first occurrences in order.
pub fn parse_list(raw: &str) -> Vec<String> {
    let mut out: Vec<String> = Vec::new();
    for part in raw.split(',') {
        let part = part.trim();
        if usable(part) && !out.iter().any(|e| e == part) {
            out.push(part.to_string());
        }
    }
    out
}

/// A `host:port` an agent could dial: non-empty host, numeric port, no
/// whitespace or scheme. Applied to everything a server sends, because the
/// result is written to disk.
pub fn usable(address: &str) -> bool {
    if address.is_empty() || address.len() > 255 || address.contains("://") {
        return false;
    }
    if address.chars().any(|c| c.is_whitespace() || c.is_control()) {
        return false;
    }
    match address.rsplit_once(':') {
        Some((host, port)) => !host.is_empty() && port.parse::<u16>().is_ok_and(|p| p > 0),
        None => false,
    }
}

/// A `NotLeader` hint as the agent receives it.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct Hint {
    pub leader: String,
    pub endpoints: Vec<String>,
    pub term: u64,
}

#[derive(Debug, Clone, Default)]
pub struct EndpointBook {
    /// What is persisted: stored endpoints, then the operator's, then whatever
    /// verified `Welcome`s added.
    list: Vec<String>,
    /// The operator's own `--control`, kept as the last resort.
    original: Vec<String>,
    last_good: Option<String>,
    /// Addresses from a `NotLeader`, dialled but never persisted.
    hinted: Vec<String>,
    cursor: usize,
}

impl EndpointBook {
    /// `stored` is what the identity holds; `original` what `--control` said.
    /// A stored list that is empty (an identity written before the field) is
    /// simply seeded from `original`.
    pub fn new(stored: &[String], original: Vec<String>) -> Self {
        let mut list: Vec<String> = Vec::new();
        for address in stored.iter().chain(original.iter()) {
            if usable(address) && !list.contains(address) && list.len() < MAX_ENDPOINTS {
                list.push(address.clone());
            }
        }
        Self {
            list,
            original,
            ..Default::default()
        }
    }

    /// The persisted list.
    pub fn list(&self) -> &[String] {
        &self.list
    }

    pub fn last_good(&self) -> Option<&str> {
        self.last_good.as_deref()
    }

    /// Every address in dial order, without repeats.
    pub fn order(&self) -> Vec<String> {
        let mut out: Vec<String> = Vec::new();
        let candidates = self
            .last_good
            .iter()
            .chain(self.hinted.iter())
            .chain(self.list.iter())
            .chain(self.original.iter());
        for address in candidates {
            if !out.contains(address) {
                out.push(address.clone());
            }
        }
        out
    }

    /// The address to dial now. Walks [`order`](Self::order) one step per
    /// failure, wrapping, so every endpoint is tried before any is repeated.
    pub fn attempt(&self) -> String {
        let order = self.order();
        if order.is_empty() {
            return String::new();
        }
        order[self.cursor % order.len()].clone()
    }

    /// The last attempt did not give a session: try the next one.
    pub fn failed(&mut self) {
        self.cursor += 1;
    }

    /// A standby named the leader. Takes the hint when its term is not older
    /// than `held_term` (0 means the standby knows none, which is accepted);
    /// returns whether it did. `from` is the address that sent it: it is not
    /// the leader, so it stops being the last good one.
    pub fn hint(&mut self, hint: &Hint, from: &str, held_term: u64) -> bool {
        if hint.term != 0 && hint.term < held_term {
            return false;
        }
        if self.last_good.as_deref() == Some(from) {
            self.last_good = None;
        }
        self.hinted.clear();
        for address in std::iter::once(&hint.leader).chain(hint.endpoints.iter()) {
            if usable(address) && address != from && !self.hinted.contains(address) {
                self.hinted.push(address.clone());
            }
        }
        self.hinted.truncate(MAX_ENDPOINTS);
        self.cursor = 0;
        true
    }

    /// A `Welcome` arrived over mTLS from `from`. It is the leader, so it is
    /// the last good address, and it and the endpoints the `Welcome` carried
    /// join the persisted list. Returns whether the list changed (and so
    /// needs writing).
    pub fn welcomed(&mut self, from: &str, advertised: &[String]) -> bool {
        self.last_good = Some(from.to_string());
        self.hinted.clear();
        self.cursor = 0;
        let before = self.list.len();
        for address in std::iter::once(&from.to_string()).chain(advertised.iter()) {
            if usable(address) && !self.list.contains(address) && self.list.len() < MAX_ENDPOINTS {
                self.list.push(address.clone());
            }
        }
        self.list.len() != before
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn s(items: &[&str]) -> Vec<String> {
        items.iter().map(|i| i.to_string()).collect()
    }

    #[test]
    fn a_list_is_split_trimmed_deduplicated_and_validated() {
        assert_eq!(
            parse_list(" a:1, b:2 ,a:1,,nohost,c:0,https://d:4,e:99999"),
            s(&["a:1", "b:2"])
        );
        assert_eq!(parse_list("[::1]:8110"), s(&["[::1]:8110"]));
        assert!(parse_list("").is_empty());
    }

    #[test]
    fn the_order_is_last_good_then_hint_then_list_then_original() {
        let mut book = EndpointBook::new(&s(&["a:1", "b:1"]), s(&["o:1"]));
        assert_eq!(book.order(), s(&["a:1", "b:1", "o:1"]));
        assert_eq!(book.attempt(), "a:1");

        book.welcomed("b:1", &[]);
        assert_eq!(book.order(), s(&["b:1", "a:1", "o:1"]));

        let hint = Hint {
            leader: "h:1".into(),
            ..Default::default()
        };
        assert!(book.hint(&hint, "a:1", 0));
        assert_eq!(book.order(), s(&["b:1", "h:1", "a:1", "o:1"]));
    }

    #[test]
    fn failures_walk_the_order_and_wrap() {
        let mut book = EndpointBook::new(&s(&["a:1", "b:1"]), s(&["o:1"]));
        let mut seen = Vec::new();
        for _ in 0..4 {
            seen.push(book.attempt());
            book.failed();
        }
        assert_eq!(seen, s(&["a:1", "b:1", "o:1", "a:1"]));
    }

    #[test]
    fn a_stored_list_wins_and_the_operators_targets_are_appended() {
        let book = EndpointBook::new(&s(&["a:1"]), s(&["b:1", "a:1"]));
        assert_eq!(book.list(), s(&["a:1", "b:1"]).as_slice());
        let seeded = EndpointBook::new(&[], s(&["x:1"]));
        assert_eq!(seeded.list(), s(&["x:1"]).as_slice());
    }

    #[test]
    fn a_hint_is_dialled_but_never_listed_until_a_welcome_from_it() {
        let mut book = EndpointBook::new(&s(&["a:1"]), s(&["a:1"]));
        let hint = Hint {
            leader: "l:1".into(),
            endpoints: s(&["m:1"]),
            term: 5,
        };
        assert!(book.hint(&hint, "a:1", 5));
        assert_eq!(book.attempt(), "l:1");
        assert_eq!(book.list(), s(&["a:1"]).as_slice(), "not persisted");

        // The hinted address fails: it never entered the list.
        book.failed();
        assert_eq!(book.list(), s(&["a:1"]).as_slice());

        // Only a Welcome from it does.
        assert!(book.welcomed("l:1", &s(&["a:1", "z:1"])));
        assert_eq!(book.list(), s(&["a:1", "l:1", "z:1"]).as_slice());
        assert_eq!(book.last_good(), Some("l:1"));
    }

    #[test]
    fn a_hint_older_than_the_held_term_is_dropped() {
        let mut book = EndpointBook::new(&s(&["a:1"]), vec![]);
        let old = Hint {
            leader: "l:1".into(),
            term: 3,
            ..Default::default()
        };
        assert!(!book.hint(&old, "a:1", 4));
        assert_eq!(book.order(), s(&["a:1"]));
        // Equal is current; zero is "the standby knows no term".
        assert!(book.hint(
            &Hint {
                term: 4,
                ..old.clone()
            },
            "a:1",
            4
        ));
        assert!(book.hint(&Hint { term: 0, ..old }, "a:1", 4));
    }

    #[test]
    fn the_standby_that_sent_a_hint_is_no_longer_the_last_good() {
        let mut book = EndpointBook::new(&s(&["a:1", "b:1"]), vec![]);
        book.welcomed("a:1", &[]);
        book.hint(
            &Hint {
                leader: "b:1".into(),
                ..Default::default()
            },
            "a:1",
            0,
        );
        assert_eq!(book.last_good(), None);
        assert_eq!(book.attempt(), "b:1");
    }

    #[test]
    fn what_a_server_sends_is_validated_and_bounded() {
        let mut book = EndpointBook::new(&s(&["a:1"]), vec![]);
        let mut many: Vec<String> = (0..100).map(|i| format!("h{i}:1")).collect();
        many.push("not an address".into());
        book.welcomed("a:1", &many);
        assert_eq!(book.list().len(), MAX_ENDPOINTS);
        assert!(!book.list().iter().any(|e| e.contains(' ')));
        // Nothing new: nothing to write.
        assert!(!book.welcomed("a:1", &[]));
    }

    #[test]
    fn a_single_endpoint_behaves_as_it_always_did() {
        let mut book = EndpointBook::new(&[], s(&["only:1"]));
        for _ in 0..3 {
            assert_eq!(book.attempt(), "only:1");
            book.failed();
        }
        assert!(!book.welcomed("only:1", &[]));
    }
}
