"""The browser gateway — one TCP port in front of every project's daemon.

Project daemons listen on Unix sockets (``nebo.core.registry``), which the
CLI, MCP bridge and SDK dial directly. A browser cannot, so this process
holds the one well-known TCP port (7861) and forwards by path:

    /                     a page listing the live projects
    /p/<project>/<rest>   -> /<rest> on that project's socket
    /_nebo/gateway        identity JSON (how `nebo serve` recognises us)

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

The price is no keep-alive on the browser path — one connection per fetch,
which is negligible on loopback or a LAN.
"""

from __future__ import annotations

import argparse
import asyncio
import html
import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
from typing import Any, Optional

from nebo.core import registry

PREFIX = "/p/"
IDENTITY_PATH = "/_nebo/gateway"
MAX_HEAD = 64 * 1024
HEAD_TIMEOUT_S = 10.0
# How long a daemon may take to answer a WebSocket handshake.
UPGRADE_TIMEOUT_S = 30.0
_CHUNK = 64 * 1024
# After refusing a request whose body we never read, keep reading briefly
# before closing: closing a socket with unread input makes the kernel send a
# reset, which can destroy the very error response the client is waiting for.
_LINGER_S = 0.25
_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
_HOP_HEADERS = {"connection", "keep-alive", "proxy-connection", "x-forwarded-prefix"}
# Dropped too unless the request is a WebSocket handshake.
_UPGRADE_HEADERS = {"upgrade", "http2-settings"}
_REASONS = {
    200: "OK", 308: "Permanent Redirect", 400: "Bad Request",
    404: "Not Found", 408: "Request Timeout", 411: "Length Required",
    431: "Request Header Fields Too Large", 502: "Bad Gateway",
}


def _version() -> str:
    try:
        from nebo import __version__

        return str(__version__)
    except Exception:
        return ""


def _hostname(host_header: str) -> str:
    """The hostname part of a Host header (IPv6 brackets kept)."""
    host = host_header.strip()
    if host.startswith("["):
        return host.split("]", 1)[0] + "]"
    return host.rsplit(":", 1)[0] if ":" in host else host


