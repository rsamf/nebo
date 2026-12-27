"""Resolve nb.init(uri=...) input into a (Mode, dest) pair."""

from __future__ import annotations

import enum
import re
from typing import Optional

from nebo.core.unixhttp import is_unix_url


class Mode(enum.Enum):
    FILE = "file"
    NETWORK = "network"


_URL_RE = re.compile(r"^(https?|wss?)://", re.IGNORECASE)
_HOST_PORT_RE = re.compile(r"^[A-Za-z0-9._-]+:\d+(/.*)?$")
_BUCKET_RE = re.compile(r"^hf://", re.IGNORECASE)

DEFAULT_FILE_URI = ".nebo/"

# What to do when a network address turns out not to be a daemon the SDK can
# log to. A local project needs no address at all: the SDK writes files and
# the project's daemon watches them. Network mode is for a daemon reachable
# by URL — elsewhere, or locally on a port of its own.
USE_FILE_MODE_INSTEAD = (
    "Log to a file instead — the default: nb.init() writes .nebo files that "
    "the project's daemon picks up live. To push events over the network, "
    "start a daemon on its own port with `nebo serve --port N --remote` and "
    'use nb.init(uri="localhost:N").'
)


def resolve_uri(uri: Optional[str]) -> tuple[Mode, str]:
    """Map a URI string to (Mode, normalized destination).

    Rules:
      * None / empty -> file mode at DEFAULT_FILE_URI.
      * http(s)://... -> network mode, dest = uri as-given.
      * ws(s)://... -> ValueError (no websocket transport here).
      * hf://... -> ValueError (buckets are a daemon-side concern).
      * unix://... -> ValueError (a local daemon's socket is for the CLI
        and MCP bridge; the SDK reaches a local daemon by writing files).
      * host:port[/path] (no leading slash, no scheme) -> network mode,
        dest = "http://" + uri.
      * Anything else -> file mode at the given path.
    """
    if not uri:
        return Mode.FILE, DEFAULT_FILE_URI
    if is_unix_url(uri):
        # A socket daemon's address as `nebo status --json` prints it. The
        # SDK doesn't dial it — and falling through to file mode would
        # silently create a local directory literally named "unix:".
        raise ValueError(
            f"nebo.init(uri={uri!r}): the SDK does not log over a daemon's "
            f"Unix socket. {USE_FILE_MODE_INSTEAD}"
        )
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
