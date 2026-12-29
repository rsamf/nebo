"""The browser gateway — one TCP port in front of every project's daemon.

Project daemons listen on Unix sockets (``nebo.core.registry``), which the
CLI and MCP bridge dial directly. A browser cannot, so this process holds
the one well-known TCP port (7861) and forwards by path:

    /                     a page listing the live projects
    /p/<project>/<rest>   -> /<rest> on that project's socket

Design constraints, all deliberate:

- **Stdlib only, protocol-agnostic.** The gateway reads one request head,
  picks a socket, and copies bytes. It never parses a response and knows
  nothing about nebo's API, so it can front daemons from any nebo version —
  projects each install their own. It must not import the web stack.
- **One request per connection.** Every project shares this origin, so a
  browser may reuse a connection for a different project. Rather than parse
  HTTP framing to re-route mid-connection, the gateway forces
  ``Connection: close`` upstream, forwards exactly the first request's
  ``Content-Length`` bytes, and discards anything after it. A request body
  with no length (chunked) is refused with 411 for the same reason: an
  undelimited body is how a second request would slip through.
- **WebSockets are spliced — after the daemon says 101.** A
  ``Upgrade: websocket`` request keeps its connection headers, but nothing
  the client sends is forwarded until the daemon has answered ``101``;
  only then are the two sockets piped until either side closes. A refusal
  is relayed and the connection ends. Any other ``Upgrade`` (``h2c`` from
  ``curl --http2``) is hop-by-hop noise: the header is dropped and the
  request is handled like every other one. Splicing on the mere presence of
  the header would hand the rest of the connection to the first project.
- **It has no token of its own — a project's token is the gateway's.** The
  daemons enforce access; the gateway never checks a request it forwards.
  What it adds is on its own surface, from two facts each daemon publishes
  in its registry entry (a digest of its token; whether reads need it):
  the project list — and the names in an ``unknown_project`` reply — omit a
  read-private project unless its token is presented, and a gateway bound
  beyond loopback serves only projects that *have* a token (one without
  gates nothing, writes included). The token arrives as ``X-Nebo-Token``,
  ``?token=``, or the ``nebo_token`` cookie that ``/?token=…`` sets, and the
  cookie is read for the gateway's own replies **only**: it is never turned
  into a header for the daemon. A cookie rides on any request a page on
  this site can cause (another port on localhost is the same site), so
  promoting it to a credential would let such a page act with the user's
  token. The UI reads the cookie itself and sends the token explicitly.
- **It says what it is.** Every response the gateway generates itself (never
  one it relays) carries ``X-Nebo-Gateway``, which is how the SDK and CLI
  tell "you reached the gateway" from "the daemon said no".

The price is no keep-alive on the browser path — one connection per fetch,
which is negligible on loopback or a LAN.
"""

from __future__ import annotations

import argparse
import asyncio
import html
import http
import ipaddress
import json
import re
import signal
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from typing import Optional
from urllib.parse import parse_qs, quote, unquote

from nebo.core import registry

PREFIX = registry.PROJECT_PREFIX
MAX_HEAD = 64 * 1024
HEAD_TIMEOUT_S = 10.0
# How long a daemon may take to answer a WebSocket handshake.
UPGRADE_TIMEOUT_S = 30.0
_CHUNK = 64 * 1024
# After answering a request itself, the gateway half-closes and keeps reading
# this long before closing: closing a socket with unread input (a body it
# never consumed, a pipelined request) makes the kernel send a reset, which
# can destroy the very response the client is waiting for.
_LINGER_S = 0.25
# How long `ensure_gateway` waits for a gateway it spawned to bind.
_START_WAIT_S = 5.0
_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
_HOP_HEADERS = {"connection", "keep-alive", "proxy-connection", "x-forwarded-prefix"}
# Dropped too unless the request is a WebSocket handshake.
_UPGRADE_HEADERS = {"upgrade", "http2-settings"}
# Where a browser keeps the token for the project list. Readable by scripts
# on purpose: the UI sends it to daemons itself (ui/src/lib/auth.ts).
TOKEN_COOKIE = "nebo_token"
_COOKIE_MAX_AGE_S = 365 * 24 * 3600


def is_loopback(host: str) -> bool:
    """Whether a bind address is reachable from this machine only. An
    unresolved hostname is assumed not to be."""
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _cookie_token(headers: dict[str, str]) -> Optional[str]:
    for part in headers.get("cookie", "").split(";"):
        name, _, value = part.strip().partition("=")
        if name == TOKEN_COOKIE and value:
            return unquote(value)
    return None


