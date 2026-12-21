"""Daemon-side project plumbing: /health identity, registry registration,
idle shutdown."""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from nebo.core import registry
from nebo.core.registry import DaemonRunningError, Entry, Registration
from nebo.server.daemon import DaemonState, create_daemon_app, idle_expired
from nebo.server.workspace import normalize_workspace, project_name, workspace_key

pytest.importorskip("fcntl")


@pytest.fixture
def logdir(tmp_path, monkeypatch) -> Path:
    d = tmp_path / "proj" / ".nebo"
    d.mkdir(parents=True)
    monkeypatch.setenv("NEBO_LOGDIR", str(d))
    for var in ("NEBO_REMOTE", "NEBO_REMOTE_EPHEMERAL", "NEBO_NO_LOCAL",
                "NEBO_CACHE_PATH", "NEBO_API_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    return d


def test_health_reports_workspace_identity(logdir):
    with TestClient(create_daemon_app()) as client:
        body = client.get("/health").json()
    ws = normalize_workspace(logdir)
    key = workspace_key(logdir)
    assert body["workspace"] == ws
    assert body["workspace_key"] == key
    assert body["project"] == project_name(ws, key) == f"proj-{key[:4]}"
    assert body["mode"] == "local"


def test_health_without_workspace_reports_none():
    client = TestClient(create_daemon_app(state=DaemonState()))
    body = client.get("/health").json()
    assert body["workspace"] is None
    assert body["workspace_key"] is None
    assert body["project"] is None


def test_no_registration_without_env(logdir):
    """The Dockerfile's bare `uvicorn --factory` launch sets no NEBO_REGISTER."""
    with TestClient(create_daemon_app()):
        assert registry.list_live() == []


def test_registers_socket_on_startup_and_releases_on_shutdown(logdir, monkeypatch):
    key = workspace_key(logdir)
    sock = registry.socket_path(key)
    monkeypatch.setenv("NEBO_REGISTER", "1")
    monkeypatch.setenv("NEBO_SOCKET", str(sock))
    with TestClient(create_daemon_app()):
        entry = registry.lookup(key)
        assert entry is not None
        assert entry.socket == str(sock) and entry.port is None
        assert entry.pid == os.getpid()
        assert entry.workspace == normalize_workspace(logdir)
        assert entry.name == f"proj-{key[:4]}"
        assert entry.started_at > 0 and entry.version
    assert registry.lookup(key) is None
    assert not (registry.daemons_dir() / f"{key}.json").exists()


def test_registers_port_for_direct_mode(logdir, monkeypatch):
    key = workspace_key(logdir)
    monkeypatch.setenv("NEBO_REGISTER", "1")
    monkeypatch.setenv("NEBO_DAEMON_PORT", "7999")
    monkeypatch.setenv("NEBO_DAEMON_HOST", "0.0.0.0")
    with TestClient(create_daemon_app()):
        entry = registry.lookup(key)
        assert entry.socket is None
        assert (entry.port, entry.host) == (7999, "0.0.0.0")
        assert entry.address == "http://localhost:7999"


def test_second_registration_leaves_live_socket(logdir, monkeypatch):
    """Binding a Unix socket unlinks whatever is at that path, so the loser
    must fail in the lifespan — before uvicorn binds — and touch nothing."""
    key = workspace_key(logdir)
    sock = registry.socket_path(key)
    live = Registration.acquire(Entry(
        key=key, name="proj-live", workspace=normalize_workspace(logdir),
        pid=os.getpid(), socket=str(sock),
    ))
    sock.write_text("live daemon's socket")
    monkeypatch.setenv("NEBO_REGISTER", "1")
    monkeypatch.setenv("NEBO_SOCKET", str(sock))
    try:
        with pytest.raises(DaemonRunningError):
            with TestClient(create_daemon_app()):
                pass
        assert sock.read_text() == "live daemon's socket"
        assert registry.lookup(key).name == "proj-live"
    finally:
        live.release()


@pytest.mark.parametrize(
    "idle_for, ws_clients, timeout, expected",
    [
        (10.0, 0, 5.0, True),     # quiet past the timeout
        (5.0, 0, 5.0, True),      # exactly at the timeout
        (4.9, 0, 5.0, False),     # not yet
        (999.0, 1, 5.0, False),   # an open browser tab keeps it alive
        (999.0, 0, 0.0, False),   # 0 = disabled
    ],
)
def test_idle_expired_function(idle_for, ws_clients, timeout, expected):
    now = 1000.0
    assert idle_expired(now, now - idle_for, ws_clients, timeout) is expected


def test_request_bumps_activity_but_health_does_not():
    state = DaemonState()
    client = TestClient(create_daemon_app(state=state))
    state.last_activity = 0.0
    client.get("/health")
    assert state.last_activity == 0.0  # `nebo projects` polling must not keep it alive
    client.get("/runs")
    assert state.last_activity > 0.0


@pytest.mark.asyncio
async def test_ingest_bumps_activity():
    state = DaemonState()
    state.last_activity = 0.0
    await state.ingest_events(
        [{"type": "run_start", "data": {"script_path": "x.py"}}], run_id="r1",
    )
    assert state.last_activity > 0.0


def test_idle_loop_requests_shutdown(monkeypatch):
    monkeypatch.setenv("NEBO_IDLE_TIMEOUT", "0.2")
    state = DaemonState()
    stopped = []
    state._shutdown = lambda: stopped.append(time.monotonic())
    with TestClient(create_daemon_app(state=state)) as client:
        client.get("/runs")
        deadline = time.monotonic() + 3
        while not stopped and time.monotonic() < deadline:
            time.sleep(0.02)
    assert stopped, "idle daemon never asked to shut down"


def test_no_idle_loop_by_default(monkeypatch):
    state = DaemonState()
    stopped = []
    state._shutdown = lambda: stopped.append(1)
    state.last_activity = 0.0  # "idle forever"
    with TestClient(create_daemon_app(state=state)):
        time.sleep(0.3)
    assert stopped == []
