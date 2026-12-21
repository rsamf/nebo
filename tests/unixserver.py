"""A throwaway HTTP server on a Unix socket, for tests.

pytest's ``tmp_path`` is too long for a ``sun_path``, so the socket lives in
a short ``/tmp`` directory that is removed on exit.
"""

from __future__ import annotations

import contextlib
import http.server
import shutil
import socketserver
import tempfile
import threading
from pathlib import Path
from typing import Callable, Iterator


class _Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


class Recorder:
    """What the server saw, in arrival order."""

    def __init__(self) -> None:
        self.requests: list[dict] = []


def make_handler(recorder: Recorder, respond: Callable[[dict], tuple[int, dict, bytes]]):
    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _handle(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            seen = {
                "method": self.command,
                "path": self.path,
                "headers": {k.lower(): v for k, v in self.headers.items()},
                "body": self.rfile.read(length) if length else b"",
            }
            recorder.requests.append(seen)
            status, headers, body = respond(seen)
            self.send_response(status)
            for k, v in headers.items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _handle

        def log_message(self, *args) -> None:  # client_address is "" on AF_UNIX
            pass

    return Handler


def _default_respond(seen: dict) -> tuple[int, dict, bytes]:
    return 200, {"Content-Type": "application/json"}, b'{"ok": true}'


@contextlib.contextmanager
def unix_http_server(
    respond: Callable[[dict], tuple[int, dict, bytes]] = _default_respond,
    path: str | Path | None = None,
) -> Iterator[tuple[str, Recorder]]:
    """Serve on a Unix socket; yields ``(socket_path, recorder)``."""
    tmp = None
    if path is None:
        tmp = tempfile.mkdtemp(prefix="nb", dir="/tmp")
        path = Path(tmp) / "s.sock"
    recorder = Recorder()
    server = _Server(str(path), make_handler(recorder, respond))
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
    )
    thread.start()
    try:
        yield str(path), recorder
    finally:
        server.shutdown()
        server.server_close()
        if tmp:
            shutil.rmtree(tmp, ignore_errors=True)
