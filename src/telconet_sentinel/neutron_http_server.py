"""Temporary HTTP endpoint. Only the experiment's stdin controls readiness."""

import re
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread


class HealthHandler(BaseHTTPRequestHandler):
    ready = True

    def do_GET(self) -> None:
        if not re.fullmatch(r"/healthz(?:\?probe=[a-f0-9]{16})?", self.path):
            self.send_error(404)
            return
        ready = HealthHandler.ready
        body = b"telconet-ready" if ready else b"starting"
        self.send_response(200 if ready else 503)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def serve() -> None:
    server: ThreadingHTTPServer | None = None
    try:
        for line in sys.stdin:
            state = line.strip()
            if state == "closed":
                if server:
                    server.shutdown()
                    server.server_close()
                    server = None
            elif state in ("ready", "unavailable"):
                HealthHandler.ready = state == "ready"
                if server is None:
                    server = ThreadingHTTPServer(("10.20.0.10", 18080), HealthHandler)
                    Thread(
                        target=server.serve_forever,
                        args=(0.05,),
                        daemon=True,
                    ).start()
            else:
                raise ValueError("unexpected HTTP control state")
            print(state, flush=True)
    finally:
        if server:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    serve()
