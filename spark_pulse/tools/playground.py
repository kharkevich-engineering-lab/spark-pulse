"""The Playground: try, and check, a running model from the app.

The browser never names a host, a port or a path. It names a run; this module
resolves the run the way the benchmark does (`readiness.api_host_of`, the
record's port and served name), checks it is ready and of a kind it can talk
to, and sends to a path fixed here, one per operation.

Nothing is kept. A prompt, an answer, a picture or a recording passes through
and is gone: no store, no event, no log line that carries content.

A kind is one entry in :data:`KINDS`. Adding one adds its operation here and its
panel in the web's ``playgroundKinds``; the router and the page do not change.
Simulation swaps the transport, not this logic: the same requests go to a
simulated engine (`mock/playground_engine.py`) that answers like the real ones.
"""

from __future__ import annotations

import asyncio
import base64
import json
import math
import struct
import time
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Callable

import httpx

from spark_pulse import tools

#: The kinds this build can talk to, and the kinds that exist but are for a
#: later release (long jobs). A run of the second sort is listed with one line
#: saying so.
LATER_KINDS = ("video", "music")

#: Seconds to wait for each kind, connect included. A picture or a speech takes
#: long; a vector does not.
TIMEOUTS = {
    "chat": 600.0,
    "embedding": 60.0,
    "decision": 60.0,
    "image": 600.0,
    "speech": 300.0,
    "transcription": 300.0,
}

#: Bounds on what a caller may ask. The models in the router hold the same ones
#: at the edge; they are repeated here so a caller of the module is held too.
MAX_TOKENS = 8192
MAX_UPLOAD_BYTES = 25 * 1024 * 1024
MAX_ANSWER_BYTES = 64 * 1024 * 1024
MAX_PIXELS_SIDE = 2048

#: How many playground requests may be in flight at once, all runs together.
MAX_IN_FLIGHT = 8


class PlaygroundError(Exception):
    """A refusal with the status to answer and the words for it."""

    def __init__(self, status: int, detail: str, upstream: int | None = None) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail
        #: The status the engine itself answered, when it did.
        self.upstream = upstream


@dataclass(frozen=True)
class Target:
    """Where a run's API is, and what to call the model there."""

    run_id: str
    kind: str
    base_url: str
    model: str
    headers: dict[str, str]
    engine: str
    name: str
    #: The run's LoRAs by name, each with how this engine is given one (`use`).
    loras: dict[str, dict[str, Any]] = field(default_factory=dict)


# ── Which runs, and which kinds ──────────────────────────────────────────────


def _is_ready(record: dict) -> bool:
    """Readiness was observed: ``running`` with ``ready_at`` set."""
    phase = tools.run_state.phase_of(record)
    return phase == tools.run_state.RUNNING and bool(record.get("ready_at"))


def _node_label(record: dict) -> str:
    nodes = record.get("nodes") or []
    return ", ".join(str(n) for n in nodes)


def list_runs() -> list[dict[str, Any]]:
    """Runs that are ready, named by model, node and kind.

    A kind this build cannot talk to yet is listed with ``supported: false``
    and the reason, so the picker can say why it cannot be chosen.
    """
    out: list[dict[str, Any]] = []
    for record in tools.deploy_dispatch.list_deployments():
        if not isinstance(record, dict) or not _is_ready(record):
            continue
        kind = tools.recipe_schema.serves_of(record)
        supported = kind in KINDS
        out.append(
            {
                "id": record.get("id"),
                "name": record.get("name") or record.get("recipe_id") or "",
                "model": record.get("served_model") or record.get("model") or "",
                "node": _node_label(record),
                "kind": kind,
                "supported": supported,
                "later": kind in LATER_KINDS,
                # What a prompt can be drawn with, for the panel's picker.
                "loras": [
                    {
                        "name": lora.get("name"),
                        "trigger": lora.get("trigger") or "",
                        "scale": lora.get("scale", 1.0),
                    }
                    for lora in _loras_of(record).values()
                ],
            }
        )
    return out


def _loras_of(record: dict) -> dict[str, dict[str, Any]]:
    """The run's LoRAs by name, each with its `use`.

    A run started before `use` was kept on the record is given the same answer
    its plan would get now: it depends on the engine alone."""
    engine = str(record.get("engine") or "")
    out: dict[str, dict[str, Any]] = {}
    for lora in record.get("loras") or []:
        if not isinstance(lora, dict) or not lora.get("name"):
            continue
        use = lora.get("use") or tools.recipe_schema.lora_use(engine, lora)
        out[str(lora["name"])] = {**lora, "use": use}
    return out


