"""Shared pytest configuration.

Suite-wide invariants:
* NEBO_NO_STORE=1 — SDK file mode opens no file, so tests don't litter
  the working dir. (A bare DaemonState() defaults to remote-ephemeral, so
  daemon-side ingest also persists nothing unless a test opts in.)
* NEBO_QUIET=1 — suppress the startup banner so pytest's stdout capture
  stays focused on what each test prints.
* NEBO_NO_DISCOVERY=1 — CLI/MCP calls never resolve a workspace from the
  cwd, so no test reaches for the repo's own .nebo/ (or a real daemon).
* NEBO_DAEMONS_DIR — a per-test daemon registry under a short /tmp path
  (a Unix socket path must fit sun_path; pytest's tmp_path does not), so
  nothing touches ~/.nebo/daemons.
"""

from __future__ import annotations

import builtins
import contextlib
import itertools
import shutil
import sys
import tempfile
from pathlib import Path

import pytest


_daemons_counter = itertools.count()


@pytest.fixture(scope="session")
def _daemons_root():
    root = Path(tempfile.mkdtemp(prefix="nbt", dir="/tmp"))
    yield root
    shutil.rmtree(root, ignore_errors=True)


@pytest.fixture(autouse=True)
def _quiet_nebo(monkeypatch: pytest.MonkeyPatch, _daemons_root: Path) -> None:
    monkeypatch.setenv("NEBO_NO_STORE", "1")
    monkeypatch.setenv("NEBO_QUIET", "1")
    monkeypatch.setenv("NEBO_NO_DISCOVERY", "1")
    monkeypatch.setenv(
        "NEBO_DAEMONS_DIR", str(_daemons_root / str(next(_daemons_counter)))
    )
    for var in ("NEBO_WORKSPACE", "NEBO_IDLE_TIMEOUT", "NEBO_GATEWAY_PORT"):
        monkeypatch.delenv(var, raising=False)


@contextlib.contextmanager
def blocked_import(prefix: str):
    """Make `import <prefix>` (and submodules) raise ImportError.

    Simulates an environment where an optional dependency (Pillow, httpx)
    is not installed, so tests can prove nebo works without it.
    """
    saved = {
        name: sys.modules.pop(name)
        for name in list(sys.modules)
        if name == prefix or name.startswith(prefix + ".")
    }
    real_import = builtins.__import__

    def _blocked(name, *args, **kwargs):
        if name == prefix or name.startswith(prefix + "."):
            raise ImportError(f"import of {name!r} blocked by test")
        return real_import(name, *args, **kwargs)

    builtins.__import__ = _blocked
    try:
        yield
    finally:
        builtins.__import__ = real_import
        sys.modules.update(saved)


@pytest.fixture
def block_import():
    """`blocked_import` as a fixture (conftest isn't importable under
    pytest 9's default importlib mode)."""
    return blocked_import


class CapturingClient:
    """Stand-in transport used by tests that assert on the SDK's wire output."""

    def __init__(self) -> None:
        self.events: list[dict] = []

    def send_event(self, event: dict) -> None:
        self.events.append(event)

    def flush(self, timeout: float = 5.0) -> bool:
        return True

    def close(self) -> None:
        pass

    def is_connected(self) -> bool:
        return True

    def by_type(self, event_type: str) -> list[dict]:
        return [e for e in self.events if e.get("type") == event_type]

    def metrics_named(self, name: str) -> list[dict]:
        return [
            e for e in self.events
            if e.get("type") == "metric" and e.get("name") == name
        ]


@pytest.fixture
def capturing_client():
    from nebo.core.state import get_state, SessionState

    SessionState.reset_singleton()
    client = CapturingClient()
    get_state()._transport = client
    try:
        yield client
    finally:
        get_state()._transport = None
        SessionState.reset_singleton()


def register_daemon(workspace: str, *, socket=None, port=None, pid=None):
    """Stand in for a daemon serving ``workspace``: claim it in the (per-test)
    registry — on ``port`` if given, else on a Unix socket (``socket``, or
    the registry's own path for it). Returns the `Registration`; call
    ``.release()`` when done."""
    import os

    from nebo.core import registry
    from nebo.server.workspace import project_name, workspace_key

    key = workspace_key(workspace)
    return registry.Registration.acquire(registry.Entry(
        key=key,
        name=project_name(workspace),
        workspace=workspace,
        pid=os.getpid() if pid is None else pid,
        socket=None if port else str(socket or registry.socket_path(key)),
        port=port,
    ))


def gateway_refusal(error: str = "not_found", **extra):
    """A `urllib.request.urlopen` stand-in that answers every request the
    way the nebo gateway answers a path it doesn't route: an HTTP 404
    carrying the gateway's identifying header."""
    import io
    import json
    import urllib.error

    from nebo.core.registry import GATEWAY_HEADER

    body = json.dumps({"error": error, **extra}).encode()

    def _open(req, timeout=None):
        url = req if isinstance(req, str) else req.full_url
        raise urllib.error.HTTPError(
            url, 404, "Not Found", {GATEWAY_HEADER: "1"}, io.BytesIO(body)
        )

    return _open
