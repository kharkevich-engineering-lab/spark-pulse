"""What the assistant keeps: conversations and memory, per person.

A conversation is held here and not in the browser, so it can be opened again
from another tab, and so nothing a browser sends can pass for a tool's result
or for a question the assistant asked: a turn brings the operator's words or
their answer to an approval, and the rest is read from this table.

A row holds the conversation twice. ``wire`` is the messages as the model gets
them; ``entries`` is what the page draws. Everything is read and written with
the owner, so one person never sees another's. With sign-in off everybody is
the same person.

Real-only, like ``event_log``: a database table, the same in simulation.
"""

from __future__ import annotations

import copy
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import JSON, Float, Index, String, Text, delete, select, update
from sqlalchemy.orm import Mapped, mapped_column

from spark_pulse.db import Base, session_scope

#: Per person: the oldest go first, and nothing is kept past the days.
MAX_CONVERSATIONS = 100
RETENTION_DAYS = 90
MAX_MEMORIES = 50
MAX_MEMORY_CHARS = 500
TITLE_CHARS = 80

#: How long a turn holds its conversation without a sign of life. A turn renews
#: it; a control plane that died in one leaves it held for this long at most.
HOLD_SECONDS = 180.0

#: An approval left open for longer is not one any more: what it was about has
#: moved on.
APPROVAL_SECONDS = 3600.0


class ConversationRow(Base):
    """One conversation."""

    __tablename__ = "assistant_conversations"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner: Mapped[str] = mapped_column(String(255), default="")
    title: Mapped[str] = mapped_column(String(200), default="")
    created_at: Mapped[float] = mapped_column(Float, default=0.0)
    updated_at: Mapped[float] = mapped_column(Float, default=0.0)
    #: Until when a turn holds it; 0 when none does.
    held_until: Mapped[float] = mapped_column(Float, default=0.0)
    wire: Mapped[list] = mapped_column(JSON, default=list)
    entries: Mapped[list] = mapped_column(JSON, default=list)
    #: Tools the operator said need no asking again in this conversation.
    allowed: Mapped[list] = mapped_column(JSON, default=list)

    __table_args__ = (
        Index("ix_assistant_conversations_owner_updated", "owner", "updated_at"),
    )


class MemoryRow(Base):
    """One thing the operator asked to be kept in mind."""

    __tablename__ = "assistant_memories"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner: Mapped[str] = mapped_column(String(255), default="", index=True)
    text: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[float] = mapped_column(Float, default=0.0)


@dataclass
class Conversation:
    id: str
    owner: str
    title: str
    wire: list[dict[str, Any]] = field(default_factory=list)
    entries: list[dict[str, Any]] = field(default_factory=list)
    allowed: list[str] = field(default_factory=list)


class Busy(RuntimeError):
    """Another turn holds the conversation."""


def _loaded(row: ConversationRow) -> Conversation:
    return Conversation(
        id=row.id,
        owner=row.owner,
        title=row.title,
        wire=copy.deepcopy(row.wire or []),
        entries=copy.deepcopy(row.entries or []),
        allowed=list(row.allowed or []),
    )


# ── Conversations ────────────────────────────────────────────────────────────


def new(owner: str, text: str) -> Conversation:
    """A conversation that is not stored yet, named after its first words."""
    line = " ".join(text.split())
    title = line if len(line) <= TITLE_CHARS else line[: TITLE_CHARS - 1] + "…"
    return Conversation(id=uuid.uuid4().hex, owner=owner, title=title)


def _where(owner: str, conversation_id: str):
    return (ConversationRow.id == conversation_id, ConversationRow.owner == owner)


def claim(owner: str, conversation_id: str) -> Conversation | None:
    """Hold a conversation for one turn, and read it. ``None`` when it is not
    there; ``Busy`` when a turn is running in it. One conditional write, so two
    tabs that approve at once cannot both go on."""
    now = time.time()
    with session_scope() as session:
        held = session.execute(
            update(ConversationRow)
            .where(*_where(owner, conversation_id), ConversationRow.held_until < now)
            .values(held_until=now + HOLD_SECONDS)
        )
        row = session.scalar(
            select(ConversationRow).where(*_where(owner, conversation_id))
        )
        if row is None:
            return None
        if not held.rowcount:  # type: ignore[attr-defined]
            raise Busy(conversation_id)
        return _loaded(row)


def insert(conversation: Conversation) -> None:
    """Store a new conversation, held by the turn that starts it, and drop the
    owner's oldest over the limits."""
    now = time.time()
    with session_scope() as session:
        session.add(
            ConversationRow(
                id=conversation.id,
                owner=conversation.owner,
                title=conversation.title,
                created_at=now,
                updated_at=now,
                held_until=now + HOLD_SECONDS,
                wire=conversation.wire,
                entries=conversation.entries,
                allowed=conversation.allowed,
            )
        )
        session.flush()
        session.execute(
            delete(ConversationRow).where(
                ConversationRow.updated_at < now - RETENTION_DAYS * 86400
            )
        )
        extra = session.scalars(
            select(ConversationRow.id)
            .where(ConversationRow.owner == conversation.owner)
            .order_by(ConversationRow.updated_at.desc())
            .offset(MAX_CONVERSATIONS)
        ).all()
        if extra:
            session.execute(
                delete(ConversationRow).where(ConversationRow.id.in_(extra))
            )


