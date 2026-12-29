"""Daemon-side project plumbing: /health identity, the launcher's registry
claim, idle shutdown."""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from nebo.core import registry
from nebo.core.registry import Entry, Registration
from nebo.server import launch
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
    assert body["project"] == project_name(ws) == f"proj-{key[:4]}"
    assert body["mode"] == "local"


def test_health_without_workspace_reports_none():
    client = TestClient(create_daemon_app(state=DaemonState()))
    body = client.get("/health").json()
    assert body["workspace"] is None
    assert body["workspace_key"] is None
    assert body["project"] is None


def test_the_app_alone_registers_nothing(logdir):
    """The Dockerfile's bare `uvicorn --factory` launch never goes through
    the launcher: one daemon on a known port needs no registry entry."""
    with TestClient(create_daemon_app()):
        assert registry.list_live() == []


@pytest.fixture
def served(monkeypatch):
    """Replace uvicorn's serve loop with a stand-in that records what the
    registry says while the daemon would be serving."""
    import uvicorn

    seen: dict = {"runs": 0}

    def fake_run(self):
        seen["runs"] += 1
        seen["config"] = self.config
        seen["live"] = registry.list_live()
        self.started = True

    monkeypatch.setattr(uvicorn.Server, "run", fake_run)
    return seen


def test_launcher_claims_the_socket_while_serving_and_releases_after(logdir, served):
    key = workspace_key(logdir)
    sock = str(registry.socket_path(key))
    assert launch.run_daemon(uds=sock) == 0
    (entry,) = served["live"]
    assert entry == Entry(
        key=key, name=f"proj-{key[:4]}", workspace=normalize_workspace(logdir),
        pid=os.getpid(), socket=sock,
    )
    assert served["config"].uds == sock
    assert registry.lookup(key) is None
    assert not (registry.daemons_dir() / f"{key}.json").exists()


def test_launcher_claims_a_port_in_direct_mode(logdir, served):
    assert launch.run_daemon(host="0.0.0.0", port=7999) == 0
    (entry,) = served["live"]
    assert entry.socket is None and (entry.port, entry.host) == (7999, "0.0.0.0")
    assert entry.address == "http://localhost:7999"
    assert (served["config"].host, served["config"].port) == ("0.0.0.0", 7999)


def test_second_registration_leaves_live_socket(logdir, served, monkeypatch, capsys):
    """Binding a Unix socket unlinks whatever is at that path, so the loser
    must fail on the claim — before it builds an app or serves — and touch
    nothing."""
    monkeypatch.setattr(registry, "_ACQUIRE_RETRY_S", 0.05)
    monkeypatch.setattr(
        "nebo.server.daemon.create_daemon_app",
        lambda *a, **k: pytest.fail("the loser must not build the app"),
    )
    key = workspace_key(logdir)
    sock = registry.socket_path(key)
    live = Registration.acquire(Entry(
        key=key, name="proj-live", workspace=normalize_workspace(logdir),
        pid=os.getpid(), socket=str(sock),
    ))
    sock.write_text("live daemon's socket")
    try:
        assert launch.run_daemon(uds=str(sock)) == launch.STARTUP_FAILURE
        assert served["runs"] == 0
        assert sock.read_text() == "live daemon's socket"
        assert registry.lookup(key).name == "proj-live"
    finally:
        live.release()
    assert "already serving this workspace" in capsys.readouterr().err


def test_launcher_reports_an_app_startup_error_in_one_line(logdir, served, monkeypatch, capsys):
    monkeypatch.setenv("NEBO_REMOTE", str(logdir / "remote"))
    monkeypatch.setenv("NEBO_REMOTE_EPHEMERAL", "1")  # both at once: invalid
    key = workspace_key(logdir)
    status = launch.run_daemon(uds=str(registry.socket_path(key)))
    err = capsys.readouterr().err
    assert status == launch.STARTUP_FAILURE and served["runs"] == 0
    assert "mutually exclusive" in err and "Traceback" not in err
    assert registry.lookup(key) is None  # the claim did not outlive the failure


@pytest.mark.parametrize(
    "idle_for, busy, timeout, expected",
    [
        (10.0, 0, 5.0, True),     # quiet past the timeout
        (5.0, 0, 5.0, True),      # exactly at the timeout
        (4.9, 0, 5.0, False),     # not yet
        (999.0, 1, 5.0, False),   # something in flight (a tab, a long-poll)
        (999.0, 0, 0.0, False),   # 0 = disabled
    ],
)
def test_idle_expired_function(idle_for, busy, timeout, expected):
    now = 1000.0
    assert idle_expired(now, now - idle_for, busy, timeout) is expected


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


