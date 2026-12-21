"""Daemon registry: flock-held entries under NEBO_DAEMONS_DIR."""

from __future__ import annotations

import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

from nebo.core import registry
from nebo.core.registry import (
    DaemonRunningError,
    Entry,
    Registration,
    RegistryError,
)

fcntl = pytest.importorskip("fcntl")

KEY = "0123456789abcdef"
KEY2 = "fedcba9876543210"


@pytest.fixture
def daemons(monkeypatch):
    # pytest's tmp_path is too long for a sun_path; sockets need a short dir.
    d = Path(tempfile.mkdtemp(prefix="nb", dir="/tmp")) / "daemons"
    monkeypatch.setenv("NEBO_DAEMONS_DIR", str(d))
    yield d
    shutil.rmtree(d.parent, ignore_errors=True)


def _entry(key=KEY, name="proj-0123", **kw) -> Entry:
    base = dict(
        key=key, name=name, workspace=f"/w/{name}/.nebo", pid=os.getpid(),
        socket=str(registry.socket_path(key)), port=None, host=None,
        started_at=123.0, version="9.9.9",
    )
    base.update(kw)
    return Entry(**base)


def test_daemons_dir_mode_0700(daemons):
    d = registry.daemons_dir()
    assert d == daemons and d.is_dir()
    assert stat.S_IMODE(d.stat().st_mode) == 0o700


def test_daemons_dir_refuses_one_others_can_enter(daemons):
    """uvicorn makes sockets 0666, so the directory is the only access
    control. A pre-existing directory other users can enter is refused —
    and left alone: nebo must never chmod a directory it didn't create
    (NEBO_DAEMONS_DIR=/tmp would otherwise lock everyone out of /tmp)."""
    daemons.mkdir(parents=True)
    os.chmod(daemons, 0o755)
    with pytest.raises(RegistryError, match="chmod 700"):
        registry.daemons_dir()
    assert stat.S_IMODE(daemons.stat().st_mode) == 0o755


def test_daemons_dir_refuses_foreign_owner(daemons, monkeypatch):
    """On a shared host someone else can pre-create /tmp/nebo-<you>; sockets
    placed there could be swapped for theirs."""
    registry.daemons_dir()
    monkeypatch.setattr(os, "getuid", lambda: daemons.stat().st_uid + 1)
    with pytest.raises(RegistryError, match="not owned by you"):
        registry.daemons_dir()


def test_daemons_dir_accepts_its_own_private_dir(daemons):
    daemons.mkdir(parents=True, mode=0o700)
    os.chmod(daemons, 0o700)
    assert registry.daemons_dir() == daemons


def test_socket_path_shape(daemons):
    assert registry.socket_path(KEY) == daemons / f"{KEY}.sock"


def test_socket_path_too_long_raises(monkeypatch, tmp_path):
    monkeypatch.setenv("NEBO_DAEMONS_DIR", str(tmp_path / ("x" * 90)))
    with pytest.raises(RegistryError, match="NEBO_DAEMONS_DIR"):
        registry.socket_path(KEY)


def test_acquire_writes_entry_and_lookup_finds_it(daemons):
    reg = Registration.acquire(_entry())
    try:
        found = registry.lookup(KEY)
        assert found == _entry()
    finally:
        reg.release()


def test_lookup_unknown_key_is_none(daemons):
    assert registry.lookup(KEY) is None


def test_second_acquire_raises_with_holder(daemons):
    reg = Registration.acquire(_entry())
    try:
        with pytest.raises(DaemonRunningError) as exc:
            Registration.acquire(_entry(pid=1, started_at=999.0))
        assert exc.value.holder == _entry()
        # The loser must not have clobbered the winner's entry.
        assert registry.lookup(KEY) == _entry()
    finally:
        reg.release()


