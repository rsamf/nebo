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

import hmac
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
_LOOPBACK_HOSTS = {None, "", "localhost", "127.0.0.1", "0.0.0.0", "::", "::1"}
_GATEWAY = "gateway"  # the gateway's claim stem, beside the daemons' keys

DEFAULT_GATEWAY_PORT = 7861
# Where the gateway mounts each project: http://<gateway>/p/<project>/…
PROJECT_PREFIX = "/p/"
# Set on every response the gateway itself generates (never on ones it
# relays), so a client can tell "this is the gateway" from "the daemon said
# no" without reading the body.
GATEWAY_HEADER = "X-Nebo-Gateway"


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


class NameInUseError(RegistryError):
    """Another live daemon already goes by this project name."""

    def __init__(self, name: str, holder: "Entry") -> None:
        self.name = name
        self.holder = holder
        super().__init__(
            f"the project name {name!r} is already used by the daemon serving "
            f"{holder.workspace} (pid {holder.pid}) — give this project "
            "another with `nebo serve --name <name>`"
        )


class GatewayRunningError(RegistryError):
    """Another live gateway already fronts this registry directory."""

    def __init__(self, info: Optional[dict] = None) -> None:
        info = info or {}
        where = f" on port {info['port']}" if info.get("port") else ""
        pid = f" (pid {info['pid']})" if info.get("pid") else ""
        super().__init__(
            f"a nebo gateway is already running{where}{pid} — stop it with "
            "`nebo gateway stop` to start one with different options"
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


def _unlink(path: Path | str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


# ── The claim: a held flock plus a description ───────────────────────────
#
# One mechanism for both kinds of process the registry knows — a daemon
# (stem = its workspace key) and the gateway (stem = "gateway"):
#
#     <stem>.lock   exclusive flock, held for the claimant's whole life
#     <stem>.json   what the claimant is, replaced atomically
#
# The lock is on its own file so that replacing the description can never
# orphan it.


class _ClaimHeld(Exception):
    """A live process already holds this claim."""


class _Claim:
    def __init__(self, stem: str, lock_file: Any) -> None:
        self._stem = stem
        self._lock_file = lock_file

    @classmethod
    def acquire(cls, stem: str) -> "_Claim":
        if fcntl is None:
            return cls(stem, None)
        lock_file = open(daemons_dir() / f"{stem}.lock", "a+")
        deadline = time.monotonic() + _ACQUIRE_RETRY_S
        while True:
            try:
                fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return cls(stem, lock_file)
            except OSError:
                if time.monotonic() >= deadline:
                    lock_file.close()
                    raise _ClaimHeld(stem) from None
                time.sleep(0.02)

    def publish(self, description: dict) -> None:
        path = daemons_dir() / f"{self._stem}.json"
        tmp = path.with_suffix(f".json.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(description))
        os.replace(tmp, path)

    def release(self, *also_remove: str) -> None:
        _unlink(daemons_dir() / f"{self._stem}.json")
        for path in also_remove:
            _unlink(path)
        if self._lock_file is not None:
            try:
                fcntl.flock(self._lock_file, fcntl.LOCK_UN)
            except OSError:
                pass
            self._lock_file.close()
            self._lock_file = None


def _held(stem: str, *, sweep: tuple[str, ...] = ()) -> bool:
    """True if a live process holds ``stem``'s claim.

    ``sweep`` names files to remove when it does not — a dead claimant's
    leftovers. They are removed while the probe's shared lock is still
    held, so a process claiming the stem at that very moment cannot have
    its fresh files deleted from under it.
    """
    if fcntl is None:
        return False
    directory = daemons_dir()
    try:
        f = open(directory / f"{stem}.lock", "r")
    except OSError:
        f = None  # never claimed: nothing can be holding it
    try:
        if f is not None:
            try:
                fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except OSError:
                return True
        for name in sweep:
            _unlink(directory / name)
        return False
    finally:
        if f is not None:
            f.close()  # closing drops the shared lock


def _description(stem: str) -> Optional[dict]:
    try:
        data = json.loads((daemons_dir() / f"{stem}.json").read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


# ── Daemons ──────────────────────────────────────────────────────────────


def display_host(host: Optional[str]) -> str:
    """The host to put in a URL someone on this machine will open."""
    return "localhost" if host in _LOOPBACK_HOSTS else str(host)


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
    # Access, for the gateway (see `nebo.core.access`): a digest of the
    # daemon's API token (None: it has none, and gates nothing) and whether
    # reads need that token.
    token_sha256: Optional[str] = None
    read_private: bool = False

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

    def accepts(self, token: Optional[str]) -> bool:
        """Whether ``token`` is this daemon's API token."""
        if not (token and self.token_sha256):
            return False
        from nebo.core.access import token_digest

        return hmac.compare_digest(token_digest(token), self.token_sha256)

    def readable_with(self, token: Optional[str]) -> bool:
        """Whether someone presenting ``token`` may read this project."""
        return not (self.token_sha256 and self.read_private) or self.accepts(token)

    @property
    def address(self) -> str:
        """Base URL a client connects to (``unix://…`` or ``http://…``)."""
        if self.socket:
            from nebo.core.unixhttp import unix_url

            return unix_url(self.socket)
        return f"http://{display_host(self.host)}:{self.port}"

    @property
    def ui_url(self) -> str:
        """Where a browser opens this project: under the gateway for a
        socket daemon (browsers can't dial a Unix socket), directly for a
        TCP one."""
        return project_ui_url(self.name) if self.socket else self.address + "/"


def health_key(base_url: str, timeout: float = 1.0) -> Optional[str]:
    """The ``workspace_key`` the daemon at ``base_url`` reports on /health,
    or ``None`` if nothing answers there as a nebo daemon. This is how a
    daemon's identity is checked when an address is all there is to go on."""
    from nebo.core.unixhttp import urlopen

    try:
        with urlopen(f"{base_url}/health", timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None
    return body.get("workspace_key") if isinstance(body, dict) else None


class Registration:
    """A daemon's claim on its workspace, held until :meth:`release`."""

    def __init__(self, entry: Entry, claim: _Claim) -> None:
        self.entry = entry
        self._claim = claim

    @classmethod
    def acquire(cls, entry: Entry) -> "Registration":
        """Claim the workspace and publish ``entry``.

        Must run before the daemon binds its socket: binding a Unix socket
        unlinks whatever file is already at that path, so the loser of a
        race would otherwise delete the live daemon's socket.
        """
        if fcntl is None:
            holder = lookup(entry.key)
            if holder is not None and holder.pid != entry.pid:
                raise DaemonRunningError(entry.key, holder)
        try:
            claim = _Claim.acquire(entry.key)
        except _ClaimHeld:
            raise DaemonRunningError(entry.key, lookup(entry.key)) from None
        claim.publish(asdict(entry))
        # Names are how the gateway routes (/p/<name>/), so they are unique
        # among live daemons. Checked after publishing: of two daemons taking
        # one name at the same moment, each sees the other and both back off.
        clash = name_holder(entry.name, other_than=entry.key)
        if clash is not None:
            claim.release()
            raise NameInUseError(entry.name, clash)
        return cls(entry, claim)

    def release(self) -> None:
        self._claim.release(*([self.entry.socket] if self.entry.socket else []))


def lookup(key: str, *, sweep: bool = False) -> Optional[Entry]:
    """The live daemon for ``key``, or ``None``. With ``sweep``, a dead
    daemon's leftover entry and socket are removed on the way."""
    entry = Entry.from_json(_description(key))
    if fcntl is None:
        # No lock to consult (Windows, direct mode only): live means the
        # entry's port answers /health *as this workspace*. Never a pid check
        # — a crashed daemon leaves its entry behind, pids are recycled, and
        # there `os.kill(pid, 0)` is CTRL_C_EVENT, not a probe.
        live = entry is not None and bool(entry.port) and health_key(entry.address) == key
        return entry if live else None
    stale = (f"{key}.json", f"{key}.sock") if sweep else ()
    return entry if _held(key, sweep=stale) else None


def list_live() -> list[Entry]:
    """Every live daemon, sorted by project name. Sweeps dead daemons' files.

    Keys come from ``.json``/``.sock`` only: a ``.lock`` is left behind by
    every workspace ever served, and one with neither can describe no daemon
    and has nothing to sweep.
    """
    keys = {
        path.stem for path in daemons_dir().iterdir()
        if path.suffix in (".json", ".sock") and _KEY_RE.match(path.stem)
    }
    live = [entry for key in keys if (entry := lookup(key, sweep=True)) is not None]
    return sorted(live, key=lambda e: (e.name, e.key))


def name_holder(name: str, *, other_than: str) -> Optional[Entry]:
    """The live daemon using project ``name``, ignoring workspace
    ``other_than`` (which may keep its own name across a restart)."""
    for entry in list_live():
        if entry.name == name and entry.key != other_than:
            return entry
    return None


# ── The browser gateway ──────────────────────────────────────────────────


def gateway_info() -> Optional[dict]:
    """``{pid, host, port}`` of the live gateway, or ``None`` — also while
    one is still starting and has not bound its port yet."""
    return _description(_GATEWAY) if _held(_GATEWAY) else None


def gateway_port() -> int:
    """The TCP port the browser gateway is (or will be) listening on.

    A running gateway's actual port wins over ``NEBO_GATEWAY_PORT``, so the
    URLs nebo prints stay right when someone started it on another port.
    """
    info = gateway_info()
    if info:
        return int(info["port"])
    return int(os.environ.get("NEBO_GATEWAY_PORT") or DEFAULT_GATEWAY_PORT)


def gateway_url() -> Optional[str]:
    """Base URL of the running gateway, or ``None`` if there is none."""
    info = gateway_info()
    if not info:
        return None
    # A gateway bound to one interface (a VPN address, say) does not answer
    # on localhost; one bound to all of them, or to loopback, does.
    return f"http://{display_host(info.get('host'))}:{info['port']}"


def project_ui_url(name: str) -> str:
    """Where the gateway serves — or, before one is running, will serve —
    project ``name``'s UI."""
    base = gateway_url() or f"http://localhost:{gateway_port()}"
    return f"{base}{PROJECT_PREFIX}{name}/"


class GatewayLock:
    """The gateway's single-owner claim. ``publish`` records its address
    once the listening socket is actually bound."""

    def __init__(self, claim: _Claim) -> None:
        self._claim = claim

    @classmethod
    def acquire(cls) -> "GatewayLock":
        try:
            return cls(_Claim.acquire(_GATEWAY))
        except _ClaimHeld:
            raise GatewayRunningError(_description(_GATEWAY)) from None

    def publish(self, host: str, port: int) -> None:
        self._claim.publish({"pid": os.getpid(), "host": host, "port": port})

    def release(self) -> None:
        self._claim.release()
