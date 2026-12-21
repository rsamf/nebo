"""Real daemon processes on real Unix sockets.

Everything else drives the daemon through TestClient or a stubbed
`uvicorn.run`, which cannot see what the *process* does to the socket file
on its way in and out. These tests can.
"""

from __future__ import annotations

import os
import signal
import subprocess
import time
from pathlib import Path

import pytest

from nebo import client
from nebo.cli import _daemon_command
from nebo.core import registry
from nebo.core.unixhttp import unix_url
from nebo.server.workspace import normalize_workspace, workspace_key

pytest.importorskip("fcntl")


def _spawn(logdir: str, sock: str) -> subprocess.Popen:
    env = {
        **os.environ,
        "NEBO_LOGDIR": logdir,
        "NEBO_REGISTER": "1",
        "NEBO_SOCKET": sock,
        "NEBO_NO_CACHE": "1",
    }
    for var in ("NEBO_CACHE_PATH", "NEBO_REMOTE", "NEBO_REMOTE_EPHEMERAL",
                "NEBO_NO_LOCAL", "NEBO_API_TOKEN", "NEBO_DAEMON_PORT"):
        env.pop(var, None)
    return subprocess.Popen(
        _daemon_command(["--uds", sock], log_level="warning"),
        env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )


def _answers(sock: str) -> bool:
    try:
        return client.get_health(url=unix_url(sock), timeout=2.0)["status"] == "ok"
    except Exception:
        return False


def _wait_until(predicate, timeout: float = 15.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


@pytest.fixture
def workspace(tmp_path) -> tuple[str, str]:
    d = tmp_path / "proj" / ".nebo"
    d.mkdir(parents=True)
    ws = normalize_workspace(d)
    return ws, str(registry.socket_path(workspace_key(ws)))


def test_losing_daemon_leaves_the_live_socket(workspace):
    """Two `nebo serve` in one workspace can both pass the CLI's pre-check
    before either registers. The loser must exit without touching the
    winner's socket — otherwise the winner lives on, locked but unreachable."""
    ws, sock = workspace
    winner = _spawn(ws, sock)
    loser = None
    try:
        assert _wait_until(lambda: _answers(sock)), "first daemon never came up"
        loser = _spawn(ws, sock)
        assert loser.wait(timeout=15) != 0, "the second daemon should fail to start"
        assert winner.poll() is None
        assert Path(sock).exists(), "the loser deleted the live daemon's socket"
        assert _answers(sock)
        assert registry.lookup(workspace_key(ws)).pid == winner.pid
    finally:
        for proc in (winner, loser):
            if proc is not None and proc.poll() is None:
                proc.send_signal(signal.SIGTERM)
                proc.wait(timeout=10)


def test_clean_shutdown_removes_socket_and_entry(workspace):
    ws, sock = workspace
    proc = _spawn(ws, sock)
    try:
        assert _wait_until(lambda: _answers(sock))
        proc.send_signal(signal.SIGTERM)
        # uvicorn shuts down gracefully, then re-raises the signal it caught.
        assert proc.wait(timeout=10) in (0, -signal.SIGTERM)
        assert not Path(sock).exists()
        assert registry.lookup(workspace_key(ws)) is None
    finally:
        if proc.poll() is None:
            proc.kill()


def test_restart_after_a_crash(workspace):
    """SIGKILL leaves the socket file and entry behind; the next start must
    take over the path cleanly."""
    ws, sock = workspace
    first = _spawn(ws, sock)
    second = None
    try:
        assert _wait_until(lambda: _answers(sock))
        first.send_signal(signal.SIGKILL)
        first.wait(timeout=5)
        assert Path(sock).exists()  # the corpse
        second = _spawn(ws, sock)
        assert _wait_until(lambda: _answers(sock)), "restart after a crash failed"
        assert registry.lookup(workspace_key(ws)).pid == second.pid
    finally:
        for proc in (first, second):
            if proc is not None and proc.poll() is None:
                proc.send_signal(signal.SIGTERM)
                proc.wait(timeout=10)