def resolve(run_id: str, *, kind: str | None = None) -> Target:
    """The run to talk to, or the refusal that says why not.

    404 for a run that does not exist; 409 for one that is not ready, or is of a
    kind other than ``kind`` (or one this build does not talk to).
    """
    record = tools.deploy_dispatch.get_deployment(run_id)
    if not isinstance(record, dict):
        raise PlaygroundError(404, f"run {run_id} not found")
    served = tools.recipe_schema.serves_of(record)
    if served in LATER_KINDS:
        raise PlaygroundError(
            409,
            f"run {run_id} serves {served}, a long job: the Playground does not "
            "talk to those yet",
        )
    if served not in KINDS:
        raise PlaygroundError(
            409, f"run {run_id} serves {served}, which the Playground does not know"
        )
    if kind is not None and served != kind:
        raise PlaygroundError(
            409, f"run {run_id} serves {served}, not {kind}: use the {served} panel"
        )
    if not _is_ready(record):
        raise PlaygroundError(
            409, f"run {run_id} is not ready yet: wait until it is running"
        )
    try:
        port = int(record.get("port") or 8000)
    except (TypeError, ValueError):
        port = 0
    if not 1 <= port <= 65535:
        raise PlaygroundError(409, f"run {run_id} has no usable port to talk to")
    host = tools.readiness.api_host_of(record)
    model = str(record.get("served_model") or record.get("model") or "").strip()
    return Target(
        run_id=run_id,
        kind=served,
        base_url=f"http://{host}:{port}/v1",
        model=model,
        headers={},
        engine=str(record.get("engine") or ""),
        name=str(record.get("name") or ""),
        loras=_loras_of(record),
    )


# ── Transport ────────────────────────────────────────────────────────────────

#: Most bytes read from an engine's answer, by what it is. Applied while reading,
#: before anything is decoded.
CAPS = {
    "json": 8 * 1024 * 1024,
    "small": 1024 * 1024,
    "media": MAX_ANSWER_BYTES,
    "error": 64 * 1024,
}

#: A chat stream ends, with an error event, past this many bytes or seconds.
MAX_STREAM_BYTES = 16 * 1024 * 1024

#: The whole of a chat answer may take this long (8192 tokens at 5 a second is
#: 27 minutes). A stalled engine is caught sooner by the per-read timeout
#: (``TIMEOUTS["chat"]``), which is not this.
CHAT_DEADLINE_SECONDS = 60 * 60.0

#: The model check is short on the whole, so a check cannot run for an hour.
CHECK_DEADLINE_SECONDS = 120.0


def _client(timeout: float) -> httpx.AsyncClient:
    """An HTTP client that follows no redirect, and in simulation asks the
    simulated engine instead of a node."""
    transport = None
    if tools.is_simulation():
        from spark_pulse.mock import playground_engine  # noqa: PLC0415

        transport = playground_engine.transport()
    return httpx.AsyncClient(
        transport=transport,
        follow_redirects=False,
        timeout=httpx.Timeout(timeout, connect=10.0),
    )


def _scrub(text: str) -> str:
    """An engine's words with any credential-looking flag or value hidden."""
    from spark_pulse.tools import redaction  # noqa: PLC0415

    return redaction.redact_flags(text)


def _engine_words(response: httpx.Response, body: bytes) -> str:
    """What the engine said was wrong, in its own words, kept short and scrubbed."""
    code = response.status_code
    if code in (401, 403):
        return (
            f"{code} this run asks for an API key, which the Playground does not "
            "hold: it sends none"
        )
    text = body[: CAPS["error"]].decode("utf-8", "replace").strip()
    try:
        parsed = json.loads(text)
        found = parsed.get("error", parsed) if isinstance(parsed, dict) else parsed
        if isinstance(found, dict):
            found = found.get("message") or found.get("detail") or found
        text = found if isinstance(found, str) else json.dumps(found)
    except ValueError:
        pass
    return _scrub(f"{code} {text[:600]}".strip())


def _identity(response: httpx.Response) -> None:
    """Refuse an answer that is encoded: it was not asked for, and could grow
    past any cap once decoded."""
    encoding = response.headers.get("content-encoding", "").strip().lower()
    if encoding and encoding != "identity":
        raise PlaygroundError(
            502, f"the engine answered with an encoded body ({encoding[:40]})"
        )


async def _read_capped(response: httpx.Response, cap: int) -> bytes:
    """The body, read raw and stopped at ``cap`` bytes."""
    _identity(response)
    declared = response.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > cap:
        raise PlaygroundError(
            502, "the engine's answer is larger than the page will take"
        )
    out = bytearray()
    try:
        async for chunk in response.aiter_raw():
            out += chunk
            if len(out) > cap:
                raise PlaygroundError(
                    502, "the engine's answer is larger than the page will take"
                )
    except httpx.StreamConsumed:
        # A response already held whole (a transport that answers from memory).
        out = bytearray(response.content)
        if len(out) > cap:
            raise PlaygroundError(
                502, "the engine's answer is larger than the page will take"
            ) from None
    return bytes(out)


class Upstream:
    """An open streamed answer. Closing it closes the engine's connection, which
    is what makes the engine stop generating.

    The stream is bounded: past ``MAX_STREAM_BYTES`` or ``deadline`` seconds in
    all (a stalled engine is caught by the per-read timeout) it ends with an error event the page shows as such.
    """

    def __init__(
        self,
        client: httpx.AsyncClient,
        response: httpx.Response,
        deadline: float = CHAT_DEADLINE_SECONDS,
    ) -> None:
        self._deadline = deadline
        self._client = client
        self._response = response
        self.closed = False

    async def chunks(self) -> AsyncIterator[bytes]:
        started = time.monotonic()
        total = 0
        try:
            async for chunk in self._response.aiter_raw():
                total += len(chunk)
                if total > MAX_STREAM_BYTES or (
                    time.monotonic() - started > self._deadline
                ):
                    yield _error_event("the answer was cut off: it ran past its limit")
                    return
                yield chunk
        except httpx.StreamConsumed:
            # An answer already held whole (a transport that answers from memory).
            yield self._response.content[:MAX_STREAM_BYTES]
        except httpx.HTTPError as exc:
            yield _error_event(f"the engine's stream broke: {type(exc).__name__}")
        finally:
            await self.aclose()

    async def aclose(self) -> None:
        if self.closed:
            return
        self.closed = True
        try:
            await self._response.aclose()
        finally:
            await self._client.aclose()


