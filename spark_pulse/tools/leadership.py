"""Which control-plane process owns the agent hub and every singleton loop (#284).

Several processes on one database (replicas, or ``--workers N`` by accident)
must not all hold agent streams and run the reconciler, the samplers and the
sweeps: they would fight and double-act. One process holds a **lease** and is
the leader; the others stand by.

**The lease is a row** (``control_lease``: name, holder, url, term,
expires_at). Acquiring and renewing are single conditional ``UPDATE``\\ s in one
transaction, built with SQLAlchemy expressions so the same code runs on SQLite
and PostgreSQL, and every comparison is on the *database's* clock: a replica
never computes an ``expires_at`` from its own wall clock, so clocks that
disagree between machines cannot make two leaders.

* The **term** is the fencing epoch the hub sends. It is
  ``greatest(row.term, floor) + 1`` on a change of holder and after a lapse,
  and a renewal keeps it, unless the floor (what an agent's
  ``Hello.known_epoch`` reported, bounded by ``control_state.check_floor``)
  is above it, which raises it. A rolled-back row therefore recovers through
  the floor rather than handing out a term an agent has already obeyed.
* The **holder id** is unique per process (host, pid, a random nonce), so a
  fresh process never renews as an old holder: its term always bumps.
* **Self-fencing** is by a local ``CLOCK_BOOTTIME`` reading taken *before* the
  last successful renew was sent, so a suspend or a VM freeze counts. Past
  ``fence_after`` (10 s of a 15 s TTL) the process stops believing it leads:
  ``is_leader()`` is false, the loops stop and the agent streams close. It then
  keeps trying as a candidate. A graceful shutdown releases the lease.
* **Loops** register with :func:`register_loop`; the lease holder starts them
  on acquiring and stops them on losing. :func:`registered_loops` lets a test
  fail any loop started outside a held lease.
* **The fence on writes** (:func:`fence`, #315) checks the stored term inside
  the *same transaction* as a deployment-record write, with a row lock on
  PostgreSQL, so a leader that paused past its TTL cannot commit one after a
  new leader took over. It does nothing unless this process holds a lease in
  HA mode.

Outside HA (``cluster.ha_mode()`` false) the lease only keeps a second process
off the same database: it is taken once at start (waiting out a holder that
crashed), renewed by the same thread, and never self-fences, never fences a
write and never reads the row on the hot path. Unknown is never "I am leader"
in HA: a process that cannot read the lease is not the leader.

Real-only, like every module that touches the database: it is imported by name
and appears in neither tools ``__init__`` list.
"""

from __future__ import annotations

import hashlib
import logging
import os
import secrets
import socket
import threading
import time
from dataclasses import dataclass
from typing import Callable, Iterable
from urllib.parse import urlparse

from sqlalchemy import (
    BigInteger,
    Float,
    Integer,
    String,
    case,
    cast,
    extract,
    func,
    insert,
    literal,
    select,
    update,
)
from sqlalchemy import event, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, Session, mapped_column

from spark_pulse import cluster, db
from spark_pulse.agent.leadership import (
    LeadershipError,
    NotLeader,
    NotLeaderInfo,
    WriteContended,
)
from spark_pulse.db import Base

from spark_pulse.tools.redaction import failure_line

logger = logging.getLogger(__name__)

__all__ = [
    "ADVERTISE_URL_ENV",
    "ControlLease",
    "LeaseHeldElsewhere",
    "Leadership",
    "LeadershipError",
    "NotLeader",
    "WriteContended",
    "current",
    "fence",
    "install",
    "is_leader",
    "new_holder_id",
    "register_loop",
    "registered_loops",
    "registered_loop_names",
    "role",
    "uninstall",
]

ADVERTISE_URL_ENV = "SPARK_PULSE_ADVERTISE_URL"

LEASE_NAME = "control"
TTL_SECONDS = 15.0
RENEW_INTERVAL_SECONDS = 3.0
#: The local clock passes this since the last successful renew was *sent*, and
#: the process stops believing it leads. Below the TTL, so it stops before a
#: standby can take over.
FENCE_AFTER_SECONDS = 10.0
#: After a gain sequence fails, how long this process stays out of the running.
GAIN_RETRY_SECONDS = 30.0

_EPOCH_JULIAN = 2440587.5


#: How long a fenced writer waits for the share lock on the lease row.
WRITER_LOCK_TIMEOUT_MS = 1000


class LeaseUnreadable(RuntimeError):
    """The lease could not be read for a reason that may pass (a dropped
    connection, a restart). Not a reason to run without a lease."""


def _lease_table_missing(exc: BaseException) -> bool:
    """The lease is unreadable *for good*: its table is not there (an
    unmigrated or older schema)."""
    text_ = str(exc).lower()
    return any(
        marker in text_
        for marker in ("no such table", "does not exist", "undefined table")
    )


class LeaseHeldElsewhere(RuntimeError):
    """Another live process holds the lease on this database."""

    def __init__(self, holder: str, url: str, term: int):
        self.holder = holder
        self.url = url
        self.term = term
        where = f" ({url})" if url else ""
        super().__init__(
            f"another control plane process, {holder}{where}, holds the "
            f"leader lease (term {term}) on this database. Two processes on "
            "one database would fight over the agent streams and every "
            "background loop; stop the other one, or run replicas on "
            "PostgreSQL with a cluster key."
        )


# ── The table ────────────────────────────────────────────────────────────────


