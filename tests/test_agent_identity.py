"""Identity, enrollment tokens and the ledger — no sockets, no hardware.

Everything here runs in milliseconds against a temporary directory. The
transport tests in ``test_agent_transport.py`` exercise the same objects over
a real mTLS connection; these pin the properties that are easier to state than
to observe.
"""

from __future__ import annotations

import datetime as dt
import random

import hashlib

import pytest
from cryptography import x509

from spark_pulse.agent import identity as ident
from spark_pulse.agent import keepalive
from spark_pulse.agent.enrollment import (
    TOKEN_TTL_SECONDS,
    EnrollmentLedger,
    NodeState,
)
from spark_pulse.agent.errors import EnrollmentRejected
from spark_pulse.agent.store import AgentIdentity


@pytest.fixture
def ca(tmp_path):
    return ident.CertificateAuthority.load_or_create(tmp_path / "ca")


@pytest.fixture
def ledger(tmp_path):
    return EnrollmentLedger(tmp_path / "enrollment.json")


# ── The CA ──────────────────────────────────────────────────────────────────


def test_ca_is_created_once_and_reloaded(tmp_path):
    """A control plane that restarts keeps the authority it already had.

    Minting a new one would silently invalidate every enrolled node, which is
    the kind of failure that looks like a network problem for a day.
    """
    first = ident.CertificateAuthority.load_or_create(tmp_path / "ca")
    second = ident.CertificateAuthority.load_or_create(tmp_path / "ca")
    assert first.certificate_pem == second.certificate_pem
    assert first.trust_bundle_pin == second.trust_bundle_pin


def test_ca_key_is_not_world_readable(tmp_path):
    ident.CertificateAuthority.load_or_create(tmp_path / "ca")
    mode = (tmp_path / "ca" / "ca.key").stat().st_mode & 0o777
    assert mode == 0o600


def test_node_certificate_carries_only_a_spiffe_uri(ca):
    """Identity is logical. No hostname, no address, nothing impersonable."""
    pair = ident.build_csr()
    issued = ca.issue_node_certificate(pair.csr_pem, "abc-123")
    cert = x509.load_pem_x509_certificate(issued.certificate_pem)
    san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert san.get_values_for_type(x509.UniformResourceIdentifier) == [
        "spiffe://spark-pulse/node/abc-123"
    ]
    assert san.get_values_for_type(x509.DNSName) == []
    assert san.get_values_for_type(x509.IPAddress) == []
    assert ident.peer_node_id(issued.certificate_pem) == "abc-123"


def test_node_certificate_is_client_auth_only(ca):
    """A node certificate cannot be replayed as a server certificate.

    Extended key usage cannot separate a control plane from a minion on its
    own — that is what the role in the SPIFFE path is for — but it does stop a
    stolen agent key from standing up something other agents will talk to.
    """
    pair = ident.build_csr()
    issued = ca.issue_node_certificate(pair.csr_pem, "abc-123")
    cert = x509.load_pem_x509_certificate(issued.certificate_pem)
    usage = cert.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
    assert list(usage) == [x509.oid.ExtendedKeyUsageOID.CLIENT_AUTH]


def test_certificates_are_backdated_against_a_slow_clock(ca):
    """A node whose clock is behind must not reject what it was just given."""
    pair = ident.build_csr()
    issued = ca.issue_node_certificate(pair.csr_pem, "abc-123")
    skew = (dt.datetime.now(dt.timezone.utc) - issued.not_before).total_seconds()
    assert skew >= ident.CLOCK_SKEW_BACKDATE - 5


def test_node_certificate_lifetime_is_ninety_days(ca):
    pair = ident.build_csr()
    issued = ca.issue_node_certificate(pair.csr_pem, "abc-123")
    days = (issued.not_after - issued.not_before).days
    assert days == pytest.approx(ident.NODE_CERT_LIFETIME_DAYS, abs=1)


def test_control_plane_identity_is_not_a_node_identity(ca):
    """The role is in the name, so a node URI cannot become a control-plane one."""
    assert ident.node_id_from_spiffe(ident.CONTROL_PLANE_SPIFFE_ID) is None
    assert ident.node_id_from_spiffe("spiffe://elsewhere/node/abc") is None
    assert ident.node_id_from_spiffe("spiffe://spark-pulse/node/a/b") is None
    assert ident.node_id_from_spiffe("spiffe://spark-pulse/node/abc") == "abc"


def test_a_certificate_claiming_two_identities_has_none(ca):
    """Two SPIFFE SANs is not a node with options; it is a certificate we refuse."""
    pair = ident.build_csr()
    issued = ca._sign(
        x509.load_pem_x509_csr(pair.csr_pem),
        ident.node_spiffe_id("first"),
        90,
        server=False,
        extra_sans=[
            x509.UniformResourceIdentifier(ident.node_spiffe_id("second")),
        ],
    )
    assert ident.peer_node_id(issued.certificate_pem) is None


# ── The pin ─────────────────────────────────────────────────────────────────


def test_pin_is_over_the_bundle_not_the_bytes(ca, tmp_path):
    """Re-encoding the bundle must not invalidate every enrollment token."""
    bundle = ca.trust_bundle_pem
    reencoded = b"\n".join(bundle.split(b"\n")) + b"\n\n"
    assert ident.spki_pin(reencoded) == ident.spki_pin(bundle)


def test_pin_changes_when_an_authority_is_added(ca, tmp_path):
    other = ident.CertificateAuthority.load_or_create(tmp_path / "other-ca")
    combined = ca.trust_bundle_pem + other.trust_bundle_pem
    assert ident.spki_pin(combined) != ca.trust_bundle_pin


def test_pin_does_not_depend_on_bundle_order(ca, tmp_path):
    other = ident.CertificateAuthority.load_or_create(tmp_path / "other-ca")
    a, b = ca.trust_bundle_pem, other.trust_bundle_pem
    assert ident.spki_pin(a + b) == ident.spki_pin(b + a)


def test_empty_bundle_is_an_error_not_a_pin():
    with pytest.raises(ValueError):
        ident.spki_pin(b"")


# ── Renewal timing ──────────────────────────────────────────────────────────


