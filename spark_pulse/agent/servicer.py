"""The control plane's side of the wire.

Two servicers, on one port, with deliberately different authentication:

* :class:`EnrollmentServicer` — ``Enroll`` is reached without a client
  certificate, because a node bootstrapping does not have one; it is
  authenticated by a single-use enrollment token. ``Renew`` is on the same
  service but demands the mutually authenticated channel the agent already
  holds, so a renewal never re-opens the token path.
* :class:`NodeSessionServicer` — mTLS only, checked in the handler rather than
  trusted from the listener. The listener accepts connections without a client
  certificate so that enrollment can reach it, which means "the transport
  required a certificate" is not a thing this code may assume. It checks.

The authorisation chain for a session, in order: a peer certificate exists and
the CA signed it (the TLS stack); it carries exactly one SPIFFE URI SAN in our
trust domain and that SAN names a *node* rather than the control plane; the
``Hello`` claims that same node id; and the enrollment ledger still accepts
that node with that key. A failure at any step is ``UNAUTHENTICATED`` or
``PERMISSION_DENIED`` — statuses are for *connection* outcomes, which is the
one thing they are allowed to carry. Command outcomes are payload, always.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable

import grpc
from sqlalchemy.exc import SQLAlchemyError

from cryptography.exceptions import UnsupportedAlgorithm

from spark_pulse.agent import agent_pb2 as pb
from spark_pulse.agent import agent_pb2_grpc as pb_grpc
from spark_pulse.agent import control_state
from spark_pulse.agent import identity as ident
from spark_pulse.agent import join
from spark_pulse.agent.enrollment import EnrollmentLedger, NodeState
from spark_pulse.agent.errors import EnrollmentRejected
from spark_pulse.agent.facts import facts_dict
from spark_pulse.agent.hub import AgentConnection, AgentHub
from spark_pulse.agent.leadership import (
    NotLeaderInfo,
    NOT_LEADER_DETAIL,
    REFUNDED_METADATA,
    STANDING_METADATA,
    EndpointsSource,
    LeaderCheck,
    trailing_metadata,
)

logger = logging.getLogger(__name__)

#: Tries to record an issuance before telling the agent to retry, and the
#: pause (seconds) that grows between them.
RECORD_ATTEMPTS = 3

#: What a CSR that cannot be certified raises: unparseable, badly signed, or a key
#: type the CA does not support. Anything else is the CA's own failure.
CSR_ERRORS = (ValueError, UnsupportedAlgorithm)
RECORD_BACKOFF = 0.2


def _outbound_fields() -> dict:
    """What this ``Welcome`` asks of the agent about outbound reachability (#295).

    Empty unless a setting reads the fact, so an agent connecting to a control
    plane that does not need it makes no request. A failure to read settings
    asks nothing rather than refusing the session.
    """
    try:
        from spark_pulse.tools import outbound

        return outbound.welcome_fields()
    except Exception:  # noqa: BLE001 — never let a setting read refuse a session
        logger.exception("could not work out the outbound checks for a Welcome")
        return {}


__all__ = [
    "EnrollmentServicer",
    "NodeSessionServicer",
    "peer_certificate",
    "peer_node_id",
]


async def leader_info(leader_check, context) -> NotLeaderInfo | None:
    """Ask the lease whether this process leads, off the event loop.

    A lease that cannot answer is not a verdict: the agent is told
    ``UNAVAILABLE`` ("leadership unknown") and redials, rather than being
    served as if this were the leader or refused as if it were not.
    """
    if leader_check is None:
        return None
    try:
        return await asyncio.to_thread(leader_check)
    except Exception:  # noqa: BLE001 — reported as unknown
        logger.exception("could not tell whether this control plane is the leader")
        await context.abort(grpc.StatusCode.UNAVAILABLE, "leadership unknown")
        raise AssertionError("unreachable")  # pragma: no cover


def peer_certificate(context: grpc.aio.ServicerContext) -> bytes | None:
    """The PEM certificate the peer presented, or None.

    ``auth_context`` only carries ``x509_pem_cert`` once the TLS stack has
    validated the chain against the CA, so its presence *is* the chain check.
    Its absence is a peer that presented nothing — which the listener permits,
    for enrollment's sake, and which every other handler refuses.
    """
    try:
        auth = context.auth_context()
    except Exception:  # pragma: no cover — only on a closed context
        return None
    values = auth.get("x509_pem_cert") or []
    return values[0] if values else None


def peer_node_id(context: grpc.aio.ServicerContext) -> str | None:
    """The node uuid the peer's certificate entitles it to, or None.

    Reads the SPIFFE URI SAN and nothing else. Not the common name, not the
    address the connection came from: identity is logical, so a node that
    moves to the other link or gets a new lease is the same node, and a
    process that happens to run on a node's address is not that node.
    """
    cert = peer_certificate(context)
    return ident.peer_node_id(cert) if cert else None


class EnrollmentServicer(pb_grpc.EnrollmentServicer):
    """Mints identities, and renews them over the authenticated channel."""

    def __init__(
        self,
        ca: ident.CertificateAuthority,
        ledger: EnrollmentLedger,
        hub: AgentHub,
        leader_check: LeaderCheck | None = None,
        on_spent: Callable[[], None] | None = None,
    ):
        self.ca = ca
        self.ledger = ledger
        self.hub = hub
        self.leader_check = leader_check
        #: Called when a token was redeemed and the node enrolled.
        self.on_spent = on_spent

    async def _refuse_if_standby(self, context: grpc.aio.ServicerContext) -> None:
        """Only the leader issues node certificates (#283).

        ``Enroll`` and ``Renew`` are gRPC, never proxied: a standby refuses
        with the hint in trailing metadata and the agent redials.
        """
        info = await leader_info(self.leader_check, context)
        if info is not None:
            context.set_trailing_metadata(trailing_metadata(info))
            await context.abort(grpc.StatusCode.FAILED_PRECONDITION, NOT_LEADER_DETAIL)
            raise AssertionError("unreachable")  # pragma: no cover

    def _identity(self, node_id: str, issued: ident.IssuedCertificate) -> pb.Identity:
        return pb.Identity(
            node_id=node_id,
            certificate_pem=issued.certificate_pem,
            trust_bundle_pem=self.ca.trust_bundle_pem,
            trust_bundle_spki=self.ca.trust_bundle_pin,
            not_before_unix=int(issued.not_before.timestamp()),
            not_after_unix=int(issued.not_after.timestamp()),
            cluster_id=self.hub.cluster_id,
            epoch=self.hub.epoch,
            spiffe_id=issued.spiffe_id,
        )

    async def _record(
        self, issued: ident.IssuedCertificate, node_id: str, context, rollback=None
    ) -> None:
        """Record an issuance, off the loop, retried; a failure is its own error.

        Never a "bad CSR", and never a reason to take the node out of the
        ledger: the certificate was signed and has not been delivered, so the
        caller is told to retry.
        """
        last: Exception | None = None
        for attempt in range(RECORD_ATTEMPTS):
            try:
                await asyncio.to_thread(self.ca.record, issued, node_id)
                return
            except Exception as exc:  # noqa: BLE001 — reported below
                last = exc
                logger.warning(
                    "could not record the issuance for %s (attempt %s): %s",
                    node_id,
                    attempt + 1,
                    exc,
                )
                if attempt + 1 < RECORD_ATTEMPTS:
                    await asyncio.sleep(RECORD_BACKOFF * (attempt + 1))
        logger.error("giving up recording the issuance for %s: %s", node_id, last)
        if rollback is not None:
            rollback()
        context.set_trailing_metadata(((REFUNDED_METADATA, "1"),))
        await context.abort(
            grpc.StatusCode.UNAVAILABLE,
            "the control plane could not record the certificate it issued; retry",
        )
        raise AssertionError("unreachable")  # pragma: no cover

    async def Enroll(  # noqa: N802 — the generated name
        self, request: pb.EnrollRequest, context: grpc.aio.ServicerContext
    ) -> pb.Identity:
        await self._refuse_if_standby(context)
        existing = peer_node_id(context)
        if existing:
            # This connection already carries a node identity, so enrolling
            # would mint a second uuid for one machine and orphan the first.
            # k0s silently ignores the token in this situation, which is why
            # re-enrollment there needs a full reset (§3.1). We refuse and say
            # what to do instead.
            await context.abort(
                grpc.StatusCode.FAILED_PRECONDITION,
                f"this connection is already enrolled as {existing}; use Renew "
                "to obtain a new certificate, or remove the node first",
            )
            raise AssertionError("unreachable")  # pragma: no cover
        # A join token carries the pin of the CA that minted it; the secret is
        # what the ledger knows. A pin that is not this CA's is a token from
        # another cluster, said as such rather than as "not recognised".
        secret = request.token
        presented = join.parse_token(request.token)
        if presented is not None:
            pin, secret = presented
            if pin != self.ca.trust_bundle_pin:
                await context.abort(
                    grpc.StatusCode.PERMISSION_DENIED,
                    "enrollment token was minted for a different cluster",
                )
                raise AssertionError("unreachable")  # pragma: no cover
        known = self.ledger.token_for(secret)
        if known is not None and known.join and presented is None:
            # A join token is the whole `sp-join-v1.<pin>.<secret>` string: a
            # bare secret skips the cluster check the prefix exists for.
            await context.abort(
                grpc.StatusCode.PERMISSION_DENIED,
                "a join token is presented as the command gives it, with its pin",
            )
            raise AssertionError("unreachable")  # pragma: no cover
        try:
            node_id = self.ledger.redeem_token(secret)
        except EnrollmentRejected as exc:
            # The message says which of unknown/expired/used it was, because
            # an operator debugging a failed install needs to know whether to
            # wait or to mint another.
            await context.abort(grpc.StatusCode.PERMISSION_DENIED, str(exc))
            raise AssertionError("unreachable")  # pragma: no cover
        grant = self.ledger.token_for(secret)
        created: join.Registration | bool = False
        if grant is not None and grant.join:
            # The registry row of a join-enrolled node is made here, with the
            # address this connection came from; the id is the ledger's.
            address = join.peer_address(context.peer())
            try:
                created = await asyncio.to_thread(
                    join.register_joined, self.ledger, node_id, address
                )
            except ValueError as exc:
                # A taken address or id: the node's problem, not worth a retry.
                self.ledger.unredeem_token(secret, node_id)
                await context.abort(
                    grpc.StatusCode.FAILED_PRECONDITION,
                    f"this node could not be registered: {exc}",
                )
                raise AssertionError("unreachable")  # pragma: no cover
            except Exception as exc:  # noqa: BLE001 - ours (the registry), refunded
                logger.exception("could not register the joined node %s", node_id)
                # register_joined has already undone its own writes.
                self.ledger.unredeem_token(secret, node_id)
                context.set_trailing_metadata(((REFUNDED_METADATA, "1"),))
                await context.abort(
                    grpc.StatusCode.UNAVAILABLE,
                    f"could not register the node ({exc}); retry",
                )
                raise AssertionError("unreachable")  # pragma: no cover
        try:
            issued = self.ca.issue_node_certificate(request.csr_pem, node_id)
        except CSR_ERRORS as exc:
            self.ledger.remove(node_id)
            join.forget_registered(node_id, created)
            await context.abort(grpc.StatusCode.INVALID_ARGUMENT, f"bad CSR: {exc}")
            raise AssertionError("unreachable")  # pragma: no cover
        except Exception as exc:  # noqa: BLE001 — ours, not the CSR's
            logger.exception("could not issue a certificate for %s", node_id)
            self.ledger.unredeem_token(secret, node_id)
            join.forget_registered(node_id, created)
            context.set_trailing_metadata(((REFUNDED_METADATA, "1"),))
            await context.abort(
                grpc.StatusCode.UNAVAILABLE,
                f"could not issue the certificate ({exc}); retry",
            )
            raise AssertionError("unreachable")  # pragma: no cover
        # A failure to record leaves the token usable: nothing was delivered.
        await self._record(
            issued,
            node_id,
            context,
            rollback=lambda: (
                self.ledger.unredeem_token(secret, node_id),
                join.forget_registered(node_id, created),
            ),
        )
        self.ledger.record_issue(
            node_id,
            public_key_fingerprint=ident.public_key_fingerprint(issued.certificate_pem),
            not_after=issued.not_after.timestamp(),
            facts=facts_dict(request.facts),
            summary=join.summary_of(request.facts),
        )
        logger.info("enrolled node %s as %s", request.requested_name, node_id)
        if self.on_spent is not None:
            self.on_spent()
        return self._identity(node_id, issued)

    async def GetTrustBundle(  # noqa: N802 — the generated name
        self, request: pb.TrustBundleRequest, context: grpc.aio.ServicerContext
    ) -> pb.TrustBundle:
        """The public CA bundle, for an agent that has not been handed one.

        Unauthenticated by design and a secret by nothing: the bundle is the
        public half of the CA. The agent checks it against the pin its
        operator's command carried before it trusts it or sends a token.
        """
        return pb.TrustBundle(trust_bundle_pem=self.ca.trust_bundle_pem)

    async def Renew(  # noqa: N802 — the generated name
        self, request: pb.RenewRequest, context: grpc.aio.ServicerContext
    ) -> pb.Identity:
        await self._refuse_if_standby(context)
        node_id = peer_node_id(context)
        if not node_id:
            await context.abort(
                grpc.StatusCode.UNAUTHENTICATED,
                "renewal requires the authenticated channel",
            )
            raise AssertionError("unreachable")  # pragma: no cover
        # The key the channel authenticated with must be the key recorded for
        # this node: a certificate for the right id on any other key is not
        # entitled to a fresh one. (The *new* key arrives in the CSR.)
        presented = peer_certificate(context)
        verdict = self.ledger.authorize(
            node_id,
            public_key_fingerprint=(
                ident.public_key_fingerprint(presented) if presented else ""
            ),
            facts=facts_dict(request.facts),
            renewal=True,
        )
        if not verdict:
            await context.abort(grpc.StatusCode.PERMISSION_DENIED, verdict.reason)
            raise AssertionError("unreachable")  # pragma: no cover
        try:
            issued = self.ca.issue_node_certificate(request.csr_pem, node_id)
        except CSR_ERRORS as exc:  # an unparseable or invalid CSR, nothing else
            await context.abort(grpc.StatusCode.INVALID_ARGUMENT, f"bad CSR: {exc}")
            raise AssertionError("unreachable")  # pragma: no cover
        except Exception as exc:  # noqa: BLE001 — ours, not the CSR's
            logger.exception("could not renew the certificate for %s", node_id)
            context.set_trailing_metadata(((REFUNDED_METADATA, "1"),))
            await context.abort(
                grpc.StatusCode.UNAVAILABLE,
                f"could not issue the certificate ({exc}); retry",
            )
            raise AssertionError("unreachable")  # pragma: no cover
        await self._record(issued, node_id, context)
        # The fingerprint is *replaced* here: a renewal is where a node
        # legitimately moves to a new key, and it asked for it over a channel
        # whose key was checked against the recorded one above.
        self.ledger.record_issue(
            node_id,
            public_key_fingerprint=ident.public_key_fingerprint(issued.certificate_pem),
            not_after=issued.not_after.timestamp(),
            facts=facts_dict(request.facts),
        )
        logger.info("renewed certificate for node %s", node_id)
        return self._identity(node_id, issued)


class NodeSessionServicer(pb_grpc.NodeSessionServicer):
    """One long-lived bidirectional stream per node."""

    def __init__(
        self,
        ledger: EnrollmentLedger,
        hub: AgentHub,
        *,
        leader_check: LeaderCheck | None = None,
        endpoints: EndpointsSource | None = None,
    ):
        self.ledger = ledger
        self.hub = hub
        #: None until #284: a single control plane is always the leader.
        self.leader_check = leader_check
        self.endpoints = endpoints

    def _endpoints(self) -> list[str]:
        try:
            return list(self.endpoints()) if self.endpoints is not None else []
        except Exception:  # noqa: BLE001 — a bad source never refuses a session
            logger.exception("could not read the control endpoints for a Welcome")
            return []

    async def Session(  # noqa: N802 — the generated name
        self, request_iterator, context: grpc.aio.ServicerContext
    ):
        cert = peer_certificate(context)
        if cert is None:
            await context.abort(
                grpc.StatusCode.UNAUTHENTICATED,
                "a session requires a client certificate",
            )
            return
        certified = ident.peer_node_id(cert)
        if not certified:
            await context.abort(
                grpc.StatusCode.UNAUTHENTICATED,
                "the certificate carries no node identity",
            )
            return

        try:
            first = await request_iterator.__anext__()
        except StopAsyncIteration:
            return
        if first.WhichOneof("body") != "hello":
            await context.abort(
                grpc.StatusCode.FAILED_PRECONDITION,
                "the first message on a session must be a Hello",
            )
            return
        hello = first.hello
        if hello.node_id != certified:
            # The heart of it: a certificate is an entitlement to *one*
            # identity. A node that holds a valid certificate and claims a
            # different id is refused, so a compromised agent cannot answer
            # for its neighbour.
            await context.abort(
                grpc.StatusCode.PERMISSION_DENIED,
                f"certificate is for {certified}, Hello claims {hello.node_id}",
            )
            return
        verdict = self.ledger.authorize(
            certified,
            public_key_fingerprint=ident.public_key_fingerprint(cert),
            facts=facts_dict(hello.facts),
        )
        if not verdict:
            if verdict.standing:
                context.set_trailing_metadata(((STANDING_METADATA, verdict.standing),))
            await context.abort(grpc.StatusCode.PERMISSION_DENIED, verdict.reason)
            return

        standby = await leader_info(self.leader_check, context)
        if standby is not None:
            # A standby parses no more than the Hello it must answer: the
            # certificate already proved the chain, so it names the leader and
            # closes. It runs no hub, writes no term and attaches nothing.
            yield pb.ControlMessage(
                not_leader=pb.NotLeader(
                    leader=standby.leader,
                    endpoints=list(standby.endpoints),
                    term=standby.term,
                )
            )
            return

        if hello.probe:
            # Only the standing was asked: accepted, and nothing attached,
            # so a node that is connected stays connected.
            yield pb.ControlMessage(
                welcome=pb.Welcome(
                    cluster_id=self.hub.cluster_id,
                    epoch=self.hub.epoch,
                    server_time_unix=int(time.time()),
                    **_outbound_fields(),
                )
            )
            return
        if hello.known_epoch > self.hub.epoch:
            # The node has already obeyed a newer term than ours: this control
            # plane was started on a fresh or restored database. The floor
            # comes only from an identity the ledger has accepted (authorize
            # above refused every other), and one jump is capped, so a single
            # agent cannot pin the term. Within the cap the term moves above
            # it and the session goes on; beyond it the session is refused.
            entry = self.ledger.get(certified)
            if entry is None or entry.state != NodeState.ACCEPTED.value:
                # Never a floor, and never attached either: the node holds an
                # epoch this control plane cannot vouch for.
                message = (
                    f"the node reports epoch {hello.known_epoch}, above this "
                    f"control plane's {self.hub.epoch}, and is not an accepted "
                    "node; run `spark-pulse-agent --reset-epoch` on the node, "
                    "which reconnects on its next attempt"
                )
                if certified not in self.hub.epoch_refusals:
                    self.hub.epoch_refusals.add(certified)
                    logger.warning("refusing agent %s: %s", certified, message)
                await context.abort(grpc.StatusCode.FAILED_PRECONDITION, message)
                return
            try:
                old = self.hub.epoch
                # The database write is blocking: keep it off the event loop.
                raised = await asyncio.to_thread(
                    self.hub.raise_term, hello.known_epoch, certified
                )
                if raised != old:
                    logger.warning(
                        "node %s knows epoch %s: term raised from %s to %s",
                        certified,
                        hello.known_epoch,
                        old,
                        raised,
                    )
            except (RuntimeError, SQLAlchemyError, TimeoutError) as exc:
                from spark_pulse.tools.leadership import NotLeader

                if isinstance(exc, NotLeader):
                    # The lease moved while this agent was being served: tell
                    # it who leads now, as a standby would.
                    standby = await leader_info(self.leader_check, context)
                    if standby is not None:
                        yield pb.ControlMessage(
                            not_leader=pb.NotLeader(
                                leader=standby.leader,
                                endpoints=list(standby.endpoints),
                                term=standby.term,
                            )
                        )
                        return
                # The term could not be written down. Not a verdict on the
                # node: say so once per node (a damaged term row is logged,
                # throttled, where it is read) and let it retry.
                if (
                    not isinstance(exc, control_state.TermCorrupt)
                    and certified not in self.hub.term_write_failures
                ):
                    self.hub.term_write_failures.add(certified)
                    logger.error(
                        "could not raise the term for %s (epoch %s): %s",
                        certified,
                        hello.known_epoch,
                        exc,
                    )
                await context.abort(
                    grpc.StatusCode.UNAVAILABLE,
                    "the control plane could not record a new term; retry",
                )
                return
            except control_state.TermFloorRefused as exc:
                message = (
                    f"this control plane's epoch {self.hub.epoch} is older "
                    f"than the node's {hello.known_epoch} and the term was not "
                    f"raised ({exc}); run `spark-pulse-agent --reset-epoch` on "
                    "the node, which reconnects on its next attempt"
                )
                if certified not in self.hub.epoch_refusals:
                    self.hub.epoch_refusals.add(certified)
                    logger.error("refusing agent %s: %s", certified, message)
                await context.abort(grpc.StatusCode.FAILED_PRECONDITION, message)
                return
        connection = AgentConnection(
            certified, agent_version=hello.agent_version, facts=hello.facts
        )
        self.hub.attach(connection)
        self.hub.term_write_failures.discard(certified)
        self.hub.epoch_refusals.discard(certified)
        logger.info("agent %s connected", certified)
        reader = asyncio.create_task(
            self._read(request_iterator, connection),
            name=f"agent-reader-{certified}",
        )
        try:
            yield pb.ControlMessage(
                welcome=pb.Welcome(
                    cluster_id=self.hub.cluster_id,
                    epoch=self.hub.epoch,
                    server_time_unix=int(time.time()),
                    endpoints=self._endpoints(),
                    **_outbound_fields(),
                )
            )
            async for message in self._drain(connection):
                yield message
        finally:
            reader.cancel()
            self.hub.detach(connection)
            logger.info("agent %s disconnected", certified)

    async def _drain(self, connection: AgentConnection):
        """Yield queued control messages until the stream closes."""
        closed = asyncio.ensure_future(connection.closed.wait())
        try:
            while True:
                pending = asyncio.ensure_future(connection.outbox.get())
                done, _ = await asyncio.wait(
                    {pending, closed}, return_when=asyncio.FIRST_COMPLETED
                )
                if pending in done:
                    yield pending.result()
                    continue
                pending.cancel()
                return
        finally:
            closed.cancel()

    async def _read(self, request_iterator, connection: AgentConnection) -> None:
        """Consume the agent's half of the stream."""
        try:
            async for message in request_iterator:
                body = message.WhichOneof("body")
                if body == "heartbeat":
                    connection.touch(message.heartbeat.facts)
                    self.ledger.note_seen(connection.node_id)
                elif body == "result":
                    connection.touch()
                    connection.deliver(message.result)
                elif body == "progress":
                    connection.touch()
                    connection.deliver_progress(message.progress)
                elif body == "hello":
                    # A second Hello on one stream. Ignored rather than
                    # honoured: identity was settled by the certificate.
                    logger.debug("ignoring a repeat Hello from %s", connection.node_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.info("stream from %s ended: %s", connection.node_id, exc)
        finally:
            # Whatever ended the read half ends the write half too, so a node
            # that goes away does not leave a writer waiting on a queue that
            # nothing will ever fill.
            connection.closed.set()