def _token_cookie(token: str) -> str:
    """The Set-Cookie value that remembers ``token`` — or, for an empty
    one, forgets it."""
    age = _COOKIE_MAX_AGE_S if token else 0
    return f"{TOKEN_COOKIE}={quote(token, safe='')}; Path=/; Max-Age={age}; SameSite=Lax"


def _parse_head(head: bytes) -> tuple[str, list[str], dict[str, str]]:
    """Split an HTTP head into its start line, its raw header lines (for
    forwarding verbatim) and a lower-cased lookup of them."""
    lines = head[:-4].decode("latin-1").split("\r\n")
    headers: dict[str, str] = {}
    for line in lines[1:]:
        name, sep, value = line.partition(":")
        if sep:
            headers[name.strip().lower()] = value.strip()
    return lines[0], lines[1:], headers


def _content_length(headers: dict[str, str]) -> Optional[int]:
    """The declared body length — 0 when absent, ``None`` when malformed."""
    try:
        length = int(headers.get("content-length") or 0)
    except ValueError:
        return None
    return length if length >= 0 else None


def _hostname(host_header: str) -> str:
    """The hostname part of a Host header (IPv6 brackets kept)."""
    host = host_header.strip()
    if host.startswith("["):
        return host.split("]", 1)[0] + "]"
    return host.rsplit(":", 1)[0] if ":" in host else host


def _index_page(
    entries: list[registry.Entry],
    host_header: str,
    *,
    token: Optional[str] = None,
    locked: bool = False,
    withheld: bool = False,
    remembered: bool = False,
) -> bytes:
    """The project list. ``token`` is what the request presented: a project
    that has a token shows where it lives on disk only to someone holding
    it (as its ``/health`` does). ``locked``: some project needs a token this request
    didn't present, so offer somewhere to enter one. ``withheld``: some
    project has no token and this gateway is not serving it. ``remembered``:
    the browser sent a token cookie, so offer to drop it."""
    rows = []
    for e in entries:
        if e.socket:
            href = f"{PREFIX}{e.name}/"
        else:
            # A direct-TCP daemon serves its own UI; link to it on whatever
            # hostname the browser used to reach us.
            href = f"http://{_hostname(host_header) or 'localhost'}:{e.port}/"
        where = e.workspace if not e.token_sha256 or e.accepts(token) else ""
        rows.append(
            f'<a class="p" href="{html.escape(href, quote=True)}">'
            f'<b>{html.escape(e.name)}</b>'
            f'<span>{html.escape(where)}</span></a>'
        )
    body = "\n".join(rows)
    if not (rows or locked or withheld):
        body = (
            '<p class="empty">No nebo daemons are running.<br>'
            "Start one with <code>nebo serve</code> in a project directory.</p>"
        )
    refresh = '<meta http-equiv="refresh" content="5">'
    if locked:
        prompt = (
            "Some projects need a different API token." if remembered
            else "Some projects need an API token."
        )
        body += (
            '\n<form class="t" method="get" action="/">'
            f'<label for="token">{prompt}</label>'
            '<div><input id="token" name="token" type="password" required '
            'autocomplete="current-password" placeholder="nb_…">'
            "<button>Show</button></div></form>"
        )
        # A timed reload would wipe a half-typed token.
        refresh = (
            "<script>setInterval(function(){var t=document.getElementById('token');"
            "if(document.activeElement!==t&&!t.value)location.reload()},5000)</script>"
        )
    if withheld:
        body += (
            '\n<p class="note">Projects with no API token are served on '
            "localhost only. Start one with <code>nebo serve --api-token …</code> "
            "to reach it here.</p>"
        )
    if remembered:
        # The UI keeps its own copy per project in localStorage (same
        # origin), so forgetting means dropping those too.
        body += (
            '\n<p class="note"><a href="/?token=" onclick="'
            "for(var k of Object.keys(localStorage))"
            "if(k.indexOf('nebo.api_token')===0)localStorage.removeItem(k)"
            '">Forget the token on this device</a></p>'
        )
    page = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
{refresh}
<title>nebo projects</title>
<style>
:root {{ color-scheme: light dark; }}
body {{ font: 16px/1.4 system-ui, sans-serif; margin: 0 auto; max-width: 40rem; padding: 1.5rem 1rem; }}
h1 {{ font-size: 1.1rem; font-weight: 600; margin: 0 0 1rem; }}
a.p {{ display: block; padding: .8rem 1rem; margin: 0 0 .6rem; border: 1px solid #8884;
  border-radius: .6rem; text-decoration: none; color: inherit; }}