def test_lookup_none_after_release(daemons):
    sock = registry.socket_path(KEY)
    reg = Registration.acquire(_entry())
    sock.write_text("")  # stands in for the bound socket file
    reg.release()
    assert registry.lookup(KEY) is None
    assert not (daemons / f"{KEY}.json").exists()
    assert not sock.exists()


def test_reacquire_after_release(daemons):
    Registration.acquire(_entry()).release()
    reg = Registration.acquire(_entry(started_at=5.0))
    try:
        assert registry.lookup(KEY).started_at == 5.0
    finally:
        reg.release()


def test_stale_files_without_lock_are_not_live_and_get_swept(daemons):
    registry.daemons_dir()
    (daemons / f"{KEY}.lock").write_text("")
    (daemons / f"{KEY}.json").write_text(
        '{"key": "%s", "name": "x", "workspace": "/w", "pid": 1}' % KEY
    )
    (daemons / f"{KEY}.sock").write_text("")
    assert registry.lookup(KEY) is None
    assert registry.list_live() == []
    assert not (daemons / f"{KEY}.json").exists()
    assert not (daemons / f"{KEY}.sock").exists()


def test_list_live_and_find_by_name(daemons):
    a = Registration.acquire(_entry(KEY, "alpha-0123"))
    b = Registration.acquire(_entry(KEY2, "beta-fedc"))
    try:
        assert [e.name for e in registry.list_live()] == ["alpha-0123", "beta-fedc"]
        assert registry.find_by_name("beta-fedc").key == KEY2
        assert registry.find_by_name("nope") is None
    finally:
        a.release()
        b.release()


def test_list_live_ignores_foreign_lock_files(daemons):
    registry.daemons_dir()
    (daemons / "gateway.lock").write_text('{"pid": 1}')
    (daemons / "notes.json").write_text("{}")
    assert registry.list_live() == []
    assert (daemons / "gateway.lock").exists()
    assert (daemons / "notes.json").exists()


def test_lock_released_on_process_death(daemons):
    code = (
        "import sys, time\n"
        "from nebo.core.registry import Entry, Registration\n"
        # Bound to a name: a dropped Registration closes its lock file.
        f"reg = Registration.acquire(Entry(key={KEY!r}, name='dead-0123', "
        "workspace='/w', pid=__import__('os').getpid()))\n"
        "print('held', flush=True)\n"
        "time.sleep(60)\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", code], stdout=subprocess.PIPE, text=True,
        env={**os.environ, "NEBO_DAEMONS_DIR": str(daemons)},
    )
    try:
        assert proc.stdout.readline().strip() == "held"
        assert registry.lookup(KEY).pid == proc.pid
        proc.send_signal(signal.SIGKILL)
        proc.wait(timeout=5)
        assert registry.lookup(KEY) is None
        assert registry.list_live() == []
        # A crash must never wedge the next start.
        Registration.acquire(_entry()).release()
    finally:
        if proc.poll() is None:
            proc.kill()


def test_acquire_waits_out_a_momentary_reader(daemons):
    """Readers probe with a brief shared lock; a starting daemon must not
    mistake one for a live holder."""
    registry.daemons_dir()
    lock = daemons / f"{KEY}.lock"
    lock.write_text("")
    held = threading.Event()

    def reader():
        with open(lock, "r") as f:
            fcntl.flock(f, fcntl.LOCK_SH)
            held.set()
            time.sleep(0.15)
            fcntl.flock(f, fcntl.LOCK_UN)

    t = threading.Thread(target=reader)
    t.start()
    held.wait(2)
    reg = Registration.acquire(_entry())
    t.join()
    reg.release()


def test_entry_from_json_ignores_unknown_fields():
    e = Entry.from_json({
        "key": KEY, "name": "n", "workspace": "/w", "pid": 7,
        "future_field": {"x": 1},
    })
    assert e == Entry(key=KEY, name="n", workspace="/w", pid=7)


