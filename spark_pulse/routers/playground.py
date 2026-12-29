"""The Playground API: try, and check, a running model from the app.

Every route names a run. The server resolves it (`tools.playground.resolve`),
checks it is ready and of the kind the route is for, and sends to a path fixed
in `tools/playground.py`: the browser never names a host, a port or a path.
Nothing the page sends or receives is stored or logged.

A browser that leaves ends the engine's request in every phase: while waiting
for the engine to answer, in the calls that return one answer, and mid-stream.
"""

from __future__ import annotations

import asyncio
from typing import Annotated, Any, Awaitable, Callable, Literal

from fastapi import APIRouter, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)
from starlette.background import BackgroundTask

from spark_pulse.config import config
from spark_pulse.tools import playground as engine_calls
from spark_pulse.tools.recipe_schema import LORA_NAME_PATTERN

router = APIRouter(prefix="/api/playground", tags=["playground"])

#: A picture a person attaches to a message: a data URL of an image, so no
#: remote address is ever fetched by the engine or the page.
_DATA_IMAGE = "data:image/"
MAX_TEXT = 100_000
MAX_PICTURE_CHARS = 12_000_000
MAX_TOTAL_TEXT = 300_000
MAX_PICTURES = 4
MAX_MESSAGES = 100
MAX_PARTS = 8


class _Slots:
    """Requests in flight now. A slot is taken before the engine is asked and
    given back exactly once, whichever way the request ends: past the cap a
    caller is told to wait (429), not queued."""

    def __init__(self) -> None:
        self.count = 0

    def take(self) -> "_Slot":
        if self.count >= engine_calls.MAX_IN_FLIGHT:
            raise HTTPException(
                status_code=429,
                detail=(
                    f"{engine_calls.MAX_IN_FLIGHT} playground requests are "
                    "already running; wait for one to finish"
                ),
            )
        self.count += 1
        return _Slot(self)


class _Slot:
    def __init__(self, slots: _Slots) -> None:
        self._slots = slots
        self._held = True

    def release(self) -> None:
        if self._held:
            self._held = False
            self._slots.count = max(0, self._slots.count - 1)


slots = _Slots()


def _require_enabled() -> None:
    if not config.playground_enabled:
        raise HTTPException(
            status_code=409,
            detail="the playground is disabled; turn it on in Settings → General",
        )


async def _target(run_id: str, kind: str | None) -> engine_calls.Target:
    """The run to talk to. Resolving reads the nodes, so it is off the event loop."""
    _require_enabled()
    try:
        return await asyncio.to_thread(engine_calls.resolve, run_id, kind=kind)
    except engine_calls.PlaygroundError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.detail) from exc


async def _left(request: Request) -> None:
    """Returns when the browser has gone: reads the ASGI receive channel the way
    the leader proxy's `_ClientWatch` does, so a cancel ends it at once."""
    while True:
        message = await request.receive()
        if message["type"] == "http.disconnect":
            return


async def _race(request: Request, work: Awaitable[Any]) -> tuple[bool, Any]:
    """Run ``work`` until it ends or the browser leaves; leaving cancels it,
    which closes the engine's request. ``(finished, result)``."""
    task = asyncio.ensure_future(work)
    watch = asyncio.ensure_future(_left(request))
    try:
        await asyncio.wait({task, watch}, return_when=asyncio.FIRST_COMPLETED)
        if task.done():
            return True, task.result()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        return False, None
    except BaseException:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        raise
    finally:
        # Not awaited: the watch is only a reader of the receive channel and a
        # server may be slow to wake it; cancelling is enough.
        watch.cancel()


async def _guarded(
    request: Request,
    run_id: str,
    kind: str | None,
    work: Callable[[engine_calls.Target], Awaitable[Any]],
):
    """Run ``work(target)`` holding one slot; the engine's refusals as HTTP."""
    target = await _target(run_id, kind)
    slot = slots.take()
    try:
        finished, result = await _race(request, work(target))
    except engine_calls.PlaygroundError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.detail) from exc
    finally:
        slot.release()
    return result if finished else Response(status_code=499)


# ── Request models: typed and bounded, no pass-through ───────────────────────


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TextPart(_Strict):
    type: Literal["text"]
    text: Annotated[str, StringConstraints(max_length=MAX_TEXT)]


class ImageUrl(_Strict):
    url: Annotated[str, StringConstraints(max_length=MAX_PICTURE_CHARS)]


class ImagePart(_Strict):
    type: Literal["image_url"]
    image_url: ImageUrl


