"""The assistant's API: which model answers, and one streamed turn.

The loop is in `tools/assistant.py`, what is kept in `tools/assistant_store.py`.
Conversations and memory belong to the signed-in person: every route here reads
and deletes the caller's own, and nothing said is logged.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import StringConstraints

from spark_pulse.config import config
from spark_pulse.routers.playground import _Strict, slots
from spark_pulse.tools import assistant as brain
from spark_pulse.tools import assistant_store as store
from spark_pulse.tools import playground as engine_calls

router = APIRouter(prefix="/api/assistant", tags=["assistant"])

#: The longest message, in characters. A log belongs in a tool result.
MAX_QUESTION = 20_000


def _require_enabled() -> None:
    if not config.assistant_enabled:
        raise HTTPException(
            status_code=409,
            detail="the assistant is disabled; turn it on in Settings → General",
        )


Id = Annotated[str, StringConstraints(min_length=1, max_length=200)]


class Decision(_Strict):
    #: The call that was asked about.
    id: Id
    approve: bool
    #: Do not ask about this tool again in this conversation.
    always: bool = False


class TurnRequest(_Strict):
    """The operator's words, or their answer to an approval. With neither, the
    last turn is taken up where it ended: after an error, or with another model."""

    run_id: Id
    conversation_id: Id | None = None
    text: (
        Annotated[
            str,
            StringConstraints(
                strip_whitespace=True, min_length=1, max_length=MAX_QUESTION
            ),
        ]
        | None
    ) = None
    decision: Decision | None = None
    #: The path the operator is on, so "this run" means something.
    page: (
        Annotated[
            str, StringConstraints(max_length=300, pattern=r"^/[A-Za-z0-9_./%-]*$")
        ]
        | None
    ) = None


def _frame(event: dict[str, Any]) -> bytes:
    return b"data: " + json.dumps(event, default=str).encode() + b"\n\n"


def _owner(request: Request) -> str:
    return brain.owner_of(getattr(request.state, "user", None))


@router.get("")
async def status():
    """Which running models can answer, and the one that does."""
    _require_enabled()
    return await asyncio.to_thread(brain.status)


async def _claim(owner: str, conversation_id: str) -> store.Conversation:
    """The conversation, held for this turn. A turn that was just stopped needs
    a moment to let go, so a held one is waited for briefly."""
    for wait in (0.2, 0.4, 0.8, 1.6, None):
        try:
            found = await asyncio.to_thread(store.claim, owner, conversation_id)
        except store.Busy:
            if wait is None:
                break
            await asyncio.sleep(wait)
            continue
        if found is None:
            raise HTTPException(status_code=404, detail="no such conversation")
        return found
    raise HTTPException(
        status_code=409, detail="the assistant is still answering in this conversation"
    )


@router.post("/turn")
async def turn(req: TurnRequest, request: Request):
    """One turn, streamed as server-sent events: words, tool steps, an approval."""
    _require_enabled()
    if req.text and req.decision:
        raise HTTPException(status_code=422, detail="either text or a decision")
    if not req.text and not req.conversation_id:
        raise HTTPException(status_code=422, detail="there is nothing to answer")
    try:
        target = await asyncio.to_thread(engine_calls.resolve, req.run_id, kind="chat")
    except engine_calls.PlaygroundError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.detail) from exc
    owner = _owner(request)
    slot = slots.take()
    approved = None
    held = None
    try:
        if req.conversation_id:
            conversation = held = await _claim(owner, req.conversation_id)
        else:
            conversation = store.new(owner, req.text or "")
        if req.text:
            brain.say(conversation, req.text)
        elif req.decision:
            approved = brain.answer_approval(
                conversation,
                req.decision.id,
                req.decision.approve,
                req.decision.always,
            )
        else:
            brain.resume(conversation)
        if held:
            await asyncio.to_thread(store.save, conversation)
        else:
            await asyncio.to_thread(store.insert, conversation)
    except BaseException as exc:
        slot.release()
        if held:
            store.release(held)
        if isinstance(exc, engine_calls.PlaygroundError):
            raise HTTPException(status_code=exc.status, detail=exc.detail) from exc
        raise

    async def body():
        try:
            yield _frame(
                {
                    "type": "conversation",
                    "id": conversation.id,
                    "title": conversation.title,
                }
            )
            events = brain.turn(
                request.app,
                target,
                conversation,
                page=req.page,
                principal=getattr(request.state, "user", None),
                approved=approved,
            )
            async with contextlib.aclosing(events) as said:
                async for event in said:
                    yield _frame(event)
        except engine_calls.PlaygroundError as exc:
            yield _frame({"type": "error", "message": exc.detail})
        finally:
            slot.release()

    return StreamingResponse(
        body(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


@router.get("/conversations")
def conversations(request: Request):
    """The caller's conversations, newest first."""
    _require_enabled()
    return {
        "conversations": store.conversations(_owner(request)),
        "days": store.RETENTION_DAYS,
    }


@router.delete("/conversations")
def remove_conversations(request: Request):
    """Delete every conversation of the caller."""
    _require_enabled()
    return {"removed": store.remove_conversations(_owner(request))}


@router.get("/conversations/{conversation_id}")
def conversation(conversation_id: str, request: Request):
    """One conversation, as the panel draws it."""
    _require_enabled()
    found = store.conversation(_owner(request), conversation_id)
    if found is None:
        raise HTTPException(status_code=404, detail="no such conversation")
    return found


@router.delete("/conversations/{conversation_id}")
def remove_conversation(conversation_id: str, request: Request):
    """Delete one conversation."""
    _require_enabled()
    if not store.remove_conversation(_owner(request), conversation_id):
        raise HTTPException(status_code=404, detail="no such conversation")
    return {"removed": 1}


@router.get("/memory")
def memory(request: Request):
    """What the assistant keeps in mind for the caller."""
    _require_enabled()
    return {"memories": store.memories(_owner(request)), "on": config.assistant_memory}


@router.delete("/memory")
def forget_all(request: Request):
    """Forget everything kept in mind for the caller."""
    _require_enabled()
    return {"removed": store.forget_all(_owner(request))}


@router.delete("/memory/{memory_id}")
def forget(memory_id: str, request: Request):
    """Forget one thing."""
    _require_enabled()
    if not store.forget(_owner(request), memory_id):
        raise HTTPException(status_code=404, detail="no such memory")
    return {"removed": 1}
