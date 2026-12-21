"""Resolve nb.init(uri=...) input into a (Mode, dest) pair."""

from __future__ import annotations

import enum
import re
from typing import Optional


class Mode(enum.Enum):
    FILE = "file"
    NETWORK = "network"


_URL_RE = re.compile(r"^(https?|wss?)://", re.IGNORECASE)
_HOST_PORT_RE = re.compile(r"^[A-Za-z0-9._-]+:\d+(/.*)?$")
_BUCKET_RE = re.compile(r"^hf://", re.IGNORECASE)
_UNIX_RE = re.compile(r"^unix://", re.IGNORECASE)
_DAEMON_SCHEME = "daemon://"

DEFAULT_FILE_URI = ".nebo/"


def resolve_uri(uri: Optional[str]) -> tuple[Mode, str]:
    """Map a URI string to (Mode, normalized destination).

    Rules:
      * None / empty -> file mode at DEFAULT_FILE_URI.
      * http(s)://... -> network mode, dest = uri as-given.
      * ws(s)://... -> ValueError (no websocket transport here).
      * hf://... -> ValueError (buckets are a daemon-side concern).
      * unix://<encoded socket path> -> network mode over a Unix socket (a
        socket-mode daemon's address, see nebo.core.unixhttp).
      * daemon:// / daemon:///path/to/.nebo -> network mode, to whichever
        daemon is serving that workspace right now (looked up once, here).
      * host:port[/path] (no leading slash, no scheme) -> network mode,
        dest = "http://" + uri.
      * Anything else -> file mode at the given path.
    """
    if not uri:
        return Mode.FILE, DEFAULT_FILE_URI
    if _UNIX_RE.match(uri):
        return Mode.NETWORK, uri
    if uri.lower().startswith(_DAEMON_SCHEME):
        return Mode.NETWORK, resolve_daemon_uri(uri)
    if _URL_RE.match(uri):
        scheme = uri.split("://", 1)[0].lower()
        if scheme in ("ws", "wss"):
            raise ValueError(
                f"nebo.init(uri={uri!r}): use http(s)://, ws not supported on init"
            )
        return Mode.NETWORK, uri
    if _BUCKET_RE.match(uri):
        # The SDK appends to an open .nebo stream, which object storage can't
        # do — and falling through to file mode would silently create a local
        # directory literally named "hf:".
        raise ValueError(
            f"nebo.init(uri={uri!r}): the SDK writes .nebo files locally, not "
            "to a bucket. Write to a local directory and publish the files, or "
            "point the daemon at the bucket with "
            "`nebo serve --logdir hf://...` and connect over http(s)://."
        )
    if _HOST_PORT_RE.match(uri):
        return Mode.NETWORK, f"http://{uri}"
    return Mode.FILE, uri


def resolve_daemon_uri(uri: str) -> str:
    """Turn ``daemon://[workspace]`` into the address of the daemon serving it.

    A socket-mode daemon has no port to name, so the SDK addresses it by
    workspace: ``daemon:///abs/path/.nebo`` names one explicitly, a bare
    ``daemon://`` means the ambient workspace (``NEBO_WORKSPACE``, else the
    nearest ``.nebo/`` at or above the cwd). The registry lookup happens once,
    at init — a run keeps the address it started with.
    """
    from nebo.core import registry
    from nebo.server.workspace import (
        normalize_workspace,
        resolve_workspace,
        workspace_key,
    )

    target = uri[len(_DAEMON_SCHEME):]
    workspace = normalize_workspace(target) if target else resolve_workspace()
    if workspace is None:
        raise ValueError(
            f"nebo.init(uri={uri!r}): no nebo workspace found here (no .nebo/ "
            "at or above the current directory). Name one explicitly: "
            "daemon:///path/to/.nebo"
        )
    entry = registry.lookup(workspace_key(workspace))
    if entry is None:
        raise ValueError(
            f"nebo.init(uri={uri!r}): no nebo daemon is serving {workspace}. "
            "Start one that accepts network runs with `nebo serve --remote` "
            "in that project."
        )
    return entry.address