def _error_event(message: str) -> bytes:
    # Blank line first: a half-sent line before it must not swallow the event.
    return (
        b"\n\ndata: " + json.dumps({"error": {"message": message}}).encode() + b"\n\n"
    )


async def _send(
    target: Target,
    method: str,
    path: str,
    *,
    timeout: float,
    stream: bool = False,
    **kwargs: Any,
) -> tuple[httpx.AsyncClient, httpx.Response]:
    """Send one request. Whatever happens (an engine's refusal, a cancel because
    the browser left), the connection is closed; a refusal is a PlaygroundError
    that carries the engine's status."""
    client = _client(timeout)
    response = None
    try:
        request = client.build_request(
            method,
            f"{target.base_url}{path}",
            headers={"Accept-Encoding": "identity", **target.headers},
            **kwargs,
        )
        try:
            response = await client.send(request, stream=True)
        except httpx.HTTPError as exc:
            raise PlaygroundError(
                502, f"the engine did not answer: {type(exc).__name__}"[:400]
            ) from exc
        if response.status_code >= 300:
            try:
                body = await _read_capped(response, CAPS["error"])
            except PlaygroundError:
                body = b""
            raise PlaygroundError(
                502, _engine_words(response, body), upstream=response.status_code
            )
        return client, response
    except BaseException:
        if response is not None:
            await response.aclose()
        await client.aclose()
        raise


async def _body(
    target: Target,
    method: str,
    path: str,
    *,
    timeout: float,
    cap: int,
    **kwargs: Any,
) -> bytes:
    """One non-streamed exchange: the whole answer, bounded in bytes and time."""

    async def go() -> bytes:
        client, response = await _send(target, method, path, timeout=timeout, **kwargs)
        try:
            return await _read_capped(response, cap)
        finally:
            await response.aclose()
            await client.aclose()

    try:
        return await asyncio.wait_for(go(), timeout)
    except asyncio.TimeoutError as exc:
        raise PlaygroundError(
            502, f"the engine did not answer within {int(timeout)} seconds"
        ) from exc


async def _json(
    target: Target, path: str, body: dict, timeout: float, cap: int = CAPS["json"]
) -> Any:
    raw = await _body(target, "POST", path, timeout=timeout, cap=cap, json=body)
    try:
        return await asyncio.to_thread(json.loads, raw)
    except ValueError as exc:
        raise PlaygroundError(
            502, "the engine answered something that is not JSON"
        ) from exc


# ── Chat ─────────────────────────────────────────────────────────────────────

#: Fields an engine may refuse as unknown on a streamed chat (SGLang is known
#: to). A 400 with them present is retried once without.
OPTIONAL_CHAT_FIELDS = ("stream_options", "chat_template_kwargs")


def chat_body(
    target: Target,
    messages: list[dict],
    *,
    max_tokens: int,
    temperature: float | None,
    thinking: bool | None,
) -> dict:
    body: dict[str, Any] = {
        "model": target.model,
        "messages": messages,
        "stream": True,
        "stream_options": {"include_usage": True},
        "max_tokens": min(max_tokens, MAX_TOKENS),
    }
    if temperature is not None:
        body["temperature"] = temperature
    if thinking is False:
        body["chat_template_kwargs"] = {"enable_thinking": False}
    return body


async def _open_chat(target: Target, body: dict, deadline: float) -> Upstream:
    client, response = await _send(
        target,
        "POST",
        "/chat/completions",
        timeout=TIMEOUTS["chat"],
        stream=True,
        json=body,
    )
    try:
        _identity(response)
    except BaseException:
        await response.aclose()
        await client.aclose()
        raise
    return Upstream(client, response, deadline)


async def open_chat(
    target: Target, body: dict, deadline: float | None = None
) -> Upstream:
    """Start a chat answer; the stream goes to the caller as it arrives.

    An engine that answers 400 to the optional streaming fields is asked once
    more without them; what the second answer says is what is reported.
    """
    deadline = CHAT_DEADLINE_SECONDS if deadline is None else deadline
    try:
        return await _open_chat(target, body, deadline)
    except PlaygroundError as exc:
        if exc.upstream == 400 and any(k in body for k in OPTIONAL_CHAT_FIELDS):
            plain = {k: v for k, v in body.items() if k not in OPTIONAL_CHAT_FIELDS}
            return await _open_chat(target, plain, deadline)
        raise