class ControlLease(Base):
    """The one row naming the leader. ``expires_at`` is epoch seconds on the
    *database's* clock."""

    __tablename__ = "control_lease"

    name: Mapped[str] = mapped_column(String(64), primary_key=True)
    holder: Mapped[str] = mapped_column(String(255), default="")
    url: Mapped[str] = mapped_column(String(512), default="")
    term: Mapped[int] = mapped_column(BigInteger, default=0)
    expires_at: Mapped[float] = mapped_column(Float, default=0.0)
    #: The holder's agent session port, so a standby can name the leader's
    #: agent address (its own port is not the leader's).
    agent_port: Mapped[int] = mapped_column(Integer, default=0)


_T = ControlLease.__table__


def _db_now(session: Session):
    """The database's clock, as epoch seconds, built per dialect."""
    if session.get_bind().dialect.name == "sqlite":
        return (func.julianday("now") - _EPOCH_JULIAN) * 86400.0
    # clock_timestamp(), not now(): now() is the transaction's *start*, and a
    # fenced writer's transaction can be long.
    return cast(extract("epoch", func.clock_timestamp()), Float)


def process_identity() -> str:
    """Names this process *start*: boot id and process start time.

    A pid is reused (a container's is always 1), so host and pid alone cannot
    say whether a lease holder is an earlier incarnation of this very process.
    The boot id changes on every reboot and the start time on every exec.
    """
    boot = ""
    started = ""
    try:
        with open("/proc/sys/kernel/random/boot_id") as handle:
            boot = handle.read().strip()
    except OSError:
        pass
    try:
        with open("/proc/self/stat") as handle:
            # Field 22 (after the parenthesised command name): start time.
            started = handle.read().rsplit(")", 1)[1].split()[19]
    except (OSError, IndexError):
        started = _IMPORTED_AT
    return hashlib.sha256(f"{boot}/{started}".encode()).hexdigest()[:10]


_IMPORTED_AT = repr(time.time())


def _timeout_statements(dialect: str, fence_after: float) -> list[str]:
    """Bound one renew's database work below the self-fence window.

    A renew that hangs on a lock or a stalled server would otherwise outlast
    ``fence_after`` and keep the thread from ever seeing its own answer.
    PostgreSQL: ``SET LOCAL`` timeouts of half the window, scoped to the
    transaction. SQLite already waits at most its connection's busy timeout.
    """
    if dialect != "postgresql":
        return []
    millis = max(100, int(fence_after * 1000 / 2))
    return [
        f"SET LOCAL statement_timeout = {millis}",
        f"SET LOCAL lock_timeout = {millis}",
    ]


def new_holder_id() -> str:
    """Unique per process: host, pid, the process-start identity and a nonce.
    Everything but the nonce identifies the process; the nonce, the lease."""
    return (
        f"{socket.gethostname()}:{os.getpid()}:{process_identity()}:"
        f"{secrets.token_hex(4)}"
    )


def _boottime() -> float:
    """A monotonic clock that keeps counting through suspend and VM freezes."""
    clock = getattr(time, "CLOCK_BOOTTIME", None)
    if clock is not None:
        try:
            return time.clock_gettime(clock)
        except OSError:  # pragma: no cover - platform without it
            pass
    return time.monotonic()


@dataclass(frozen=True)
class _Attempt:
    held: bool
    term: int = 0
    holder: str = ""
    url: str = ""
    agent_port: int = 0


# ── The lease ────────────────────────────────────────────────────────────────


