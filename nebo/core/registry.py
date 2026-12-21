"""Daemon registry — which nebo daemon serves which workspace.

One entry per live daemon under ``~/.nebo/daemons/`` (``NEBO_DAEMONS_DIR``),
keyed by the workspace key the cache already uses
(``nebo.server.workspace.workspace_key``):

    <key>.lock   exclusive flock held for the daemon's whole life
    <key>.json   the entry (pid, address, workspace, project name)
    <key>.sock   the daemon's Unix socket (socket-mode daemons)

**Liveness is the lock, never the files.** The kernel drops a flock when its
holder dies, so a crashed daemon's entry is self-evidently stale — no pid
files to go wrong, no ports to probe. The ``.json`` only describes whoever
holds the lock.

Stdlib only, and nothing from ``nebo.server``: the daemon, the gateway, the
CLI and the SDK all import this, and the gateway must stay usable against a
daemon from a different nebo version (so ``Entry.from_json`` is lenient).
"""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Any, Optional

try:
    import fcntl
except ImportError:  # Windows: no flock — liveness is a /health identity check.
    fcntl = None  # type: ignore[assignment]

# sun_path is 108 bytes on Linux and 104 on macOS; stay clear of both.
MAX_SOCKET_PATH = 100
# Readers probe a lock by taking it shared for an instant. A starting daemon
# retries this long before concluding a real daemon holds it.
_ACQUIRE_RETRY_S = 0.5
_KEY_RE = re.compile(r"^[0-9a-f]{16}$")
DEFAULT_GATEWAY_PORT = 7861


class RegistryError(RuntimeError):
    """The registry cannot be used as configured."""


class DaemonRunningError(RegistryError):
    """Another live daemon already serves this workspace."""

    def __init__(self, key: str, holder: Optional["Entry"] = None) -> None:
        self.key = key
        self.holder = holder
        detail = ""
        if holder is not None:
            detail = f" (pid {holder.pid}, {holder.workspace})"
        super().__init__(
            f"a nebo daemon is already serving this workspace{detail}"
        )


def daemons_dir() -> Path:
    """The registry directory: created private (0700), or refused.

    uvicorn chmods the sockets it binds to 0666, so this directory is the
    only thing between a daemon and every other local user. It therefore
    fails closed: a directory nebo creates is 0700; one that already exists
    must be yours and closed to group/other, or this raises. nebo never
    chmods a directory it didn't create — `NEBO_DAEMONS_DIR=/tmp` must not
    lock the machine out of /tmp, and a directory someone else pre-created
    under a shared /tmp is not one to put sockets in.
    """
    override = os.environ.get("NEBO_DAEMONS_DIR")
    path = Path(override) if override else Path.home() / ".nebo" / "daemons"
    try:
        path.mkdir(parents=True, mode=0o700)
        os.chmod(path, 0o700)  # mkdir's mode is masked by the umask
    except FileExistsError:
        pass
    if not hasattr(os, "getuid"):  # Windows: no POSIX ownership or modes
        return path
    info = path.stat()
    if info.st_uid != os.getuid():
        raise RegistryError(
            f"nebo's daemon directory {path} is not owned by you (uid "
            f"{info.st_uid}). Point NEBO_DAEMONS_DIR at a directory of your own."
        )
    if info.st_mode & 0o077:
        raise RegistryError(
            f"nebo's daemon directory {path} is open to other users (mode "
            f"{info.st_mode & 0o777:o}); daemon sockets inside it would be too.\n"
            f"  Run `chmod 700 {path}`, or point NEBO_DAEMONS_DIR elsewhere."
        )
    return path


def socket_path(key: str) -> Path:
    path = daemons_dir() / f"{key}.sock"
    if len(os.fsencode(str(path))) > MAX_SOCKET_PATH:
        raise RegistryError(
            f"daemon socket path is too long for a Unix socket: {path}\n"
            "  Set NEBO_DAEMONS_DIR to a shorter directory (e.g. /tmp/nebo-$USER)."
        )
    return path


def _lock_path(key: str) -> Path:
    return daemons_dir() / f"{key}.lock"


def _entry_path(key: str) -> Path:
    return daemons_dir() / f"{key}.json"