a.p:hover, a.p:focus {{ border-color: #888; }}
a.p b {{ display: block; }}
a.p span {{ display: block; font: 12px ui-monospace, monospace; opacity: .65; overflow-wrap: anywhere; }}
.empty {{ opacity: .7; }}
form.t {{ margin: 1rem 0 0; }}
form.t label {{ display: block; margin: 0 0 .4rem; }}
form.t div {{ display: flex; gap: .5rem; }}
form.t input {{ flex: 1; min-width: 0; font: inherit; padding: .5rem .7rem;
  border: 1px solid #8886; border-radius: .5rem; background: transparent; color: inherit; }}
form.t button {{ font: inherit; padding: .5rem 1rem; border: 1px solid #8886;
  border-radius: .5rem; background: transparent; color: inherit; }}
.note {{ font-size: .85rem; opacity: .7; }}
.note a {{ color: inherit; }}
code {{ font: 14px ui-monospace, monospace; }}
</style></head><body>
<h1>nebo projects</h1>
{body}
</body></html>
"""
    return page.encode("utf-8")


@dataclass
class _Request:
    method: str
    path: str
    query: str  # "" or "?a=b"
    version: str
    header_lines: list[str]
    headers: dict[str, str]


class _Client:
    """One browser connection, and the gateway's own way of answering it."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.reader = reader
        self.writer = writer
        self.head_only = False  # set once the request is known to be a HEAD

    async def reply(
        self,
        status: int,
        body: bytes = b"",
        content_type: str = "application/json",
        headers: Optional[dict[str, str]] = None,
    ) -> None:
        lines = [
            f"HTTP/1.1 {status} {http.HTTPStatus(status).phrase}",
            f"Content-Type: {content_type}",
            f"Content-Length: {len(body)}",
            "Cache-Control: no-store",
            "Connection: close",
            f"{registry.GATEWAY_HEADER}: 1",
        ]
        lines += [f"{k}: {v}" for k, v in (headers or {}).items()]
        self.writer.write(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"))
        if not self.head_only:
            self.writer.write(body)
        await self.writer.drain()
        # Half-close and drain (see _LINGER_S). A client that has read its
        # response closes at once, so this rarely waits.
        if self.writer.can_write_eof():
            self.writer.write_eof()
        try:
            while await asyncio.wait_for(self.reader.read(_CHUNK), _LINGER_S):
                pass
        except (asyncio.TimeoutError, ConnectionError, ValueError):
            pass

    async def json(self, status: int, payload: dict) -> None:
        await self.reply(status, json.dumps(payload).encode("utf-8"))


class Gateway:
    """The listening gateway. ``start()`` binds; ``stop()`` tears down."""

    def __init__(self, host: str = "localhost", port: Optional[int] = None) -> None:
        self.host = host
        self.port = registry.gateway_port() if port is None else port
        # Bound to this machine only: projects with no token are served too.
        self.local = is_loopback(host)
        self._server: Optional[asyncio.AbstractServer] = None
        self._lock: Optional[registry.GatewayLock] = None
        self._tasks: set[asyncio.Task] = set()
        # Socket-mode project name -> workspace key, as of the last registry
        # scan. Only a hint: every hit is re-checked against the registry, so
        # a restarted or dead daemon is never served from memory.
        self._names: dict[str, str] = {}

    @property
    def open_connections(self) -> int:
        return len(self._tasks)

    async def start(self) -> None:
        self._lock = registry.GatewayLock.acquire()
        try:
            self._server = await asyncio.start_server(
                self._on_client, self.host, self.port, limit=MAX_HEAD
            )
        except BaseException:
            self._lock.release()
            self._lock = None
            raise
        self.port = self._server.sockets[0].getsockname()[1]
        self._lock.publish(self.host, self.port)

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
        for task in list(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        if self._server is not None:
            try:
                await self._server.wait_closed()
            except Exception:
                pass
            self._server = None
        if self._lock is not None:
            self._lock.release()
            self._lock = None

    # ── Connection handling ────────────────────────────────────────────

    async def _on_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        if task is not None:
            self._tasks.add(task)
        try:
            client = _Client(reader, writer)
            request = await self._read_request(client)
            if request is not None:
                route = await self._route(client, request)
                if route is not None:
                    await self._forward(client, request, *route)
        except (ConnectionError, asyncio.IncompleteReadError, OSError):
            pass
        finally:
            if task is not None:
                self._tasks.discard(task)
            try:
                writer.close()
            except Exception:
                pass

    async def _read_request(self, client: _Client) -> Optional[_Request]:
        """The one request this connection gets, or ``None`` after answering
        a malformed one."""
        try:
            head = await asyncio.wait_for(
                client.reader.readuntil(b"\r\n\r\n"), HEAD_TIMEOUT_S
            )
        except asyncio.LimitOverrunError:
            await client.json(431, {"error": "request_head_too_large"})
            return None
        except asyncio.IncompleteReadError as e:
            if e.partial:
                await client.json(400, {"error": "bad_request"})
            return None
        except asyncio.TimeoutError:
            await client.json(408, {"error": "request_timeout"})
            return None

        start_line, header_lines, headers = _parse_head(head)
        parts = start_line.split(" ")
        if len(parts) != 3 or not parts[2].startswith("HTTP/"):
            await client.json(400, {"error": "bad_request"})
            return None
        method, target, version = parts
        # Browsers send origin-form; tolerate absolute-form from a proxy.
        if "://" in target.split("?", 1)[0]:
            target = "/" + target.split("://", 1)[1].partition("/")[2]
        path, _, query = target.partition("?")
        client.head_only = method == "HEAD"
        return _Request(
            method, path, f"?{query}" if query else "", version, header_lines, headers
        )

    def _serves(self, entry: registry.Entry) -> bool:
        """Whether this gateway offers ``entry`` at all. A project with no
        token gates nothing, so it stays on this machine."""
        return self.local or entry.token_sha256 is not None

    def _visible(self, token: Optional[str]) -> tuple[list[registry.Entry], bool, bool]:
        """The live projects someone presenting ``token`` may be shown, and
        whether any was left out for wanting a token (``locked``) or for
        having none (``withheld``)."""
        live = registry.list_live()
        served = [e for e in live if self._serves(e)]
        shown = [e for e in served if e.readable_with(token)]
        return shown, len(shown) < len(served), len(served) < len(live)

    async def _index(self, client: _Client, request: _Request) -> None:
        headers = request.headers
        query = parse_qs(request.query[1:], keep_blank_values=True)
        if "token" in query:
            # The token form, or a link someone was sent. Remember it and
            # get it out of the address bar; it is not checked here — which
            # projects it opens is the list's business.
            await client.reply(303, b"", "text/plain", {
                "Location": "/", "Set-Cookie": _token_cookie(query["token"][-1]),
            })
            return
        cookie = _cookie_token(headers)
        token = headers.get("x-nebo-token") or cookie
        shown, locked, withheld = self._visible(token)
        page = _index_page(
            shown, headers.get("host", ""), token=token,
            locked=locked, withheld=withheld, remembered=cookie is not None,
        )
        await client.reply(200, page, "text/html; charset=utf-8")

    def _rescan(self) -> None:
        self._names = {e.name: e.key for e in registry.list_live() if e.socket}

    def _find(self, name: str) -> Optional[registry.Entry]:
        """The live socket daemon called ``name``. A miss leaves ``_names``
        freshly scanned."""
        key = self._names.get(name)
        if key is not None:
            entry = registry.lookup(key)
            if entry is not None and entry.name == name:
                return entry
        self._rescan()
        key = self._names.get(name)
        return registry.lookup(key) if key is not None else None

    async def _route(
        self, client: _Client, request: _Request
    ) -> Optional[tuple[str, str, registry.Entry]]:
        """``(project, rest of path, entry)`` for a request to forward;
        otherwise answers it here and returns ``None``."""
        path = request.path
        if path == "/":
            await self._index(client, request)
            return None
        if not path.startswith(PREFIX):
            await client.json(404, {
                "error": "not_found",
                "detail": (
                    "this is the nebo gateway; each project's UI and API live "
                    "under /p/<project>/ — see / for the list"
                ),
            })
            return None

        name, slash, rest = path[len(PREFIX):].partition("/")
        valid = bool(_NAME_RE.match(name))
        if valid and not slash:
            # Relative asset URLs only resolve under the trailing slash.
            await client.reply(
                308, b"", "text/plain",
                {"Location": f"{PREFIX}{name}/{request.query}"},
            )
            return None
        if valid:
            entry = self._find(name)
        else:
            entry = None
            self._rescan()
        if entry is None:
            headers = request.headers
            token = (
                headers.get("x-nebo-token")
                or (parse_qs(request.query[1:]).get("token") or [None])[-1]
                or _cookie_token(headers)
            )
            await client.json(404, {
                "error": "unknown_project",
                "projects": sorted(e.name for e in self._visible(token)[0] if e.socket),
            })
            return None
        if not self._serves(entry):
            await client.json(403, {
                "error": "project_has_no_token",
                "detail": (
                    f"project '{name}' has no API token, so this gateway serves "
                    "it on localhost only — restart it with "
                    "`nebo serve --api-token <token>` to reach it from here"
                ),
            })
            return None
        return name, rest, entry

    async def _forward(
        self, client: _Client, request: _Request, name: str, rest: str,
        entry: registry.Entry,
    ) -> None:
        headers = request.headers
        websocket = headers.get("upgrade", "").strip().lower() == "websocket"
        if "transfer-encoding" in headers:
            await client.json(411, {
                "error": "length_required",
                "detail": "the nebo gateway needs a Content-Length on request bodies",
            })
            return
        length = _content_length(headers)
        if length is None:
            await client.json(400, {"error": "bad_content_length"})
            return

        unreachable = {"error": "daemon_unreachable", "project": name}
        try:
            up_reader, up_writer = await asyncio.open_unix_connection(entry.socket)
        except OSError:
            await client.json(502, unreachable)
            return

        dropped = _HOP_HEADERS if websocket else _HOP_HEADERS | _UPGRADE_HEADERS
        kept = [
            line for line in request.header_lines
            if line.partition(":")[0].strip().lower() not in dropped
        ]
        kept.append("Connection: Upgrade" if websocket else "Connection: close")
        kept.append(f"X-Forwarded-Prefix: {PREFIX}{name}")
        start_line = f"{request.method} /{rest}{request.query} {request.version}"
        try:
            up_writer.write(("\r\n".join([start_line, *kept]) + "\r\n\r\n").encode("latin-1"))
            await up_writer.drain()
            if websocket:
                accepted = await self._relay_handshake(client, up_reader)
                if accepted is None:
                    await client.json(502, unreachable)
                if not accepted:
                    return
            inbound = asyncio.ensure_future(
                self._client_to_upstream(client.reader, up_writer, None if websocket else length)
            )
            outbound = asyncio.ensure_future(self._pipe(up_reader, client.writer))
            try:
                # Whichever side finishes first ends the exchange: the daemon
                # closing means the response is complete; the client closing
                # means nobody is left to read it (as nginx treats an abort).
                await asyncio.wait({inbound, outbound}, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for task in (inbound, outbound):
                    task.cancel()
                await asyncio.gather(inbound, outbound, return_exceptions=True)
        finally:
            try:
                up_writer.close()
            except Exception:
                pass

    @staticmethod
    async def _relay_handshake(
        client: _Client, up_reader: asyncio.StreamReader
    ) -> Optional[bool]:
        """Relay the daemon's answer to a WebSocket handshake.

        ``True`` only for ``101`` — the caller may then splice. ``False`` for
        anything else: an ordinary response, relayed (exactly its
        ``Content-Length``, since the daemon was not asked to close), after
        which the exchange is over and nothing further from the client ever
        reaches the daemon. ``None`` if the daemon never answered.
        """
        try:
            head = await asyncio.wait_for(
                up_reader.readuntil(b"\r\n\r\n"), UPGRADE_TIMEOUT_S
            )
        except (asyncio.TimeoutError, asyncio.IncompleteReadError,
                asyncio.LimitOverrunError, ConnectionError, OSError):
            return None
        client.writer.write(head)
        await client.writer.drain()
        status_line, _, headers = _parse_head(head)
        status = status_line.split(" ")
        if len(status) >= 2 and status[1] == "101":
            return True
        remaining = _content_length(headers) or 0
        try:
            while remaining > 0:
                data = await asyncio.wait_for(
                    up_reader.read(min(_CHUNK, remaining)), UPGRADE_TIMEOUT_S
                )
                if not data:
                    break
                remaining -= len(data)
                client.writer.write(data)
                await client.writer.drain()
        except (asyncio.TimeoutError, ConnectionError, OSError):
            pass
        return False

    @staticmethod
    async def _pipe(src: asyncio.StreamReader, dst: asyncio.StreamWriter) -> None:
        try:
            while data := await src.read(_CHUNK):
                dst.write(data)
                await dst.drain()
        except (ConnectionError, OSError):
            pass

    @staticmethod
    async def _client_to_upstream(
        src: asyncio.StreamReader, dst: asyncio.StreamWriter, length: Optional[int]
    ) -> None:
        """Forward the request body. ``length=None`` (an upgraded connection)
        splices everything; otherwise exactly ``length`` bytes are forwarded
        and whatever the client sends afterwards is read and dropped, so a
        second request on this connection reaches no daemon."""
        try:
            remaining = length
            while True:
                data = await src.read(_CHUNK)
                if not data:
                    return
                if remaining is None:
                    dst.write(data)
                    await dst.drain()
                elif remaining > 0:
                    dst.write(data[:remaining])
                    remaining -= min(remaining, len(data))
                    await dst.drain()
        except (ConnectionError, OSError):
            pass


async def serve_gateway(
    host: str = "localhost",
    port: Optional[int] = None,
    *,
    exit_when_idle: bool = False,
    idle_exit_s: float = 60.0,
) -> None:
    """Run the gateway until cancelled — or, with ``exit_when_idle``, until
    no project daemon has been alive and no connection open for
    ``idle_exit_s`` (an auto-started gateway cleans itself up)."""
    gateway = Gateway(host, port)
    await gateway.start()
    try:
        if not exit_when_idle:
            await asyncio.Event().wait()
        tick = min(10.0, idle_exit_s / 4)
        last_busy = time.monotonic()
        while True:
            await asyncio.sleep(tick)
            if gateway.open_connections or registry.list_live():
                last_busy = time.monotonic()
            elif time.monotonic() - last_busy >= idle_exit_s:
                return
    finally:
        await gateway.stop()


def port_in_use(port: int) -> bool:
    """Whether something is listening on ``port`` on this machine."""
    for family, addr in ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")):
        try:
            with socket.socket(family, socket.SOCK_STREAM) as s:
                s.settimeout(0.5)
                if s.connect_ex((addr, port)) == 0:
                    return True
        except OSError:
            continue
    return False


def ensure_gateway(port: Optional[int] = None) -> tuple[bool, str]:
    """Make sure a gateway is running; start a detached one if not.

    Returns ``(True, base_url)`` or ``(False, reason)``. The spawned gateway
    exits by itself once every project daemon is gone.
    """
    url = registry.gateway_url()
    if url:
        return True, url
    if port is None:
        port = registry.gateway_port()
    proc = subprocess.Popen(
        [sys.executable, "-m", "nebo.server.gateway",
         "--port", str(port), "--exit-when-idle"],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, start_new_session=True,
    )
    deadline = time.monotonic() + _START_WAIT_S
    while True:
        # Checked after the spawn exits too: another `nebo serve` may have
        # won the race to start one at the same moment.
        url = registry.gateway_url()
        if url:
            return True, url
        if proc.poll() is not None or time.monotonic() >= deadline:
            break
        time.sleep(0.02)
    if proc.poll() is None:
        proc.terminate()
        return False, f"the gateway did not come up on port {port} within {_START_WAIT_S:.0f}s"
    if port_in_use(port):
        return False, f"port {port} is in use by another program"
    return False, f"the gateway failed to start on port {port} (exit code {proc.returncode})"


def run(host: str = "localhost", port: Optional[int] = None, *, exit_when_idle: bool = False) -> int:
    """Serve until interrupted; returns a process exit status."""

    async def _serve() -> None:
        task = asyncio.ensure_future(
            serve_gateway(host, port, exit_when_idle=exit_when_idle)
        )
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, task.cancel)
            except (NotImplementedError, RuntimeError):
                pass
        try:
            await task
        except asyncio.CancelledError:
            pass

    try:
        asyncio.run(_serve())
    except registry.RegistryError as e:  # incl. GatewayRunningError
        print(f"nebo gateway: {e}", file=sys.stderr)
        return 1
    except OSError as e:
        shown = port if port is not None else registry.gateway_port()
        print(f"nebo gateway: cannot listen on {host}:{shown} — {e}", file=sys.stderr)
        return 1
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="nebo gateway",
        description="Serve every running nebo project's UI from one port.",
    )
    parser.add_argument("--host", default="localhost",
                        help="Interface to bind (default: localhost; use 0.0.0.0 "
                             "to reach projects from other devices)")
    parser.add_argument("--port", type=int, default=None,
                        help="Port (default: NEBO_GATEWAY_PORT or 7861)")
    parser.add_argument("--exit-when-idle", action="store_true",
                        help="Exit once no project daemon has been running for a minute")
    args = parser.parse_args(argv)
    return run(args.host, args.port, exit_when_idle=args.exit_when_idle)


if __name__ == "__main__":
    sys.exit(main())