class SseReader:
    """Reads server-sent events from bytes as they arrive, one line at a time.

    Nothing is parsed twice: a complete line is read once and dropped. A line
    that never ends is refused at 1 MB.
    """

    MAX_LINE = 1024 * 1024

    def __init__(self) -> None:
        self._buffer = b""
        self.done = False

    def _line(self, raw: bytes) -> dict | None:
        text = raw.decode("utf-8", "replace").strip()
        if not text.startswith("data:"):
            return None
        data = text[5:].strip()
        if data == "[DONE]":
            self.done = True
            return None
        try:
            parsed = json.loads(data)
        except ValueError:
            return None
        return parsed if isinstance(parsed, dict) else None

    def feed(self, chunk: bytes) -> list[dict]:
        self._buffer += chunk
        events: list[dict] = []
        while b"\n" in self._buffer:
            raw, self._buffer = self._buffer.split(b"\n", 1)
            event = self._line(raw)
            if event is not None:
                events.append(event)
        if len(self._buffer) > self.MAX_LINE:
            raise PlaygroundError(502, "the engine's stream has a line that never ends")
        return events

    def flush(self) -> list[dict]:
        """The last frame, when the stream ended without a newline after it."""
        rest, self._buffer = self._buffer, b""
        event = self._line(rest) if rest else None
        return [event] if event is not None else []


def event_error(event: dict) -> str | None:
    """The words of an error event inside a stream, scrubbed, or ``None``."""
    found = event.get("error")
    if not found:
        return None
    if isinstance(found, dict):
        found = found.get("message") or json.dumps(found)
    return _scrub(str(found))[:600]


# ── Embedding ────────────────────────────────────────────────────────────────


def cosine(a: list[float], b: list[float]) -> float | None:
    """The similarity of two vectors, or ``None`` when one has no direction."""
    if len(a) != len(b) or not a:
        return None
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(x * x for x in b))
    if not na or not nb or math.isnan(na) or math.isnan(nb):
        return None
    return sum(x * y for x, y in zip(a, b)) / (na * nb)


def _embedding_answer(answer: Any, texts: list[str]) -> dict[str, Any]:
    data = answer.get("data") if isinstance(answer, dict) else None
    if not isinstance(data, list) or len(data) != len(texts):
        raise PlaygroundError(
            502, f"the engine answered {len(data or [])} vectors for {len(texts)} texts"
        )
    try:
        vectors = [list(map(float, (d or {}).get("embedding") or [])) for d in data]
    except (TypeError, ValueError) as exc:
        raise PlaygroundError(502, "a vector is not made of numbers") from exc
    usage = answer.get("usage") or {}
    tokens = usage.get("prompt_tokens") or usage.get("total_tokens")
    norms = [math.sqrt(sum(x * x for x in v)) for v in vectors]
    return {
        "dimensions": len(vectors[0]) if vectors else 0,
        "tokens": int(tokens) if isinstance(tokens, (int, float)) and tokens else None,
        "norms": [None if math.isnan(n) else round(n, 6) for n in norms],
        "preview": [[round(x, 5) for x in v[:8]] for v in vectors],
        "similarity": cosine(vectors[0], vectors[1]) if len(vectors) == 2 else None,
    }


async def embed(target: Target, texts: list[str]) -> dict[str, Any]:
    started = time.monotonic()
    answer = await _json(
        target,
        "/embeddings",
        {"model": target.model, "input": texts},
        TIMEOUTS["embedding"],
    )
    got = await asyncio.to_thread(_embedding_answer, answer, texts)
    got["seconds"] = round(time.monotonic() - started, 4)
    return got


# ── Decision ─────────────────────────────────────────────────────────────────

#: What the page calls a question type, and what the engine calls it.
DECISION_TYPES = {"choice": "choice", "yes_no": "noul", "score": "score"}


def decision_questions(questions: list[dict]) -> tuple[dict, dict]:
    """The engine's ``questions`` and the labels the answer is read against."""
    asked: dict[str, dict] = {}
    labels: dict[str, dict] = {}
    for index, q in enumerate(questions):
        qid = f"q{index}"
        kind = DECISION_TYPES[q["type"]]
        item: dict[str, Any] = {"type": kind, "instructions": q["text"]}
        options = list(q.get("options") or [])
        if kind == "choice":
            item["criteria"] = {f"o{i}": label for i, label in enumerate(options)}
        elif kind == "score":
            item["criteria"] = options
        asked[qid] = item
        labels[qid] = {"type": kind, "options": options}
    return asked, labels


def decision_bars(info: dict, answer: Any) -> list[dict[str, Any]]:
    """An answer as ``[{label, probability}]`` in the question's order, whatever
    shape the engine used for it. Unknown stays unknown: a missing probability is
    ``None``, never 0."""
    if info["type"] == "noul":
        p: float | None = answer if isinstance(answer, (int, float)) else None
        if isinstance(answer, dict):
            for key in ("noul", "probability", "value", "true", "p"):
                if isinstance(answer.get(key), (int, float)):
                    p = answer[key]
                    break
            if p is None and isinstance(answer.get("probabilities"), dict):
                probs = answer["probabilities"]
                p = probs.get("true", probs.get("yes"))
        if not isinstance(p, (int, float)):
            return [
                {"label": "true", "probability": None},
                {"label": "false", "probability": None},
            ]
        return [
            {"label": "true", "probability": float(p)},
            {"label": "false", "probability": 1.0 - float(p)},
        ]
    probs = answer.get("probabilities") if isinstance(answer, dict) else None
    probs = probs if isinstance(probs, dict) else {}
    rows: list[dict[str, Any]] = []
    for i, label in enumerate(info["options"]):
        keys = (f"o{i}", label) if info["type"] == "choice" else (i, str(i), label)
        value = next((probs[k] for k in keys if k in probs), None)
        rows.append(
            {
                "label": label,
                "probability": (
                    float(value) if isinstance(value, (int, float)) else None
                ),
            }
        )
    known = [r["probability"] for r in rows if r["probability"] is not None]
    total = sum(known)
    if known and total > 0:
        for r in rows:
            if r["probability"] is not None:
                r["probability"] = r["probability"] / total
    return rows


