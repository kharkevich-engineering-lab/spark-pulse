"""A stub engine: ``stub-serve MODEL --host H --port N``."""

import json
import os
import signal
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def say(text: str) -> None:
    print(f"stub: {text}", flush=True)


def main(argv: list[str]) -> int:
    model, host, port = "", "0.0.0.0", 8000
    rest = iter(argv)
    for arg in rest:
        if arg == "--port":
            port = int(next(rest))
        elif arg == "--host":
            host = next(rest)
        elif not arg.startswith("-") and not model:
            model = arg
    say(
        f"argv={json.dumps(argv)} uid={os.getuid()} gid={os.getgid()} cwd={os.getcwd()}"
    )

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):  # noqa: N802
            if self.path.startswith("/health"):
                body = {"status": "ok"}
            elif self.path.rstrip("/").endswith("/models"):
                body = {
                    "object": "list",
                    "data": [{"id": model or "stub", "object": "model"}],
                }
            else:
                self.send_response(404)
                self.end_headers()
                return
            data = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = ThreadingHTTPServer((host, port), Handler)

    def on_term(signum, _frame):
        say(f"SIGTERM received (signal {signum}), shutting down")
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, on_term)
    say(f"listening on {host}:{port} for model {model!r}")
    server.serve_forever()
    say("exited cleanly")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
