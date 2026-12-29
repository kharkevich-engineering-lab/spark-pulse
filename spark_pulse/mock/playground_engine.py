"""A simulated engine for the Playground: believable answers, offline.

Simulation swaps the transport, not the logic: the Playground's own requests go
to this handler instead of a node, and it answers each operation the way the
real engines do (a streamed chat with its thinking and its usage, a vector, a
picture, a spoken WAV). Nothing is stored.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import math
import re
import struct
import uuid
import zlib
from typing import AsyncIterator

import httpx

from spark_pulse.mock import assistant_model

THINKING = "The person greets me. A short, friendly answer is enough."
ANSWER = (
    "Hello! I am running on a simulated engine, so this answer is made up, "
    "but it streams the way a real one does: a few words at a time, with the "
    "thinking apart from the reply and the counts at the end."
)
#: Said when the message asks for Markdown, to see how each piece is drawn.
MARKDOWN = (
    "## Markdown\n\n"
    "An answer can hold **bold**, *italic*, `code` and a "
    "[link](https://github.com/kharkevich-engineering-lab/spark-pulse).\n\n"
    "1. A numbered list\n2. With a second line\n   - and one inside it\n\n"
    "| Kind | Drawn as |\n| --- | --- |\n| Table | A table |\n"
    "| Code | A block with a copy button |\n\n"
    '```python\ndef greet(name: str) -> str:\n    return f"Hello, {name}"\n```\n\n'
    "> This answer is made up: it comes from a simulated engine."
)


class _Stream(httpx.AsyncByteStream):
    def __init__(self, parts: AsyncIterator[bytes]) -> None:
        self._parts = parts

    async def __aiter__(self) -> AsyncIterator[bytes]:
        async for part in self._parts:
            yield part

    async def aclose(self) -> None:
        close = getattr(self._parts, "aclose", None)
        if close:
            await close()


def _event(payload: dict) -> bytes:
    return b"data: " + json.dumps(payload).encode() + b"\n\n"


async def _tool_parts(body: dict) -> AsyncIterator[bytes]:
    """A turn of the assistant: the reply in pieces, a tool call's arguments in
    two, the way a tool-calling engine streams them."""
    reply = assistant_model.reply(body.get("messages") or [])
    for word in re.findall(r"\S+\s*", reply.think):
        await asyncio.sleep(0.02)
        yield _event({"choices": [{"delta": {"reasoning_content": word}}]})
    for piece in re.findall(r"\s*\S+\s*", reply.text):
        await asyncio.sleep(0.02)
        yield _event({"choices": [{"delta": {"content": piece}}]})
    for index, (name, args) in enumerate(reply.calls):
        await asyncio.sleep(0.15)
        text = json.dumps(args)
        half = len(text) // 2
        first = {
            "index": index,
            "id": f"call_{uuid.uuid4().hex[:12]}",
            "type": "function",
            "function": {"name": name, "arguments": text[:half]},
        }
        rest = {"index": index, "function": {"arguments": text[half:]}}
        yield _event({"choices": [{"delta": {"tool_calls": [first]}}]})
        yield _event({"choices": [{"delta": {"tool_calls": [rest]}}]})
    finish = "tool_calls" if reply.calls else "stop"
    yield _event({"choices": [{"delta": {}, "finish_reason": finish}]})
    prompt = sum(len(str(m.get("content"))) for m in body.get("messages") or []) // 4
    words = len(reply.text.split()) + len(reply.think.split())
    yield _event(
        {
            "choices": [],
            "usage": {"prompt_tokens": max(prompt, 1), "completion_tokens": words},
        }
    )
    yield b"data: [DONE]\n\n"


async def _chat_parts(body: dict) -> AsyncIterator[bytes]:
    last = ""
    for message in reversed(body.get("messages") or []):
        content = message.get("content")
        if isinstance(content, list):
            content = " ".join(
                p.get("text", "") for p in content if isinstance(p, dict)
            )
        if message.get("role") == "user" and content:
            last = str(content)
            break
    thinking = (body.get("chat_template_kwargs") or {}).get(
        "enable_thinking"
    ) is not False
    reply = ANSWER if not last else f"You said: {last[:200]}. {ANSWER}"
    if "markdown" in last.lower():
        reply = MARKDOWN
    words = reply.split(" ")[: max(1, int(body.get("max_tokens") or 1024))]
    if thinking:
        for word in THINKING.split(" "):
            await asyncio.sleep(0.01)
            yield _event({"choices": [{"delta": {"reasoning_content": word + " "}}]})
    for word in words:
        await asyncio.sleep(0.02)
        yield _event({"choices": [{"delta": {"content": word + " "}}]})
    yield _event({"choices": [{"delta": {}, "finish_reason": "stop"}]})
    prompt = sum(len(str(m.get("content"))) for m in body.get("messages") or []) // 4
    yield _event(
        {
            "choices": [],
            "usage": {
                "prompt_tokens": max(prompt, 1),
                "completion_tokens": len(words)
                + (len(THINKING.split(" ")) if thinking else 0),
            },
        }
    )
    yield b"data: [DONE]\n\n"


def _vector(text: str, size: int = 384) -> list[float]:
    """A stable unit vector for a text: the same text, the same vector, and
    texts that share words land near each other."""
    out = [0.0] * size
    for word in re.findall(r"\w+", text.lower()) or [""]:
        digest = hashlib.sha256(word.encode()).digest()
        for i in range(0, 32, 2):
            index = int.from_bytes(digest[i : i + 2], "big") % size
            out[index] += 1.0 if digest[i] % 2 else -1.0
    norm = math.sqrt(sum(x * x for x in out)) or 1.0
    return [x / norm for x in out]


def _png(width: int, height: int, seed: int) -> bytes:
    rows = b""
    for y in range(height):
        row = bytearray([0])
        for x in range(width):
            row += bytes(
                (
                    (x * 255 // max(width, 1) + seed) % 256,
                    y * 255 // max(height, 1),
                    150,
                )
            )
        rows += bytes(row)

    def chunk(kind: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(kind + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", crc)

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(rows))
        + chunk(b"IEND", b"")
    )


def _wav(seconds: float = 1.5, rate: int = 16000) -> bytes:
    count = int(seconds * rate)
    samples = struct.pack(
        f"<{count}h",
        *(int(9000 * math.sin(2 * math.pi * 220 * i / rate)) for i in range(count)),
    )
    header = b"RIFF" + struct.pack("<I", 36 + len(samples)) + b"WAVEfmt "
    header += struct.pack("<IHHIIHH", 16, 1, 1, rate, rate * 2, 2, 16)
    return header + b"data" + struct.pack("<I", len(samples)) + samples


def _decision(body: dict) -> dict:
    answers: dict = {}
    for qid, q in (body.get("questions") or {}).items():
        kind = q.get("type")
        if kind == "noul":
            answers[qid] = {"noul": 0.82}
            continue
        criteria = q.get("criteria") or {}
        keys = (
            list(criteria) if isinstance(criteria, dict) else list(range(len(criteria)))
        )
        weights = [0.6 / (i + 1) + 0.05 for i in range(len(keys))]
        total = sum(weights)
        answers[qid] = {"probabilities": {k: w / total for k, w in zip(keys, weights)}}
    return {"answers": answers}


async def _handle(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    if path.endswith("/chat/completions"):
        body = json.loads(request.content or b"{}")
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=_Stream(
                _tool_parts(body) if body.get("tools") else _chat_parts(body)
            ),
        )
    if path.endswith("/embeddings"):
        body = json.loads(request.content or b"{}")
        texts = body.get("input") or []
        texts = [texts] if isinstance(texts, str) else texts
        return httpx.Response(
            200,
            json={
                "data": [
                    {"index": i, "embedding": _vector(t)} for i, t in enumerate(texts)
                ],
                "usage": {"prompt_tokens": sum(len(t.split()) for t in texts)},
            },
        )
    if path.endswith("/systemone"):
        return httpx.Response(200, json=_decision(json.loads(request.content or b"{}")))
    if path.endswith("/images/generations"):
        body = json.loads(request.content or b"{}")
        width, _, height = str(body.get("size") or "512x512").partition("x")
        await asyncio.sleep(0.4)
        png = _png(
            int(width or 512) // 4, int(height or 512) // 4, int(body.get("seed") or 0)
        )
        return httpx.Response(
            200, json={"data": [{"b64_json": base64.b64encode(png).decode()}]}
        )
    if path.endswith(("/set_lora", "/unmerge_lora_weights")):
        return httpx.Response(200, json={"status": "ok", "message": "simulated"})
    if path.endswith("/audio/voices"):
        return httpx.Response(200, json={"voices": ["alloy", "ember", "juniper"]})
    if path.endswith("/audio/speech"):
        await asyncio.sleep(0.3)
        return httpx.Response(
            200, content=_wav(), headers={"content-type": "audio/wav"}
        )
    if path.endswith("/audio/transcriptions"):
        await asyncio.sleep(0.3)
        return httpx.Response(
            200,
            json={"text": "This is a simulated transcript of the recording you sent."},
        )
    return httpx.Response(404, json={"error": {"message": f"no route {path}"}})


def transport() -> httpx.AsyncBaseTransport:
    return httpx.MockTransport(_handle)
