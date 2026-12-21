"""HTTP over Unix domain sockets, stdlib only.

A socket-mode daemon listens on ``~/.nebo/daemons/<key>.sock`` instead of a
TCP port. Its address is written as a URL so it can travel through every
place a daemon URL already does on the CLI/MCP side (``--url``,
``NEBO_CLI_URL``). The SDK is not a consumer: it reaches a local daemon by
writing files, and ``nb.init(uri="unix://…")`` is rejected.

    unix://<percent-encoded absolute socket path>[/path-prefix]

Two entry points, matching the two ways nebo already speaks HTTP:

- :func:`urlopen` — a drop-in for ``urllib.request.urlopen`` that also
  understands ``unix://``. Every other scheme is handed to the real
  ``urllib.request.urlopen`` untouched.
- :class:`UnixHTTPConnection` — the ``http.client`` connection underneath
  it, usable directly by a caller that manages keep-alive itself.
"""

from __future__ import annotations

import http.client
import os
import socket
import urllib.parse
import urllib.request
from typing import Any

SCHEME = "unix"
_PREFIX = f"{SCHEME}://"


def is_unix_url(url: object) -> bool:
    return isinstance(url, str) and url.lower().startswith(_PREFIX)


def unix_url(socket_path: Any) -> str:
    """The base URL for a daemon listening on ``socket_path``."""
    path = os.path.abspath(os.fspath(socket_path))
    return _PREFIX + urllib.parse.quote(path, safe="")


def parse_unix_url(url: str) -> tuple[str, str]:
    """Split a ``unix://`` URL into ``(socket_path, path_prefix)``.

    Parsed by hand: ``urlsplit().hostname`` lowercases, which would corrupt
    a case-sensitive socket path.
    """
    if not is_unix_url(url):
        raise ValueError(f"not a unix:// URL: {url!r}")
    netloc, _, rest = url[len(_PREFIX):].partition("/")
    prefix = ("/" + rest).rstrip("/") if rest else ""
    return urllib.parse.unquote(netloc), prefix


class UnixHTTPConnection(http.client.HTTPConnection):
    """``http.client.HTTPConnection`` over an ``AF_UNIX`` stream socket.

    ``host`` is the socket path, raw or percent-encoded (urllib hands its
    handlers the decoded form, a ``unix://`` netloc is the encoded one).
    """

    def __init__(self, host: str, port: Any = None, timeout: Any = socket._GLOBAL_DEFAULT_TIMEOUT, **kwargs: Any) -> None:
        self.socket_path = host if host.startswith("/") else urllib.parse.unquote(host)
        super().__init__("localhost", timeout=timeout, **kwargs)

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        if self.timeout is not socket._GLOBAL_DEFAULT_TIMEOUT:
            sock.settimeout(self.timeout)
        try:
            sock.connect(self.socket_path)
        except OSError:
            sock.close()
            raise
        self.sock = sock


class _UnixHandler(urllib.request.AbstractHTTPHandler):
    """Teaches a urllib opener the ``unix`` scheme."""

    def unix_open(self, req: urllib.request.Request):
        return self.do_open(UnixHTTPConnection, req)

    def unix_request(self, req: urllib.request.Request):
        # Otherwise urllib sends the socket path as the Host header.
        if not req.has_header("Host"):
            req.add_unredirected_header("Host", "localhost")
        return self.do_request_(req)

    def unix_response(self, request: urllib.request.Request, response: Any):
        # urllib's HTTPErrorProcessor only covers http/https; without this a
        # 4xx/5xx would come back as an ordinary response and callers that
        # catch HTTPError would silently treat it as success.
        code = response.status
        if not (200 <= code < 300):
            response = self.parent.error(
                "http", request, response, code, response.reason, response.headers
            )
        return response


_opener: Any = None


def urlopen(req: Any, timeout: Any = socket._GLOBAL_DEFAULT_TIMEOUT):
    """``urllib.request.urlopen`` that also opens ``unix://`` URLs."""
    url = req if isinstance(req, str) else req.full_url
    if not is_unix_url(url):
        # Looked up at call time, so tests that monkeypatch
        # urllib.request.urlopen keep working.
        return urllib.request.urlopen(req, timeout=timeout)
    global _opener
    if _opener is None:
        _opener = urllib.request.build_opener(_UnixHandler)
    return _opener.open(req, timeout=timeout)