class Leadership:
    """One process's claim on the lease, and what follows from holding it."""

    def __init__(
        self,
        *,
        holder: str | None = None,
        url: str = "",
        ha: bool | None = None,
        name: str = LEASE_NAME,
        ttl: float = TTL_SECONDS,
        renew_interval: float = RENEW_INTERVAL_SECONDS,
        fence_after: float = FENCE_AFTER_SECONDS,
        clock: Callable[[], float] | None = None,
        prepare: Callable[[int], None] | None = None,
        before_ready: Callable[[], None] | None = None,
        settle: "Callable[[], object] | Iterable[Callable[[], object]] | None" = None,
        on_term: Callable[[int], None] | None = None,
        on_lose: Callable[[], None] | None = None,
        background_gain: bool | None = None,
    ):
        self.holder = holder or new_holder_id()
        self.url = url
        self.ha = cluster.ha_mode() if ha is None else ha
        self.name = name
        self.ttl = ttl
        self.renew_interval = renew_interval
        self.fence_after = fence_after
        self._clock = clock or _boottime
        #: Steps on acquiring, in order: ``prepare(term)`` (migrate, reload the
        #: ledger, give the hub its epoch) runs before anything is accepted;
        #: ``settle()`` (recovery, scheduled deploys) runs after, then the
        #: registered loops start.
        self._before_ready = before_ready
        self._prepare = prepare
        if settle is None:
            self._settle_steps: list[Callable[[], object]] = []
        elif callable(settle):
            self._settle_steps = [settle]
        else:
            self._settle_steps = list(settle)
        self._on_term = on_term
        self._on_lose = on_lose
        #: In HA the post-acquire work runs on its own thread so a long
        #: recovery pass cannot stall the renewals.
        self._background_gain = True if background_gain is None else background_gain
        self._lock = threading.RLock()
        self._holds = False
        self._ready = False
        self._term = 0
        self._renewed_at = float("-inf")
        self._floor = 0
        self._observed = _Attempt(False)
        self._agent_port = 0
        self._retry_at = float("-inf")
        self._logged_terms: set[int] = set()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._gain_thread: threading.Thread | None = None
        self._gain_generation = 0
        self._started_loops: list[str] = []
        #: Leaderships a record write found deposed, for the lease thread to
        #: finish (stop the loops) outside any lock.
        self._pending_lost: list[tuple[bool, list[str]]] = []
        self._prepare_error = ""
        #: Set by a self-fence: the next renew of our own row is a new
        #: acquisition and raises the term by one.
        self._bump = False
        self._unleased = False
        self._autorun = False
        self._stopped = False
        self._last_error: BaseException | None = None
        self._prepared = threading.Event()
        #: Set once a gain's post-acquire work (settle steps, loops) is done.
        self._settled = threading.Event()
        #: HA: the process's agent runtime must be up before this process
        #: goes ready (its settle pass and the hub need it). Born set;
        #: :meth:`hold_for_runtime` clears it for the HA start-up order.
        self._runtime_started = threading.Event()
        self._runtime_started.set()

    # ── What the rest of the process asks ────────────────────────────────

    def is_leader(self) -> bool:
        """Whether this process may act as the leader right now.

        Memory only: the lease row is never read here. In HA it is false once
        the local clock says the last successful renew is older than
        ``fence_after`` (suspend and freezes count), and until the gain
        sequence has finished.
        """
        if not self._ready:
            return False
        if self.ha and self._clock() - self._renewed_at >= self.fence_after:
            return False
        return True

    @property
    def term(self) -> int:
        return self._term if self._holds else 0

    @property
    def term_seen(self) -> int:
        return max(self._term, self._observed.term)

    def role(self) -> str:
        return "leader" if self.is_leader() else "standby"

    def holds(self) -> bool:
        """Whether this process holds the lease row (not whether it is ready)."""
        with self._lock:
            return self._holds

    def set_agent_port(self, port: int) -> None:
        """Publish this process's agent session port with the lease row.

        Known only once the agent server has bound, which in HA is after the
        lease was taken: the row is updated now (best effort) and every later
        renewal carries it, so a standby's ``NotLeader`` names the leader's
        own port rather than the standby's.
        """
        self._agent_port = int(port)
        if not self.holds():
            return
        try:
            with db.session_scope() as session:
                session.execute(
                    update(_T)
                    .where(_T.c.name == self.name, _T.c.holder == self.holder)
                    .values(agent_port=self._agent_port)
                )
        except Exception as exc:  # the next renewal carries it
            logger.debug("could not publish the agent port yet: %s", exc)

    def leader_hint(self) -> dict:
        """Who leads, as far as this process knows (never read from the database)."""
        seen = self._observed
        return {"leader": seen.url, "holder": seen.holder, "term": self.term_seen}

    def holder_summary(self) -> dict:
        """What ``/api/settings`` reports about the lease."""
        seen = self._observed
        mine = self.is_leader()
        return {
            "mode": "ha" if self.ha else "single",
            "role": self.role(),
            "holder": self.holder if mine else seen.holder,
            "url": self.url if mine else seen.url,
            "term": self._term if mine else seen.term,
            "this_replica": self.holder,
            "error": self._prepare_error,
        }

    def raise_floor(self, floor: int) -> int:
        """An agent knows a higher epoch than this lease's term: lift it.

        Renews at once with the floor, so the term the hub sends moves above
        ``floor`` before the next command. Does database work, so it is called
        off the event loop (the servicer reaches it through the hub's
        ``raise_term`` in ``asyncio.to_thread``). It returns the new term and
        does **not** call ``on_term``: the hub that asked sets its own epoch
        from the return value, so nothing re-enters the hub. Raises
        ``TermFloorRefused`` for a floor too far above the term to be believed.
        """
        from spark_pulse.agent import control_state

        with self._lock:
            control_state.check_floor(floor, self._term)
            self._floor = max(self._floor, floor)
            holds, term = self._holds, self._term
        if not holds:
            raise NotLeader("this process does not hold the lease")
        if floor <= term:
            return term
        sent = self._clock()
        attempt = self._attempt()
        with self._lock:
            if not attempt.held:
                pending = self._flip_lost()
            else:
                pending = None
                self._renewed_at = max(self._renewed_at, sent)
                self._term = max(self._term, attempt.term)
                term = self._term
            self._observe(attempt)
        if pending is not None:
            self._pending_lost.append(pending)  # the lease thread stops the loops
            raise NotLeader("the lease was lost while raising the term")
        return term

    # ── The lease statements ─────────────────────────────────────────────

    def _attempt(self, window: float | None = None) -> _Attempt:
        """Renew, else take over, else insert: one transaction, DB clock.

        ``window`` is the time this attempt may spend (default: the self-fence
        window); its statement and lock timeouts are half of it."""
        floor = literal(self._floor, BigInteger)
        try:
            with db.session_scope() as session:
                for statement in _timeout_statements(
                    session.get_bind().dialect.name,
                    self.fence_after if window is None else window,
                ):
                    session.execute(text(statement))
                now = _db_now(session)
                renewed = session.execute(
                    update(_T)
                    .where(
                        _T.c.name == self.name,
                        _T.c.holder == self.holder,
                        _T.c.expires_at > now,
                    )
                    .values(
                        url=self.url,
                        agent_port=self._agent_port,
                        expires_at=now + self.ttl,
                        term=case(
                            (floor > _T.c.term, floor + 1),
                            else_=_T.c.term + (1 if self._bump else 0),
                        ),
                    )
                ).rowcount
                if not renewed:
                    taken = session.execute(
                        update(_T)
                        .where(_T.c.name == self.name, _T.c.expires_at <= now)
                        .values(
                            holder=self.holder,
                            url=self.url,
                            agent_port=self._agent_port,
                            expires_at=now + self.ttl,
                            term=case((floor > _T.c.term, floor), else_=_T.c.term) + 1,
                        )
                    ).rowcount
                    if not taken:
                        exists = session.execute(
                            select(_T.c.name).where(_T.c.name == self.name)
                        ).first()
                        if exists is None:
                            session.execute(
                                insert(_T).values(
                                    name=self.name,
                                    holder=self.holder,
                                    url=self.url,
                                    agent_port=self._agent_port,
                                    term=self._floor + 1,
                                    expires_at=now + self.ttl,
                                )
                            )
                row = session.execute(
                    select(_T.c.holder, _T.c.url, _T.c.term, _T.c.agent_port).where(
                        _T.c.name == self.name
                    )
                ).first()
        except IntegrityError:
            # Another process inserted the first row between our two looks.
            return self._read_only()
        if row is None:
            return _Attempt(False)
        port = int(row.agent_port or 0)
        if row.holder == self.holder:
            return _Attempt(True, int(row.term), row.holder, row.url, port)
        return _Attempt(False, int(row.term), row.holder, row.url, port)

    def _attempt_retrying(self) -> _Attempt:
        """:meth:`_attempt`, retried at once when the database *answered* that
        a lock timed out. That is contention (a long writer holding the row),
        not a partition, so it is not a reason to wait a whole interval; the
        self-fence clock is unchanged, because an unconfirmed lease is
        unconfirmed whatever the reason."""
        started = self._clock()
        try:
            return self._attempt()
        except Exception as exc:
            if "lock timeout" not in str(exc).lower():
                raise
            # One retry, inside what is left below the self-fence window: the
            # first attempt may have spent half of it already.
            remaining = self.fence_after - (self._clock() - started)
            if remaining < self.fence_after * 0.2:
                raise
            logger.info("the lease renew waited on a lock; retrying: %s", exc)
            return self._attempt(window=remaining * 0.8)

    def _read_only(self) -> _Attempt:
        with db.session_scope() as session:
            row = session.execute(
                select(_T.c.holder, _T.c.url, _T.c.term, _T.c.agent_port).where(
                    _T.c.name == self.name
                )
            ).first()
        if row is None:
            return _Attempt(False)
        return _Attempt(
            row.holder == self.holder,
            int(row.term),
            row.holder,
            row.url,
            int(row.agent_port or 0),
        )

    def _release_row(self) -> None:
        with db.session_scope() as session:
            now = _db_now(session)
            session.execute(
                update(_T)
                .where(_T.c.name == self.name, _T.c.holder == self.holder)
                .values(expires_at=now)
            )

    def _observe(self, attempt: _Attempt) -> None:
        if attempt.holder:
            self._observed = attempt
            if attempt.holder != self.holder and self._prepare_error:
                # Someone else holds the lease (and may have migrated): this
                # replica's own earlier failure no longer says anything.
                self._prepare_error = ""

    # ── The cycle ────────────────────────────────────────────────────────

    def tick(self) -> None:
        """One renew-or-acquire attempt. The thread calls this every
        ``renew_interval``; tests call it directly.

        No lock is held across a database call, a join or a callback: state
        flips happen under ``_lock`` and everything slow runs after it.
        """
        if self._unleased:
            return
        self._finish_pending()
        with self._lock:
            now = self._clock()
            fence_now = (
                self.ha and self._holds and now - self._renewed_at >= self.fence_after
            )
            if fence_now:
                # A slow renew, a suspend or a frozen VM: whatever the row
                # says, this process may not have been leading for a while.
                # The re-gain below is a new acquisition, so the term bumps.
                self._bump = True
                pending = self._flip_lost()
            else:
                pending = None
        if pending is not None:
            self._finish_lost(
                *pending, "the lease was not renewed in time (self-fence)"
            )
        sent = self._clock()
        if sent < self._retry_at:
            return  # standing down after a failed prepare: no win-release churn
        try:
            attempt = self._attempt_retrying()
        except Exception as exc:  # a database we cannot reach: unknown
            self._last_error = exc
            logger.warning("could not reach the leader lease: %s", exc)
            return
        self._last_error = None
        notify: int | None = None
        generation: int | None = None
        lost = None
        with self._lock:
            self._observe(attempt)
            if not attempt.held:
                if self._holds:
                    lost = self._flip_lost()
            else:
                self._renewed_at = sent
                self._bump = False
                if not self._holds:
                    # Decided and recorded in one critical section: a second
                    # tick (the start path and the renew thread) now sees the
                    # lease held and cannot gain it again.
                    generation = self._begin_gain(attempt.term)
                elif attempt.term != self._term:
                    # Our term moved without us asking (a floor raised elsewhere).
                    self._term = attempt.term
                    notify = attempt.term
        if lost is not None:
            self._finish_lost(*lost, "another control plane holds the lease")
        elif notify is not None and self._on_term is not None:
            self._on_term(notify)
        elif generation is not None:
            self._gain(attempt.term, generation)

    def _begin_gain(self, term: int) -> int:
        """Hold the lease from now on. Caller holds ``_lock``."""
        self._holds = True
        self._term = term
        self._prepare_error = ""
        self._prepared.clear()
        self._settled.clear()
        self._gain_generation += 1
        return self._gain_generation

    def _gain(self, term: int, generation: int) -> None:
        """Hold the lease from now on; prepare to lead without stalling renewals.

        ``prepare`` (a migration, a ledger reload) can outlast the TTL, so in
        HA it runs on its own thread while the lease thread keeps renewing.
        Nothing is accepted (``is_leader()`` stays false) until it is done and
        the lease is confirmed still held.
        """
        logger.info("acquired the control lease as %s (term %s)", self.holder, term)
        if self._autorun:
            # Renewing must not wait for the post-acquire work, background or
            # inline: a settle pass longer than the TTL would let the lease lapse.
            self._ensure_thread()
        if self._background_gain:
            self._gain_thread = threading.Thread(
                target=self._lead,
                args=(generation,),
                name="leader-gain",
                daemon=True,
            )
            self._gain_thread.start()
        else:
            self._lead(generation)

    def _current(self, generation: int) -> bool:
        with self._lock:
            return self._holds and generation == self._gain_generation

    def _stand_down(self, generation: int, exc: Exception) -> None:
        logger.error(
            "acquired the lease but could not prepare to lead (%s); standing down",
            exc,
        )
        with self._lock:
            if generation == self._gain_generation:
                self._holds = False
                self._ready = False
                self._prepare_error = failure_line(exc)
                self._retry_at = self._clock() + GAIN_RETRY_SECONDS
                failed = True
            else:
                failed = False
        # Not ``_prepared``: a waiter must never take a failed migration
        # for a migrated schema.
        if failed:
            self._release_quietly()

    def _lead(self, generation: int) -> None:
        try:
            self._lead_inner(generation)
        finally:
            # Every way out of a gain (done, failed, abandoned) ends the wait
            # for it; ``wait_settled`` callers check what they got.
            self._settled.set()

    def _lead_inner(self, generation: int) -> None:
        try:
            if self._prepare is not None:
                self._prepare(self._term)
            if self._on_term is not None:
                self._on_term(self._term)
        except Exception as exc:
            self._stand_down(generation, exc)
            return
        self._prepared.set()
        # The process's own runtime (listeners, hub) may still be starting.
        while not self._runtime_started.wait(0.2):
            if not self._current(generation):
                return
        try:
            # What the runtime holds may have moved since ``prepare`` ran (a
            # standby's copy of the ledger is as old as its start): read it
            # again right before this process is allowed to lead.
            if self._before_ready is not None:
                self._before_ready()
        except Exception as exc:
            self._stand_down(generation, exc)
            return
        with self._lock:
            if not (self._holds and generation == self._gain_generation):
                return  # lost the lease while preparing: abandon
            self._ready = True
        self._settle_and_start(generation)

    @property
    def prepare_error(self) -> str:
        """Why the last on-acquire preparation failed, or ""."""
        return self._prepare_error

    def hold_for_runtime(self) -> None:
        """HA start-up acquires the lease before the runtime exists: do not go
        ready until :meth:`runtime_started`."""
        self._runtime_started.clear()

    def runtime_started(self) -> None:
        """The agent runtime is up: a gain may now go ready."""
        self._runtime_started.set()

    def wait_settled(self, timeout: float) -> bool:
        """Whether the post-acquire work (recovery, loops) has finished."""
        return self._settled.wait(timeout)

    def wait_prepared(self, timeout: float) -> bool:
        """Whether the on-acquire preparation (migration) has finished."""
        return self._prepared.wait(timeout)

    def _settle_and_start(self, generation: int) -> None:
        for step in self._settle_steps:
            if not self._current(generation):
                self._settled.set()
                return  # lost the lease between steps: do the rest for nobody
            try:
                step()
            except WriteContended as exc:
                logger.debug("an on-acquire settle step met a busy lease row: %s", exc)
            except Exception as exc:
                logger.warning("an on-acquire settle step failed: %s", exc)
        started: list[str] = []
        for loop in registered_loops():
            if generation != self._gain_generation or not self._ready:
                break  # lost the lease while starting: start no more
            try:
                loop.start()
                _loop_started(loop.name)
                started.append(loop.name)
            except Exception as exc:
                logger.warning("could not start the %s loop: %s", loop.name, exc)
        with self._lock:
            keep = generation == self._gain_generation and self._ready
            if keep:
                self._started_loops = started
        if not keep:
            self._stop_loops(started)
        self._settled.set()

    def _stop_loops(self, names: Iterable[str]) -> None:
        wanted = set(names)
        for loop in reversed(registered_loops()):
            if loop.name in wanted:
                _loop_stopped(loop.name)
                try:
                    loop.stop()
                except Exception as exc:
                    logger.warning("could not stop the %s loop: %s", loop.name, exc)

    def _flip_lost(self) -> tuple[bool, list[str]]:
        """Under ``_lock``: stop believing, and take the list of started loops.
        Stopping them is :meth:`_finish_lost`, after the lock is released."""
        was = self._holds
        self._holds = False
        self._ready = False
        self._gain_generation += 1
        started, self._started_loops = self._started_loops, []
        return was, started

    def _finish_lost(self, was: bool, started: list[str], reason: str) -> None:
        """Outside ``_lock``: log, stop the loops (a loop may be mid-write, and
        its write takes ``_lock``), close the agent streams."""
        if was:
            logger.warning("no longer the leader: %s", reason)
        self._stop_loops(started or [loop.name for loop in registered_loops()])
        if was and self._on_lose is not None:
            try:
                self._on_lose()
            except Exception as exc:
                logger.warning("closing the agent streams failed: %s", exc)

    def _finish_pending(self) -> None:
        """Stop the loops of a leadership a record write found deposed."""
        while self._pending_lost:
            was, started = self._pending_lost.pop()
            self._finish_lost(was, started, "a record write found the lease taken")

    def _lose(self, reason: str) -> None:
        with self._lock:
            pending = self._flip_lost()
        self._finish_lost(*pending, reason)

    def _release_quietly(self) -> None:
        try:
            self._release_row()
        except Exception as exc:
            logger.debug("could not release the lease: %s", exc)

    # ── Start and stop ───────────────────────────────────────────────────

    def start(self, *, wait_for_holder: float = 0.0, refuse: bool = True) -> None:
        """Make the first attempt now, then renew in the background.

        Outside HA a live holder is a second process on the same database and
        raises :class:`LeaseHeldElsewhere` after waiting ``wait_for_holder``
        (a crashed one lapses within the TTL). A process that was a previous
        incarnation of this one (same host and pid) is not "live": the lease
        is taken over. With ``refuse=False`` (simulation, where dev and e2e
        runs share one database file on purpose) a held lease is not an error:
        this process runs *without* the lease, as it did before there was one.
        """
        self._autorun = True
        self._stopped = False
        deadline = self._clock() + wait_for_holder
        while True:
            try:
                self._tick_or_raise()
            except (LeaseHeldElsewhere, LeaseUnreadable) as held:
                if self.ha:
                    break
                if isinstance(held, LeaseUnreadable):
                    if self._clock() >= deadline:
                        raise
                    time.sleep(min(1.0, self.ttl / 3))
                    continue
                if not refuse:
                    logger.warning(
                        "another process holds the lease on this database; "
                        "running without it (simulation)"
                    )
                    self._unleased = True
                    self._start_unleased()
                    return
                if self._clock() >= deadline:
                    raise
                time.sleep(min(1.0, self.ttl / 3))
                continue
            break
        if not self.ha and not self._unleased:
            # The post-acquire work runs on its own thread, but a single
            # process reports a failed prepare at start, as it always did.
            wait_until = self._clock() + 60.0
            while (
                not self._prepared.is_set()
                and not self._prepare_error
                and self._holds
                and self._clock() < wait_until
            ):
                time.sleep(0.02)
            if self._prepare_error:
                raise RuntimeError(
                    "took the leader lease but could not prepare to lead: "
                    f"{self._prepare_error}"
                )
        self._ensure_thread()

    def _ensure_thread(self) -> None:
        with self._lock:
            if self._thread is not None or self._stopped:
                return
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._run, name="leader-lease", daemon=True
            )
            self._thread.start()

    def _start_unleased(self) -> None:
        """Run without a lease. Every loop runs here, whoever else is on this
        database: a simulation process beside a dev server, on purpose. There
        is no renew thread and no promotion; this is not a leader election."""
        with self._lock:
            self._holds = True
            self._term = 0
            self._renewed_at = self._clock()
            self._ready = True
            self._gain_generation += 1
            generation = self._gain_generation
        if self._runtime_started.is_set():
            self._settle_and_start(generation)
            return

        def after_runtime() -> None:
            while not self._runtime_started.wait(0.2):
                if not self._current(generation):
                    return
            self._settle_and_start(generation)

        self._gain_thread = threading.Thread(
            target=after_runtime, name="unleased-start", daemon=True
        )
        self._gain_thread.start()

    def _tick_or_raise(self) -> None:
        self.tick()
        if self._holds:
            return
        seen = self._observed
        if self._prepare_error:
            if self.ha:
                return  # logged by _gain; stands by and tries again later
            raise RuntimeError(
                "took the leader lease but could not prepare to lead: "
                f"{self._prepare_error}"
            )
        if self.ha:
            raise LeaseHeldElsewhere(seen.holder, seen.url, seen.term)
        if seen.holder and self._same_process_earlier(seen.holder):
            # Our own earlier incarnation (an app built twice in one process):
            # nothing else can be that holder, so it is stale by definition.
            with db.session_scope() as session:
                session.execute(
                    update(_T)
                    .where(_T.c.name == self.name, _T.c.holder == seen.holder)
                    .values(expires_at=_db_now(session))
                )
            self.tick()
            if self._holds:
                return
        if seen.holder:
            raise LeaseHeldElsewhere(seen.holder, seen.url, seen.term)
        # Nothing read. Only a lease table that is known not to be there (an
        # unmigrated schema) lets a single-process install carry on without a
        # lease; one failed read is not that, and is retried or raised.
        if self._last_error is not None and not _lease_table_missing(self._last_error):
            raise LeaseUnreadable(
                f"could not read the leader lease: {self._last_error}"
            )
        logger.warning("the leader lease could not be read; running without it")
        self._unleased = True
        self._start_unleased()

    def _same_process_earlier(self, holder: str) -> bool:
        mine = self.holder.rsplit(":", 1)[0]
        return holder.rsplit(":", 1)[0] == mine and holder != self.holder

    def _run(self) -> None:
        while not self._stop.wait(self.renew_interval):
            try:
                self.tick()
            except Exception:  # pragma: no cover - the loop must not die
                logger.exception("the lease cycle failed")

    def stop(self, *, release: bool = True) -> None:
        """Stop renewing, stop the loops and give the lease up."""
        self._stopped = True  # nothing restarts the renew thread after this
        self._stop.set()
        thread, self._thread = self._thread, None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=5)
        self._finish_pending()
        with self._lock:
            held = self._holds
            pending = self._flip_lost() if held else None
        if pending is not None:
            self._finish_lost(*pending, "shutting down")
        gain, self._gain_thread = self._gain_thread, None
        if gain is not None and gain is not threading.current_thread():
            gain.join(timeout=5)  # it abandons itself: the generation moved on
        if release and not self._unleased:
            # Unconditional: the statement only touches a row naming this
            # holder, so a lease already lost (or never won) is a no-op.
            self._release_quietly()

    # ── The fence on writes ──────────────────────────────────────────────

    def check_write(self, session: Session) -> None:
        """The predicate :func:`fence` adds to a writer's transaction.

        Three answers: the row still names this holder and term (write);
        the row names this holder at a *newer* term (a floor raised it, and
        that commit landed before this process noted it: adopt the term and
        write); anything else, another holder or an expired lease, is a
        deposed leader (refuse).
        """
        if not self._holds:
            self._refuse("this process does not hold the lease")
        now = _db_now(session)
        if session.get_bind().dialect.name == "postgresql":
            # Writers yield to the renew, never the reverse: the renew's UPDATE
            # needs the row exclusively, and many share-lockers queued ahead of
            # it could starve it past the self-fence window. A writer that
            # cannot get the share lock soon fails *its own write* (the caller
            # retries), and the lease is untouched.
            session.execute(text(f"SET LOCAL lock_timeout = {WRITER_LOCK_TIMEOUT_MS}"))
        try:
            row = session.execute(
                select(_T.c.holder, _T.c.term, _T.c.expires_at > now)
                .where(_T.c.name == self.name)
                .with_for_update(read=True)
            ).first()
        except Exception as exc:
            if "lock timeout" in str(exc).lower():
                raise WriteContended(
                    "the lease row is busy (a renewal is in progress); "
                    "retry the write"
                ) from exc
            raise
        if session.get_bind().dialect.name == "postgresql":
            # The short timeout covered the share lock only: the writer's own
            # flush and commit (which may wait on a row another transaction
            # holds) keep the connection's setting.
            session.execute(text("SET LOCAL lock_timeout = DEFAULT"))
        if row is not None and row[0] == self.holder and row[2]:
            # Still us. One compare-and-set on the term this process knows: only
            # the writer that actually raised it registers the notification,
            # and an equal or older snapshot (this process has itself committed
            # a higher term already) is simply a holder that is still us.
            term = int(row[1])
            with self._lock:
                raised = term > self._term
                if raised:
                    self._term = term
            if raised and self._on_term is not None:
                # Not while this transaction holds the lease row FOR SHARE: the
                # callback takes the hub's lock, and the thread holding that
                # lock may be waiting on this very row. After commit.
                event.listen(
                    session,
                    "after_commit",
                    lambda _session, term=term: self._on_term(term),
                    once=True,
                )
            return
        # Deposed: stop believing at once (a flag flip under the lock), and
        # leave stopping the loops to the lease thread. This writer may be one
        # of those loops, and a loop never joins itself.
        with self._lock:
            if self._holds:
                self._pending_lost.append(self._flip_lost())
        self._refuse("the lease no longer names this process and term")

    def _refuse(self, why: str) -> None:
        term = self._term
        if term not in self._logged_terms:
            self._logged_terms.add(term)
            logger.error("refusing a run record write (term %s): %s", term, why)
        raise NotLeader(why)

    # ── What a standby tells an agent ────────────────────────────────────

    def leader_check(
        self, session_port: Callable[[], int]
    ) -> "Callable[[], NotLeaderInfo | None]":
        """The ``leader_check`` the agent server calls: ``None`` while leading,
        otherwise where the leader is (its web host, this process's agent port)."""

        def check() -> NotLeaderInfo | None:
            if self.is_leader():
                return None
            seen = self._observed
            port = session_port()
            host = urlparse(seen.url).hostname if seen.url else ""
            # The leader's own port, as it published it; unknown (0) names no
            # leader rather than guessing this replica's port.
            leader = f"{host}:{seen.agent_port}" if host and seen.agent_port else ""
            own = urlparse(self.url).hostname if self.url else ""
            endpoints = tuple(
                dict.fromkeys(
                    a for a in (leader, f"{own}:{port}" if own and port else "") if a
                )
            )
            return NotLeaderInfo(
                leader=leader, endpoints=endpoints, term=self.term_seen
            )

        return check


