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

import base64
import json
import math
import struct
import time
from dataclasses import dataclass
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

    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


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
            }
        )
    return out


def _engine_key(record: dict) -> str:
    """The key the engine asks for, when the run's own settings carry one.

    Read from the run's environment on the server, added to the request here and
    never sent to the browser.
    """
    env = record.get("env") or (record.get("params") or {}).get("env") or {}
    if isinstance(env, dict):
        for name in ("VLLM_API_KEY", "OPENAI_API_KEY", "API_KEY"):
            if env.get(name):
                return str(env[name])
    return ""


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
    port = int(record.get("port") or 8000)
    host = tools.readiness.api_host_of(record)
    key = _engine_key(record)
    model = str(record.get("served_model") or record.get("model") or "").strip()
    return Target(
        run_id=run_id,
        kind=served,
        base_url=f"http://{host}:{port}/v1",
        model=model,
        headers={"Authorization": f"Bearer {key}"} if key else {},
        engine=str(record.get("engine") or ""),
        name=str(record.get("name") or ""),
    )


# ── Transport ────────────────────────────────────────────────────────────────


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


def _engine_words(response: httpx.Response, body: bytes) -> str:
    """What the engine said was wrong, in its own words, kept short."""
    text = body.decode("utf-8", "replace").strip()
    try:
        parsed = json.loads(text)
        found = parsed.get("error", parsed) if isinstance(parsed, dict) else parsed
        if isinstance(found, dict):
            found = found.get("message") or found.get("detail") or found
        text = found if isinstance(found, str) else json.dumps(found)
    except ValueError:
        pass
    return f"{response.status_code} {text[:600]}".strip()


class Upstream:
    """An open streamed answer. Closing it closes the engine's connection, which
    is what makes the engine stop generating."""

    def __init__(self, client: httpx.AsyncClient, response: httpx.Response) -> None:
        self._client = client
        self._response = response
        self.closed = False

    async def chunks(self) -> AsyncIterator[bytes]:
        try:
            async for chunk in self._response.aiter_raw():
                yield chunk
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


async def _send(
    target: Target,
    method: str,
    path: str,
    *,
    timeout: float,
    stream: bool = False,
    **kwargs: Any,
) -> tuple[httpx.AsyncClient, httpx.Response]:
    client = _client(timeout)
    try:
        request = client.build_request(
            method,
            f"{target.base_url}{path}",
            headers=target.headers,
            **kwargs,
        )
        response = await client.send(request, stream=stream)
    except httpx.HTTPError as exc:
        await client.aclose()
        raise PlaygroundError(
            502, f"the engine did not answer: {type(exc).__name__}: {exc}"[:400]
        ) from exc
    if response.status_code >= 300:
        try:
            body = await response.aread()
        finally:
            await response.aclose()
            await client.aclose()
        raise PlaygroundError(502, _engine_words(response, body))
    return client, response


async def _json(target: Target, path: str, body: dict, timeout: float) -> Any:
    client, response = await _send(target, "POST", path, timeout=timeout, json=body)
    try:
        return response.json()
    except ValueError as exc:
        raise PlaygroundError(
            502, "the engine answered something that is not JSON"
        ) from exc
    finally:
        await response.aclose()
        await client.aclose()


# ── Chat ─────────────────────────────────────────────────────────────────────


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


async def open_chat(target: Target, body: dict) -> Upstream:
    """Start a chat answer; the stream goes to the caller untouched."""
    client, response = await _send(
        target,
        "POST",
        "/chat/completions",
        timeout=TIMEOUTS["chat"],
        stream=True,
        json=body,
    )
    return Upstream(client, response)


def _sse_events(text: str) -> list[dict]:
    events = []
    for line in text.splitlines():
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if not data or data == "[DONE]":
            continue
        try:
            parsed = json.loads(data)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            events.append(parsed)
    return events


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