def test_renewal_lands_between_fifty_and_eighty_percent_of_life():
    now = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)
    not_after = now + dt.timedelta(days=90)
    lifetime = 90 * 86400
    seen = set()
    for seed in range(200):
        delay = ident.renewal_delay(now, not_after, now=now, rng=random.Random(seed))
        assert 0.50 * lifetime <= delay <= 0.80 * lifetime
        seen.add(round(delay))
    # Jitter, not a constant: a rack enrolled in one minute must not renew in
    # one minute.
    assert len(seen) > 100


def test_renewal_of_an_overdue_certificate_is_immediate():
    now = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)
    assert (
        ident.renewal_delay(
            now - dt.timedelta(days=89), now + dt.timedelta(days=1), now=now
        )
        == 0.0
    )


# ── Keepalive ───────────────────────────────────────────────────────────────


def test_server_min_ping_interval_is_below_the_client_keepalive():
    """The ENHANCE_YOUR_CALM trap, asserted rather than remembered.

    Break the relationship and the connection dies, the client silently
    doubles its interval, and detection gets slower over hours with nothing in
    any log saying why.
    """
    keepalive.check_invariant()
    assert keepalive.SERVER_MIN_PING_INTERVAL_MS < keepalive.CLIENT_KEEPALIVE_MS


def test_both_sides_permit_pings_without_calls():
    """An agent holding an idle stream is the normal case, not the exception."""
    for options in (keepalive.client_options(), keepalive.server_options()):
        assert ("grpc.keepalive_permit_without_calls", 1) in options


def test_the_invariant_is_checkable_and_fails_loudly(monkeypatch):
    monkeypatch.setattr(keepalive, "SERVER_MIN_PING_INTERVAL_MS", 20_000)
    with pytest.raises(ValueError, match="ENHANCE_YOUR_CALM"):
        keepalive.check_invariant()


# ── Tokens ──────────────────────────────────────────────────────────────────


def test_token_mints_a_random_uuid_not_the_name(ledger):
    """The node never proposes an identity and cannot choose one."""
    first = ledger.redeem_token(ledger.mint_token("spark-a"))
    second = ledger.redeem_token(ledger.mint_token("spark-a"))
    assert first != second
    assert "spark-a" not in first


def test_the_token_itself_is_never_stored(ledger, tmp_path):
    """Only the SHA-256 is kept, so a stolen state store yields no token.

    Asserted against what the store actually holds rather than against a
    serialisation of it: the ledger lives in the database now, and what matters
    is that the secret is absent from whatever is written, not from the shape
    it used to be written in. On SQLite that is the bytes of the file, which
    would catch the secret leaking into any column or index; on a server
    backend the file is on another machine, so it is the rows themselves.
    """
    from pathlib import Path

    from sqlalchemy import text
    from sqlalchemy.engine import make_url

    from spark_pulse import db as database

    secret = ledger.mint_token("spark-a")
    url = make_url(database.database_url())
    if url.get_backend_name() == "sqlite":
        database.dispose()  # flush the pool so the file on disk is complete
        stored = Path(url.database or "").read_bytes()
    else:
        with database.session_scope() as session:
            rows = session.execute(text("SELECT * FROM enrollment_tokens")).all()
        stored = repr(rows).encode()

    assert secret.encode() not in stored
    assert hashlib.sha256(secret.encode()).hexdigest().encode() in stored


def test_token_reuse_is_refused_and_says_so(ledger):
    secret = ledger.mint_token("spark-a")
    ledger.redeem_token(secret)
    with pytest.raises(EnrollmentRejected, match="already used"):
        ledger.redeem_token(secret)


def test_expired_token_is_refused_and_says_so(ledger):
    secret = ledger.mint_token("spark-a")
    with pytest.raises(EnrollmentRejected, match="expired"):
        ledger.redeem_token(secret, now=9e9)


def test_token_lifetime_is_ten_minutes(ledger):
    secret = ledger.mint_token("spark-a")
    grant = ledger.token_for(secret)
    assert TOKEN_TTL_SECONDS == 600
    assert grant.expires_at - grant.created_at == pytest.approx(600, abs=1)


def test_unknown_token_is_refused(ledger):
    with pytest.raises(EnrollmentRejected, match="not recognised"):
        ledger.redeem_token("not-a-token")


def test_sweep_drops_only_long_dead_tokens(ledger):
    ledger.mint_token("spark-a")
    assert ledger.sweep() == 0
    assert ledger.sweep(now=9e9) == 1


def test_ledger_survives_a_reload(tmp_path):
    first = EnrollmentLedger(tmp_path / "e.json")
    node_id = first.redeem_token(first.mint_token("spark-a"))
    first.record_issue(node_id, public_key_fingerprint="abc", not_after=1.0)
    second = EnrollmentLedger(tmp_path / "e.json")
    assert second.get(node_id).state == NodeState.ACCEPTED.value
    assert second.authorize(node_id)


def test_the_json_import_runs_once_and_a_removal_does_not_undo_it(tmp_path):
    """Keyed on the ``meta`` table, never on "are the tables empty".

    Removing the last node empties them, and an import keyed on emptiness
    would then readmit exactly the node an operator had deliberately removed —
    which for a membership list is the worst of the stores to get wrong.
    """
    import json

    path = tmp_path / "e.json"
    path.write_text(
        json.dumps(
            {
                "nodes": {"node-1": {"node_id": "node-1", "state": "accepted"}},
                "tokens": {},
            }
        )
    )
    assert EnrollmentLedger(path).get("node-1").state == NodeState.ACCEPTED.value

    EnrollmentLedger(path).remove("node-1")

    assert EnrollmentLedger(path).get("node-1") is None


# ── One row at a time ───────────────────────────────────────────────────────
#
# Two ledgers over one database is how these state "somebody else wrote a row
# we have not seen". It is also the only cheap way to observe *which* rows a
# write touched: a write that rewrote the whole ledger from its own working
# copy shows up as the other ledger's node quietly disappearing.


def test_accepting_one_node_leaves_a_node_it_never_saw_alone(tmp_path):
    """One acceptance writes one row.

    The whole-ledger write deleted every row absent from the working copy, so
    admitting a node erased any node enrolled after this ledger last read.
    """
    first = EnrollmentLedger(tmp_path / "e.json")
    second = EnrollmentLedger(tmp_path / "e.json")
    mine = first.redeem_token(first.mint_token("spark-a"))
    theirs = second.redeem_token(second.mint_token("spark-b"))

    first.record_issue(mine, public_key_fingerprint="k", not_after=1.0)

    reloaded = EnrollmentLedger(tmp_path / "e.json")
    assert reloaded.get(mine).state == NodeState.ACCEPTED.value
    assert reloaded.get(theirs) is not None


