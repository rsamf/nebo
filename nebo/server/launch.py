"""Run one daemon process — nebo's own entry point around uvicorn.

`nebo serve` starts every daemon through here (`python -m nebo.server.launch`
in the background, `run_daemon()` in the foreground), and this is where a
daemon claims its workspace in the registry.

Two things only the process itself can get right:

- **The claim comes before everything else.** A second daemon for a
  workspace must lose before it touches the cache or binds: binding a Unix
  socket unlinks whatever is at that path, so a loser that got that far would
  delete the live daemon's socket.
- **uvicorn must not own the socket path.** `uvicorn.run` and
  `python -m uvicorn` end with ``finally: os.remove(config.uds)`` on *every*
  exit path, including a failed start — again deleting the winner's socket.
  `uvicorn.Server` is driven directly instead (it has no such cleanup), and
  the socket is removed by `Registration.release()`, which only the process
  holding the claim ever reaches. Don't route startup back through
  `uvicorn.run`.

The Docker image's bare ``uvicorn … --factory`` launch does not come through
here and so registers nothing — a container has one daemon on a known port.
"""

from __future__ import annotations

import argparse
import os
import signal
import sys
from typing import Optional

# Matches uvicorn's own exit status for "the application failed to start".
STARTUP_FAILURE = 3


def _fail(error: Exception) -> int:
    message = str(error)
    if not message.startswith("nebo serve"):
        message = f"nebo serve: {message}"
    print(message, file=sys.stderr)
    return STARTUP_FAILURE


def run_daemon(
    *,
    uds: Optional[str] = None,
    host: Optional[str] = None,
    port: Optional[int] = None,
    log_level: str = "info",
) -> int:
    """Serve the workspace named by ``NEBO_LOGDIR`` on a Unix socket (``uds``)
    or on TCP (``host``/``port``) until stopped; return an exit status."""
    import uvicorn

    from nebo.core import access
    from nebo.core.registry import Entry, Registration, RegistryError
    from nebo.server.workspace import normalize_workspace, project_name, workspace_key

    registration = None
    logdir = os.environ.get("NEBO_LOGDIR")
    if logdir:
        workspace = normalize_workspace(logdir)
        gates = access.from_env()
        try:
            registration = Registration.acquire(Entry(
                key=workspace_key(workspace),
                name=project_name(workspace),
                workspace=workspace,
                pid=os.getpid(),
                socket=uds,
                port=None if uds else port,
                host=None if uds else host,
                token_sha256=access.token_digest(gates.token) if gates.token else None,
                read_private=gates.read_private,
            ))
        except RegistryError as e:
            return _fail(e)
    try:
        from nebo.server.daemon import create_daemon_app

        try:
            app = create_daemon_app()
        except Exception as e:
            return _fail(e)
        bind = {"uds": uds} if uds else {"host": host, "port": port}
        server = uvicorn.Server(uvicorn.Config(app, log_level=log_level, **bind))
        # uvicorn shuts down gracefully on SIGTERM and then re-raises it with
        # the previous handler restored. The default handler would kill the
        # process right there, before `finally` can release the claim.
        try:
            signal.signal(signal.SIGTERM, lambda *_: None)
        except ValueError:
            pass  # not the main thread: nothing delivers signals here anyway
        try:
            server.run()
        except KeyboardInterrupt:
            pass
        return 0 if server.started else STARTUP_FAILURE
    finally:
        if registration is not None:
            registration.release()


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m nebo.server.launch")
    bind = parser.add_mutually_exclusive_group(required=True)
    bind.add_argument("--uds")
    bind.add_argument("--port", type=int)
    parser.add_argument("--host", default="localhost")
    parser.add_argument("--log-level", default="info")
    args = parser.parse_args(argv)
    return run_daemon(
        uds=args.uds, host=args.host, port=args.port, log_level=args.log_level
    )


if __name__ == "__main__":
    sys.exit(main())