async def embed(target: Target, texts: list[str]) -> dict[str, Any]:
    started = time.monotonic()
    answer = await _json(
        target,
        "/embeddings",
        {"model": target.model, "input": texts},
        TIMEOUTS["embedding"],
    )
    data = answer.get("data") if isinstance(answer, dict) else None
    if not isinstance(data, list) or len(data) != len(texts):
        raise PlaygroundError(
            502, f"the engine answered {len(data or [])} vectors for {len(texts)} texts"
        )
    vectors = [list(map(float, (d or {}).get("embedding") or [])) for d in data]
    usage = answer.get("usage") or {}
    tokens = usage.get("prompt_tokens") or usage.get("total_tokens")
    norms = [math.sqrt(sum(x * x for x in v)) for v in vectors]
    return {
        "dimensions": len(vectors[0]) if vectors else 0,
        "tokens": int(tokens) if isinstance(tokens, (int, float)) and tokens else None,
        "norms": [None if math.isnan(n) else round(n, 6) for n in norms],
        "preview": [[round(x, 5) for x in v[:8]] for v in vectors],
        "similarity": cosine(vectors[0], vectors[1]) if len(vectors) == 2 else None,
        "seconds": round(time.monotonic() - started, 4),
    }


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


def image_facts(data: bytes) -> dict[str, Any] | None:
    """Width, height and type of a PNG, JPEG or WebP, or ``None`` when the bytes
    are not a picture this can read."""
    if data[:8] == b"\x89PNG\r\n\x1a\n" and len(data) >= 24:
        w, h = struct.unpack(">II", data[16:24])
        return {"mime": "image/png", "width": w, "height": h}
    if data[:3] == b"\xff\xd8\xff":
        pos = 2
        while pos + 9 < len(data):
            if data[pos] != 0xFF:
                pos += 1
                continue
            marker = data[pos + 1]
            if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                h, w = struct.unpack(">HH", data[pos + 5 : pos + 9])
                return {"mime": "image/jpeg", "width": w, "height": h}
            pos += 2 + struct.unpack(">H", data[pos + 2 : pos + 4])[0]
        return None
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return {"mime": "image/webp", "width": None, "height": None}
    return None