# ── The loops ────────────────────────────────────────────────────────────────


#: What one step of a loop may take when the loop does not say otherwise.
DEFAULT_STEP_LIMIT_SECONDS = 60.0


@dataclass(frozen=True)
class Loop:
    name: str
    start: Callable[[], object]
    stop: Callable[[], object]
    #: Seconds between passes, or a function that reads it now (a period an
    #: operator can change), or ``None`` for a loop whose pace is not fixed
    #: (it is never judged late, only failing).
    period: "float | Callable[[], float | None] | None" = None
    #: The longest one step of a pass may take with no sign of progress: one
    #: node asked, one run converged. A loop is stuck when it has said nothing
    #: for its periods plus this, never because a long pass of healthy steps
    #: is still going.
    step_limit: float = DEFAULT_STEP_LIMIT_SECONDS


_loops: dict[str, Loop] = {}
_loops_lock = threading.Lock()


def register_loop(
    name: str,
    start: Callable[[], object],
    stop: Callable[[], object],
    period: "float | Callable[[], float | None] | None" = None,
    step_limit: float = DEFAULT_STEP_LIMIT_SECONDS,
) -> None:
    """Register a leader-only loop. The lease holder starts it on acquiring and
    stops it on losing. Registering again under a name replaces it.

    ``period`` is how often the loop passes; with it, a loop that has not
    passed in :data:`LATE_AFTER_PERIODS` of them (plus ``step_limit``, the
    longest a single step may take) is reported unhealthy. A loop with long
    steps calls :func:`loop_progress` after each, so a long healthy pass is not
    mistaken for a stuck one."""
    with _loops_lock:
        _loops[name] = Loop(name, start, stop, period, step_limit)


