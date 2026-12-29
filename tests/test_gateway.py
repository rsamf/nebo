"""The browser gateway: one TCP port in front of every project's socket."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
import socket
import subprocess
import sys
import time

import pytest

from nebo.core import registry
from nebo.core.access import token_digest
from nebo.core.registry import Entry, GatewayRunningError, Registration
from nebo.server import gateway as gw_mod
from nebo.server.gateway import Gateway, ensure_gateway, serve_gateway

pytest.importorskip("fcntl")

KEY_A = "aaaaaaaaaaaaaaaa"
KEY_B = "bbbbbbbbbbbbbbbb"


class Upstream:
    """A fake project daemon on a Unix socket. It records every request it
    is handed and — unless told to honor `Connection: close` like uvicorn —
    keeps the connection open, so a leaked second request would be seen."""

    def __init__(self, honor_close: bool = True, accept_upgrade: bool = True) -> None:
        self.honor_close = honor_close
        # False: answer an Upgrade request like a server that doesn't speak
        # that protocol — an ordinary response on a connection left open.
        self.accept_upgrade = accept_upgrade
        self.requests: list[dict] = []
        self.server: asyncio.AbstractServer | None = None

    async def start(self, path) -> None:
        self.server = await asyncio.start_unix_server(self._handle, path=str(path))

    async def stop(self) -> None:
        if self.server is not None:
            self.server.close()

    async def _handle(self, reader, writer) -> None:
        try:
            while True:
                head = await reader.readuntil(b"\r\n\r\n")
                lines = head.decode("latin-1").split("\r\n")
                method, target, _ = lines[0].split(" ", 2)
                headers = {}
                for line in lines[1:]:
                    if line:
                        k, v = line.split(":", 1)
                        headers[k.strip().lower()] = v.strip()
                n = int(headers.get("content-length", 0))
                body = await reader.readexactly(n) if n else b""
                self.requests.append(
                    {"method": method, "target": target, "headers": headers, "body": body}
                )
                if "upgrade" in headers and not self.accept_upgrade:
                    writer.write(
                        b"HTTP/1.1 403 Forbidden\r\nContent-Type: text/plain\r\n"
                        b"Content-Length: 9\r\n\r\nforbidden"
                    )
                    await writer.drain()
                    continue
                if "upgrade" in headers:
                    writer.write(
                        b"HTTP/1.1 101 Switching Protocols\r\n"
                        b"Upgrade: websocket\r\nConnection: Upgrade\r\n\r\n"
                    )
                    await writer.drain()
                    while data := await reader.read(1024):
                        writer.write(b"echo:" + data)
                        await writer.drain()
                    return
                payload = json.dumps({"target": target, "n": len(body)}).encode()
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                    + b"Content-Length: %d\r\n\r\n" % len(payload) + payload
                )
                await writer.drain()
                if self.honor_close and headers.get("connection", "").lower() == "close":
                    return
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()


@contextlib.asynccontextmanager
async def running_gateway(**kw):
    gw = Gateway("127.0.0.1", 0, **kw)
    await gw.start()
    try:
        yield gw
    finally:
        await gw.stop()


@contextlib.asynccontextmanager
async def project(name: str, key: str, *, token=None, read_private=False, **upstream_kw):
    """A fake project daemon, registered. ``token`` gives it an API token
    (writes need it); ``read_private`` makes reads need it too."""
    sock = registry.socket_path(key)
    up = Upstream(**upstream_kw)
    await up.start(sock)
    reg = Registration.acquire(Entry(
        key=key, name=name, workspace=f"/w/{name}/.nebo", pid=os.getpid(),
        socket=str(sock),
        token_sha256=token_digest(token) if token else None,
        read_private=read_private,
    ))
    try:
        yield up
    finally:
        await up.stop()
        reg.release()


async def roundtrip(port: int, raw: bytes, timeout: float = 3.0) -> bytes:
    """Send raw bytes, return everything the gateway sends until it closes."""
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(raw)
    await writer.drain()
    try:
        return await asyncio.wait_for(reader.read(-1), timeout)
    finally:
        writer.close()


def parse(resp: bytes) -> tuple[int, dict, bytes]:
    head, _, body = resp.partition(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    status = int(lines[0].split(" ")[1])
    headers = {}
    for line in lines[1:]:
        k, v = line.split(":", 1)
        headers[k.strip().lower()] = v.strip()
    return status, headers, body


def get(path: str, extra: str = "") -> bytes:
    return f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1\r\n{extra}\r\n".encode()


# ── The gateway's own pages ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_index_lists_live_projects():
    async with running_gateway() as gw, project("alpha-aaaa", KEY_A), project("beta-bbbb", KEY_B):
        status, headers, body = parse(await roundtrip(gw.port, get("/")))
    assert status == 200
    assert headers["content-type"].startswith("text/html")
    page = body.decode()
    assert 'href="/p/alpha-aaaa/"' in page and 'href="/p/beta-bbbb/"' in page
    assert "/w/alpha-aaaa/.nebo" in page
    assert 'name="viewport"' in page  # phones are a first-class client


@pytest.mark.asyncio
async def test_index_links_direct_tcp_daemons_to_their_own_port():
    reg = Registration.acquire(Entry(
        key=KEY_A, name="direct-aaaa", workspace="/w/direct/.nebo",
        pid=os.getpid(), port=9001,
    ))
    try:
        async with running_gateway() as gw:
            raw = get("/").replace(b"Host: 127.0.0.1", b"Host: laptop.lan:7861")
            _, _, body = parse(await roundtrip(gw.port, raw))
    finally:
        reg.release()
    assert 'href="http://laptop.lan:9001/"' in body.decode()


@pytest.mark.asyncio
async def test_index_empty_state_names_the_fix():
    async with running_gateway() as gw:
        status, _, body = parse(await roundtrip(gw.port, get("/")))
    assert status == 200 and "nebo serve" in body.decode()


@pytest.mark.asyncio
async def test_index_escapes_workspace_paths():
    reg = Registration.acquire(Entry(
        key=KEY_A, name="x-aaaa", workspace="/w/<script>alert(1)</script>/.nebo",
        pid=os.getpid(), port=9001,
    ))
    try:
        async with running_gateway() as gw:
            _, _, body = parse(await roundtrip(gw.port, get("/")))
    finally:
        reg.release()
    assert "<script>alert(1)" not in body.decode()


@pytest.mark.asyncio
async def test_unknown_path_returns_404_hint():
    async with running_gateway() as gw:
        status, _, body = parse(await roundtrip(gw.port, get("/runs")))
    assert status == 404
    assert "/p/<project>/" in json.loads(body)["detail"]


@pytest.mark.asyncio
async def test_redirect_adds_trailing_slash():
    async with running_gateway() as gw, project("alpha-aaaa", KEY_A) as up:
        status, headers, _ = parse(await roundtrip(gw.port, get("/p/alpha-aaaa?run=r1")))
    assert status == 308
    assert headers["location"] == "/p/alpha-aaaa/?run=r1"
    assert up.requests == []


# ── Forwarding ─────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_forward_strips_prefix_and_sets_headers():
    async with running_gateway() as gw, project("alpha-aaaa", KEY_A) as up:
        raw = get("/p/alpha-aaaa/runs?x=1", "Connection: keep-alive\r\nX-Nebo-Token: t\r\n")
        status, _, body = parse(await roundtrip(gw.port, raw))
    assert status == 200 and json.loads(body) == {"target": "/runs?x=1", "n": 0}
    seen = up.requests[0]
    assert seen["target"] == "/runs?x=1"
    assert seen["headers"]["connection"] == "close"
    assert seen["headers"]["x-forwarded-prefix"] == "/p/alpha-aaaa"
    assert seen["headers"]["x-nebo-token"] == "t"
    assert seen["headers"]["host"] == "127.0.0.1"


@pytest.mark.asyncio
async def test_forward_root_of_a_project():
    async with running_gateway() as gw, project("alpha-aaaa", KEY_A) as up:
        await roundtrip(gw.port, get("/p/alpha-aaaa/?run=r1"))
    assert up.requests[0]["target"] == "/?run=r1"


@pytest.mark.asyncio
async def test_routes_to_the_named_project_only():
    async with running_gateway() as gw, project("alpha-aaaa", KEY_A) as a, project("beta-bbbb", KEY_B) as b:
        await roundtrip(gw.port, get("/p/beta-bbbb/runs"))
        await roundtrip(gw.port, get("/p/alpha-aaaa/tree"))
    assert [r["target"] for r in a.requests] == ["/tree"]
    assert [r["target"] for r in b.requests] == ["/runs"]


@pytest.mark.asyncio
async def test_post_body_larger_than_head_buffer_arrives_intact():
    body = os.urandom(1024 * 1024)
    raw = (
        b"POST /p/alpha-aaaa/events HTTP/1.1\r\nHost: x\r\n"
        b"Content-Type: application/msgpack\r\n"
        + b"Content-Length: %d\r\n\r\n" % len(body) + body
    )
    async with running_gateway() as gw, project("alpha-aaaa", KEY_A) as up:
        status, _, resp = parse(await roundtrip(gw.port, raw, timeout=10))
    assert status == 200 and json.loads(resp)["n"] == len(body)
    assert up.requests[0]["body"] == body


@pytest.mark.asyncio
async def test_websocket_upgrade_is_spliced():
    async with running_gateway() as gw, project("alpha-aaaa", KEY_A) as up:
        reader, writer = await asyncio.open_connection("127.0.0.1", gw.port)
        writer.write(get(
            "/p/alpha-aaaa/stream?token=t",
            "Upgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: k\r\n",
        ))
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 3)
        assert head.startswith(b"HTTP/1.1 101")
        for msg in (b"one", b"two"):  # stays open, both directions, repeatedly
            writer.write(msg)
            await writer.drain()
            assert await asyncio.wait_for(reader.readexactly(5 + len(msg)), 3) == b"echo:" + msg
        writer.close()
    seen = up.requests[0]
    assert seen["target"] == "/stream?token=t"
    assert seen["headers"]["connection"].lower() == "upgrade"
    assert seen["headers"]["upgrade"] == "websocket"


@pytest.mark.asyncio
async def test_second_request_on_connection_is_not_forwarded():
    """One origin fronts every project, so a browser may reuse a connection
    for another project. Only the first request may be routed; anything
    after it must reach no daemon at all."""
    async with running_gateway() as gw, \
            project("alpha-aaaa", KEY_A, honor_close=False) as a, \
            project("beta-bbbb", KEY_B, honor_close=False) as b:
        reader, writer = await asyncio.open_connection("127.0.0.1", gw.port)
        writer.write(get("/p/alpha-aaaa/one") + get("/p/beta-bbbb/two") + get("/p/alpha-aaaa/three"))
        await writer.drain()
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 3)
        assert head.startswith(b"HTTP/1.1 200")
        await asyncio.sleep(0.3)  # time for a leak to arrive, if there were one
        assert [r["target"] for r in a.requests] == ["/one"]
        assert b.requests == []
        writer.close()


@pytest.mark.asyncio
async def test_non_websocket_upgrade_is_an_ordinary_request():
    """`curl --http2` sends `Upgrade: h2c`. Upgrade is hop-by-hop: it must be
    dropped, not treated as a licence to splice the connection — a spliced
    connection would carry the follow-up requests to the first project."""
    async with running_gateway() as gw, \
            project("alpha-aaaa", KEY_A, honor_close=False) as a, \
            project("beta-bbbb", KEY_B, honor_close=False) as b:
        reader, writer = await asyncio.open_connection("127.0.0.1", gw.port)
        h2c = "Connection: Upgrade, HTTP2-Settings\r\nUpgrade: h2c\r\nHTTP2-Settings: AAMAAABk\r\n"
        writer.write(get("/p/alpha-aaaa/health", h2c) + get("/p/beta-bbbb/health") + get("/health"))
        await writer.drain()
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 3)
        assert head.startswith(b"HTTP/1.1 200")
        await asyncio.sleep(0.3)
        assert [r["target"] for r in a.requests] == ["/health"]
        assert b.requests == []
        seen = a.requests[0]["headers"]
        assert "upgrade" not in seen and "http2-settings" not in seen
        assert seen["connection"] == "close"
        writer.close()


@pytest.mark.asyncio
async def test_refused_websocket_upgrade_is_not_spliced():
    """Only a 101 from the daemon makes this a WebSocket. A refusal is
    relayed and the connection ends; nothing sent afterwards is forwarded."""
    async with running_gateway() as gw, \
            project("alpha-aaaa", KEY_A, honor_close=False, accept_upgrade=False) as a:
        reader, writer = await asyncio.open_connection("127.0.0.1", gw.port)
        writer.write(get(
            "/p/alpha-aaaa/stream",
            "Upgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: k\r\n",
        ))
        await writer.drain()
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 3)
        assert head.startswith(b"HTTP/1.1 403")
        assert await asyncio.wait_for(reader.readexactly(9), 3) == b"forbidden"
        writer.write(get("/health"))  # would execute on alpha if spliced
        await writer.drain()
        assert await asyncio.wait_for(reader.read(), 3) == b""  # closed, no 2nd response
        assert [r["target"] for r in a.requests] == ["/stream"]
        writer.close()


@pytest.mark.asyncio
async def test_websocket_upstream_that_never_answers_gets_502(monkeypatch):
    monkeypatch.setattr(gw_mod, "UPGRADE_TIMEOUT_S", 0.3)
    sock = registry.socket_path(KEY_A)

    async def mute(reader, writer):
        await reader.read()  # accept, never answer

    server = await asyncio.start_unix_server(mute, path=str(sock))
    reg = Registration.acquire(Entry(
        key=KEY_A, name="mute-aaaa", workspace="/w", pid=os.getpid(), socket=str(sock),
    ))
    try:
        async with running_gateway() as gw:
            raw = get("/p/mute-aaaa/stream", "Upgrade: websocket\r\nConnection: Upgrade\r\n")
            status, _, body = parse(await roundtrip(gw.port, raw))
    finally:
        server.close()
        reg.release()
    assert status == 502 and json.loads(body)["error"] == "daemon_unreachable"


@pytest.mark.asyncio
async def test_chunked_request_body_is_refused():
    """A body with no Content-Length can't be delimited without parsing it,
    and an undelimited body is how a second request would slip through."""
    raw = (
        b"POST /p/alpha-aaaa/events HTTP/1.1\r\nHost: x\r\n"
        b"Transfer-Encoding: chunked\r\n\r\n4\r\nabcd\r\n0\r\n\r\n"
    )
    async with running_gateway() as gw, project("alpha-aaaa", KEY_A) as up:
        status, _, _ = parse(await roundtrip(gw.port, raw))
    assert status == 411 and up.requests == []


# ── Failure modes ──────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_unknown_project_returns_404_with_the_live_ones():
    async with running_gateway() as gw, project("alpha-aaaa", KEY_A):
        status, _, body = parse(await roundtrip(gw.port, get("/p/nope-0000/runs")))
    assert status == 404
    assert json.loads(body) == {"error": "unknown_project", "projects": ["alpha-aaaa"]}


@pytest.mark.asyncio
async def test_stale_entry_returns_404():
    """A daemon that died without cleaning up leaves a .json and a .sock
    but no lock. That must read as gone — promptly, not as a hang."""
    d = registry.daemons_dir()
    (d / f"{KEY_A}.lock").write_text("")
    (d / f"{KEY_A}.json").write_text(json.dumps(
        {"key": KEY_A, "name": "dead-aaaa", "workspace": "/w", "pid": 1,
         "socket": str(d / f"{KEY_A}.sock")}
    ))
    (d / f"{KEY_A}.sock").write_text("")
    async with running_gateway() as gw:
        started = time.monotonic()
        status, _, body = parse(await roundtrip(gw.port, get("/p/dead-aaaa/runs")))
    assert status == 404 and json.loads(body)["error"] == "unknown_project"
    assert time.monotonic() - started < 1.0


@pytest.mark.asyncio
async def test_unreachable_socket_returns_502():
    """Lock held (daemon alive) but nothing accepting on the socket yet."""
    reg = Registration.acquire(Entry(
        key=KEY_A, name="slow-aaaa", workspace="/w", pid=os.getpid(),
        socket=str(registry.socket_path(KEY_A)),
    ))
    try:
        async with running_gateway() as gw:
            status, _, body = parse(await roundtrip(gw.port, get("/p/slow-aaaa/runs")))
    finally:
        reg.release()
    assert status == 502 and json.loads(body)["error"] == "daemon_unreachable"


@pytest.mark.asyncio
async def test_project_restart_is_picked_up():
    """The name→socket cache must not pin a daemon that has since restarted."""
    async with running_gateway() as gw:
        async with project("alpha-aaaa", KEY_A) as first:
            await roundtrip(gw.port, get("/p/alpha-aaaa/a"))
        status, _, _ = parse(await roundtrip(gw.port, get("/p/alpha-aaaa/b")))
        assert status == 404
        async with project("alpha-aaaa", KEY_A) as second:
            status, _, _ = parse(await roundtrip(gw.port, get("/p/alpha-aaaa/c")))
    assert status == 200
    assert [r["target"] for r in first.requests] == ["/a"]
    assert [r["target"] for r in second.requests] == ["/c"]


@pytest.mark.asyncio
async def test_garbage_request_gets_400():
    async with running_gateway() as gw:
        status, _, _ = parse(await roundtrip(gw.port, b"nonsense\r\n\r\n"))
    assert status == 400


@pytest.mark.asyncio
async def test_oversized_head_gets_431():
    raw = b"GET / HTTP/1.1\r\nX-Big: " + b"a" * (gw_mod.MAX_HEAD + 10) + b"\r\n\r\n"
    async with running_gateway() as gw:
        status, _, _ = parse(await roundtrip(gw.port, raw))
    assert status == 431


# ── Lifecycle ──────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_second_gateway_cannot_take_lock(monkeypatch):
    monkeypatch.setattr(registry, "_ACQUIRE_RETRY_S", 0.05)
    async with running_gateway() as gw:
        assert registry.gateway_info() == {
            "pid": os.getpid(), "host": "127.0.0.1", "port": gw.port,
        }
        assert registry.gateway_port() == gw.port
        with pytest.raises(GatewayRunningError):
            await Gateway("127.0.0.1", 0).start()
    assert registry.gateway_info() is None


@pytest.mark.asyncio
async def test_exits_when_idle():
    await asyncio.wait_for(
        serve_gateway("127.0.0.1", 0, exit_when_idle=True, idle_exit_s=0.2), 3
    )


@pytest.mark.asyncio
async def test_stays_up_while_a_daemon_is_live():
    reg = Registration.acquire(Entry(
        key=KEY_A, name="alpha-aaaa", workspace="/w", pid=os.getpid(), port=9001,
    ))
    task = asyncio.ensure_future(
        serve_gateway("127.0.0.1", 0, exit_when_idle=True, idle_exit_s=0.2)
    )
    try:
        await asyncio.sleep(0.7)
        assert not task.done()
        reg.release()
        await asyncio.wait_for(task, 3)
    finally:
        reg.release()
        if not task.done():
            task.cancel()


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_ensure_gateway_spawns_once_and_reuses():
    port = _free_port()
    try:
        ok, url = ensure_gateway(port)
        assert ok and url == f"http://localhost:{port}"
        info = registry.gateway_info()
        assert info["port"] == port and info["pid"] != os.getpid()
        assert ensure_gateway(port) == (True, url)
        assert registry.gateway_info()["pid"] == info["pid"]  # no second process
    finally:
        info = registry.gateway_info()
        if info and info.get("pid") and info["pid"] != os.getpid():
            os.kill(info["pid"], signal.SIGTERM)


def test_ensure_gateway_reports_a_taken_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen(1)
        port = s.getsockname()[1]
        ok, reason = ensure_gateway(port)
    assert not ok and str(port) in reason
    assert registry.gateway_info() is None


def test_gateway_module_stays_light():
    """The gateway fronts daemons from any nebo version and must not drag in
    the web stack."""
    code = (
        "import sys, nebo.server.gateway\n"
        "bad = [m for m in ('fastapi', 'uvicorn', 'starlette', 'nebo.server.daemon') "
        "if m in sys.modules]\n"
        "assert not bad, bad\n"
    )
    subprocess.run([sys.executable, "-c", code], check=True)


@pytest.mark.asyncio
async def test_own_replies_carry_the_gateway_header_and_relayed_ones_do_not():
    """The SDK and CLI tell "this is the gateway" from "the daemon said no"
    by this header, so everything the gateway answers itself carries it —
    and nothing it merely relays does."""
    marker = registry.GATEWAY_HEADER.lower()
    reg = Registration.acquire(Entry(
        key=KEY_B, name="slow-bbbb", workspace="/w", pid=os.getpid(),
        socket=str(registry.socket_path(KEY_B)),
    ))
    try:
        async with running_gateway() as gw, project("alpha-aaaa", KEY_A):
            own = [
                await roundtrip(gw.port, get("/")),                    # index
                await roundtrip(gw.port, get("/health")),              # not routed
                await roundtrip(gw.port, get("/p/alpha-aaaa")),        # redirect
                await roundtrip(gw.port, get("/p/nope-0000/health")),  # no such project
                await roundtrip(gw.port, get("/p/slow-bbbb/health")),  # daemon unreachable
            ]
            relayed = await roundtrip(gw.port, get("/p/alpha-aaaa/health"))
    finally:
        reg.release()
    assert [parse(r)[0] for r in own] == [200, 404, 308, 404, 502]
    assert all(parse(r)[1][marker] == "1" for r in own)
    assert parse(relayed)[0] == 200 and marker not in parse(relayed)[1]


# ── Access: the gateway honors each project's own token ───────────────────

TOKEN = "nb_secret"


async def _index(gw, extra: str = "") -> str:
    status, _, body = parse(await roundtrip(gw.port, get("/", extra)))
    assert status == 200
    return body.decode()


@pytest.mark.asyncio
async def test_index_hides_a_read_private_project_until_its_token_is_shown():
    async with running_gateway() as gw, project("open-aaaa", KEY_A), \
            project("locked-bbbb", KEY_B, token=TOKEN, read_private=True):
        anon = await _index(gw)
        wrong = await _index(gw, "X-Nebo-Token: nb_wrong\r\n")
        by_header = await _index(gw, f"X-Nebo-Token: {TOKEN}\r\n")
        by_cookie = await _index(gw, f"Cookie: theme=dark; nebo_token={TOKEN}\r\n")
    for page in (anon, wrong):
        assert "open-aaaa" in page
        assert "locked-bbbb" not in page  # neither its name nor its path
        assert 'name="token"' in page  # somewhere to enter one
    for page in (by_header, by_cookie):
        assert 'href="/p/open-aaaa/"' in page and 'href="/p/locked-bbbb/"' in page
        assert 'name="token"' not in page


@pytest.mark.asyncio
async def test_index_lists_a_token_project_whose_reads_are_public():
    """A token alone gates writes (the default); anyone may read, so anyone
    may see it listed."""
    async with running_gateway() as gw, project("shown-aaaa", KEY_A, token=TOKEN):
        page = await _index(gw)
        owner = await _index(gw, f"X-Nebo-Token: {TOKEN}\r\n")
    assert 'href="/p/shown-aaaa/"' in page and 'name="token"' not in page
    # ...but where it lives on disk is for the token's holder, as on /health.
    assert "/w/shown-aaaa" not in page and "/w/shown-aaaa/.nebo" in owner


@pytest.mark.asyncio
async def test_forgetting_the_token_also_clears_the_copies_the_ui_saved():
    async with running_gateway() as gw:
        page = await _index(gw, f"Cookie: nebo_token={TOKEN}\r\n")
    assert 'href="/?token="' in page and "localStorage.removeItem" in page


@pytest.mark.asyncio
async def test_a_token_in_the_index_query_becomes_a_cookie():
    async with running_gateway() as gw, project("locked-aaaa", KEY_A, token="a b;c", read_private=True):
        status, headers, _ = parse(await roundtrip(gw.port, get("/?token=a%20b%3Bc")))
        cookie = headers["set-cookie"]
        page = await _index(gw, f"Cookie: {cookie.split(';', 1)[0]}\r\n")
    assert status == 303 and headers["location"] == "/"  # the token leaves the URL
    assert cookie.startswith("nebo_token=a%20b%3Bc;")
    assert "Path=/" in cookie and "SameSite=Lax" in cookie
    assert "locked-aaaa" in page


@pytest.mark.asyncio
async def test_an_empty_token_forgets_the_cookie():
    async with running_gateway() as gw:
        status, headers, _ = parse(await roundtrip(gw.port, get("/?token=")))
    assert status == 303
    assert headers["set-cookie"].startswith("nebo_token=;") and "Max-Age=0" in headers["set-cookie"]


@pytest.mark.asyncio
async def test_the_cookie_is_never_turned_into_a_credential():
    """A cookie rides on any request a page on this site makes, so the
    gateway uses it for its own project list only. The daemon is shown a
    token only when the client sent one on purpose — as a header or in the
    query — or a forged cross-origin request would be authenticated."""
    async with running_gateway() as gw, project("locked-aaaa", KEY_A, token=TOKEN, read_private=True) as up:
        await roundtrip(gw.port, get("/p/locked-aaaa/runs", f"Cookie: nebo_token={TOKEN}\r\n"))
        await roundtrip(gw.port, get("/p/locked-aaaa/runs?token=q", "X-Nebo-Token: h\r\n"))
    cookie_only, explicit = up.requests
    assert "x-nebo-token" not in cookie_only["headers"] and "token" not in cookie_only["target"]
    assert explicit["headers"]["x-nebo-token"] == "h" and explicit["target"] == "/runs?token=q"


@pytest.mark.asyncio
async def test_beyond_loopback_only_projects_with_a_token_are_served():
    """A project with no token gates nothing. That is fine on this machine;
    on a network it would hand every reader write access too."""
    gw = Gateway("0.0.0.0", 0)
    await gw.start()
    try:
        async with project("open-aaaa", KEY_A) as open_up, \
                project("guarded-bbbb", KEY_B, token=TOKEN) as guarded_up:
            page = await _index(gw)
            refused = parse(await roundtrip(gw.port, get("/p/open-aaaa/runs")))
            served = parse(await roundtrip(gw.port, get("/p/guarded-bbbb/runs")))
    finally:
        await gw.stop()
    assert "guarded-bbbb" in page and "open-aaaa" not in page
    status, headers, body = refused
    assert status == 403 and json.loads(body)["error"] == "project_has_no_token"
    assert "--api-token" in json.loads(body)["detail"]
    assert registry.GATEWAY_HEADER.lower() in headers
    assert open_up.requests == []
    assert served[0] == 200 and len(guarded_up.requests) == 1


@pytest.mark.asyncio
async def test_unknown_project_reply_does_not_name_a_locked_project():
    async with running_gateway() as gw, project("open-aaaa", KEY_A), \
            project("locked-bbbb", KEY_B, token=TOKEN, read_private=True):
        anon = parse(await roundtrip(gw.port, get("/p/nope/runs")))
        known = parse(await roundtrip(gw.port, get(f"/p/nope/runs?token={TOKEN}")))
    assert anon[0] == 404 and json.loads(anon[2])["projects"] == ["open-aaaa"]
    assert json.loads(known[2])["projects"] == ["locked-bbbb", "open-aaaa"]