def _index_page(entries: list[registry.Entry], host_header: str) -> bytes:
    rows = []
    for e in entries:
        if e.socket:
            href = f"{PREFIX}{e.name}/"
        else:
            # A direct-TCP daemon serves its own UI; link to it on whatever
            # hostname the browser used to reach us.
            href = f"http://{_hostname(host_header) or 'localhost'}:{e.port}/"
        rows.append(
            f'<a class="p" href="{html.escape(href, quote=True)}">'
            f'<b>{html.escape(e.name)}</b>'
            f'<span>{html.escape(e.workspace)}</span></a>'
        )
    body = "\n".join(rows) or (
        '<p class="empty">No nebo daemons are running.<br>'
        "Start one with <code>nebo serve</code> in a project directory.</p>"
    )
    page = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="refresh" content="5">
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
code {{ font: 14px ui-monospace, monospace; }}
</style></head><body>
<h1>nebo projects</h1>
{body}
</body></html>
"""
    return page.encode("utf-8")


class Gateway:
    """The listening gateway. ``start()`` binds; ``stop()`` tears down."""

    def __init__(self, host: str = "localhost", port: Optional[int] = None) -> None:
        self.host = host
        self.port = registry.gateway_port() if port is None else port
        self._server: Optional[asyncio.AbstractServer] = None
        self._lock: Optional[registry.GatewayLock] = None
        self._tasks: set[asyncio.Task] = set()
        # project name -> workspace key. Only a hint: every hit is re-checked
        # against the registry, so a restarted or dead daemon is never served
        # from memory.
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
            await self._handle(reader, writer)
        except (ConnectionError, asyncio.IncompleteReadError, OSError):
            pass
        finally:
            if task is not None:
                self._tasks.discard(task)
            try:
                writer.close()
            except Exception:
                pass

    async def _reply(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        status: int,
        body: bytes = b"",
        content_type: str = "application/json",
        headers: Optional[dict[str, str]] = None,
        *,
        head_only: bool = False,
        linger: bool = False,
    ) -> None:
        lines = [
            f"HTTP/1.1 {status} {_REASONS.get(status, 'Error')}",
            f"Content-Type: {content_type}",
            f"Content-Length: {len(body)}",
            "Cache-Control: no-store",
            "Connection: close",
        ]
        for k, v in (headers or {}).items():
            lines.append(f"{k}: {v}")
        writer.write(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"))
        if not head_only:
            writer.write(body)
        await writer.drain()
        if linger:
            if writer.can_write_eof():
                writer.write_eof()
            try:
                while await asyncio.wait_for(reader.read(_CHUNK), _LINGER_S):
                    pass
            except (asyncio.TimeoutError, ConnectionError, ValueError):
                pass

    async def _json(self, reader, writer, status: int, payload: dict, **kw: Any) -> None:
        # `nebo_gateway` is how the SDK and CLI tell "you reached the
        # gateway" from "the daemon said no" — see nebo.core.client.
        body = json.dumps({"nebo_gateway": True, **payload}).encode("utf-8")
        await self._reply(reader, writer, status, body, **kw)

    def _find(self, name: str) -> Optional[registry.Entry]:
        key = self._names.get(name)
        if key is not None:
            entry = registry.lookup(key)
            if entry is not None and entry.name == name:
                return entry
        self._names = {e.name: e.key for e in registry.list_live()}
        key = self._names.get(name)
        return registry.lookup(key) if key is not None else None

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), HEAD_TIMEOUT_S)
        except asyncio.LimitOverrunError:
            await self._json(reader, writer, 431, {"error": "request_head_too_large"}, linger=True)
            return
        except asyncio.IncompleteReadError as e:
            if e.partial:
                await self._json(reader, writer, 400, {"error": "bad_request"})
            return
        except asyncio.TimeoutError:
            await self._json(reader, writer, 408, {"error": "request_timeout"})
            return

        lines = head[:-4].decode("latin-1").split("\r\n")
        parts = lines[0].split(" ")
        if len(parts) != 3 or not parts[2].startswith("HTTP/"):
            await self._json(reader, writer, 400, {"error": "bad_request"}, linger=True)
            return
        method, target, version = parts
        header_lines = lines[1:]
        headers: dict[str, str] = {}
        for line in header_lines:
            name, sep, value = line.partition(":")
            if sep:
                headers[name.strip().lower()] = value.strip()

        # Browsers send origin-form; tolerate absolute-form from a proxy.
        if "://" in target.split("?", 1)[0]:
            target = "/" + target.split("://", 1)[1].partition("/")[2]
        path, _, query = target.partition("?")
        suffix = f"?{query}" if query else ""
        head_only = method == "HEAD"
        has_body = bool(headers.get("content-length", "0").strip("0")) or (
            "transfer-encoding" in headers
        )

        if path == "/":
            page = _index_page(registry.list_live(), headers.get("host", ""))
            await self._reply(
                reader, writer, 200, page, "text/html; charset=utf-8",
                head_only=head_only, linger=has_body,
            )
            return
        if path == IDENTITY_PATH:
            await self._json(reader, writer, 200, {
                "version": _version(),
                "pid": os.getpid(),
                "projects": [e.name for e in registry.list_live()],
            }, head_only=head_only, linger=has_body)
            return
        if not path.startswith(PREFIX):
            await self._json(reader, writer, 404, {
                "error": "not_found",
                "detail": (
                    "this is the nebo gateway; each project's UI and API live "
                    "under /p/<project>/ — see / for the list"
                ),
            }, head_only=head_only, linger=has_body)
            return

        name, slash, rest = path[len(PREFIX):].partition("/")
        if not slash and _NAME_RE.match(name):
            # Relative asset URLs only resolve under the trailing slash.
            await self._reply(
                reader, writer, 308, b"", "text/plain",
                {"Location": f"{PREFIX}{name}/{suffix}"}, linger=has_body,
            )
            return
        entry = self._find(name) if _NAME_RE.match(name) else None
        if entry is None or not entry.socket:
            await self._json(reader, writer, 404, {
                "error": "unknown_project",
                "projects": [e.name for e in registry.list_live() if e.socket],
            }, head_only=head_only, linger=has_body)
            return

        websocket = headers.get("upgrade", "").strip().lower() == "websocket"
        if "transfer-encoding" in headers:
            await self._json(reader, writer, 411, {
                "error": "length_required",
                "detail": "the nebo gateway needs a Content-Length on request bodies",
            }, linger=True)
            return
        try:
            length = int(headers.get("content-length") or 0)
            if length < 0:
                raise ValueError
        except ValueError:
            await self._json(reader, writer, 400, {"error": "bad_content_length"}, linger=True)
            return

        try:
            up_reader, up_writer = await asyncio.open_unix_connection(entry.socket)
        except OSError:
            await self._json(reader, writer, 502, {
                "error": "daemon_unreachable", "project": name,
            }, head_only=head_only, linger=has_body)
            return

        dropped = _HOP_HEADERS if websocket else _HOP_HEADERS | _UPGRADE_HEADERS
        kept = [
            line for line in header_lines
            if line.partition(":")[0].strip().lower() not in dropped
        ]
        kept.append("Connection: Upgrade" if websocket else "Connection: close")
        kept.append(f"X-Forwarded-Prefix: {PREFIX}{name}")
        new_head = "\r\n".join([f"{method} /{rest}{suffix} {version}", *kept]) + "\r\n\r\n"

        try:
            up_writer.write(new_head.encode("latin-1"))
            await up_writer.drain()
            if websocket and not await self._websocket_accepted(
                reader, writer, up_reader, name
            ):
                return
            inbound = asyncio.ensure_future(
                self._client_to_upstream(reader, up_writer, None if websocket else length)
            )
            outbound = asyncio.ensure_future(self._pipe(up_reader, writer))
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

    async def _websocket_accepted(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        up_reader: asyncio.StreamReader,
        name: str,
    ) -> bool:
        """Relay the daemon's answer to a WebSocket handshake.

        True only for ``101`` — the caller may then splice. Anything else is
        an ordinary response: it is relayed (exactly its ``Content-Length``,
        since the daemon was not asked to close) and the exchange is over,
        with nothing further from the client ever reaching the daemon.
        """
        try:
            head = await asyncio.wait_for(
                up_reader.readuntil(b"\r\n\r\n"), UPGRADE_TIMEOUT_S
            )
        except (asyncio.TimeoutError, asyncio.IncompleteReadError,
                asyncio.LimitOverrunError, ConnectionError, OSError):
            await self._json(reader, writer, 502, {
                "error": "daemon_unreachable", "project": name,
            })
            return False
        writer.write(head)
        await writer.drain()
        lines = head[:-4].decode("latin-1").split("\r\n")
        status = lines[0].split(" ")
        if len(status) >= 2 and status[1] == "101":
            return True
        length = 0
        for line in lines[1:]:
            key, sep, value = line.partition(":")
            if sep and key.strip().lower() == "content-length":
                try:
                    length = max(0, int(value.strip()))
                except ValueError:
                    length = 0
        try:
            while length > 0:
                data = await asyncio.wait_for(
                    up_reader.read(min(_CHUNK, length)), UPGRADE_TIMEOUT_S
                )
                if not data:
                    break
                length -= len(data)
                writer.write(data)
                await writer.drain()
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


def _port_in_use(port: int) -> bool:
    for family, addr in ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")):
        try:
            with socket.socket(family, socket.SOCK_STREAM) as s:
                s.settimeout(0.5)
                if s.connect_ex((addr, port)) == 0:
                    return True
        except OSError:
            continue
    return False


def ensure_gateway(port: Optional[int] = None, wait_s: float = 5.0) -> tuple[bool, str]:
    """Make sure a gateway is running; start a detached one if not.

    Returns ``(True, base_url)`` or ``(False, reason)``. The spawned gateway
    exits by itself once every project daemon is gone.
    """
    info = registry.gateway_info()
    if info and info.get("port"):
        return True, f"http://localhost:{info['port']}"
    if port is None:
        port = registry.gateway_port()
    proc = subprocess.Popen(
        [sys.executable, "-m", "nebo.server.gateway",
         "--port", str(port), "--exit-when-idle"],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, start_new_session=True,
    )
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        info = registry.gateway_info()
        if info and info.get("port"):
            return True, f"http://localhost:{info['port']}"
        if proc.poll() is not None:
            break
        time.sleep(0.05)
    # Lost a race to another `nebo serve` starting one at the same moment?
    info = registry.gateway_info()
    if info and info.get("port"):
        return True, f"http://localhost:{info['port']}"
    if proc.poll() is None:
        proc.terminate()
        return False, f"the gateway did not come up on port {port} within {wait_s:.0f}s"
    if _port_in_use(port):
        return False, f"port {port} is in use by another program"
    return False, f"the gateway failed to start on port {port} (exit code {proc.returncode})"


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

    async def _run() -> None:
        task = asyncio.ensure_future(
            serve_gateway(args.host, args.port, exit_when_idle=args.exit_when_idle)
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
        asyncio.run(_run())
    except registry.RegistryError as e:  # incl. GatewayRunningError
        print(f"nebo gateway: {e}", file=sys.stderr)
        return 1
    except OSError as e:
        print(f"nebo gateway: cannot listen on {args.host}:{args.port or registry.gateway_port()} — {e}",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