def registered_loops() -> list[Loop]:
    with _loops_lock:
        return list(_loops.values())


def registered_loop_names() -> list[str]:
    return [loop.name for loop in registered_loops()]


# ── What each loop last did ──────────────────────────────────────────────────
#
# A loop thread that dies, or hangs inside a call that never returns, leaves
# nothing behind: the page just stops moving. Each loop says when a pass ends
# (``loop_pass``) and when one fails (``loop_failed``); a loop with a period
# that has said neither for several periods is late.

#: A loop is late when this many of its periods, plus its longest step, pass
#: in silence.
LATE_AFTER_PERIODS = 3


@dataclass
class _LoopState:
    started_at: float
    last_pass: float | None = None
    last_progress: float | None = None
    last_error: str = ""
    last_error_at: float | None = None
    errors: int = 0


_health: dict[str, _LoopState] = {}
_health_lock = threading.Lock()


def _loop_started(name: str) -> None:
    with _health_lock:
        _health[name] = _LoopState(started_at=time.time())


def _loop_stopped(name: str) -> None:
    with _health_lock:
        _health.pop(name, None)


def loop_progress(name: str) -> None:
    """Loop ``name`` finished a step of a pass that is still going (one node
    asked, one run converged): it is working, not stuck."""
    with _health_lock:
        state = _health.get(name)
        if state is not None:
            state.last_progress = time.time()


