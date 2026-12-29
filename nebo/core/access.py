"""Who may read and write a daemon — its API-token settings.

A daemon has at most one token (``NEBO_API_TOKEN``), and two independent
gates that say what needs it:

    read  (``NEBO_READ_MODE``,  default ``public``)   GET / HEAD
    write (``NEBO_WRITE_MODE``, default ``private``)  everything else

With no token both gates are open whatever the modes say — the local "no
auth needed" workflow.

The daemon enforces these. The launcher publishes the two facts the gateway
needs (a digest of the token, and whether reads are gated) in the registry
entry, so the same token that opens a project opens it on the gateway too:
there is no gateway token. Stdlib only — the gateway imports this.
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class Access:
    token: Optional[str]
    read_private: bool
    write_private: bool


def from_env() -> Access:
    token = os.environ.get("NEBO_API_TOKEN") or None

    def private(var: str, default: str) -> bool:
        return token is not None and os.environ.get(var, default).lower() == "private"

    return Access(
        token,
        read_private=private("NEBO_READ_MODE", "public"),
        write_private=private("NEBO_WRITE_MODE", "private"),
    )


def token_digest(token: str) -> str:
    """What the registry stores in place of a token."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()
