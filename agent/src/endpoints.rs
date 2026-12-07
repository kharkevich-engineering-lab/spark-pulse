//! The control endpoints an agent may dial, and the order it tries them in.
//!
//! An agent used to dial exactly one address, so a second control plane (or a
//! moved one) stranded every node until someone reinstalled it. It now holds a
//! list, as k3s and Nomad agents do, and learns more from the server.
//!
//! **Trust, in one place.** The *list* (what is persisted in the identity)
//! changes only from an mTLS-verified `Welcome`: [`EndpointBook::welcomed`] is
//! the only way a learned address enters it. A `NotLeader` frame names an
//! address to *dial*, never to keep: [`EndpointBook::not_leader`] holds it in
//! memory until a `Welcome` from that address succeeds, and drops one whose
//! term is older than the epoch the agent already holds. A standby's TLS
//! identity is still checked against the CA like any other.
//!
//! **Two kinds of entry.** The operator's own `--control` targets are never
//! dropped. Everything else is *learned*, and each verified `Welcome` replaces
//! the learned part with the address that sent it plus what it advertised, so a
//! replica that left the cluster stops being dialled. The cap applies to the
//! learned part.
//!
//! **Order.** A hinted leader (while a hint is pending), then the last
//! address that welcomed us, then the operator's targets, then the learned
//! ones. Only the learned ones are written to the identity. The book is a plain value
//! with no I/O so the order and the trust rules are unit-tested.

/// The most learned addresses the list will hold. A server that sends more is
/// not believed past this: the list is persisted, and its growth is bounded.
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
        Some((host, port)) => {
            let port_ok = port.parse::<u16>().is_ok_and(|p| p > 0);
            // A host with a colon in it is an IPv6 literal and must be
            // bracketed, or `::1:8110` would dial the wrong thing.
            let host_ok = match host.strip_prefix('[') {
                Some(inner) => inner.strip_suffix(']').is_some_and(|v| !v.is_empty()),
                None => !host.is_empty() && !host.contains(':') && !host.contains(']'),
            };
            port_ok && host_ok
        }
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
    /// Every endpoint, operator's first. Not persisted.
    list: Vec<String>,
    learned: Vec<String>,
    /// The operator's own `--control`, never dropped.
    original: Vec<String>,
    last_good: Option<String>,
    /// Addresses from a `NotLeader`, dialled but never persisted.
    hinted: Vec<String>,
    cursor: usize,
    /// A `Welcome` arrived on the current session: if it drops, the next dial
    /// starts again from the last good address rather than moving on.
    settled: bool,
    /// `NotLeader` hints taken since the last `Welcome`.
    hints: u32,
}

/// How many hints in a row are followed without a pause. Two replicas naming
/// each other must not become a dial storm, so past this the backoff applies.
pub const PROMPT_HINTS: u32 = 2;

impl EndpointBook {
    /// `stored` is the learned list the identity holds; `original` is what
    /// `--control` says now. A stored address the operator names is theirs.
    pub fn new(stored: &[String], original: Vec<String>) -> Self {
        let mut book = Self {
            original,
            ..Default::default()
        };
        book.learned = book.learn(stored.iter());
        book.rebuild();
        book
    }