def loop_pass(name: str) -> None:
    """A pass of loop ``name`` finished (whether or not it had work)."""
    from spark_pulse.logging_setup import resolved

    with _health_lock:
        state = _health.get(name)
        if state is not None:
            state.last_pass = time.time()
    # What failed last pass is gone: the next failure says so again.
    resolved(("sweep", name))


def loop_failed(name: str, exc: BaseException | str) -> None:
    """A pass of loop ``name`` failed; the loop goes on."""
    # Only the type and a first line, through the same redaction as the log: an
    # error from a driver can carry a connection string or bound values.
    from spark_pulse.tools.redaction import first_line

    text = (
        f"{type(exc).__name__}: {first_line(str(exc))}"
        if isinstance(exc, BaseException)
        else first_line(exc)
    )
    with _health_lock:
        state = _health.get(name)
        if state is not None:
            now = time.time()
            state.last_error = text[:300]
            state.last_error_at = now
            state.errors += 1
            # A pass that failed still ran: the loop is alive, not late.
            state.last_pass = now


def _period_of(loop: "Loop | None") -> float | None:
    """The loop's period as it is now: read each time it is judged."""
    period = loop.period if loop is not None else None
    if callable(period):
        try:
            period = period()
        except Exception:  # noqa: BLE001 — an unreadable period is not judged
            return None
    return float(period) if period is not None else None