@dataclass
class Entry:
    """One live daemon. Exactly one of ``socket`` / ``port`` is set."""

    key: str
    name: str
    workspace: str
    pid: int
    socket: Optional[str] = None
    port: Optional[int] = None
    host: Optional[str] = None
    started_at: float = 0.0
    version: str = ""

    def to_json(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_json(cls, data: Any) -> Optional["Entry"]:
        """Parse leniently: unknown fields are ignored, a missing required
        one yields ``None`` — a daemon from another nebo version must not
        crash a reader."""
        if not isinstance(data, dict):
            return None
        known = {f.name for f in fields(cls)}
        try:
            return cls(**{k: v for k, v in data.items() if k in known})
        except TypeError:
            return None

    @property
    def address(self) -> str:
        """Base URL a client connects to (``unix://…`` or ``http://…``)."""
        if self.socket:
            from nebo.core.unixhttp import unix_url

            return unix_url(self.socket)
        host = "localhost" if self.host in _LOOPBACK_HOSTS else self.host
        return f"http://{host}:{self.port}"

    @property
    def ui_url(self) -> str:
        """Where a browser opens this project: under the gateway for a
        socket daemon (browsers can't dial a Unix socket), directly for a
        TCP one."""
        if self.socket:
            return f"http://localhost:{gateway_port()}/p/{self.name}/"
        return self.address + "/"


def _read_entry(key: str) -> Optional[Entry]:
    try:
        return Entry.from_json(json.loads(_entry_path(key).read_text()))
    except (OSError, ValueError):
        return None


def _unlink(path: Path | str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


def _answers_as(entry: Entry) -> bool:
    """Liveness where there is no flock (Windows): the daemon at the entry's
    address answers /health *as this workspace*.

    Not a pid check on purpose. A crashed daemon leaves its JSON behind and
    pids are recycled, so "the pid exists" proves nothing — and on Windows
    ``os.kill(pid, 0)`` is not a probe at all: signal 0 is ``CTRL_C_EVENT``.
    Only TCP daemons exist without flock (socket mode needs it), so this is
    one loopback request.
    """
    import urllib.request

    if not entry.port:
        return False
    try:
        with urllib.request.urlopen(f"{entry.address}/health", timeout=1.0) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except Exception:
        return False
    return isinstance(body, dict) and body.get("workspace_key") == entry.key


class Registration:
    """A daemon's claim on its workspace, held until :meth:`release`."""

    def __init__(self, entry: Entry, lock_file: Any) -> None:
        self.entry = entry
        self._lock_file = lock_file

    @classmethod
    def acquire(cls, entry: Entry) -> "Registration":
        """Take the workspace's lock and publish ``entry``.

        Must run before the daemon binds its socket: binding a Unix socket
        unlinks whatever file is already at that path, so the loser of a
        race would otherwise delete the live daemon's socket.
        """
        key = entry.key
        lock_file = None
        if fcntl is not None:
            lock_file = open(_lock_path(key), "a+")
            deadline = time.monotonic() + _ACQUIRE_RETRY_S
            while True:
                try:
                    fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        lock_file.close()
                        raise DaemonRunningError(key, _read_entry(key)) from None
                    time.sleep(0.02)
        else:
            holder = lookup(key)
            if holder is not None and holder.pid != entry.pid:
                raise DaemonRunningError(key, holder)

        # Atomic replace: a reader never sees a half-written entry. The lock
        # lives on a separate file precisely so this rename can't orphan it.
        tmp = _entry_path(key).with_suffix(f".json.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(entry.to_json()))
        os.replace(tmp, _entry_path(key))
        return cls(entry, lock_file)

    def release(self) -> None:
        _unlink(_entry_path(self.entry.key))
        if self.entry.socket:
            _unlink(self.entry.socket)
        if self._lock_file is not None:
            try:
                fcntl.flock(self._lock_file, fcntl.LOCK_UN)
            except OSError:
                pass
            self._lock_file.close()
            self._lock_file = None


def _lock_is_held(key: str, *, sweep: bool = False) -> bool:
    """True if a live process holds ``key``'s lock.

    With ``sweep``, a dead daemon's leftover ``.json``/``.sock`` are removed
    while the shared lock is still held, so a daemon starting at the same
    moment cannot have its fresh entry deleted from under it.
    """
    try:
        f = open(_lock_path(key), "r")
    except OSError:
        return False
    try:
        try:
            fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except OSError:
            return True
        if sweep:
            _unlink(_entry_path(key))
            _unlink(daemons_dir() / f"{key}.sock")
        fcntl.flock(f, fcntl.LOCK_UN)
        return False
    finally:
        f.close()


def lookup(key: str) -> Optional[Entry]:
    """The live daemon for ``key``, or ``None``."""
    if fcntl is None:
        entry = _read_entry(key)
        return entry if entry is not None and _answers_as(entry) else None
    if not _lock_is_held(key):
        return None
    return _read_entry(key)


def list_live() -> list[Entry]:
    """Every live daemon, sorted by project name. Sweeps dead daemons' files."""
    directory = daemons_dir()
    keys = set()
    for path in directory.iterdir():
        if path.suffix in (".lock", ".json", ".sock") and _KEY_RE.match(path.stem):
            keys.add(path.stem)
    live = []
    for key in keys:
        if fcntl is None:
            entry = lookup(key)
        else:
            entry = _read_entry(key) if _lock_is_held(key, sweep=True) else None
        if entry is not None:
            live.append(entry)
    return sorted(live, key=lambda e: (e.name, e.key))


def find_by_name(name: str) -> Optional[Entry]:
    for entry in list_live():
        if entry.name == name:
            return entry
    return None


# ── The browser gateway's own claim ──────────────────────────────────────


def gateway_port() -> int:
    """The TCP port the browser gateway is (or will be) listening on.

    A running gateway's actual port wins over ``NEBO_GATEWAY_PORT``, so the
    URLs nebo prints stay right when someone started it on another port.
    """
    info = gateway_info()
    if info and info.get("port"):
        return int(info["port"])
    return int(os.environ.get("NEBO_GATEWAY_PORT") or DEFAULT_GATEWAY_PORT)


class GatewayRunningError(RegistryError):
    """Another live gateway already fronts this registry directory."""

    def __init__(self, info: dict) -> None:
        self.info = info
        where = f" on port {info['port']}" if info.get("port") else ""
        pid = f" (pid {info['pid']})" if info.get("pid") else ""
        super().__init__(f"a nebo gateway is already running{where}{pid}")


def _gateway_lock_path() -> Path:
    return daemons_dir() / "gateway.lock"


def gateway_info() -> Optional[dict]:
    """``{pid, host, port}`` of the live gateway, or ``None``.

    Same contract as the daemon entries: the held flock is the liveness
    signal, the file's contents only describe the holder.
    """
    if fcntl is None:
        return None
    try:
        f = open(_gateway_lock_path(), "r")
    except OSError:
        return None
    try:
        try:
            fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except OSError:
            try:
                info = json.loads(f.read() or "{}")
            except ValueError:
                info = {}
            return info if isinstance(info, dict) else {}
        fcntl.flock(f, fcntl.LOCK_UN)
        return None
    finally:
        f.close()


class GatewayLock:
    """The gateway's single-owner claim. ``publish`` records its address
    once the listening socket is actually bound."""

    def __init__(self) -> None:
        self._file: Any = None

    @classmethod
    def acquire(cls) -> "GatewayLock":
        lock = cls()
        if fcntl is None:
            return lock
        f = open(_gateway_lock_path(), "a+")
        deadline = time.monotonic() + _ACQUIRE_RETRY_S
        while True:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    f.seek(0)
                    try:
                        info = json.loads(f.read() or "{}")
                    except ValueError:
                        info = {}
                    f.close()
                    raise GatewayRunningError(info if isinstance(info, dict) else {}) from None
                time.sleep(0.02)
        f.seek(0)
        f.truncate()
        f.flush()
        lock._file = f
        return lock

    def publish(self, host: str, port: int) -> None:
        if self._file is None:
            return
        self._file.seek(0)
        self._file.truncate()
        json.dump({"pid": os.getpid(), "host": host, "port": port}, self._file)
        self._file.flush()

    def release(self) -> None:
        if self._file is None:
            return
        try:
            self._file.seek(0)
            self._file.truncate()
            self._file.flush()
            fcntl.flock(self._file, fcntl.LOCK_UN)
        except OSError:
            pass
        self._file.close()
        self._file = None
_LOOPBACK_HOSTS = {None, "", "localhost", "127.0.0.1", "0.0.0.0", "::", "::1"}