def test_entry_from_json_rejects_missing_required():
    assert Entry.from_json({"key": KEY}) is None
    assert Entry.from_json("nonsense") is None


def test_port_entry_address():
    e = Entry(key=KEY, name="n", workspace="/w", pid=1, port=9001, host="0.0.0.0")
    assert e.address == "http://localhost:9001"
    e2 = Entry(key=KEY, name="n", workspace="/w", pid=1, port=9001, host="10.0.0.5")
    assert e2.address == "http://10.0.0.5:9001"


def test_socket_entry_address():
    e = Entry(key=KEY, name="n", workspace="/w", pid=1, socket="/tmp/Nb/a.sock")
    assert e.address == "unix://%2Ftmp%2FNb%2Fa.sock"


def test_gateway_port_default_and_env(monkeypatch):
    monkeypatch.delenv("NEBO_GATEWAY_PORT", raising=False)
    assert registry.gateway_port() == 7861
    monkeypatch.setenv("NEBO_GATEWAY_PORT", "9100")
    assert registry.gateway_port() == 9100


def test_ui_url_socket_entry_points_at_gateway(monkeypatch):
    monkeypatch.setenv("NEBO_GATEWAY_PORT", "9100")
    e = Entry(key=KEY, name="proj-0123", workspace="/w", pid=1, socket="/tmp/a.sock")
    assert e.ui_url == "http://localhost:9100/p/proj-0123/"


def test_ui_url_port_entry_is_direct():
    e = Entry(key=KEY, name="proj-0123", workspace="/w", pid=1, port=9001)
    assert e.ui_url == "http://localhost:9001/"


# ── Without flock (Windows): liveness is "the daemon answers as this workspace" ──


def _health_fake(monkeypatch, key=None, error=None):
    import io
    import json as _json
    import urllib.request

    probed = []

    def fake_urlopen(req, timeout=None):
        probed.append(req if isinstance(req, str) else req.full_url)
        if error is not None:
            raise error
        return io.BytesIO(_json.dumps({"status": "ok", "workspace_key": key}).encode())

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    return probed


@pytest.fixture
def no_flock(daemons, monkeypatch):
    monkeypatch.setattr(registry, "fcntl", None)

    def never(*a, **k):  # os.kill(pid, 0) is CTRL_C_EVENT on Windows
        raise AssertionError("liveness must not signal a process")

    monkeypatch.setattr(os, "kill", never)
    return daemons


def _write_entry(daemons, **kw):
    import json as _json

    registry.daemons_dir()
    entry = dict(key=KEY, name="win-0123", workspace="/w", pid=4321, port=9001)
    entry.update(kw)
    (daemons / f"{KEY}.json").write_text(_json.dumps(entry))


def test_no_flock_live_when_the_port_answers_as_this_workspace(no_flock, monkeypatch):
    _write_entry(no_flock)
    probed = _health_fake(monkeypatch, key=KEY)
    assert registry.lookup(KEY).pid == 4321
    assert probed == ["http://localhost:9001/health"]
    assert [e.key for e in registry.list_live()] == [KEY]


def test_no_flock_stale_entry_is_not_live(no_flock, monkeypatch):
    """A crashed daemon leaves its JSON behind; a recycled pid or another
    program on that port must not read as this daemon."""
    import urllib.error

    _write_entry(no_flock)
    _health_fake(monkeypatch, error=urllib.error.URLError("refused"))
    assert registry.lookup(KEY) is None
    _health_fake(monkeypatch, key="f" * 16)  # some other workspace's daemon
    assert registry.lookup(KEY) is None
    assert registry.list_live() == []


def test_no_flock_second_daemon_is_refused(no_flock, monkeypatch):
    _write_entry(no_flock)
    _health_fake(monkeypatch, key=KEY)
    with pytest.raises(DaemonRunningError):
        Registration.acquire(Entry(key=KEY, name="x", workspace="/w", pid=99, port=9002))