def loop_health(now: float | None = None) -> list[dict[str, object]]:
    """Each started loop: when it last passed, its last error and a verdict.

    ``ok``; ``failing`` (its latest pass failed); ``late`` (nothing for
    :data:`LATE_AFTER_PERIODS` periods, so it died or hangs). Empty on a
    replica that is not the leader: it runs none.
    """
    now = time.time() if now is None else now
    registered = {loop.name: loop for loop in registered_loops()}
    # Read before the lock: a period can read settings, which can wait on the
    # database, and every loop reports through this lock.
    periods = {name: _period_of(loop) for name, loop in registered.items()}
    out: list[dict[str, object]] = []
    with _health_lock:
        for name, state in _health.items():
            loop = registered.get(name)
            period = periods.get(name)
            step = loop.step_limit if loop is not None else DEFAULT_STEP_LIMIT_SECONDS
            seen = max(state.last_pass or 0.0, state.last_progress or 0.0)
            seen = seen or state.started_at
            late = (
                period is not None and now - seen > LATE_AFTER_PERIODS * period + step
            )
            failing = bool(
                state.last_error_at and state.last_error_at >= (state.last_pass or 0)
            )
            out.append(
                {
                    "name": name,
                    "status": "late" if late else "failing" if failing else "ok",
                    "last_pass_at": state.last_pass,
                    "last_error": state.last_error,
                    "last_error_at": state.last_error_at,
                    "errors": state.errors,
                    "period_seconds": period,
                }
            )
    return out