def test_denying_one_node_leaves_a_node_it_never_saw_alone(tmp_path):
    """Denial is the mutation on the connection path, and it is one row."""
    first = EnrollmentLedger(tmp_path / "e.json")
    second = EnrollmentLedger(tmp_path / "e.json")
    mine = first.redeem_token(first.mint_token("spark-a"))
    theirs = second.redeem_token(second.mint_token("spark-b"))

    first.deny(mine, "operator said so")

    reloaded = EnrollmentLedger(tmp_path / "e.json")
    assert reloaded.get(mine).state == NodeState.DENIED.value
    assert reloaded.get(theirs) is not None


def test_removing_a_node_deletes_that_row_and_no_other(tmp_path):
    """A removal names the node it removes, rather than everything else."""
    first = EnrollmentLedger(tmp_path / "e.json")
    second = EnrollmentLedger(tmp_path / "e.json")
    mine = first.redeem_token(first.mint_token("spark-a"))
    theirs = second.redeem_token(second.mint_token("spark-b"))

    first.remove(mine)

    reloaded = EnrollmentLedger(tmp_path / "e.json")
    assert reloaded.get(mine) is None
    assert reloaded.get(theirs) is not None


def test_a_redemption_stores_the_spent_token_and_the_node_together(ledger, tmp_path):
    """Half a redemption is a token that can be spent a second time."""
    secret = ledger.mint_token("spark-a")
    node_id = ledger.redeem_token(secret)

    reloaded = EnrollmentLedger(tmp_path / "enrollment.json")
    assert reloaded.get(node_id).state == NodeState.PENDING.value
    with pytest.raises(EnrollmentRejected, match="already used"):
        reloaded.redeem_token(secret)


def test_a_certificate_count_is_not_reset_by_a_ledger_that_missed_the_others(tmp_path):
    """``issued`` is the "re-enrolling in a loop" signal, and it is a counter.

    A counter is the one field a narrow write can silently roll back: this
    ledger's copy says zero because it has not read since. Writing one over a
    stored two is the reading that says nothing is wrong.
    """
    first = EnrollmentLedger(tmp_path / "e.json")
    node_id = first.redeem_token(first.mint_token("spark-a"))
    second = EnrollmentLedger(tmp_path / "e.json")
    second.record_issue(node_id, public_key_fingerprint="k", not_after=1.0)
    second.record_issue(node_id, public_key_fingerprint="k", not_after=1.0)

    assert first.record_issue(node_id, public_key_fingerprint="k", not_after=1.0).issued
    assert EnrollmentLedger(tmp_path / "e.json").get(node_id).issued == 3


def test_a_heartbeat_reaches_the_database_with_that_nodes_next_write(tmp_path):
    """Ten-second heartbeats are not ten-second database writes."""
    ledger = EnrollmentLedger(tmp_path / "e.json")
    node_id = ledger.redeem_token(ledger.mint_token("spark-a"))

    ledger.note_seen(node_id)
    seen = ledger.get(node_id).last_seen
    assert seen > 0
    assert EnrollmentLedger(tmp_path / "e.json").get(node_id).last_seen == 0.0

    ledger.record_issue(node_id, public_key_fingerprint="k", not_after=1.0)
    assert EnrollmentLedger(tmp_path / "e.json").get(node_id).last_seen == seen


def test_the_housekeeping_sweep_is_the_write_that_reconciles_the_whole_ledger(tmp_path):
    """The whole-ledger write keeps its semantics: absent from the set, gone.

    That is why nothing on the enrollment or connection path uses it any more.
    Housekeeping is where reconciling the tables with the working copy is the
    job rather than a side effect of saving one node.
    """
    first = EnrollmentLedger(tmp_path / "e.json")
    second = EnrollmentLedger(tmp_path / "e.json")
    theirs = second.redeem_token(second.mint_token("spark-b"))
    first.mint_token("spark-a")

    assert first.sweep(now=9e9) == 1

    reloaded = EnrollmentLedger(tmp_path / "e.json")
    assert reloaded.get(theirs) is None


def test_minting_a_token_deletes_the_tokens_its_sweep_dropped(tmp_path):
    """A token dropped from memory and left in the table comes back on reload."""
    ledger = EnrollmentLedger(tmp_path / "e.json")
    ledger.mint_token("spark-a", ttl=-2 * TOKEN_TTL_SECONDS)
    ledger.mint_token("spark-b")

    reloaded = EnrollmentLedger(tmp_path / "e.json")
    assert reloaded.sweep(now=9e9) == 1


# ── Membership and reimage detection ────────────────────────────────────────


def test_an_unenrolled_node_is_not_authorized(ledger):
    assert not ledger.authorize("never-seen")
    assert "not enrolled" in ledger.authorize("never-seen").reason


def test_a_new_key_for_an_accepted_uuid_denies_the_node(ledger):
    """A reimaged or copied identity is surfaced, never silently trusted."""
    node_id = ledger.redeem_token(ledger.mint_token("spark-a"))
    ledger.record_issue(node_id, public_key_fingerprint="key-one", not_after=1.0)
    verdict = ledger.authorize(node_id, public_key_fingerprint="key-two")
    assert not verdict
    assert "different key" in verdict.reason
    # And it stays denied: the decision is a human's, not the next retry's.
    assert not ledger.authorize(node_id, public_key_fingerprint="key-one")


def test_a_changed_hardware_fingerprint_denies_the_node(ledger):
    node_id = ledger.redeem_token(ledger.mint_token("spark-a"))
    ledger.record_issue(
        node_id,
        public_key_fingerprint="key-one",
        not_after=1.0,
        facts={"hardware_fingerprint": "board-one"},
    )
    verdict = ledger.authorize(
        node_id,
        public_key_fingerprint="key-one",
        facts={"hardware_fingerprint": "board-two"},
    )
    assert not verdict
    assert "reimaged" in verdict.reason


