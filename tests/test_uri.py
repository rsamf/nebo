import pytest
from nebo.core.uri import resolve_uri, Mode


@pytest.mark.parametrize(
    "uri,expected_mode,expected_dest",
    [
        (None, Mode.FILE, ".nebo/"),
        ("", Mode.FILE, ".nebo/"),
        (".nebo/", Mode.FILE, ".nebo/"),
        ("runs/today/", Mode.FILE, "runs/today/"),
        ("/var/log/nebo/", Mode.FILE, "/var/log/nebo/"),
        ("./runs", Mode.FILE, "./runs"),
        ("http://localhost:7861", Mode.NETWORK, "http://localhost:7861"),
        ("https://me.hf.space", Mode.NETWORK, "https://me.hf.space"),
        ("localhost:7861", Mode.NETWORK, "http://localhost:7861"),
        ("my-host:9000/api", Mode.NETWORK, "http://my-host:9000/api"),
        ("1.2.3.4:80", Mode.NETWORK, "http://1.2.3.4:80"),
    ],
)
def test_resolve_uri_happy_paths(uri, expected_mode, expected_dest):
    mode, dest = resolve_uri(uri)
    assert mode is expected_mode
    assert dest == expected_dest


def test_resolve_uri_rejects_ws():
    with pytest.raises(ValueError, match="ws not supported"):
        resolve_uri("ws://localhost:7861")
    with pytest.raises(ValueError, match="ws not supported"):
        resolve_uri("wss://example.com")


def test_resolve_uri_ipv6_must_use_full_url():
    mode, dest = resolve_uri("http://[::1]:7861/")
    assert mode is Mode.NETWORK
    assert dest == "http://[::1]:7861/"


# ─── Socket daemons: unix:// and daemon:// ──────────────────────────────────

import os

from nebo.core.registry import Entry, Registration
from nebo.core.unixhttp import unix_url
from nebo.server.workspace import normalize_workspace, project_name, workspace_key


def _serve(ws: str, sock: str) -> Registration:
    key = workspace_key(ws)
    return Registration.acquire(Entry(
        key=key, name=project_name(ws, key), workspace=ws, pid=os.getpid(),
        socket=sock,
    ))


def test_unix_uri_is_network_mode():
    uri = unix_url("/tmp/Nb/a.sock")
    assert resolve_uri(uri) == (Mode.NETWORK, uri)


def test_daemon_uri_resolves_registered_socket(tmp_path):
    ws = normalize_workspace(tmp_path / "proj" / ".nebo")
    reg = _serve(ws, "/tmp/Nb/a.sock")
    try:
        assert resolve_uri(f"daemon://{ws}") == (Mode.NETWORK, unix_url("/tmp/Nb/a.sock"))
    finally:
        reg.release()


def test_bare_daemon_uri_uses_the_ambient_workspace(tmp_path, monkeypatch):
    ws = normalize_workspace(tmp_path / "proj" / ".nebo")
    monkeypatch.setenv("NEBO_WORKSPACE", ws)
    reg = _serve(ws, "/tmp/Nb/b.sock")
    try:
        assert resolve_uri("daemon://") == (Mode.NETWORK, unix_url("/tmp/Nb/b.sock"))
    finally:
        reg.release()


def test_daemon_uri_resolves_a_direct_tcp_daemon(tmp_path):
    ws = normalize_workspace(tmp_path / "proj" / ".nebo")
    key = workspace_key(ws)
    reg = Registration.acquire(Entry(
        key=key, name="p", workspace=ws, pid=os.getpid(), port=9001,
    ))
    try:
        assert resolve_uri(f"daemon://{ws}") == (Mode.NETWORK, "http://localhost:9001")
    finally:
        reg.release()


def test_daemon_uri_without_daemon_raises(tmp_path):
    ws = normalize_workspace(tmp_path / "proj" / ".nebo")
    with pytest.raises(ValueError) as exc:
        resolve_uri(f"daemon://{ws}")
    assert ws in str(exc.value) and "nebo serve --remote" in str(exc.value)


def test_bare_daemon_uri_without_a_workspace_raises(monkeypatch):
    monkeypatch.delenv("NEBO_WORKSPACE", raising=False)
    with pytest.raises(ValueError, match="daemon:///"):
        resolve_uri("daemon://")