class ChatMessage(_Strict):
    role: Literal["system", "user", "assistant"]
    content: (
        Annotated[str, StringConstraints(max_length=MAX_TEXT)]
        | Annotated[list[TextPart | ImagePart], Field(max_length=MAX_PARTS)]
    )


class ChatRequest(_Strict):
    messages: list[ChatMessage] = Field(min_length=1, max_length=MAX_MESSAGES)
    max_tokens: int = Field(default=4096, ge=1, le=engine_calls.MAX_TOKENS)
    temperature: float | None = Field(default=None, ge=0, le=2)
    thinking: bool | None = None

    @model_validator(mode="after")
    def _within_totals(self) -> "ChatRequest":
        text, pictures, picture_chars = 0, 0, 0
        for message in self.messages:
            if isinstance(message.content, str):
                text += len(message.content)
                continue
            for part in message.content:
                if isinstance(part, TextPart):
                    text += len(part.text)
                else:
                    pictures += 1
                    picture_chars += len(part.image_url.url)
        if text > MAX_TOTAL_TEXT:
            raise ValueError(
                f"the conversation is longer than {MAX_TOTAL_TEXT} characters"
            )
        if pictures > MAX_PICTURES or picture_chars > MAX_PICTURE_CHARS:
            raise ValueError("too many or too large pictures in the conversation")
        return self


class EmbeddingRequest(_Strict):
    texts: list[Annotated[str, StringConstraints(min_length=1, max_length=8000)]] = (
        Field(min_length=1, max_length=2)
    )


class DecisionQuestion(_Strict):
    type: Literal["choice", "yes_no", "score"]
    text: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    options: list[Annotated[str, StringConstraints(min_length=1, max_length=80)]] = (
        Field(default_factory=list, max_length=12)
    )


class DecisionRequest(_Strict):
    state: Annotated[str, StringConstraints(min_length=1, max_length=8000)]
    questions: list[DecisionQuestion] = Field(min_length=1, max_length=10)


class ImageRequest(_Strict):
    prompt: Annotated[str, StringConstraints(min_length=1, max_length=2000)]
    size: str | None = Field(default=None, pattern=r"^\d{2,4}x\d{2,4}$")
    steps: int | None = Field(default=None, ge=1, le=100)
    seed: int | None = Field(default=None, ge=0, le=2**31 - 1)
    #: One of the run's LoRAs, by name. How the engine is given it is the
    #: server's to know (the run's `use`); a page sends the name alone.
    lora: Annotated[str, StringConstraints(pattern=LORA_NAME_PATTERN)] | None = None


class SpeechRequest(_Strict):
    text: Annotated[str, StringConstraints(min_length=1, max_length=2000)]
    voice: Annotated[str, StringConstraints(max_length=80)] | None = None
    #: For a model that only copies a voice: a recording as a data URL and what
    #: is said in it, or `sample` to use the recording the benchmark ships.
    ref_audio: (
        Annotated[
            str, StringConstraints(max_length=10_000_000, pattern=r"^data:audio/")
        ]
        | None
    ) = None
    ref_text: Annotated[str, StringConstraints(max_length=1000)] | None = None
    sample: bool = False
    language: Annotated[str, StringConstraints(max_length=12)] | None = None


def _checked_messages(req: ChatRequest) -> list[dict]:
    out: list[dict] = []
    for message in req.messages:
        content = message.content
        if isinstance(content, str):
            out.append({"role": message.role, "content": content})
            continue
        for part in content:
            if isinstance(part, ImagePart) and not part.image_url.url.startswith(
                _DATA_IMAGE
            ):
                raise HTTPException(
                    status_code=422,
                    detail="a picture must be attached as an image, not a link",
                )
        out.append({"role": message.role, "content": [p.model_dump() for p in content]})
    return out


def _size_ok(size: str | None) -> None:
    if size:
        w, h = (int(v) for v in size.split("x"))
        if max(w, h) > engine_calls.MAX_PIXELS_SIDE or min(w, h) < 64:
            raise HTTPException(
                status_code=422,
                detail=f"a size must be between 64 and {engine_calls.MAX_PIXELS_SIDE} pixels",
            )


# ── Routes ───────────────────────────────────────────────────────────────────


@router.get("/runs")
async def runs():
    """Runs that are ready, named by model, node and kind, for the picker.

    A run of a kind the Playground does not talk to yet (video, music) is listed
    with ``supported: false``.
    """
    _require_enabled()
    return await asyncio.to_thread(engine_calls.list_runs)