def _enrolled(ledger, **facts):
    node_id = ledger.redeem_token(ledger.mint_token("spark-a"))
    ledger.record_issue(
        node_id, public_key_fingerprint="key-one", not_after=1.0, facts=facts
    )
    return node_id


def _connects(ledger, node_id, **facts):
    return ledger.authorize(node_id, public_key_fingerprint="key-one", facts=facts)


def test_a_reboot_that_moves_the_legacy_print_does_not_deny_the_node(ledger):
    """Seen on a DGX Spark: one more 4 KiB page after a reboot, denied as reimaged.

    The legacy print hashes the memory size; the stable one does not. When
    both are sent only the stable one is compared, so the legacy value moving
    is not a verdict.
    """
    node_id = _enrolled(
        ledger, hardware_fingerprint="legacy-before", stable_fingerprint="stable"
    )
    assert _connects(
        ledger,
        node_id,
        hardware_fingerprint="legacy-after",
        stable_fingerprint="stable",
    )
    assert ledger.get(node_id).state == NodeState.ACCEPTED.value


def test_a_changed_stable_print_still_denies_the_node(ledger):
    node_id = _enrolled(ledger, hardware_fingerprint="l", stable_fingerprint="one")
    verdict = _connects(
        ledger, node_id, hardware_fingerprint="l", stable_fingerprint="two"
    )
    assert not verdict
    assert "reimaged" in verdict.reason


def test_a_node_enrolled_before_the_stable_print_records_it_on_connecting(ledger):
    """Every node in the field enrolled with only the legacy print.

    Its agent update must not deny it — the control node among them, which
    would stop the control plane starting — so the first stable print it sends
    is recorded, and from then on is what it is held to.
    """
    node_id = _enrolled(ledger, hardware_fingerprint="legacy-at-enrolment")
    assert _connects(
        ledger,
        node_id,
        hardware_fingerprint="legacy-after-a-reboot",
        stable_fingerprint="stable",
    )
    assert ledger.get(node_id).stable_fingerprint == "stable"
    assert not _connects(
        ledger,
        node_id,
        hardware_fingerprint="legacy-after-a-reboot",
        stable_fingerprint="something-else",
    )


def test_an_agent_without_the_stable_print_is_held_to_the_legacy_one(ledger):
    """An old agent behind a current control plane: the check it always had."""
    node_id = _enrolled(ledger, hardware_fingerprint="board-one")
    assert _connects(ledger, node_id, hardware_fingerprint="board-one")
    assert not _connects(ledger, node_id, hardware_fingerprint="board-two")


def test_enrolment_records_both_prints(ledger):
    node_id = _enrolled(ledger, hardware_fingerprint="l", stable_fingerprint="s")
    entry = ledger.get(node_id)
    assert (entry.hardware_fingerprint, entry.stable_fingerprint) == ("l", "s")


def test_a_reboot_does_not_deny_the_node(ledger):
    """boot_id changes every reboot, so it must not be an identity check."""
    node_id = ledger.redeem_token(ledger.mint_token("spark-a"))
    ledger.record_issue(
        node_id,
        public_key_fingerprint="key-one",
        not_after=1.0,
        facts={"boot_id": "boot-one", "hardware_fingerprint": "board-one"},
    )
    assert ledger.authorize(
        node_id,
        public_key_fingerprint="key-one",
        facts={"boot_id": "boot-two", "hardware_fingerprint": "board-one"},
    )


def test_removal_and_denial_are_different_actions(ledger):
    node_id = ledger.redeem_token(ledger.mint_token("spark-a"))
    ledger.record_issue(node_id, public_key_fingerprint="k", not_after=1.0)
    ledger.deny(node_id, "operator said so")
    assert ledger.get(node_id).state == NodeState.DENIED.value
    ledger.remove(node_id)
    assert ledger.get(node_id) is None


def test_an_unreadable_ledger_refuses_to_start(tmp_path):
    """Not an empty cluster. §3.3: refuse to start, do not report nothing."""
    from spark_pulse.tools.atomic_json import StateFileError

    path = tmp_path / "e.json"
    path.write_text("{ this is not json")
    with pytest.raises(StateFileError):
        EnrollmentLedger(path)


# ── The node's identity directory ───────────────────────────────────────────


def test_identity_round_trips(tmp_path, ca):
    pair = ident.build_csr()
    issued = ca.issue_node_certificate(pair.csr_pem, "abc-123")
    identity = AgentIdentity(
        directory=tmp_path / "agent",
        node_id="abc-123",
        key_pem=pair.key_pem,
        certificate_pem=issued.certificate_pem,
        trust_bundle_pem=ca.trust_bundle_pem,
        trust_bundle_pin=ca.trust_bundle_pin,
    )
    identity.save()
    loaded = AgentIdentity.load(tmp_path / "agent")
    assert loaded.node_id == "abc-123"
    assert loaded.trust_bundle_pin == ca.trust_bundle_pin
    assert (tmp_path / "agent" / "node.key").stat().st_mode & 0o777 == 0o600


def test_no_identity_is_none_but_half_an_identity_is_an_error(tmp_path):
    """Half an identity is a failed install, not a node that never enrolled."""
    assert AgentIdentity.load(tmp_path / "agent") is None
    (tmp_path / "agent").mkdir()
    (tmp_path / "agent" / "node.crt").write_bytes(b"x")
    with pytest.raises(RuntimeError, match="partial agent identity"):
        AgentIdentity.load(tmp_path / "agent")


def test_destroy_is_the_remove_action(tmp_path, ca):
    pair = ident.build_csr()
    issued = ca.issue_node_certificate(pair.csr_pem, "abc-123")
    identity = AgentIdentity(
        directory=tmp_path / "agent",
        node_id="abc-123",
        key_pem=pair.key_pem,
        certificate_pem=issued.certificate_pem,
        trust_bundle_pem=ca.trust_bundle_pem,
        trust_bundle_pin=ca.trust_bundle_pin,
    )
    identity.save()
    identity.destroy()
    assert AgentIdentity.load(tmp_path / "agent") is None


