"""A small OpenAI-compatible server, for tools that benchmark one.

``/v1/models``, and ``/v1/chat/completions`` and ``/v1/completions`` both
streaming (server-sent events, one token a chunk, a final ``usage`` chunk) and
not. It answers instantly with a fixed word, which is what a load generator
needs in order to finish: it is measuring the client, not a model.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MODEL = "stub-model"
WORD = " word"


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):  # silence
        pass

    def _send_json(self, payload: dict, status: int = 200) -> None:
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802
        if self.path.rstrip("/").endswith("/models"):
            self._send_json(
                {"object": "list", "data": [{"id": MODEL, "object": "model"}]}
            )
        elif self.path.startswith("/health"):
            self._send_json({"status": "ok"})
        else:
            self._send_json({"error": "not found"}, 404)

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        request = json.loads(self.rfile.read(length) or b"{}")
        chat = self.path.rstrip("/").endswith("/chat/completions")
        count = int(
            request.get("max_tokens") or request.get("max_completion_tokens") or 8
        )
        count = max(1, min(count, 256))
        prompt_tokens = max(
            1,
            len(
                json.dumps(
                    request.get("messages") or request.get("prompt") or ""
                ).split()
            ),
        )
        usage = {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": count,
            "total_tokens": prompt_tokens + count,
        }

        def chunk(text: str, finish: str | None = None) -> dict:
            if chat:
                choice = {
                    "index": 0,
                    "delta": {"content": text} if text else {},
                    "finish_reason": finish,
                }
                return {
                    "object": "chat.completion.chunk",
                    "model": MODEL,
                    "choices": [choice],
                }
            return {
                "object": "text_completion",
                "model": MODEL,
                "choices": [{"index": 0, "text": text, "finish_reason": finish}],
            }

        if not request.get("stream"):
            text = WORD * count
            choice = (
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": text},
                    "finish_reason": "length",
                }
                if chat
                else {"index": 0, "text": text, "finish_reason": "length"}
            )
            self._send_json(
                {
                    "object": "chat.completion" if chat else "text_completion",
                    "model": MODEL,
                    "choices": [choice],
                    "usage": usage,
                }
            )
            return

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()

        def emit(payload: str) -> None:
            data = f"data: {payload}\n\n".encode()
            self.wfile.write(f"{len(data):x}\r\n".encode() + data + b"\r\n")
            self.wfile.flush()

        for _ in range(count):
            emit(json.dumps(chunk(WORD)))
        emit(json.dumps(chunk("", "length")))
        final = chunk("")
        final["choices"] = []
        final["usage"] = usage
        emit(json.dumps(final))
        emit("[DONE]")
        self.wfile.write(b"0\r\n\r\n")
        self.wfile.flush()


def serve(port: int = 0) -> tuple[ThreadingHTTPServer, str]:
    """Start the stub on ``port`` (0 picks one); returns it and its ``/v1`` URL."""
    server = ThreadingHTTPServer(("127.0.0.1", port), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}/v1"