async def paint(
    target: Target,
    prompt: str,
    *,
    size: str | None,
    steps: int | None,
    seed: int | None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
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
    answer = await _json(target, "/images/generations", body, TIMEOUTS["image"])
    items = answer.get("data") if isinstance(answer, dict) else None
    encoded = (items[0] or {}).get("b64_json") if items else None
    if not encoded:
        raise PlaygroundError(502, "the engine answered no picture")
    try:
        data = base64.b64decode(encoded, validate=False)
    except ValueError as exc:
        raise PlaygroundError(502, "the picture is not valid base64") from exc
    if len(data) > MAX_ANSWER_BYTES:
        raise PlaygroundError(502, "the picture is larger than the page will take")
    facts = image_facts(data)
    return {
        "seconds": round(time.monotonic() - started, 3),
        "seed": seed,
        "bytes": len(data),
        "decodable": facts is not None,
        "mime": facts["mime"] if facts else None,
        "width": facts["width"] if facts else None,
        "height": facts["height"] if facts else None,
        "image_base64": base64.b64encode(data).decode("ascii"),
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
        client, response = await _send(target, "GET", "/audio/voices", timeout=20.0)
    except PlaygroundError:
        return []
    try:
        listed = response.json()
    except ValueError:
        return []
    finally:
        await response.aclose()
        await client.aclose()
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


async def speak(target: Target, text: str, voice: str | None) -> dict[str, Any]:
    body: dict[str, Any] = {
        "model": target.model,
        "input": text,
        "response_format": "wav",
    }
    if voice:
        body["voice"] = voice
    started = time.monotonic()
    client, response = await _send(
        target, "POST", "/audio/speech", timeout=TIMEOUTS["speech"], json=body
    )
    try:
        data = await response.aread()
    finally:
        await response.aclose()
        await client.aclose()
    if len(data) > MAX_ANSWER_BYTES:
        raise PlaygroundError(502, "the recording is larger than the page will take")
    facts = wav_facts(data)
    return {
        "seconds": round(time.monotonic() - started, 3),
        "bytes": len(data),
        "decodable": facts is not None,
        "audio_seconds": round(facts["seconds"], 3) if facts else None,
        "sample_rate": facts["sample_rate"] if facts else None,
        "silent": bool(facts and facts["peak"] is not None and facts["peak"] < 0.001),
        "audio_base64": base64.b64encode(data).decode("ascii"),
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
    client, response = await _send(
        target,
        "POST",
        "/audio/transcriptions",
        timeout=TIMEOUTS["transcription"],
        data=fields,
        files={"file": (filename or "audio", data, content_type or "audio/wav")},
    )
    try:
        answer = response.json()
    finally:
        await response.aclose()
        await client.aclose()
    text = str(answer.get("text") or "") if isinstance(answer, dict) else ""
    return {"text": text, "seconds": round(time.monotonic() - started, 3)}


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
    error: str | None = None,
    first: float | None = None,
    total: float | None = None,
    tokens: int | None = None,
) -> dict[str, Any]:
    rate = None
    if tokens and total and first is not None and total - first > 0:
        rate = round(tokens / (total - first), 2)
    return {
        "kind": kind,
        "verdict": verdict,
        "reason": reason,
        "error": error,
        "first_token_seconds": None if first is None else round(first, 3),
        "total_seconds": None if total is None else round(total, 3),
        "tokens": tokens,
        "tokens_per_second": rate,
    }


async def _check_chat(target: Target) -> dict[str, Any]:
    body = chat_body(
        target,
        [{"role": "user", "content": "Reply with one short sentence: hello."}],
        max_tokens=256,
        temperature=0,
        thinking=False,
    )
    started = time.monotonic()
    upstream = await open_chat(target, body)
    text, first, tokens, raw = "", None, None, ""
    try:
        async for chunk in upstream.chunks():
            raw += chunk.decode("utf-8", "replace")
            if first is None:
                for event in _sse_events(raw):
                    delta = ((event.get("choices") or [{}])[0] or {}).get("delta") or {}
                    spoken = (
                        delta.get("content")
                        or delta.get("reasoning_content")
                        or delta.get("reasoning")
                    )
                    if spoken:
                        first = time.monotonic() - started
                        break
    finally:
        await upstream.aclose()
    total = time.monotonic() - started
    for event in _sse_events(raw):
        delta = ((event.get("choices") or [{}])[0] or {}).get("delta") or {}
        text += delta.get("content") or ""
        usage = event.get("usage")
        if isinstance(usage, dict) and usage.get("completion_tokens"):
            tokens = int(usage["completion_tokens"])
    seen = text.strip()
    if not seen and first is None:
        return _verdict(
            "chat", "looks_wrong", reason="empty_text", total=total, tokens=tokens
        )
    if not seen:
        # Only thinking came back inside the small budget: it answered, with
        # nothing to read yet. Say so rather than call it working.
        return _verdict(
            "chat",
            "looks_wrong",
            reason="empty_text",
            first=first,
            total=total,
            tokens=tokens,
        )
    return _verdict("chat", "works", first=first, total=total, tokens=tokens)


async def _check_embedding(target: Target) -> dict[str, Any]:
    started = time.monotonic()
    got = await embed(target, ["A short sentence to embed."])
    total = time.monotonic() - started
    norm = (got["norms"] or [None])[0]
    if not got["dimensions"] or norm is None:
        return _verdict("embedding", "looks_wrong", reason="bad_vector", total=total)
    if norm == 0:
        return _verdict("embedding", "looks_wrong", reason="zero_vector", total=total)
    return _verdict("embedding", "works", total=total, tokens=None)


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
    return _verdict("decision", "works", total=total)


async def _check_image(target: Target) -> dict[str, Any]:
    got = await paint(
        target, "a red circle on a white background", size="256x256", steps=None, seed=1
    )
    if not got["decodable"]:
        return _verdict(
            "image", "looks_wrong", reason="bad_picture", total=got["seconds"]
        )
    return _verdict("image", "works", total=got["seconds"])


async def _check_speech(target: Target) -> dict[str, Any]:
    names = await voices(target)
    got = await speak(target, "Hello, this is a test.", names[0] if names else None)
    if not got["decodable"]:
        return _verdict(
            "speech", "looks_wrong", reason="bad_audio", total=got["seconds"]
        )
    if got["silent"] or not got["audio_seconds"]:
        return _verdict(
            "speech", "looks_wrong", reason="silent_audio", total=got["seconds"]
        )
    return _verdict("speech", "works", total=got["seconds"])


async def _check_transcription(target: Target) -> dict[str, Any]:
    clips = tools.benchmarking.bench_audio()
    clip = clips.get("en") or next(iter(clips.values()))
    from pathlib import Path  # noqa: PLC0415

    data = Path(clip["path"]).read_bytes()
    got = await transcribe(target, data, Path(clip["path"]).name, "audio/wav", "en")
    if not got["text"].strip():
        return _verdict(
            "transcription", "looks_wrong", reason="empty_text", total=got["seconds"]
        )
    return _verdict("transcription", "works", total=got["seconds"])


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
    except Exception as exc:  # noqa: BLE001 — a verdict, whatever went wrong
        return _verdict(
            target.kind, "failed", error=f"{type(exc).__name__}: {exc}"[:400]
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