@router.post("/{run_id}/check")
async def check_model(run_id: str, request: Request):
    """Check this model: one small, safe request for the run's kind, and a verdict.

    ``works``, ``looks_wrong`` (it answered, but the answer is empty, silent,
    undecodable or not a number) or ``failed`` with the engine's own error, with
    the time to first token, the total time and tokens a second where they exist.
    """
    return await _guarded(request, run_id, None, engine_calls.check)


@router.post("/{run_id}/chat")
async def chat(run_id: str, req: ChatRequest, request: Request):
    """A chat answer, streamed through as the engine sends it (server-sent events).

    The upstream request is closed as soon as the browser goes, in every phase,
    so the engine stops generating. The stream is bounded in bytes and time.
    """
    target = await _target(run_id, "chat")
    messages = _checked_messages(req)
    slot = slots.take()
    try:
        finished, upstream = await _race(
            request,
            engine_calls.open_chat(
                target,
                engine_calls.chat_body(
                    target,
                    messages,
                    max_tokens=req.max_tokens,
                    temperature=req.temperature,
                    thinking=req.thinking,
                ),
            ),
        )
    except engine_calls.PlaygroundError as exc:
        slot.release()
        raise HTTPException(status_code=exc.status, detail=exc.detail) from exc
    except BaseException:
        slot.release()
        raise
    if not finished:
        slot.release()
        return Response(status_code=499)

    async def close() -> None:
        # Both the end of the body and the response's background task call
        # this; each part of it is idempotent, so the slot goes back once.
        try:
            await upstream.aclose()
        finally:
            slot.release()

    async def body():
        try:
            async for chunk in upstream.chunks():
                yield chunk
        finally:
            await close()

    return StreamingResponse(
        body(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        background=BackgroundTask(close),
    )


@router.post("/{run_id}/embeddings")
async def embeddings(run_id: str, req: EmbeddingRequest, request: Request):
    """Embed one or two texts: dimensions, a preview, and the similarity of two."""
    return await _guarded(
        request, run_id, "embedding", lambda t: engine_calls.embed(t, req.texts)
    )


@router.post("/{run_id}/decision")
async def decision(run_id: str, req: DecisionRequest, request: Request):
    """Ask typed questions about a state; each answer as probabilities."""
    questions = [q.model_dump() for q in req.questions]
    for q in questions:
        if q["type"] != "yes_no" and len(q["options"]) < 2:
            raise HTTPException(
                status_code=422, detail="a choice or a score needs two options"
            )
    return await _guarded(
        request,
        run_id,
        "decision",
        lambda t: engine_calls.decide(t, req.state, questions),
    )


@router.post("/{run_id}/image")
async def image(run_id: str, req: ImageRequest, request: Request):
    """One picture from a prompt, as base64 with its facts."""
    _size_ok(req.size)
    return await _guarded(
        request,
        run_id,
        "image",
        lambda t: engine_calls.paint(
            t, req.prompt, size=req.size, steps=req.steps, seed=req.seed, lora=req.lora
        ),
    )


@router.get("/{run_id}/voices")
async def voices(run_id: str, request: Request):
    """The voices a speech run lists; empty when it lists none."""
    found = await _guarded(request, run_id, "speech", engine_calls.voices)
    return found if isinstance(found, Response) else {"voices": found}


@router.post("/{run_id}/speech")
async def speech(run_id: str, req: SpeechRequest, request: Request):
    """Speak a text: a WAV as base64 with its length."""
    clone = None
    if req.ref_audio:
        clone = {"ref_audio": req.ref_audio, "ref_text": req.ref_text or ""}
    elif req.sample:
        clone = {"sample": req.language or ""}
    return await _guarded(
        request,
        run_id,
        "speech",
        lambda t: engine_calls.speak(t, req.text, req.voice, clone),
    )


@router.post("/{run_id}/transcription")
async def transcription(
    run_id: str,
    request: Request,
    file: UploadFile = File(...),
    language: Annotated[str | None, Form(max_length=12)] = None,
):
    """Transcribe an uploaded recording (at most 25 MB; the size is checked
    before the upload is read whole)."""
    data = await file.read(engine_calls.MAX_UPLOAD_BYTES + 1)
    if len(data) > engine_calls.MAX_UPLOAD_BYTES:
        raise HTTPException(
            status_code=413, detail="that recording is larger than 25 MB"
        )
    name = (file.filename or "audio")[:120]
    kind = file.content_type or "audio/wav"
    return await _guarded(
        request,
        run_id,
        "transcription",
        lambda t: engine_calls.transcribe(t, data, name, kind, language),
    )
