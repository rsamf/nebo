"""Run one daemon process — nebo's own entry point around uvicorn.

``nebo serve`` used to hand the daemon to ``uvicorn.run`` (foreground) or
``python -m uvicorn`` (background). Both end with::

    finally:
        if config.uds and os.path.exists(config.uds):
            os.remove(config.uds)

which runs on *every* exit path — including a daemon that failed to start
because another daemon already serves the workspace. The loser never binds
(the registry lock stops it in the lifespan), but it would still delete the
winner's socket on its way out, leaving a live, locked, unreachable daemon.

So the socket path is nebo's to manage, not uvicorn's: ``uvicorn.Server``
is driven directly (it has no such cleanup), and the socket is removed by
``Registration.release()`` — which only the process that actually holds the
workspace ever reaches. Don't route daemon startup back through
``uvicorn.run``.
"""

from __future__ import annotations

import argparse
import sys
from typing import Optional

# Matches uvicorn's own exit status for "the application failed to start".
STARTUP_FAILURE = 3


def run_daemon(
    *,
    uds: Optional[str] = None,
    host: Optional[str] = None,
    port: Optional[int] = None,
    log_level: str = "info",
) -> int:
    """Serve the daemon until it stops; return a process exit status."""
    import uvicorn

    bind = {"uds": uds} if uds else {"host": host or "localhost", "port": port or 7861}
    config = uvicorn.Config(
        "nebo.server.daemon:create_daemon_app",
        factory=True,
        log_level=log_level,
        **bind,
    )
    server = uvicorn.Server(config)
    try:
        server.run()
    except KeyboardInterrupt:
        pass
    return 0 if server.started else STARTUP_FAILURE


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m nebo.server.launch")
    parser.add_argument("--uds")
    parser.add_argument("--host")
    parser.add_argument("--port", type=int)
    parser.add_argument("--log-level", default="info")
    args = parser.parse_args(argv)
    return run_daemon(
        uds=args.uds, host=args.host, port=args.port, log_level=args.log_level
    )


if __name__ == "__main__":
    sys.exit(main())