def test_a_renewal_carrying_a_different_bundle_is_refused(tmp_path, ca):
    """The one thing a pin exists to catch."""

    other = ident.CertificateAuthority.load_or_create(tmp_path / "other")
    pair = ident.build_csr()
    issued = ca.issue_node_certificate(pair.csr_pem, "abc-123")
    identity = AgentIdentity(
        directory=tmp_path / "agent",
        node_id="abc-123",
        key_pem=pair.key_pem,
        certificate_pem=issued.certificate_pem,
        trust_bundle_pem=ca.trust_bundle_pem,
        trust_bundle_pin=ca.trust_bundle_pin,
    )
    identity.save()
    # The check renewal makes before adopting anything. A renewal that arrives
    # carrying a different trust bundle is the one thing a pin exists to
    # catch, and adopting it would delete the protection at exactly the moment
    # it mattered. The agent refuses it; this is the predicate it refuses on.
    assert identity.verify_pin(identity.trust_bundle_pem)
    assert not identity.verify_pin(other.trust_bundle_pem)
    del issued


# ── The versioned print (v2): permanent MACs of physical NICs ────────────────


def test_a_record_with_only_v1_records_v2_when_the_key_is_presented(ledger):
    """Upgrade path: accepted even when v1 has since moved (Podman installed)."""
    node_id = _enrolled(ledger, stable_fingerprint="v1-at-enrolment")
    assert ledger.get(node_id).fingerprint_v2 == ""
    assert _connects(
        ledger,
        node_id,
        stable_fingerprint="v1-after-podman",
        fingerprint_v2="v2-a",
    )
    assert ledger.get(node_id).fingerprint_v2 == "v2-a"
    assert ledger.get(node_id).state == NodeState.ACCEPTED.value
    # From then on v2 alone is compared: v1 moving is not a verdict.
    assert _connects(
        ledger, node_id, stable_fingerprint="v1-moved-again", fingerprint_v2="v2-a"
    )


def test_v2_is_not_recorded_on_a_session_with_the_wrong_key(ledger):
    node_id = _enrolled(ledger, stable_fingerprint="v1")
    verdict = ledger.authorize(
        node_id,
        public_key_fingerprint="key-two",
        facts={"stable_fingerprint": "v1", "fingerprint_v2": "v2-a"},
    )
    assert not verdict
    assert ledger.get(node_id).fingerprint_v2 == ""


def test_a_v2_mismatch_denies_the_node_for_a_human(ledger):
    node_id = _enrolled(ledger, stable_fingerprint="v1", fingerprint_v2="v2-a")
    verdict = _connects(ledger, node_id, stable_fingerprint="v1", fingerprint_v2="v2-b")
    assert not verdict
    assert "reimaged" in verdict.reason
    entry = ledger.get(node_id)
    assert entry.state == NodeState.DENIED.value
    assert "reimaged" in entry.denied_reason


def test_an_agent_without_v2_is_still_judged_on_v1(ledger):
    node_id = _enrolled(ledger, stable_fingerprint="v1", fingerprint_v2="v2-a")
    assert _connects(ledger, node_id, stable_fingerprint="v1")
    assert not _connects(ledger, node_id, stable_fingerprint="other")


def test_enrolment_records_v2_and_keeps_v1_for_a_rollback(ledger):
    node_id = _enrolled(ledger, stable_fingerprint="s", fingerprint_v2="m")
    entry = ledger.get(node_id)
    assert (entry.stable_fingerprint, entry.fingerprint_v2) == ("s", "m")


def test_a_stored_record_without_the_v2_field_loads():
    from spark_pulse.agent.enrollment import LedgerEntry

    entry = LedgerEntry.from_dict(
        {"node_id": "n", "stable_fingerprint": "s", "unknown_future_field": 1}
    )
    assert entry.fingerprint_v2 == ""
    assert entry.stable_fingerprint == "s"


def _keyless(ledger, **facts):
    """A record from before keys were kept: nothing to vouch for a session."""
    node_id = ledger.redeem_token(ledger.mint_token("spark-a"))
    ledger.record_issue(node_id, public_key_fingerprint="", not_after=1.0, facts=facts)
    return node_id


def test_a_keyless_record_does_not_adopt_v2_over_a_moved_v1(ledger):
    """No key to vouch for the session, so v1 is still the judge: a reimaged
    machine behind an old record must not be let in by sending any v2."""
    node_id = _keyless(ledger, stable_fingerprint="v1")
    verdict = ledger.authorize(
        node_id, facts={"stable_fingerprint": "other", "fingerprint_v2": "v2-a"}
    )
    assert not verdict
    assert "reimaged" in verdict.reason
    assert ledger.get(node_id).fingerprint_v2 == ""


def test_a_keyless_record_adopts_v2_once_v1_matches(ledger):
    node_id = _keyless(ledger, stable_fingerprint="v1")
    assert ledger.authorize(
        node_id, facts={"stable_fingerprint": "v1", "fingerprint_v2": "v2-a"}
    )
    assert ledger.get(node_id).fingerprint_v2 == "v2-a"


def test_a_session_presenting_no_key_is_judged_on_v1(ledger):
    node_id = _enrolled(ledger, stable_fingerprint="v1")
    verdict = ledger.authorize(
        node_id, facts={"stable_fingerprint": "other", "fingerprint_v2": "v2-a"}
    )
    assert not verdict
    assert ledger.get(node_id).fingerprint_v2 == ""


# ── Endpoints in the identity (#281) ────────────────────────────────────────


def test_control_endpoints_round_trip_and_an_old_identity_has_none(tmp_path, ca):
    pair = ident.build_csr()
    issued = ca.issue_node_certificate(pair.csr_pem, "abc")
    identity = AgentIdentity(
        directory=tmp_path / "agent",
        node_id="abc",
        key_pem=pair.key_pem,
        certificate_pem=issued.certificate_pem,
        trust_bundle_pem=ca.trust_bundle_pem,
        trust_bundle_pin=ca.trust_bundle_pin,
        control_endpoints=["a:8110", "b:8110"],
    )
    identity.save()
    assert AgentIdentity.load(tmp_path / "agent").control_endpoints == [
        "a:8110",
        "b:8110",
    ]
    meta = tmp_path / "agent" / "identity.json"
    import json

    data = json.loads(meta.read_text())
    del data["control_endpoints"]
    meta.write_text(json.dumps(data))
    assert AgentIdentity.load(tmp_path / "agent").control_endpoints == []


# ── The shared CA (#283) ────────────────────────────────────────────────────