    /// The addresses worth keeping as learned: valid, not the operator's, once.
    fn learn<'a>(&self, from: impl Iterator<Item = &'a String>) -> Vec<String> {
        let mut out: Vec<String> = Vec::new();
        for address in from {
            if usable(address)
                && !self.original.contains(address)
                && !out.contains(address)
                && out.len() < MAX_ENDPOINTS
            {
                out.push(address.clone());
            }
        }
        out
    }

    fn rebuild(&mut self) {
        self.list = self
            .original
            .iter()
            .chain(self.learned.iter())
            .cloned()
            .collect();
    }

    /// Every endpoint known: the operator's targets, then the learned ones.
    pub fn list(&self) -> &[String] {
        &self.list
    }

    /// What is persisted: only the learned part. The operator's targets come
    /// from `--control` at each start, so a changed `--control` is the
    /// authoritative seed and an old address is not kept alive by the file.
    pub fn learned(&self) -> &[String] {
        &self.learned
    }

    pub fn last_good(&self) -> Option<&str> {
        self.last_good.as_deref()
    }

    /// Every address in dial order, without repeats.
    pub fn order(&self) -> Vec<String> {
        let mut out: Vec<String> = Vec::new();
        // A pending hint goes first: it was just handed to us by a replica
        // that knows better than the last session did.
        let candidates = self
            .hinted
            .iter()
            .chain(self.last_good.iter())
            .chain(self.list.iter());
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

    /// The session ended without serving. One that had been welcomed starts
    /// over from the last good address; only a dial or handshake that never
    /// got a `Welcome` moves on to the next endpoint.
    pub fn failed(&mut self) {
        if self.settled {
            self.settled = false;
            self.cursor = 0;
        } else {
            self.cursor += 1;
        }
    }

    /// A standby answered with `NotLeader`. Returns whether there is now a
    /// leader to dial: false for a hint older than `held_term` (0 means the
    /// standby knows none, which is accepted) and for one that names nothing
    /// new to dial. In both cases the cursor moves past `from`, exactly as for
    /// a failed dial, and the caller keeps its backoff.
    pub fn not_leader(&mut self, hint: &Hint, from: &str, held_term: u64) -> bool {
        if self.hint(hint, from, held_term) {
            self.hints += 1;
            return true;
        }
        self.failed();
        false
    }

    /// Whether the hint just taken may be followed without waiting: the first
    /// [`PROMPT_HINTS`] since the last `Welcome` are, the rest back off.
    pub fn hint_is_prompt(&self) -> bool {
        self.hints <= PROMPT_HINTS
    }

    fn hint(&mut self, hint: &Hint, from: &str, held_term: u64) -> bool {
        self.settled = false;
        if hint.term != 0 && hint.term < held_term {
            return false;
        }
        let mut hinted: Vec<String> = Vec::new();
        for address in std::iter::once(&hint.leader).chain(hint.endpoints.iter()) {
            if usable(address) && address != from && !hinted.contains(address) {
                hinted.push(address.clone());
            }
        }
        hinted.truncate(MAX_ENDPOINTS);
        if hinted.is_empty() {
            return false;
        }
        if self.last_good.as_deref() == Some(from) {
            self.last_good = None;
        }
        self.hinted = hinted;
        self.cursor = 0;
        true
    }

    /// A `Welcome` arrived over mTLS from `from`. It is the leader, so it is
    /// the last good address, and the learned part of the list becomes it plus
    /// what the `Welcome` advertised. Returns whether the list changed.
    pub fn welcomed(&mut self, from: &str, advertised: &[String]) -> bool {
        self.last_good = Some(from.to_string());
        self.hinted.clear();
        self.cursor = 0;
        self.settled = true;
        self.hints = 0;
        // A server that advertises nothing (a single control plane, or an
        // older one) has said nothing about the others: keep what was learned
        // and only add the sender. One that lists replicas replaces it.
        let learned = if advertised.is_empty() {
            let mut kept = self.learned.clone();
            let fresh = usable(from)
                && !self.original.contains(&from.to_string())
                && !kept.iter().any(|a| a == from);
            if fresh {
                // The sender goes in ahead of the cap: the oldest learned
                // entry makes room.
                kept.push(from.to_string());
                while kept.len() > MAX_ENDPOINTS {
                    kept.remove(0);
                }
            }
            kept
        } else {
            let incoming: Vec<String> = std::iter::once(from.to_string())
                .chain(advertised.iter().cloned())
                .collect();
            self.learn(incoming.iter())
        };
        let changed = learned != self.learned;
        self.learned = learned;
        self.rebuild();
        changed
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn s(items: &[&str]) -> Vec<String> {
        items.iter().map(|i| i.to_string()).collect()
    }

    fn nothing() -> Hint {
        Hint::default()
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
    fn the_order_is_hint_then_last_good_then_list_with_the_original_last() {
        let mut book = EndpointBook::new(&s(&["a:1", "b:1"]), s(&["o:1"]));
        assert_eq!(book.order(), s(&["o:1", "a:1", "b:1"]));
        assert_eq!(book.attempt(), "o:1");

        book.welcomed("b:1", &[]);
        assert_eq!(book.order()[0], "b:1");

        let hint = Hint {
            leader: "h:1".into(),
            ..Default::default()
        };
        assert!(book.not_leader(&hint, "a:1", 0));
        let order = book.order();
        assert_eq!(&order[..2], s(&["h:1", "b:1"]).as_slice());
        assert!(order.contains(&"o:1".to_string()));
    }

    #[test]
    fn failures_walk_the_order_and_wrap() {
        let mut book = EndpointBook::new(&s(&["a:1", "b:1"]), s(&["o:1"]));
        let mut seen = Vec::new();
        for _ in 0..4 {
            seen.push(book.attempt());
            book.failed();
        }
        assert_eq!(seen, s(&["o:1", "a:1", "b:1", "o:1"]));
    }

    #[test]
    fn the_operators_targets_are_kept_and_the_rest_is_learned() {
        let book = EndpointBook::new(&s(&["a:1"]), s(&["b:1", "a:1"]));
        assert_eq!(book.list(), s(&["b:1", "a:1"]).as_slice());
        let seeded = EndpointBook::new(&[], s(&["x:1"]));
        assert_eq!(seeded.list(), s(&["x:1"]).as_slice());
        let stored = EndpointBook::new(&s(&["old:1", "x:1"]), s(&["x:1"]));
        assert_eq!(stored.list(), s(&["x:1", "old:1"]).as_slice());
        assert_eq!(stored.learned(), s(&["old:1"]).as_slice());
    }

    #[test]
    fn a_hint_is_dialled_but_never_listed_until_a_welcome_from_it() {
        let mut book = EndpointBook::new(&s(&["a:1"]), s(&["a:1"]));
        let hint = Hint {
            leader: "l:1".into(),
            endpoints: s(&["m:1"]),
            term: 5,
        };
        assert!(book.not_leader(&hint, "a:1", 5));
        assert_eq!(book.attempt(), "l:1");
        assert_eq!(book.list(), s(&["a:1"]).as_slice(), "not persisted");

        // The hinted address fails: it never entered the list.
        book.failed();
        assert_eq!(book.list(), s(&["a:1"]).as_slice());

        // Only a Welcome from it does.
        assert!(book.welcomed("l:1", &s(&["a:1", "z:1"])));
        assert_eq!(book.list(), s(&["a:1", "l:1", "z:1"]).as_slice());
        assert_eq!(book.learned(), s(&["l:1", "z:1"]).as_slice());
        assert_eq!(book.last_good(), Some("l:1"));
    }

    #[test]
    fn a_hint_older_than_the_held_term_is_dropped_and_moves_on() {
        let mut book = EndpointBook::new(&[], s(&["a:1", "b:1"]));
        let old = Hint {
            leader: "l:1".into(),
            term: 3,
            ..Default::default()
        };
        assert!(!book.not_leader(&old, "a:1", 4));
        assert_eq!(book.attempt(), "b:1", "the cursor moved past the sender");
        // Equal is current; zero is "the standby knows no term".
        assert!(book.not_leader(
            &Hint {
                term: 4,
                ..old.clone()
            },
            "a:1",
            4
        ));
        assert!(book.not_leader(&Hint { term: 0, ..old }, "a:1", 4));
    }

    #[test]
    fn a_welcome_replaces_the_learned_part_and_never_the_operators() {
        let mut book = EndpointBook::new(&s(&["gone:1", "b:1"]), s(&["op:1"]));
        assert!(book.welcomed("b:1", &s(&["c:1"])));
        assert_eq!(book.list(), s(&["op:1", "b:1", "c:1"]).as_slice());
        // A Welcome that advertises nothing keeps what was learned.
        assert!(!book.welcomed("c:1", &[]));
        assert_eq!(book.learned(), s(&["b:1", "c:1"]).as_slice());
        // ...and adds its sender.
        assert!(book.welcomed("d:1", &[]));
        assert_eq!(book.learned(), s(&["b:1", "c:1", "d:1"]).as_slice());
        // One that lists replicas replaces the learned part.
        assert!(book.welcomed("d:1", &s(&["e:1"])));
        assert_eq!(book.learned(), s(&["d:1", "e:1"]).as_slice());
        assert_eq!(book.list(), s(&["op:1", "d:1", "e:1"]).as_slice());
    }

    #[test]
    fn what_a_server_sends_is_validated_and_the_learned_part_bounded() {
        let mut book = EndpointBook::new(&[], s(&["op:1", "op:2"]));
        let mut many: Vec<String> = (0..100).map(|i| format!("h{i}:1")).collect();
        many.push("not an address".into());
        book.welcomed("a:1", &many);
        assert_eq!(book.list().len(), MAX_ENDPOINTS + 2);
        assert!(book.list().contains(&"op:2".to_string()));
        assert!(!book.list().iter().any(|e| e.contains(' ')));
        assert!(!book.welcomed("a:1", &many));
    }

    #[test]
    fn a_changed_control_is_the_seed_and_the_old_address_is_not_dialled_first() {
        // The identity learned nothing (the operator's A was never persisted).
        let moved = EndpointBook::new(&[], s(&["b:1"]));
        assert_eq!(moved.attempt(), "b:1");
        assert_eq!(moved.order(), s(&["b:1"]));
        // A address the Welcome advertised stays learned, but after the
        // operator's own target.
        let kept = EndpointBook::new(&s(&["a:1"]), s(&["b:1"]));
        assert_eq!(kept.attempt(), "b:1");
        assert_eq!(kept.order(), s(&["b:1", "a:1"]));
    }

    #[test]
    fn the_sender_of_an_empty_welcome_evicts_the_oldest_learned_entry() {
        let full: Vec<String> = (0..MAX_ENDPOINTS).map(|i| format!("h{i}:1")).collect();
        let mut book = EndpointBook::new(&full, vec![]);
        assert_eq!(book.learned().len(), MAX_ENDPOINTS);
        assert!(book.welcomed("new:1", &[]));
        assert_eq!(book.learned().len(), MAX_ENDPOINTS);
        assert_eq!(book.learned().last().unwrap(), "new:1");
        assert!(!book.learned().contains(&"h0:1".to_string()), "oldest left");
        assert_eq!(book.attempt(), "new:1");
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

    #[test]
    fn a_hint_that_names_nothing_to_dial_is_a_failed_dial() {
        let mut book = EndpointBook::new(&[], s(&["a:1", "b:1"]));
        // The standby names itself, or nobody.
        assert!(!book.not_leader(&nothing(), "a:1", 0));
        assert_eq!(book.attempt(), "b:1");
        let only_self = Hint {
            leader: "b:1".into(),
            ..Default::default()
        };
        assert!(!book.not_leader(&only_self, "b:1", 0));
        assert_eq!(book.attempt(), "a:1", "two standbys alternate");
    }

    #[test]
    fn a_pending_hint_is_dialled_before_a_dead_last_good() {
        let mut book = EndpointBook::new(&[], s(&["a:1", "b:1"]));
        book.welcomed("a:1", &[]);
        book.failed(); // a was the leader; the session dropped
        assert_eq!(book.attempt(), "a:1");
        // a is down. b answers, as a standby, naming c.
        book.failed();
        assert_eq!(book.attempt(), "b:1");
        let hint = Hint {
            leader: "c:1".into(),
            ..Default::default()
        };
        assert!(book.not_leader(&hint, "b:1", 0));
        assert_eq!(book.attempt(), "c:1");
    }

    #[test]
    fn a_clean_end_without_a_welcome_moves_on() {
        let mut book = EndpointBook::new(&[], s(&["a:1", "b:1"]));
        assert_eq!(book.attempt(), "a:1");
        book.failed(); // what run_forever does for Ok(()) with no Welcome
        assert_eq!(book.attempt(), "b:1");
    }

    #[test]
    fn ipv6_hosts_must_be_bracketed() {
        assert!(usable("[::1]:8110"));
        assert!(usable("[fe80::1]:8110"));
        assert!(!usable("::1:8110"));
        assert!(!usable("fe80::1:8110"));
        assert!(!usable("[::1:8110"));
        assert!(!usable("[]:8110"));
        assert!(!usable("a]:8110"));
        assert!(usable("host.example:8110"));
    }

    #[test]
    fn hints_back_off_after_two_in_a_row_until_a_welcome() {
        let mut book = EndpointBook::new(&[], s(&["a:1", "b:1"]));
        let names = |leader: &str| Hint {
            leader: leader.into(),
            ..Default::default()
        };
        // a and b each name the other as the leader: a storm if followed.
        let mut prompt = Vec::new();
        for i in 0..5 {
            let (from, leader) = if i % 2 == 0 {
                ("a:1", "b:1")
            } else {
                ("b:1", "a:1")
            };
            assert!(book.not_leader(&names(leader), from, 0));
            prompt.push(book.hint_is_prompt());
        }
        assert_eq!(prompt, vec![true, true, false, false, false]);
        book.welcomed("b:1", &[]);
        assert!(book.not_leader(&names("a:1"), "b:1", 0));
        assert!(book.hint_is_prompt(), "a Welcome resets the count");
    }

    #[test]
    fn two_standbys_alternate_until_one_leads() {
        let mut book = EndpointBook::new(&[], s(&["a:1", "b:1"]));
        let mut dialled = Vec::new();
        let mut backed_off = 0;
        for _ in 0..4 {
            let target = book.attempt();
            dialled.push(target.clone());
            // Both are standbys that know no leader.
            if !book.not_leader(&nothing(), &target, 0) {
                backed_off += 1; // the caller does not reset its backoff
            }
        }
        assert_eq!(dialled, s(&["a:1", "b:1", "a:1", "b:1"]));
        assert_eq!(backed_off, 4);
        // b now leads.
        assert_eq!(book.attempt(), "a:1");
        book.failed();
        assert_eq!(book.attempt(), "b:1");
        book.welcomed("b:1", &[]);
        assert_eq!(book.attempt(), "b:1");
    }

    #[test]
    fn a_session_that_was_welcomed_restarts_from_the_last_good() {
        let mut book = EndpointBook::new(&[], s(&["a:1", "b:1", "c:1"]));
        book.failed(); // a: dial failed
        assert_eq!(book.attempt(), "b:1");
        book.welcomed("b:1", &[]);
        // The session served, then dropped: b again, not c.
        book.failed();
        assert_eq!(book.attempt(), "b:1");
        // A dial that then never gets a Welcome moves on.
        book.failed();
        assert_ne!(book.attempt(), "b:1");
    }

    #[test]
    fn the_standby_that_sent_a_hint_is_no_longer_the_last_good() {
        let mut book = EndpointBook::new(&[], s(&["a:1", "b:1"]));
        book.welcomed("a:1", &[]);
        book.not_leader(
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
}