def save(conversation: Conversation, *, release: bool = False) -> None:
    """Write what the turn has so far. A conversation deleted meanwhile stays
    deleted."""
    now = time.time()
    with session_scope() as session:
        session.execute(
            update(ConversationRow)
            .where(*_where(conversation.owner, conversation.id))
            .values(
                wire=copy.deepcopy(conversation.wire),
                entries=copy.deepcopy(conversation.entries),
                allowed=list(conversation.allowed),
                updated_at=now,
                held_until=0.0 if release else now + HOLD_SECONDS,
            )
        )


def renew(conversation: Conversation) -> None:
    """Say that the turn is still running."""
    with session_scope() as session:
        session.execute(
            update(ConversationRow)
            .where(
                *_where(conversation.owner, conversation.id),
                # A turn that has let go is not held again by a late renewal.
                ConversationRow.held_until > 0,
            )
            .values(held_until=time.time() + HOLD_SECONDS)
        )


def release(conversation: Conversation) -> None:
    """Let go of a conversation without writing anything of the turn."""
    with session_scope() as session:
        session.execute(
            update(ConversationRow)
            .where(*_where(conversation.owner, conversation.id))
            .values(held_until=0.0)
        )


def conversations(owner: str) -> list[dict[str, Any]]:
    """The owner's conversations, newest first, without their content."""
    row = ConversationRow
    oldest = time.time() - RETENTION_DAYS * 86400
    with session_scope() as session:
        found = session.execute(
            select(row.id, row.title, row.updated_at)
            .where(row.owner == owner, row.updated_at >= oldest)
            .order_by(row.updated_at.desc())
            .limit(MAX_CONVERSATIONS)
        ).all()
    return [{"id": i, "title": t, "updated_at": u} for i, t, u in found]


def conversation(owner: str, conversation_id: str) -> dict[str, Any] | None:
    """One conversation as the page draws it."""
    with session_scope() as session:
        row = session.scalar(
            select(ConversationRow).where(*_where(owner, conversation_id))
        )
        if row is None:
            return None
        entries = copy.deepcopy(row.entries or [])
        out = {
            "id": row.id,
            "title": row.title,
            "updated_at": row.updated_at,
            "busy": row.held_until >= time.time(),
        }
    for part in open_approvals(entries):
        if expired(part):
            part["state"] = "declined"
    return {**out, "entries": entries}


def remove_conversation(owner: str, conversation_id: str) -> bool:
    with session_scope() as session:
        gone = session.execute(
            delete(ConversationRow).where(*_where(owner, conversation_id))
        )
        return bool(gone.rowcount)  # type: ignore[attr-defined]


def remove_conversations(owner: str) -> int:
    with session_scope() as session:
        gone = session.execute(
            delete(ConversationRow).where(ConversationRow.owner == owner)
        )
        return int(gone.rowcount)  # type: ignore[attr-defined]


def open_approvals(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The approvals nobody has answered, as the parts themselves."""
    return [
        part
        for entry in entries
        for part in entry.get("parts") or []
        if part.get("kind") == "approval" and part.get("state") == "open"
    ]


def expired(part: dict[str, Any]) -> bool:
    return time.time() - float(part.get("asked_at") or 0) > APPROVAL_SECONDS


# ── Memory ───────────────────────────────────────────────────────────────────


def memories(owner: str) -> list[dict[str, Any]]:
    """What is kept in mind for this person, oldest first."""
    with session_scope() as session:
        rows = session.scalars(
            select(MemoryRow)
            .where(MemoryRow.owner == owner)
            .order_by(MemoryRow.created_at, MemoryRow.id)
        ).all()
        return [{"id": r.id, "text": r.text, "created_at": r.created_at} for r in rows]


def remember(owner: str, text: str) -> dict[str, Any]:
    """Keep one fact. Saying the same thing twice keeps it once; a full memory
    refuses, so that nothing is forgotten without a word."""
    said = " ".join(text.split())
    if not said:
        raise ValueError("there is nothing to remember")
    if len(said) > MAX_MEMORY_CHARS:
        raise ValueError(f"at most {MAX_MEMORY_CHARS} characters in one memory")
    kept = memories(owner)
    same = next((m for m in kept if m["text"].lower() == said.lower()), None)
    if same:
        return same
    if len(kept) >= MAX_MEMORIES:
        raise ValueError(
            f"the memory is full ({MAX_MEMORIES}); something has to be forgotten first"
        )
    made = {"id": uuid.uuid4().hex[:8], "text": said, "created_at": time.time()}
    with session_scope() as session:
        session.add(MemoryRow(owner=owner, **made))
    return made


def forget(owner: str, memory_id: str) -> bool:
    with session_scope() as session:
        gone = session.execute(
            delete(MemoryRow).where(MemoryRow.owner == owner, MemoryRow.id == memory_id)
        )
        return bool(gone.rowcount)  # type: ignore[attr-defined]


def forget_all(owner: str) -> int:
    with session_scope() as session:
        gone = session.execute(delete(MemoryRow).where(MemoryRow.owner == owner))
        return int(gone.rowcount)  # type: ignore[attr-defined]
