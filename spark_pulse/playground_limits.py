"""Bound a Playground request before anything parses it.

A pure ASGI layer, outside the others: a declared ``Content-Length`` over the
limit is refused at once, and a body with none (or a lying one) is counted as it
is read and stopped at the limit. The upload is refused by size before it is
spooled whole.
"""

from __future__ import annotations

import json

from starlette.types import ASGIApp, Message, Receive, Scope, Send

PREFIX = "/api/playground/"

#: Most bytes a request body may hold, by route. A recording gets its 25 MB and a
#: little for the form around it; a chat holds pictures as data URLs.
LIMITS = {
    "transcription": 26 * 1024 * 1024,
    "chat": 16 * 1024 * 1024,
    "speech": 12 * 1024 * 1024,
}
DEFAULT_LIMIT = 256 * 1024


def limit_for(path: str) -> int:
    return LIMITS.get(path.rstrip("/").rsplit("/", 1)[-1], DEFAULT_LIMIT)


class PlaygroundLimits:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] != "http"
            or scope["method"] not in ("POST", "PUT", "PATCH")
            or not scope["path"].startswith(PREFIX)
        ):
            await self.app(scope, receive, send)
            return
        limit = limit_for(scope["path"])
        declared = dict(scope.get("headers", ())).get(b"content-length", b"")
        if declared.isdigit() and int(declared) > limit:
            await self._refuse(send, limit)
            return
        seen = 0
        exceeded = False

        async def counted() -> Message:
            nonlocal seen, exceeded
            message = await receive()
            if message["type"] == "http.request":
                seen += len(message.get("body", b""))
                if seen > limit:
                    # The app must see a failure, never a complete body: a
                    # valid document followed by padding must not start work.
                    exceeded = True
                    return {"type": "http.disconnect"}
            return message

        refused = False

        async def tracked(message: Message) -> None:
            nonlocal refused
            if not exceeded:
                await send(message)
            elif message["type"] == "http.response.start" and not refused:
                refused = True
                await self._refuse(send, limit)

        try:
            await self.app(scope, counted, tracked)
        except Exception:
            # The app failed on the body it was refused (a disconnect); the
            # answer is still 413.
            if not exceeded:
                raise
            if not refused:
                await self._refuse(send, limit)

    @staticmethod
    async def _refuse(send: Send, limit: int) -> None:
        body = json.dumps(
            {"detail": f"that request is larger than {limit // 1024} KB"}
        ).encode()
        await send(
            {
                "type": "http.response.start",
                "status": 413,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                    (b"connection", b"close"),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})