def test_inflight_request_blocks_idle_shutdown(monkeypatch):
    """`nebo runs wait` is one long-poll. Activity stamped only when a request
    *starts* would let the daemon SIGTERM itself under a waiter — leaving a
    daemon that holds its lock but no longer accepts connections."""
    import threading

    monkeypatch.setenv("NEBO_IDLE_TIMEOUT", "0.1")
    state = DaemonState()
    stopped: list[float] = []
    state._shutdown = lambda: stopped.append(time.monotonic())
    with TestClient(create_daemon_app(state=state)) as client:
        client.post(
            "/events", params={"run_id": "r1"},
            json=[{"type": "run_start", "data": {"script_path": "x.py"}}],
        )
        started = time.monotonic()
        waiter = threading.Thread(
            target=lambda: client.get("/runs/r1/alerts/wait", params={"timeout": 0.6})
        )
        waiter.start()
        time.sleep(0.4)  # 4x the idle timeout, request still in flight
        assert stopped == [], "the daemon shut down under an in-flight request"
        waiter.join(timeout=5)
        deadline = time.monotonic() + 3
        while not stopped and time.monotonic() < deadline:
            time.sleep(0.02)
    assert stopped, "the daemon never shut down once the request finished"
    assert stopped[0] - started >= 0.6


def test_activity_is_stamped_when_a_request_finishes():
    state = DaemonState()
    client = TestClient(create_daemon_app(state=state))
    client.get("/runs")
    assert state.inflight == 0
    state.last_activity = 0.0
    client.get("/runs")
    assert state.last_activity > 0.0 and state.inflight == 0


def test_health_hides_the_workspace_path_when_auth_is_on(logdir, monkeypatch):
    """/health is deliberately ungated. With a token configured it must not
    hand an unauthenticated caller the workspace's path or bucket URI; the
    key and project name are all a client needs to verify its daemon."""
    monkeypatch.setenv("NEBO_API_TOKEN", "s3cret")
    with TestClient(create_daemon_app()) as client:
        body = client.get("/health").json()
    assert body["workspace"] is None
    assert body["workspace_key"] == workspace_key(logdir)
    assert body["project"]


def test_launcher_and_health_use_the_remembered_name(logdir, served):
    from nebo.server.workspace import set_project_name

    set_project_name(normalize_workspace(logdir), "vision")
    key = workspace_key(logdir)
    assert launch.run_daemon(uds=str(registry.socket_path(key))) == 0
    assert served["live"][0].name == "vision"
    with TestClient(create_daemon_app()) as client:
        assert client.get("/health").json()["project"] == "vision"


def test_launcher_refuses_a_name_in_use(logdir, served, capsys):
    from nebo.server.workspace import set_project_name

    set_project_name(normalize_workspace(logdir), "vision")
    other = Registration.acquire(Entry(
        key="f" * 16, name="vision", workspace="/elsewhere/.nebo", pid=os.getpid(), port=9001,
    ))
    try:
        key = workspace_key(logdir)
        status = launch.run_daemon(uds=str(registry.socket_path(key)))
    finally:
        other.release()
    assert status == launch.STARTUP_FAILURE and served["runs"] == 0
    assert "'vision' is already used" in capsys.readouterr().err


def test_launcher_registers_the_token_digest_and_read_mode(logdir, served, monkeypatch):
    """The gateway decides what to list from the registry alone, so the entry
    says whether the project has a token and whether reads need it — as a
    digest, never the token."""
    from nebo.core.access import token_digest

    monkeypatch.setenv("NEBO_API_TOKEN", "nb_t0ken")
    monkeypatch.setenv("NEBO_READ_MODE", "Private")
    sock = str(registry.socket_path(workspace_key(logdir)))
    assert launch.run_daemon(uds=sock) == 0
    (entry,) = served["live"]
    assert entry.token_sha256 == token_digest("nb_t0ken") and entry.read_private
    assert entry.readable_with("nb_t0ken") and not entry.readable_with(None)


def test_launcher_registers_no_token_by_default(logdir, served, monkeypatch):
    monkeypatch.delenv("NEBO_API_TOKEN", raising=False)
    monkeypatch.setenv("NEBO_READ_MODE", "private")  # means nothing without a token
    sock = str(registry.socket_path(workspace_key(logdir)))
    assert launch.run_daemon(uds=sock) == 0
    (entry,) = served["live"]
    assert entry.token_sha256 is None and entry.read_private is False


def test_access_from_env(monkeypatch):
    from nebo.core import access

    monkeypatch.delenv("NEBO_API_TOKEN", raising=False)
    monkeypatch.delenv("NEBO_READ_MODE", raising=False)
    monkeypatch.delenv("NEBO_WRITE_MODE", raising=False)
    assert access.from_env() == access.Access(None, False, False)
    monkeypatch.setenv("NEBO_API_TOKEN", "t")
    assert access.from_env() == access.Access("t", False, True)  # the defaults
    monkeypatch.setenv("NEBO_READ_MODE", "PRIVATE")
    monkeypatch.setenv("NEBO_WRITE_MODE", "public")
    assert access.from_env() == access.Access("t", True, False)