async def decide(target: Target, state: str, questions: list[dict]) -> dict[str, Any]:
    asked, labels = decision_questions(questions)
    started = time.monotonic()
    answer = await _json(
        target,
        "/systemone",
        {"model": target.model, "state": state, "questions": asked},
        TIMEOUTS["decision"],
        CAPS["small"],
    )
    answers = answer.get("answers", answer) if isinstance(answer, dict) else None
    if not isinstance(answers, dict):
        raise PlaygroundError(502, "the engine's answer holds no answers")
    return {
        "seconds": round(time.monotonic() - started, 4),
        "answers": [
            {
                "question": questions[i]["text"],
                "type": questions[i]["type"],
                "bars": decision_bars(labels[f"q{i}"], answers.get(f"q{i}")),
            }
            for i in range(len(questions))
        ],
    }


# ── Image ────────────────────────────────────────────────────────────────────

#: A picture side past this is not a picture this will say is fine.
MAX_SIDE = 32768

_PNG_END = b"\x00\x00\x00\x00IEND\xaeB`\x82"


def _sane(width: int | None, height: int | None) -> bool:
    return bool(width and height and 0 < width <= MAX_SIDE and 0 < height <= MAX_SIDE)


def image_facts(data: bytes) -> dict[str, Any] | None:
    """Width, height and type of a whole PNG, JPEG or WebP, or ``None`` when the
    bytes are not a complete picture with sane, non-zero dimensions."""
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        if len(data) < 45 or data[12:16] != b"IHDR" or data[8:12] != b"\x00\x00\x00\r":
            return None
        w, h = struct.unpack(">II", data[16:24])
        if not _sane(w, h) or not data.endswith(_PNG_END) or b"IDAT" not in data:
            return None
        return {"mime": "image/png", "width": w, "height": h}
    if data[:3] == b"\xff\xd8\xff":
        if not data.endswith(b"\xff\xd9"):
            return None
        pos = 2
        while pos + 9 < len(data):
            if data[pos] != 0xFF:
                pos += 1
                continue
            marker = data[pos + 1]
            if marker == 0xFF:
                pos += 1
                continue
            if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                h, w = struct.unpack(">HH", data[pos + 5 : pos + 9])
                if not _sane(w, h):
                    return None
                return {"mime": "image/jpeg", "width": w, "height": h}
            pos += 2 + struct.unpack(">H", data[pos + 2 : pos + 4])[0]
        return None
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP" and len(data) >= 30:
        if int.from_bytes(data[4:8], "little") + 8 != len(data):
            return None
        kind = data[12:16]
        if kind == b"VP8X":
            w = int.from_bytes(data[24:27], "little") + 1
            h = int.from_bytes(data[27:30], "little") + 1
        elif kind == b"VP8L" and data[20] == 0x2F:
            bits = int.from_bytes(data[21:25], "little")
            w, h = (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
        elif kind == b"VP8 " and data[23:26] == b"\x9d\x01\x2a":
            w = int.from_bytes(data[26:28], "little") & 0x3FFF
            h = int.from_bytes(data[28:30], "little") & 0x3FFF
        else:
            return None
        if not _sane(w, h):
            return None
        return {"mime": "image/webp", "width": w, "height": h}
    return None


def _decode_picture(encoded: str) -> tuple[bytes, dict[str, Any] | None]:
    data = base64.b64decode(encoded, validate=False)
    return data, image_facts(data)


#: Setting a LoRA by a call may take minutes the first time in a run: the
#: engine makes room for one then (336 s was seen on Qwen-Image-2512).
LORA_CALL_SECONDS = 900.0

#: One at a time per run, where a LoRA is set by a call: the engine keeps it for
#: every request until the next call, so "set this one, then draw" has to be one
#: step or two people draw with each other's LoRA.
_LORA_TURNS: dict[str, asyncio.Lock] = {}


async def _lora_call(target: Target, step: dict[str, Any]) -> None:
    # `use` writes the path from the port's root, and `base_url` ends in /v1.
    path = str(step.get("path") or "").removeprefix("/v1")
    await _body(
        target,
        "POST",
        path,
        timeout=LORA_CALL_SECONDS,
        cap=CAPS["small"],
        json=step.get("body") or {},
    )


async def paint(
    target: Target,
    prompt: str,
    *,
    size: str | None,
    steps: int | None,
    seed: int | None,
    lora: str | None = None,
) -> dict[str, Any]:
    """One picture, with the run's LoRA named ``lora`` or with none.

    Where the engine takes a LoRA in the request, its fields are added. Where it
    is told by a call, the call (or the one that ends a LoRA, for a plain
    picture) and the picture are one turn of the run."""
    if lora is not None and lora not in target.loras:
        raise PlaygroundError(400, f"run {target.run_id} has no LoRA named {lora}")
    use = target.loras[lora]["use"] if lora else {}
    by_call = next(
        (one["use"] for one in target.loras.values() if one["use"].get("call")),
        None,
    )
    if by_call is None:
        return await _paint(target, prompt, size, steps, seed, lora, use.get("request"))
    # ponytail: the call is made every time, also when the LoRA is unchanged;
    # remember the last one per run if the seconds it costs come to matter.
    async with _LORA_TURNS.setdefault(target.run_id, asyncio.Lock()):
        await _lora_call(target, use["call"] if lora else by_call["off"])
        return await _paint(target, prompt, size, steps, seed, lora, None)


async def _paint(
    target: Target,
    prompt: str,
    size: str | None,
    steps: int | None,
    seed: int | None,
    lora: str | None,
    extra: dict[str, Any] | None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        **(extra or {}),
        "model": target.model,
        "prompt": prompt,
        "n": 1,
        "response_format": "b64_json",
    }
    if size:
        body["size"] = size
    if steps:
        body["num_inference_steps"] = steps
    if seed is not None:
        body["seed"] = seed
    started = time.monotonic()
    answer = await _json(
        target, "/images/generations", body, TIMEOUTS["image"], CAPS["media"]
    )
    items = answer.get("data") if isinstance(answer, dict) else None
    encoded = (items[0] or {}).get("b64_json") if items else None
    if not encoded or not isinstance(encoded, str):
        raise PlaygroundError(502, "the engine answered no picture")
    try:
        data, facts = await asyncio.to_thread(_decode_picture, encoded)
    except ValueError as exc:
        raise PlaygroundError(502, "the picture is not valid base64") from exc
    if len(data) > MAX_ANSWER_BYTES:
        raise PlaygroundError(502, "the picture is larger than the page will take")
    return {
        "seconds": round(time.monotonic() - started, 3),
        "seed": seed,
        "lora": lora,
        "bytes": len(data),
        "decodable": facts is not None,
        "mime": facts["mime"] if facts else None,
        "width": facts["width"] if facts else None,
        "height": facts["height"] if facts else None,
        "image_base64": encoded if facts else "",
    }


# ── Speech ───────────────────────────────────────────────────────────────────


def wav_facts(data: bytes) -> dict[str, Any] | None:
    """Seconds, sample rate and the loudest sample of a 16-bit PCM WAV, or
    ``None`` when it is not one this can read. ``peak`` is 0 to 1."""
    if len(data) < 44 or data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        return None
    pos, rate, byte_rate, bits, fmt = 12, None, None, None, None
    while pos + 8 <= len(data):
        cid = data[pos : pos + 4]
        size = int.from_bytes(data[pos + 4 : pos + 8], "little")
        body = pos + 8
        if cid == b"fmt " and size >= 16:
            fmt = int.from_bytes(data[body : body + 2], "little")
            rate = int.from_bytes(data[body + 4 : body + 8], "little")
            byte_rate = int.from_bytes(data[body + 8 : body + 12], "little")
            bits = int.from_bytes(data[body + 14 : body + 16], "little")
        elif cid == b"data":
            available = len(data) - body
            if size in (0, 0xFFFFFFFF) or size > available:
                size = available
            if not byte_rate:
                return None
            peak: float | None = None
            if fmt == 1 and bits == 16:
                samples = struct.unpack(
                    f"<{size // 2}h", data[body : body + (size // 2) * 2]
                )
                peak = max((abs(s) for s in samples), default=0) / 32768.0
            return {"seconds": size / byte_rate, "sample_rate": rate, "peak": peak}
        pos = body + size + (size & 1)
    return None


async def voices(target: Target) -> list[str]:
    """The voices the engine lists; empty when it lists none."""
    try:
        raw = await _body(
            target, "GET", "/audio/voices", timeout=20.0, cap=CAPS["small"]
        )
        listed = await asyncio.to_thread(json.loads, raw)
    except (PlaygroundError, ValueError):
        return []
    if isinstance(listed, dict):
        listed = listed.get("voices") or listed.get("data") or []
    names = []
    for voice in listed if isinstance(listed, list) else []:
        name = (
            voice.get("id") or voice.get("name") if isinstance(voice, dict) else voice
        )
        if name:
            names.append(str(name)[:80])
    return names[:200]


def _wants_a_voice_to_copy(exc: PlaygroundError) -> bool:
    """Whether a refused phrase came from a model that only clones a voice:
    the benchmark's own reading of the refusal."""
    from spark_pulse.tools.benchmarking import (  # noqa: PLC0415
        _wants_a_voice_to_copy as benchmark_reading,
    )

    return exc.upstream == 400 and benchmark_reading(exc)


def _sample_voice(language: str | None) -> dict[str, Any]:
    from spark_pulse.tools.benchmarking import _clone_settings  # noqa: PLC0415

    return _clone_settings(language)[0]


def _speech_facts(data: bytes) -> dict[str, Any]:
    facts = wav_facts(data)
    return {
        "decodable": facts is not None,
        "audio_seconds": round(facts["seconds"], 3) if facts else None,
        "sample_rate": facts["sample_rate"] if facts else None,
        "silent": bool(facts and facts["peak"] is not None and facts["peak"] < 0.001),
        "audio_base64": base64.b64encode(data).decode("ascii"),
    }


async def speak(
    target: Target,
    text: str,
    voice: str | None,
    clone: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Speak ``text``. ``clone`` is what a model that only copies a voice needs:
    ``{"ref_audio": data URL, "ref_text": str}`` or ``{"sample": language}`` for
    the recording the benchmark ships."""
    body: dict[str, Any] = {
        "model": target.model,
        "input": text,
        "response_format": "wav",
    }
    if voice:
        body["voice"] = voice
    if clone:
        if clone.get("sample") is not None:
            body.update(await asyncio.to_thread(_sample_voice, clone["sample"] or None))
        else:
            body.update(
                task_type="Base",
                ref_audio=clone["ref_audio"],
                ref_text=clone.get("ref_text") or "",
            )
        body.pop("voice", None)
    started = time.monotonic()
    data = await _body(
        target,
        "POST",
        "/audio/speech",
        timeout=TIMEOUTS["speech"],
        cap=CAPS["media"],
        json=body,
    )
    facts = await asyncio.to_thread(_speech_facts, data)
    return {
        "seconds": round(time.monotonic() - started, 3),
        "bytes": len(data),
        **facts,
    }


# ── Transcription ────────────────────────────────────────────────────────────


async def transcribe(
    target: Target, data: bytes, filename: str, content_type: str, language: str | None
) -> dict[str, Any]:
    if len(data) > MAX_UPLOAD_BYTES:
        raise PlaygroundError(413, "that recording is larger than 25 MB")
    fields = {"model": target.model, "temperature": "0"}
    if language:
        fields["language"] = language
    started = time.monotonic()
    raw = await _body(
        target,
        "POST",
        "/audio/transcriptions",
        timeout=TIMEOUTS["transcription"],
        cap=CAPS["small"],
        data=fields,
        files={"file": (filename or "audio", data, content_type or "audio/wav")},
    )
    try:
        answer = await asyncio.to_thread(json.loads, raw)
    except ValueError as exc:
        raise PlaygroundError(
            502, "the engine answered something that is not JSON"
        ) from exc
    text = str(answer.get("text") or "") if isinstance(answer, dict) else ""
    return {"text": text[:200_000], "seconds": round(time.monotonic() - started, 3)}


# ── Check this model ─────────────────────────────────────────────────────────

#: A word of what is wrong with an answer that arrived. The page says each in
#: words; the server gives the code.
WRONG = (
    "empty_text",
    "zero_vector",
    "bad_vector",
    "no_answers",
    "bad_picture",
    "silent_audio",
    "bad_audio",
)


def _verdict(
    kind: str,
    verdict: str,
    *,
    reason: str | None = None,
    note: str | None = None,
    error: str | None = None,
    first: float | None = None,
    total: float | None = None,
    tokens: int | None = None,
    came_back: dict[str, Any] | None = None,
) -> dict[str, Any]:
    rate = None
    if tokens and total and first is not None and total - first > 0:
        rate = round(tokens / (total - first), 2)
    return {
        "kind": kind,
        "verdict": verdict,
        "reason": reason,
        "note": note,
        "error": error,
        "first_token_seconds": None if first is None else round(first, 3),
        "total_seconds": None if total is None else round(total, 3),
        "tokens": tokens,
        "tokens_per_second": rate,
        "came_back": came_back or {},
    }


async def _check_chat(target: Target) -> dict[str, Any]:
    # A budget a thinking model that ignores the switch can usually finish in.
    body = chat_body(
        target,
        [{"role": "user", "content": "Reply with one short sentence: hello."}],
        max_tokens=1024,
        temperature=0,
        thinking=False,
    )
    started = time.monotonic()
    upstream = await open_chat(target, body, CHECK_DEADLINE_SECONDS)
    reader = SseReader()
    chars, reasoned, first, tokens, finished = 0, False, None, None, False

    def read(events: list[dict]) -> str | None:
        nonlocal chars, reasoned, first, tokens, finished
        for event in events:
            failed = event_error(event)
            if failed:
                return failed
            choice = (event.get("choices") or [{}])[0] or {}
            delta = choice.get("delta") or {}
            said = delta.get("content") or ""
            thought = delta.get("reasoning_content") or delta.get("reasoning") or ""
            if (said or thought) and first is None:
                first = time.monotonic() - started
            chars += len(said)
            reasoned = reasoned or bool(thought)
            if choice.get("finish_reason"):
                finished = True
            usage = event.get("usage")
            if isinstance(usage, dict) and usage.get("completion_tokens"):
                tokens = int(usage["completion_tokens"])
        return None

    failed: str | None = None
    try:
        async for chunk in upstream.chunks():
            failed = read(reader.feed(chunk))
            if failed:
                break
        failed = failed or read(reader.flush())
    finally:
        await upstream.aclose()
    total = time.monotonic() - started
    if failed:
        return _verdict("chat", "failed", error=failed, first=first, total=total)
    ended = finished or reader.done
    came = {"characters": chars}
    if chars:
        return _verdict(
            "chat",
            "works",
            note=None if ended else "cut_short",
            first=first,
            total=total,
            tokens=tokens,
            came_back=came,
        )
    if reasoned:
        # It thought and produced no words inside the budget: it answers, and
        # the page says it only thought.
        return _verdict(
            "chat",
            "works",
            note="only_thought",
            first=first,
            total=total,
            tokens=tokens,
            came_back=came,
        )
    return _verdict(
        "chat",
        "looks_wrong",
        reason="empty_text",
        first=first,
        total=total,
        tokens=tokens,
    )


async def _check_embedding(target: Target) -> dict[str, Any]:
    started = time.monotonic()
    got = await embed(target, ["A short sentence to embed."])
    total = time.monotonic() - started
    norm = (got["norms"] or [None])[0]
    came = {"dimensions": got["dimensions"]}
    if not got["dimensions"] or norm is None:
        return _verdict("embedding", "looks_wrong", reason="bad_vector", total=total)
    if norm == 0:
        return _verdict("embedding", "looks_wrong", reason="zero_vector", total=total)
    return _verdict("embedding", "works", total=total, came_back=came)


async def _check_decision(target: Target) -> dict[str, Any]:
    started = time.monotonic()
    got = await decide(
        target,
        "The battery lasts two days and the screen is sharp.",
        [{"type": "yes_no", "text": "The review is positive.", "options": []}],
    )
    total = time.monotonic() - started
    bars = (got["answers"] or [{}])[0].get("bars") or []
    known = [b["probability"] for b in bars if b["probability"] is not None]
    if not known or any(math.isnan(p) or p < 0 or p > 1 for p in known):
        return _verdict("decision", "looks_wrong", reason="no_answers", total=total)
    return _verdict(
        "decision", "works", total=total, came_back={"answers": len(got["answers"])}
    )


async def _check_image(target: Target) -> dict[str, Any]:
    got = await paint(
        target, "a red circle on a white background", size="256x256", steps=None, seed=1
    )
    if not got["decodable"]:
        return _verdict(
            "image", "looks_wrong", reason="bad_picture", total=got["seconds"]
        )
    return _verdict(
        "image",
        "works",
        total=got["seconds"],
        came_back={"width": got["width"], "height": got["height"]},
    )


async def _check_speech(target: Target) -> dict[str, Any]:
    names = await voices(target)
    note = None
    try:
        got = await speak(target, "Hello, this is a test.", names[0] if names else None)
    except PlaygroundError as exc:
        if not _wants_a_voice_to_copy(exc):
            raise
        # A model that only copies a voice: give it the benchmark's recording.
        got = await speak(target, "Hello, this is a test.", None, {"sample": "en"})
        note = "cloned_sample"
    if not got["decodable"]:
        return _verdict(
            "speech", "looks_wrong", reason="bad_audio", total=got["seconds"]
        )
    if got["silent"] or not got["audio_seconds"]:
        return _verdict(
            "speech", "looks_wrong", reason="silent_audio", total=got["seconds"]
        )
    return _verdict(
        "speech",
        "works",
        note=note,
        total=got["seconds"],
        came_back={"audio_seconds": got["audio_seconds"]},
    )


async def _check_transcription(target: Target) -> dict[str, Any]:
    from pathlib import Path  # noqa: PLC0415

    clips = tools.benchmarking.bench_audio()
    clip = clips.get("en") or next(iter(clips.values()))
    data = await asyncio.to_thread(Path(clip["path"]).read_bytes)
    got = await transcribe(target, data, Path(clip["path"]).name, "audio/wav", "en")
    if not got["text"].strip():
        return _verdict(
            "transcription", "looks_wrong", reason="empty_text", total=got["seconds"]
        )
    return _verdict(
        "transcription",
        "works",
        total=got["seconds"],
        came_back={"words": len(got["text"].split())},
    )


async def check(target: Target) -> dict[str, Any]:
    """One small, safe request for the run's kind, and a verdict.

    ``works``; ``looks_wrong`` (it answered, and the answer is empty, silent,
    undecodable or not a number: ``reason`` says which); or ``failed`` with the
    engine's own words in ``error``. A figure that was not measured is ``None``.
    """
    try:
        return await KINDS[target.kind].check(target)
    except PlaygroundError as exc:
        if exc.status == 502:
            return _verdict(target.kind, "failed", error=exc.detail)
        raise
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 — a verdict, whatever went wrong
        return _verdict(
            target.kind, "failed", error=_scrub(f"{type(exc).__name__}: {exc}")[:400]
        )


@dataclass(frozen=True)
class Kind:
    """One kind the Playground talks to: how it is checked."""

    check: Callable[[Target], Any]


KINDS: dict[str, Kind] = {
    "chat": Kind(_check_chat),
    "embedding": Kind(_check_embedding),
    "decision": Kind(_check_decision),
    "image": Kind(_check_image),
    "speech": Kind(_check_speech),
    "transcription": Kind(_check_transcription),
}