@pytest.fixture
def cluster_key(tmp_path, monkeypatch):
    from spark_pulse import cluster

    path = cluster.generate_key_file(tmp_path / "cluster.key")
    monkeypatch.setenv(cluster.CLUSTER_KEY_FILE_ENV, str(path))
    return path


def _rows(table):
    from spark_pulse import db

    with db.session_scope() as session:
        return session.query(table).count()


def test_subkeys_differ_per_purpose_and_never_equal_the_key(cluster_key):
    from spark_pulse import cluster

    keys = {p: cluster.subkey(p) for p in cluster.PURPOSES}
    assert len(set(keys.values())) == len(cluster.PURPOSES)
    assert cluster.cluster_key() not in keys.values()
    assert cluster.subkey("ca-seal") == cluster.subkey("ca-seal")
    with pytest.raises(ValueError):
        cluster.subkey("made-up")


def test_a_sealed_value_is_bound_to_its_purpose_and_row(cluster_key):
    from spark_pulse import cluster

    sealed = cluster.seal("ca-seal", b"secret", b"row-1")
    assert cluster.unseal("ca-seal", sealed, b"row-1") == b"secret"
    with pytest.raises(cluster.SealError):
        cluster.unseal("ca-seal", sealed, b"row-2")
    with pytest.raises(cluster.SealError):
        cluster.unseal("config-secrets", sealed, b"row-1")


def test_generating_a_key_refuses_to_overwrite_and_is_private(tmp_path):
    from spark_pulse import cluster

    path = cluster.generate_key_file(tmp_path / "k")
    assert path.stat().st_mode & 0o777 == 0o600
    with pytest.raises(FileExistsError):
        cluster.generate_key_file(path)
    cluster.generate_key_file(path, force=True)


def test_ha_mode_needs_postgres_and_a_key(cluster_key, monkeypatch):
    from spark_pulse import cluster

    # Whatever database the suite runs on, say which one this is.
    monkeypatch.setattr("spark_pulse.db.database_url", lambda: "sqlite:////tmp/x.db")
    assert not cluster.ha_mode()
    monkeypatch.setattr(
        "spark_pulse.db.database_url", lambda: "postgresql+psycopg://u@h/db"
    )
    assert cluster.ha_mode()
    monkeypatch.delenv(cluster.CLUSTER_KEY_FILE_ENV)
    assert not cluster.ha_mode()


def test_the_key_is_validated_once_per_content(cluster_key, monkeypatch):
    from spark_pulse import cluster

    decoded = []
    real = cluster.base64.b64decode
    monkeypatch.setattr(
        cluster.base64, "b64decode", lambda *a, **k: decoded.append(1) or real(*a, **k)
    )
    first = cluster.cluster_key()
    assert cluster.cluster_key() == first
    assert len(decoded) == 1