# ── The process-wide handle ──────────────────────────────────────────────────

_current: Leadership | None = None


def current() -> Leadership | None:
    return _current


def install(lease: Leadership | None) -> None:
    global _current
    _current = lease


def uninstall(lease: Leadership | None = None) -> None:
    global _current
    if lease is None or _current is lease:
        _current = None


def is_leader() -> bool:
    """Whether this process may run leader-only work.

    No lease installed (a CLI, a test without ``lifespan``) is the single
    process case: it is the leader, with nothing to read.
    """
    lease = _current
    return True if lease is None else lease.is_leader()


def role() -> str:
    return "leader" if is_leader() else "standby"


# ── The fence on writes (#315) ───────────────────────────────────────────────


def fence(session: Session) -> None:
    """Hold this transaction's writes to the lease (#315).

    Does nothing unless a lease is installed in HA mode. Otherwise the lease
    row is checked once per transaction, **immediately before commit**
    (``before_commit``), not per row and not before the writer's own work: the
    row must still name this holder and be unexpired on the database's clock,
    and it is read ``FOR SHARE`` so a takeover cannot commit between that check
    and the writer's commit. Holding the share lock only for the end of the
    transaction keeps a long ``save()`` from blocking the renewal. Zero rows
    raises :class:`NotLeader` out of the commit, which rolls the write back.
    A process that already knows it does not hold the lease refuses at once,
    without a database round trip.
    """
    lease = _current
    if lease is None or not lease.ha:
        return
    if session is None:
        raise NotLeader("a record write outside a transaction cannot be fenced")
    if not lease._holds or not lease.is_leader():
        # Holding the row is not leading: until the gain finished (and after a
        # self-fence) this process may not write a run record.
        lease._refuse("this process is not the leader")
    if session.info.get(_FENCED):
        return
    session.info[_FENCED] = True
    if not session.info.get(_REARMED):
        # Once per session, for good: a rolled-back transaction leaves nothing
        # registered to stack up behind the retry.
        session.info[_REARMED] = True
        event.listen(session, "before_commit", _check_before_commit)
        event.listen(session, "after_transaction_end", _fence_ended)


def _check_before_commit(session: Session) -> None:
    lease = _current
    if lease is not None and session.info.get(_FENCED):
        lease.check_write(session)


def _fence_ended(session: Session, transaction) -> None:
    if transaction.parent is None:  # the root, not a savepoint
        session.info.pop(_FENCED, None)


_REARMED = "spark_pulse.lease_fence_rearm"
_FENCED = "spark_pulse.lease_fenced"
