"""The Playground API: try, and check, a running model from the app.

Every route names a run. The server resolves it (`tools.playground.resolve`),
checks it is ready and of the kind the route is for, and sends to a path fixed
in `tools/playground.py`: the browser never names a host, a port or a path.
Nothing the page sends or receives is stored or logged.
"""

from __future__ import annotations

import asyncio
from typing import Annotated, Literal

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from starlette.background import BackgroundTask

from spark_pulse.config import config
from spark_pulse.tools import playground as engine_calls

router = APIRouter(prefix="/api/playground", tags=["playground"])

#: Requests in flight now. A stream holds its slot until it ends or is closed,
#: so slow generations cannot take every worker; past the cap a caller is told
#: to wait (429), not queued.
_in_flight = 0
_lock = asyncio.Lock()

#: A picture a person attaches to a message: a data URL of an image, so no
#: remote address is ever fetched by the engine or the page.
_DATA_IMAGE = "data:image/"
MAX_TEXT = 100_000
MAX_PICTURE_CHARS = 12_000_000


def _require_enabled() -> None:
    if not config.playground_enabled:
        raise HTTPException(
            status_code=409,
            detail="the playground is disabled; turn it on in Settings → General",
        )


async def _take() -> None:
    global _in_flight
    async with _lock:
        if _in_flight >= engine_calls.MAX_IN_FLIGHT:
            raise HTTPException(
                status_code=429,
                detail=(
                    f"{engine_calls.MAX_IN_FLIGHT} playground requests are "
                    "already running; wait for one to finish"
                ),
            )
        _in_flight += 1


async def _release() -> None:
    global _in_flight
    async with _lock:
        _in_flight = max(0, _in_flight - 1)


def _target(run_id: str, kind: str | None) -> engine_calls.Target:
    _require_enabled()
    try:
        return engine_calls.resolve(run_id, kind=kind)
    except engine_calls.PlaygroundError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.detail) from exc


async def _guarded(run_id: str, kind: str | None, work):
    """Run ``work(target)`` holding one slot; the engine's refusals as HTTP."""
    target = _target(run_id, kind)
    await _take()
    try:
        return await work(target)
    except engine_calls.PlaygroundError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.detail) from exc
    finally:
        await _release()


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
        | list[TextPart | ImagePart]
    )


class ChatRequest(_Strict):
    messages: list[ChatMessage] = Field(min_length=1, max_length=200)
    max_tokens: int = Field(default=1024, ge=1, le=engine_calls.MAX_TOKENS)
    temperature: float | None = Field(default=None, ge=0, le=2)
    thinking: bool | None = None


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


class SpeechRequest(_Strict):
    text: Annotated[str, StringConstraints(min_length=1, max_length=2000)]
    voice: Annotated[str, StringConstraints(max_length=80)] | None = None


def _checked_messages(req: ChatRequest) -> list[dict]:
    out = []
    for message in req.messages:
        content = message.content
        if isinstance(content, list):
            for part in content:
                if isinstance(part, ImagePart) and not part.image_url.url.startswith(
                    _DATA_IMAGE
                ):
                    raise HTTPException(
                        status_code=422,
                        detail="a picture must be attached as an image, not a link",
                    )
            content = [p.model_dump() for p in content]
        out.append({"role": message.role, "content": content})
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
def runs():
    """Runs that are ready, named by model, node and kind, for the picker.

    A run of a kind the Playground does not talk to yet (video, music) is listed
    with ``supported: false``.
    """
    _require_enabled()
    return engine_calls.list_runs()


@router.post("/{run_id}/check")
async def check_model(run_id: str):
    """Check this model: one small, safe request for the run's kind, and a verdict.

    ``works``, ``looks_wrong`` (it answered, but the answer is empty, silent,
    undecodable or not a number) or ``failed`` with the engine's own error, with
    the time to first token, the total time and tokens a second where they exist.
    """
    return await _guarded(run_id, None, engine_calls.check)


@router.post("/{run_id}/chat")
async def chat(run_id: str, req: ChatRequest):
    """A chat answer, streamed through as the engine sends it (server-sent events).

    The upstream request is closed as soon as the browser goes, so the engine
    stops generating.
    """
    target = _target(run_id, "chat")
    messages = _checked_messages(req)
    await _take()
    try:
        upstream = await engine_calls.open_chat(
            target,
            engine_calls.chat_body(
                target,
                messages,
                max_tokens=req.max_tokens,
                temperature=req.temperature,
                thinking=req.thinking,
            ),
        )
    except engine_calls.PlaygroundError as exc:
        await _release()
        raise HTTPException(status_code=exc.status, detail=exc.detail) from exc
    except BaseException:
        await _release()
        raise

    async def close() -> None:
        try:
            await upstream.aclose()
        finally:
            await _release()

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
async def embeddings(run_id: str, req: EmbeddingRequest):
    """Embed one or two texts: dimensions, a preview, and the similarity of two."""
    return await _guarded(
        run_id, "embedding", lambda t: engine_calls.embed(t, req.texts)
    )


@router.post("/{run_id}/decision")
async def decision(run_id: str, req: DecisionRequest):
    """Ask typed questions about a state; each answer as probabilities."""
    questions = [q.model_dump() for q in req.questions]
    for q in questions:
        if q["type"] != "yes_no" and len(q["options"]) < 2:
            raise HTTPException(
                status_code=422, detail="a choice or a score needs two options"
            )
    return await _guarded(
        run_id, "decision", lambda t: engine_calls.decide(t, req.state, questions)
    )


@router.post("/{run_id}/image")
async def image(run_id: str, req: ImageRequest):
    """One picture from a prompt, as base64 with its facts."""
    _size_ok(req.size)
    return await _guarded(
        run_id,
        "image",
        lambda t: engine_calls.paint(
            t, req.prompt, size=req.size, steps=req.steps, seed=req.seed
        ),
    )


@router.get("/{run_id}/voices")
async def voices(run_id: str):
    """The voices a speech run lists; empty when it lists none."""
    return {
        "voices": await _guarded(run_id, "speech", engine_calls.voices),
    }


@router.post("/{run_id}/speech")
async def speech(run_id: str, req: SpeechRequest):
    """Speak a text: a WAV as base64 with its length."""
    return await _guarded(
        run_id, "speech", lambda t: engine_calls.speak(t, req.text, req.voice)
    )


@router.post("/{run_id}/transcription")
async def transcription(
    run_id: str,
    file: UploadFile = File(...),
    language: Annotated[str | None, Form(max_length=12)] = None,
):
    """Transcribe an uploaded recording (at most 25 MB)."""
    data = await file.read(engine_calls.MAX_UPLOAD_BYTES + 1)
    if len(data) > engine_calls.MAX_UPLOAD_BYTES:
        raise HTTPException(
            status_code=413, detail="that recording is larger than 25 MB"
        )
    name = (file.filename or "audio")[:120]
    kind = file.content_type or "audio/wav"
    return await _guarded(
        run_id,
        "transcription",
        lambda t: engine_calls.transcribe(t, data, name, kind, language),
    )