def test_an_in_place_rewrite_with_the_same_mtime_is_picked_up(cluster_key):
    import os

    from spark_pulse import cluster

    first = cluster.cluster_key()
    stamp = cluster_key.stat()
    other = cluster.base64.b64encode(bytes(range(32))) + b"\n"
    assert len(other) == stamp.st_size
    with open(cluster_key, "r+b") as handle:  # same inode, same size
        handle.write(other)
    os.utime(cluster_key, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    assert cluster_key.stat().st_mtime_ns == stamp.st_mtime_ns
    assert cluster.cluster_key() == bytes(range(32)) != first


def test_a_replaced_key_file_is_picked_up(cluster_key):
    from spark_pulse import cluster

    first = cluster.cluster_key()
    cluster.generate_key_file(cluster_key, force=True)
    second = cluster.cluster_key()
    assert second != first and len(second) == cluster.KEY_BYTES


def test_a_key_file_that_vanishes_after_being_cached_still_raises(
    cluster_key, monkeypatch
):
    from spark_pulse import cluster

    monkeypatch.setattr(cluster, "postgres_configured", lambda: True)
    cluster.ha_key()
    cluster_key.unlink()
    with pytest.raises(cluster.ClusterKeyError, match="cannot read"):
        cluster.ha_key()
    with pytest.raises(cluster.ClusterKeyError, match="cannot read"):
        cluster.ha_mode()
    # Reporting sites ask for the path only and never raise.
    assert cluster.ha_configured()


def test_a_key_made_malformed_after_being_cached_raises(cluster_key):
    from spark_pulse import cluster

    cluster.cluster_key()
    cluster_key.write_text("not a key at all, and longer than before\n")
    with pytest.raises(cluster.ClusterKeyError, match="not base64|decodes to"):
        cluster.cluster_key()


def test_the_permission_warning_is_once_per_file_version(cluster_key, caplog):
    import logging

    from spark_pulse import cluster

    cluster_key.chmod(0o644)
    with caplog.at_level(logging.WARNING):
        cluster.cluster_key()
        cluster.cluster_key()
        cluster.generate_key_file(cluster_key, force=True)  # a new version
        cluster_key.chmod(0o644)
        cluster.cluster_key()
    assert sum("readable by" in r.message for r in caplog.records) == 2


def test_a_chmod_after_caching_is_warned_about(cluster_key, caplog):
    import logging

    from spark_pulse import cluster

    cluster.cluster_key()
    assert not caplog.records
    cluster_key.chmod(0o644)
    with caplog.at_level(logging.WARNING):
        cluster.cluster_key()
        cluster.cluster_key()
    assert sum("readable by" in r.message for r in caplog.records) == 1


def test_the_colocated_default_keeps_its_files_and_creates_no_rows(tmp_path):
    from spark_pulse.agent import ca_store

    store = ca_store.store_for(tmp_path / "ca")
    assert isinstance(store, ca_store.FileStore)
    store.load_or_create()
    assert (tmp_path / "ca" / "ca.key").exists()
    assert _rows(ca_store.CaRow) == 0
    assert _rows(ca_store.IssuedCertificateRow) == 0


def test_two_stores_over_one_database_share_one_ca(tmp_path, cluster_key):
    from spark_pulse.agent import ca_store

    a = ca_store.DbStore(tmp_path / "a" / "ca").load_or_create()
    b = ca_store.DbStore(tmp_path / "b" / "ca").load_or_create()
    assert a.trust_bundle_pem == b.trust_bundle_pem
    assert a.cluster_id == b.cluster_id
    assert _rows(ca_store.CaRow) == 1
    # A certificate issued through A verifies under B's bundle, and the
    # issuance is recorded sealed.
    pair = ident.build_csr()
    issued = a.issue_node_certificate(pair.csr_pem, "node-1")
    a.record(issued, "node-1")
    cert = x509.load_pem_x509_certificate(issued.certificate_pem)
    cert.verify_directly_issued_by(x509.load_pem_x509_certificate(b.trust_bundle_pem))
    assert _rows(ca_store.IssuedCertificateRow) == 1
    serial = format(cert.serial_number, "x")
    meta = ca_store.DbStore(key=None).issued(serial)
    assert meta["node_id"] == "node-1"


def test_a_database_dump_without_the_key_cannot_sign(tmp_path, cluster_key):
    from spark_pulse import cluster, db
    from spark_pulse.agent import ca_store

    ca_store.DbStore().load_or_create()
    with db.session_scope() as session:
        row = session.get(ca_store.CaRow, "ca")
        assert "PRIVATE KEY" not in row.key_sealed
        assert "PRIVATE KEY" not in row.cert_pem
    other = tmp_path / "other.key"
    cluster.generate_key_file(other)
    with pytest.raises(cluster.SealError):
        ca_store.DbStore(key=_key(other)).load_or_create()


def _key(path):
    import base64

    return base64.b64decode(path.read_text().strip())


def test_a_wrong_key_refuses_to_start(tmp_path, cluster_key, monkeypatch):
    from spark_pulse import cluster
    from spark_pulse.agent import ca_store

    ca_store.DbStore().load_or_create()
    other = cluster.generate_key_file(tmp_path / "other.key")
    monkeypatch.setenv(cluster.CLUSTER_KEY_FILE_ENV, str(other))
    with pytest.raises(cluster.ClusterKeyError):
        ca_store.DbStore().load_or_create()


def test_a_tampered_sealed_row_is_refused(cluster_key):
    from spark_pulse import cluster, db
    from spark_pulse.agent import ca_store

    ca_store.DbStore().load_or_create()
    with db.session_scope() as session:
        row = session.get(ca_store.CaRow, "ca")
        head, nonce, body = row.key_sealed.split(".")
        flipped = ("A" if body[0] != "A" else "B") + body[1:]
        row.key_sealed = ".".join((head, nonce, flipped))
    with pytest.raises(cluster.SealError):
        ca_store.DbStore().load_or_create()


def test_a_swapped_certificate_on_the_row_is_refused(tmp_path, cluster_key):
    from spark_pulse import cluster, db
    from spark_pulse.agent import ca_store

    ca_store.DbStore().load_or_create()
    other = ident.CertificateAuthority.load_or_create(tmp_path / "elsewhere")
    with db.session_scope() as session:
        session.get(ca_store.CaRow, "ca").cert_pem = other.certificate_pem.decode()
    with pytest.raises(cluster.SealError):
        ca_store.DbStore().load_or_create()


def test_the_file_ca_is_adopted_once_and_not_again_after_a_row_is_deleted(
    tmp_path, cluster_key
):
    from spark_pulse import db
    from spark_pulse.agent import ca_store

    original = ident.CertificateAuthority.load_or_create(tmp_path / "agent" / "ca")
    # A database start beside an unadopted file CA refuses to mint another.
    with pytest.raises(ca_store.UnadoptedCaError):
        ca_store.DbStore(tmp_path / "agent" / "ca").load_or_create()

    assert ca_store.adopt_file_ca(tmp_path / "agent" / "ca") is True
    adopted = ca_store.DbStore(tmp_path / "agent" / "ca").load_or_create()
    assert adopted.trust_bundle_pem == original.trust_bundle_pem

    assert ca_store.adopt_file_ca(tmp_path / "agent" / "ca") is False
    with db.session_scope() as session:
        session.delete(session.get(ca_store.CaRow, "ca"))
    assert ca_store.adopt_file_ca(tmp_path / "agent" / "ca") is False
    assert _rows(ca_store.CaRow) == 0
    # A vanished row is not a reason to mint a CA that orphans every node.
    with pytest.raises(ca_store.CaMissingError):
        ca_store.DbStore(tmp_path / "agent" / "ca").load_or_create()
    assert _rows(ca_store.CaRow) == 0


def test_adopting_refuses_over_a_different_ca(tmp_path, cluster_key):
    from spark_pulse.agent import ca_store

    ca_store.DbStore().load_or_create()
    ident.CertificateAuthority.load_or_create(tmp_path / "agent" / "ca")
    with pytest.raises(ca_store.AdoptRefused):
        ca_store.adopt_file_ca(tmp_path / "agent" / "ca")


def test_a_database_holding_a_ca_without_a_key_is_refused(
    tmp_path, cluster_key, monkeypatch
):
    from spark_pulse import cluster
    from spark_pulse.agent import ca_store

    ca_store.DbStore().load_or_create()
    monkeypatch.delenv(cluster.CLUSTER_KEY_FILE_ENV)
    monkeypatch.setattr(cluster, "postgres_configured", lambda: True)
    with pytest.raises(cluster.ClusterKeyMissing):
        ca_store.store_for(tmp_path / "ca")


def test_issuing_does_not_record_and_recording_is_its_own_step(tmp_path, cluster_key):
    from spark_pulse.agent import ca_store

    ca = ca_store.DbStore().load_or_create()
    pair = ident.build_csr()
    issued = ca.issue_node_certificate(pair.csr_pem, "node-1")
    assert _rows(ca_store.IssuedCertificateRow) == 0
    ca.record(issued, "node-1")
    assert _rows(ca_store.IssuedCertificateRow) == 1


def test_issuance_rows_past_expiry_and_retention_are_pruned_on_write(
    tmp_path, cluster_key
):
    from spark_pulse import db
    from spark_pulse.agent import ca_store

    ca = ca_store.DbStore().load_or_create()
    pair = ident.build_csr()
    old = ca.issue_node_certificate(pair.csr_pem, "old")
    ca.record(old, "old")
    with db.session_scope() as session:
        row = session.query(ca_store.IssuedCertificateRow).one()
        row.not_after = 1.0  # long expired
    fresh = ca.issue_node_certificate(pair.csr_pem, "new")
    ca.record(fresh, "new")
    with db.session_scope() as session:
        assert [r.node_id for r in session.query(ca_store.IssuedCertificateRow)] == [
            "new"
        ]


def test_forcing_a_new_key_replaces_it_atomically_and_leaves_no_temp(tmp_path):
    import os

    from spark_pulse import cluster

    path = cluster.generate_key_file(tmp_path / "k")
    before = path.read_text()
    cluster.generate_key_file(path, force=True)
    assert path.read_text() != before
    assert path.stat().st_mode & 0o777 == 0o600
    assert os.listdir(tmp_path) == ["k"]


def test_recording_an_issuance_twice_is_a_success(cluster_key):
    from spark_pulse.agent import ca_store

    ca = ca_store.DbStore().load_or_create()
    issued = ca.issue_node_certificate(ident.build_csr().csr_pem, "node-1")
    ca.record(issued, "node-1")
    ca.record(issued, "node-1")
    assert _rows(ca_store.IssuedCertificateRow) == 1


def test_adoption_that_loses_a_race_reads_what_the_winner_wrote(
    tmp_path, cluster_key, monkeypatch
):
    from sqlalchemy.exc import IntegrityError

    from spark_pulse.agent import ca_store

    original = ident.CertificateAuthority.load_or_create(tmp_path / "agent" / "ca")

    def lost(*args, **kwargs):
        # The other replica's adoption lands first.
        raise IntegrityError("insert", {}, Exception("duplicate key"))

    # Same CA won: already adopted.
    winner = ca_store.DbStore(tmp_path / "agent" / "ca")
    cert_pem, sealed = winner._seal_key(original)
    from spark_pulse import db

    with db.session_scope() as session:
        session.add(ca_store.CaRow(name="ca", cert_pem=cert_pem, key_sealed=sealed))
    monkeypatch.setattr(ca_store, "_adopt_once", lost)
    assert ca_store.adopt_file_ca(tmp_path / "agent" / "ca") is False

    # A different CA won: refused.
    with db.session_scope() as session:
        session.get(ca_store.CaRow, "ca").cert_pem = "someone else's"
    with pytest.raises(ca_store.AdoptRefused):
        ca_store.adopt_file_ca(tmp_path / "agent" / "ca")


def test_a_key_others_can_read_is_warned_about(tmp_path, cluster_key, caplog):
    import logging

    from spark_pulse import cluster

    cluster._cache.clear()
    cluster_key.chmod(0o644)
    assert "readable by its group or others" in cluster.key_permission_warning()
    with caplog.at_level(logging.WARNING):
        cluster.cluster_key()
        cluster.cluster_key()
    assert sum("readable by" in r.message for r in caplog.records) == 1
    cluster_key.chmod(0o600)
    assert cluster.key_permission_warning() is None


# ── Join tokens and the awaiting state (#282) ───────────────────────────────


def test_a_join_token_redeems_to_awaiting_and_a_preapproved_one_to_pending(ledger):
    """Redemption alone is never admission: ``record_issue`` is what accepts a
    node, and it leaves an awaiting one awaiting."""
    secret = ledger.mint_token("lab", join=True)
    node_id = ledger.redeem_token(secret)
    assert ledger.get(node_id).state == NodeState.AWAITING_APPROVAL.value

    pre = ledger.mint_token("pre", join=True, preapproved=True)
    pre_id = ledger.redeem_token(pre)
    assert ledger.get(pre_id).state == NodeState.PENDING.value
    ledger.record_issue(pre_id, public_key_fingerprint="k", not_after=1.0)
    assert ledger.get(pre_id).state == NodeState.ACCEPTED.value

    ledger.record_issue(node_id, public_key_fingerprint="k2", not_after=1.0)
    assert ledger.get(node_id).state == NodeState.AWAITING_APPROVAL.value


def test_an_awaiting_node_is_refused_with_a_reason_until_admitted(ledger):
    node_id = ledger.redeem_token(ledger.mint_token("lab", join=True))
    ledger.record_issue(node_id, public_key_fingerprint="k", not_after=1.0)
    verdict = ledger.authorize(node_id, public_key_fingerprint="k")
    assert not verdict
    assert "awaiting approval" in verdict.reason
    assert [e.node_id for e in ledger.awaiting()] == [node_id]

    ledger.admit(node_id)
    assert ledger.authorize(node_id, public_key_fingerprint="k")
    assert ledger.awaiting() == []


def test_admit_only_takes_an_awaiting_node(ledger):
    with pytest.raises(KeyError):
        ledger.admit("nobody")
    node_id = ledger.redeem_token(ledger.mint_token("lab", join=True))
    ledger.deny(node_id, "no")
    with pytest.raises(ValueError, match="denied"):
        ledger.admit(node_id)


def test_a_join_token_is_single_use_and_expires(ledger):
    secret = ledger.mint_token("lab", join=True, ttl=10)
    ledger.redeem_token(secret)
    with pytest.raises(EnrollmentRejected, match="already used"):
        ledger.redeem_token(secret)
    late = ledger.mint_token("late", join=True, ttl=10)
    with pytest.raises(EnrollmentRejected, match="expired"):
        ledger.redeem_token(late, now=10**12)


def test_only_the_hash_of_a_join_token_is_stored_and_the_flags_survive(ledger):
    secret = ledger.mint_token("lab", join=True, preapproved=True)
    grant = ledger.token_for(secret)
    assert grant.token_hash == hashlib.sha256(secret.encode()).hexdigest()
    assert secret not in str(grant.to_dict())
    assert grant.preapproved and grant.join
    reloaded = EnrollmentLedger(ledger.path)
    assert reloaded.token_for(secret).preapproved is True
    assert reloaded.live_tokens() == 1


def test_a_reimaged_node_is_denied_whatever_state_it_joined_in(ledger):
    node_id = ledger.redeem_token(ledger.mint_token("lab", join=True))
    ledger.record_issue(
        node_id,
        public_key_fingerprint="k",
        not_after=1.0,
        facts={"fingerprint_v2": "machine-a"},
    )
    ledger.admit(node_id)
    assert ledger.authorize(
        node_id, public_key_fingerprint="k", facts={"fingerprint_v2": "machine-a"}
    )
    assert not ledger.authorize(
        node_id, public_key_fingerprint="k", facts={"fingerprint_v2": "machine-b"}
    )
    assert ledger.get(node_id).state == NodeState.DENIED.value
