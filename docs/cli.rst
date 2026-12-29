.. _CLI Reference:

CLI Reference
#############

Installing nebo also installs the ``nebo`` command. It has two groups of
subcommands:

* **Server & admin** — start/stop the daemon, manage its cache, install
  agent skills, deploy to a Hugging Face Space.
* **Agent-callable Q&A and writes** — read runs, text, metrics, and the
  DAG from a running daemon, manage alert rules, and push new entries
  into a run. These are the same commands the shipped agent skills use.

.. code-block:: bash

    nebo serve                       # start this project's daemon
    nebo runs list                   # list runs
    nebo metrics get train --name train/loss --values-only
    nebo alerts set --title "loss spiked" --condition "train/loss > 5"


Connection options
******************

Every command that talks to a daemon accepts the same connection flags.
With none given, a command finds **its project's daemon by itself**: it
walks up from the current directory to the nearest ``.nebo/`` and looks
that workspace up in the daemon registry (see `Projects and the
gateway`_). Run ``nebo runs list`` from anywhere inside a project and it
reaches that project's daemon — no port to remember.

Values resolve in this order: explicit flags (``--url``, ``--port``,
``--workspace``) → environment (``NEBO_CLI_URL``, ``NEBO_CLI_PORT``,
``NEBO_WORKSPACE``) → the workspace owning the current directory. There
is no default address after that. If a workspace is found but no daemon
is serving it, the command fails with an error naming the workspace; run
outside any project with nothing named, it fails with "no nebo project
here". Either way it makes no request — it never reaches for whatever
happens to be listening on port 7861.

A daemon that was not started with ``nebo serve`` (the Docker image runs
one directly on port 7861) is not in the registry; name it with
``--port`` or ``NEBO_CLI_PORT``, as the image itself does.

.. option:: --url <url>

    Daemon URL (overrides ``--port`` and ``--workspace``). Default:
    ``NEBO_CLI_URL`` env.

.. option:: --port <port>

    Daemon TCP port on localhost, for a daemon started with
    ``nebo serve --port``. Default: ``NEBO_CLI_PORT`` env.

.. option:: --workspace <dir-or-uri>

    The workspace whose daemon to use — a ``.nebo`` directory (the
    project directory containing it works too; ``~`` is expanded) or an
    ``hf://`` URI.
    Default: ``NEBO_WORKSPACE`` env, else the nearest ``.nebo/`` at or
    above the current directory.

.. option:: --api-token <token>

    ``X-Nebo-Token`` to send with requests — required when the daemon
    enforces auth (see :option:`nebo serve --api-token` and
    ``nebo deploy``). Default: ``NEBO_API_TOKEN`` env.

.. option:: --json

    Emit machine-readable JSON instead of human-formatted output.


Server & admin
**************

nebo serve
==========

.. program:: nebo serve

Start the persistent daemon: it watches a log directory for ``.nebo``
files written by SDK file-mode runs, accepts network-mode events over
HTTP, and serves the web UI, the REST API, and the ``/stream``
WebSocket.

.. code-block:: bash

    nebo serve                                  # foreground, this project
    nebo serve -d --logdir ~/experiments/.nebo  # background daemon
    nebo serve --port 7861                      # direct mode: one daemon, UI at /

By default the daemon listens on a **Unix socket**, not a TCP port, so
any number of projects can each run their own daemon on one machine.
The UI is served through the gateway at
``http://localhost:7861/p/<project>/`` — ``nebo serve`` prints the exact
URL. See `Projects and the gateway`_.

Starting a daemon for a workspace that already has one is not an error:
``nebo serve`` reports the running daemon's PID and URL and exits 0.

.. option:: --port <port>

    **Direct mode.** Bind this TCP port and serve the UI at its root,
    with no gateway — one daemon, one port. This is what containers and
    Hugging Face Spaces use. Default: none (socket mode).

.. option:: --host <host>

    Direct mode: the interface to bind (implies ``--port 7861`` unless
    given). Default: none (socket mode).

.. option:: --name <name>

    Name this project. The name is its label in ``nebo projects`` and its
    path on the gateway: ``nebo serve --name vision`` serves the UI at
    ``http://localhost:7861/p/vision/``. Lowercase letters, digits and
    hyphens, at most 48 characters.

    The name is **remembered** in the workspace (``.nebo/meta/project.json``),
    so later ``nebo serve`` runs use it without the flag. Two running
    projects can't share a name: the second is refused and told which
    project holds it. To rename a running project, ``nebo stop`` it first.
    Default: ``<directory>-<4 hex characters>``. Not available for a bucket
    (``hf://``) workspace, which is read-only.

.. option:: --no-gateway

    Socket mode only: don't auto-start the browser gateway.

.. option:: --idle-timeout <seconds>

    Exit after this long with no requests, no ingest, and no open
    browser tab (default: never). Health checks don't count as activity.
    Restarting is cheap, so this suits daemons started by agents. Env:
    ``NEBO_IDLE_TIMEOUT``.

.. option:: --daemon, -d

    Run in the background. The daemon's output goes to
    ``~/.nebo/daemons/<key>.log``; if it fails to start, ``nebo serve``
    prints the error and the path to that log.

.. option:: --logdir <dir-or-uri>

    The daemon's **workspace root**, in every mode. Default:
    ``NEBO_WORKSPACE``, else the nearest ``.nebo/`` at or above the
    current directory, else ``./.nebo``. It anchors the SQLite cache, the run-tree ``meta/`` directory, and the
    default ``--remote`` directory. It is also the location the watcher
    tails for ``.nebo`` files written by SDK file-mode runs (ingested as
    they grow, resuming across restarts).

    Either a local directory or a Hugging Face archive (a Storage Bucket or
    a dataset repo) — see :ref:`bucket-workspaces` below. An archive is
    **read-only**: the daemon serves runs from it and never writes to it.

.. _bucket-workspaces:

Archive workspaces (Hugging Face)
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

``--logdir`` also accepts a Hugging Face **Storage Bucket** — S3-like object
storage, which is what the Hub recommends for logs and artifacts::

    nebo serve --logdir hf://buckets/acme/runs
    nebo serve --logdir hf://buckets/acme/runs/experiments   # a subdirectory

A dataset repo works too, if you want git history over the archive — at the
cost of that history growing on every republish::

    nebo serve --logdir hf://datasets/acme/runs
    nebo serve --logdir hf://datasets/acme/runs@main         # a pinned revision

The daemon reads ``.nebo`` files straight out of the archive, which decouples
the runs from the machine serving them: the daemon can run on your laptop, a
server, or a Hugging Face Space, and any of those can be destroyed and
recreated without losing a run. That is what makes a Space that scales to zero
viable as a dashboard — on every cold start the daemon rebuilds its run list
from the file headers alone (a few hundred bytes per run) and reads a run's
body only when someone opens it.

.. important::

   **The daemon only reads an archive; it never writes to one.** A ``.nebo``
   file is an append-only event stream and object storage cannot append, so
   publishing is a separate step. Group and doc mutations against an archive
   workspace return ``409``.

Publishing
^^^^^^^^^^

Log locally — the SDK always writes ``.nebo`` files to disk — then sync the
directory up::

    from huggingface_hub import sync_bucket

    sync_bucket(
        source=".nebo",
        dest="hf://buckets/acme/runs",
        delete=True,   # mirror the local directory, rather than accumulate
    )

The ``hf buckets sync`` CLI does the same thing. For a dataset repo, use
``HfApi.upload_folder(..., delete_patterns=["*.nebo"])`` instead.

Organizing runs
^^^^^^^^^^^^^^^

Set ``NEBO_GROUP`` when you log and the group travels **in the ``.nebo``
header**, so the daemon rebuilds the run tree from the archive itself with
nothing extra to publish::

    NEBO_GROUP=experiments/baseline python train.py

That covers placement. The things a header cannot express — explicit
``nebo runs mv`` moves and group docs — live in ``meta/``, so curate a local
workspace and sync its ``meta/`` up alongside the runs. The daemon reads it on
start, and an archived placement then wins over the header.

Notes
^^^^^

* **Credentials** resolve ``--hf-token`` → ``HF_TOKEN`` → a cached
  ``huggingface-cli login``. Read access is all the daemon ever needs, and a
  public archive needs no token at all.
* **Polling is slower.** Each scan is an HTTP request, so the default interval
  is 30 s rather than 0.5 s. A dataset repo additionally gates the scan behind
  a cheap commit check, so an idle one costs almost nothing. Override with
  ``--poll-interval``.
* **``--remote`` stays local.** It writes ``.nebo`` files, so it is always a
  directory; combine an archive ``--logdir`` with a local ``--remote DIR`` if
  you also want network intake.
* Requires ``huggingface_hub`` — ``pip install 'nebo[deploy]'``.

.. option:: --hf-token <token>

    Hugging Face token for an ``hf://`` ``--logdir``. Defaults to
    ``HF_TOKEN`` / a cached login. Read access is sufficient.

.. option:: --poll-interval <seconds>

    How often to scan the workspace. Defaults to 0.5 s locally, 30 s for an
    archive.

**Daemon modes.** By default (plain ``nebo serve``) the daemon is
**local**: it only ingests ``.nebo`` files from ``--logdir`` and *rejects*
runs pushed over the network (the SDK fails fast with a clear error). To
accept network runs, pick one:

.. list-table::
   :header-rows: 1

   * - Invocation
     - Network runs
     - Persistence
   * - ``nebo serve``
     - rejected
     - — (local file watcher only)
   * - ``nebo serve --remote [DIR]``
     - accepted
     - daemon writes ``.nebo`` files to ``DIR``
   * - ``nebo serve --remote-ephemeral``
     - accepted
     - none (RAM + cache only; CI, demos, tests)

.. option:: --remote [<dir>]

    Accept runs over the network and persist them as ``.nebo`` files in
    ``<dir>`` (default ``<logdir>/remote/``). Mutually exclusive with
    ``--remote-ephemeral``; the directory may not equal ``--logdir`` but
    may nest under it. Always a local directory — with a bucket
    ``--logdir`` there is no default to derive, so pass one explicitly.

.. option:: --remote-ephemeral

    Accept network runs but do **not** persist them (RAM + disposable
    cache only). For CI, demos, and tests.

.. option:: --no-local

    Disable the directory watcher (the logdir still anchors the cache and
    ``meta/``). Requires ``--remote`` or ``--remote-ephemeral`` — with the
    watcher off and no network intake the daemon would ingest nothing.

.. option:: --api-token <token>

    Require this token on API requests via the ``X-Nebo-Token`` header
    or ``?token=`` query parameter. Sets ``NEBO_API_TOKEN``. The gateway
    honors the same token — see `One token`_.

.. option:: --read <public|private>

    Read access mode (default: ``public``). Only matters when
    ``--api-token`` is set: ``private`` requires the token on GET
    requests too.

.. option:: --write <public|private>

    Write access mode (default: ``private``). Only matters when
    ``--api-token`` is set: ``private`` requires the token on any
    request that mutates state.

.. option:: --cache-path <file>

    SQLite cache database path (default:
    ``~/.nebo/cache/<logdir-hash>.db``). The cache bounds the daemon's
    memory and makes restarts fast; ``.nebo`` files remain the source
    of truth and the cache can always be rebuilt from them.

.. option:: --no-cache

    Disable the SQLite cache: pure-RAM daemon, no eviction, no restart
    persistence. Memory grows with everything ever ingested.

.. option:: --ram-budget <mb>

    RAM budget for resident run data — metric points and log lines
    across all runs (default: ``384``). Beyond it, the idlest runs are
    evicted from RAM (rehydrated from the cache if they resume) and a lone
    oversized still-active run is served from the cache instead.

.. option:: --media-lru <mb>

    In-RAM media byte-cache budget (default: ``256``). This is a hot
    window, not a capacity limit — media beyond it is read back from
    disk on demand.

.. option:: --cache-retention-days <days>

    At startup, delete cache databases untouched for this many days
    (default: ``30``).

Environment mirrors: ``NEBO_REMOTE`` (a path, or ``1`` for the default
dir), ``NEBO_REMOTE_EPHEMERAL``, plus the cache flags ``NEBO_CACHE_PATH``,
``NEBO_NO_CACHE``, ``NEBO_RAM_BUDGET_MB``, ``NEBO_MEDIA_LRU_MB``,
``NEBO_CACHE_RETENTION_DAYS``.

nebo cache
==========

.. program:: nebo cache

Inspect or delete the daemon's SQLite cache databases. Pure file
operations — no daemon required. Deleting a cache is safe for runs
backed by ``.nebo`` files (it rebuilds on the next ``serve``); runs from
a ``--remote-ephemeral`` daemon live only in the cache and are deleted
with it. The run tree (``meta/tree.json``) lives under ``--logdir``, not
the cache, so ``cache clear`` never touches your run organization.

.. code-block:: bash

    nebo cache ls                    # list cache dbs with logdir + size
    nebo cache clear ~/exp/.nebo     # delete the cache for one logdir
    nebo cache clear --all           # delete every cache db

.. option:: ls [--json]

    List cache databases with their recorded logdir, size, and last
    modification time.

.. option:: clear [LOGDIR | --all]

    Delete the cache database for ``LOGDIR`` (matched by path hash or
    recorded logdir), or every cache database with ``--all``.

nebo status
===========

.. program:: nebo status

Show which daemon the current directory resolves to — project name,
workspace, UI URL — and its recent runs. Accepts the shared
`connection options`_.

nebo stop
=========

.. program:: nebo stop

Stop this workspace's daemon.

.. option:: --workspace <dir-or-uri>

    Workspace whose daemon to stop. Default: ``NEBO_WORKSPACE`` env,
    else the nearest ``.nebo/`` at or above the current directory.

.. option:: --all

    Stop every nebo daemon running on this machine.

nebo projects
=============

.. program:: nebo projects

List the nebo daemons running on this machine — project name, workspace,
PID and UI URL — and whether the gateway is up.

.. option:: --json

    Emit machine-readable JSON.

nebo gateway
============

.. program:: nebo gateway

Run the browser gateway in the foreground, or stop the running one with
``nebo gateway stop``. You rarely need this: ``nebo serve`` starts a
gateway automatically, and that one exits by itself a minute after the
last daemon stops.

.. option:: --host <host>

    Interface to bind (default: ``localhost``). ``--host 0.0.0.0`` lets
    another device — a phone on the same network — open your projects.
    Bound beyond localhost, the gateway serves **only projects that have
    an API token**; one started without ``--api-token`` gets a ``403``
    and is left off the list. See `One token`_.

.. option:: --port <port>

    Port (default: ``NEBO_GATEWAY_PORT`` env or ``7861``).

Projects and the gateway
========================

Each daemon serves one **workspace** (its ``--logdir``). Daemons register
under ``~/.nebo/daemons/`` (``NEBO_DAEMONS_DIR``), keyed by workspace, and
normally listen on a Unix socket there. Three things follow:

* **No port conflicts.** Two projects never compete for a port, and
  ``nebo serve`` in one project is never blocked by another's daemon.
* **Commands find the right daemon.** The CLI and the MCP bridge resolve
  the workspace from the current directory and dial its socket directly.
* **One URL for the browser.** The gateway holds port 7861:
  ``http://localhost:7861/`` lists the running projects and
  ``/p/<project>/`` is each project's UI and API. A project's name is its
  directory name plus a short hash, so the URL is stable across restarts —
  or a name of your choosing, with ``nebo serve --name``.

A daemon started with ``--port`` skips all of this and serves directly on
that port, exactly as before — the right shape for a container or a
published Space.

One token
~~~~~~~~~

The gateway has no token of its own: **a project's API token is also its
token on the gateway.** Set one token for everything you run —

.. code-block:: bash

    export NEBO_API_TOKEN=nb_...        # in your shell profile
    nebo serve --read private           # every project you start uses it

— and the daemon, the CLI, the MCP bridge, the SDK's network mode and the
gateway all use that one value. What it controls is the daemon's own
``--read`` / ``--write`` modes, unchanged; on top of that the gateway:

* **lists a project only to someone who may read it.** A ``--read
  private`` project is missing from ``http://localhost:7861/`` (and from
  the names in an unknown-project error) until its token is presented.
  The page has a field for it; ``/?token=<token>`` does the same from a
  link, and scripts send ``X-Nebo-Token``. A project whose reads are
  public is listed for everyone, without its path on disk.
* **asks for the token once per browser.** The list remembers it in a
  cookie that each project's UI also reads, and a token entered in a
  project's own sign-in prompt is shared back — so one entry opens the
  list and every project that uses that token. *Forget the token on this
  device* on the list page clears it.
* **serves only token-protected projects beyond localhost** (``nebo
  gateway --host 0.0.0.0``). A project with no token gates nothing —
  writes included — so it stays reachable on this machine only.

Projects may still be given different tokens (``nebo serve --api-token``
per project); each token then opens the projects that use it.

The cookie is never treated as a credential for a project's API: the
gateway forwards requests untouched, and a daemon accepts a token only
from the ``X-Nebo-Token`` header or ``?token=``.

nebo load
=========

.. program:: nebo load

Load a ``.nebo`` file into the daemon for viewing and Q&A — useful for
historical files that live outside the watched logdir.

.. code-block:: bash

    nebo load ./archive/2026-05-01_120000_abc123.nebo

.. option:: file

    Path to the ``.nebo`` file.

nebo mcp / nebo mcp-stdio
=========================

.. program:: nebo mcp

``nebo mcp`` prints an MCP server config block for Claude Code (or any
MCP client); ``nebo mcp-stdio`` is the stdio transport that config
invokes. The config pins the project's workspace (``NEBO_WORKSPACE``)
rather than a port, and the bridge looks the daemon up on every call —
so it keeps working across daemon restarts.

.. code-block:: bash

    nebo mcp >> .mcp.json            # or paste into your client config

.. option:: --workspace <dir-or-uri>

    Workspace to pin in the config (default: the one owning the current
    directory).

.. option:: --port <port>

    Pin the bridge to a daemon on this TCP port instead (for a daemon
    started with ``nebo serve --port``).

nebo skills
===========

.. program:: nebo skills

List or install the agent skills that ship with nebo (e.g. ``runs-qa``
for run Q&A and derived metrics, and the instrumentation skill for
writing nebo-integrated code).

.. code-block:: bash

    nebo skills list
    nebo skills install            # all skills (the default)
    nebo skills install runs-qa    # a subset, named explicitly

.. option:: list

    List available skills.

.. option:: install [SKILL ...] [--platform <p>] [--project]

    Install agent skills. With no names, **all** shipped skills are
    installed; name one or more to install just those.

    * ``--platform`` — ``claude-code`` (default), ``codex``,
      ``agents-md``, or ``all``.
    * ``--project`` — for claude-code, install under
      ``./.claude/skills`` instead of ``~/.claude/skills``.

nebo deploy
===========

.. program:: nebo deploy

Deploy the nebo daemon to a Hugging Face Space, so you can stream runs
to a URL and watch them from anywhere (the UI is mobile-friendly).

.. code-block:: bash

    nebo deploy --space-id username/my-dashboard

.. option:: --space-id <id>

    Hugging Face Space ID, e.g. ``username/my-dashboard``. Required.

.. option:: --hf-token <token>

    Hugging Face write token (defaults to ``HF_TOKEN`` env or the
    cached ``huggingface-cli`` login).

.. option:: --api-token <token>

    Token clients must send via ``X-Nebo-Token``. Random if omitted;
    printed at the end of the deploy.

.. option:: --private

    Create the Space as private.

.. option:: --logdir <hf-uri>

    Serve runs from a Hugging Face archive (see :ref:`bucket-workspaces`)
    instead of the Space's ``/data`` volume::

        nebo deploy --space-id me/dash --logdir hf://buckets/me/runs

    This matters because a Space's ``/data`` only survives a restart if
    the Space has paid persistent storage attached — otherwise a Space
    that scales to zero loses every run it was holding. Reading from an
    archive makes the Space stateless: rebuild it, pause it, or let it
    sleep, and the same runs come back.

    With ``--logdir`` the Space accepts **no writes at all** — not runs
    pushed over the network, and not run-tree edits, which return ``409``.
    Publish to the archive separately; see
    :ref:`bucket-workspaces` for the ``sync_bucket`` recipe and for
    organizing runs with ``NEBO_GROUP``.

    A public archive needs no credential. For a private one, add
    ``HF_TOKEN`` under the Space's **Settings → Secrets** — a read token is
    enough, since the daemon never writes. ``nebo deploy`` deliberately
    does not plant that secret for you: the token it deploys with is
    write-scoped, and a Space secret can be read by anyone who can push to
    the Space.

.. option:: --from-source

    Build a wheel from this checkout and ship it instead of installing
    nebo from PyPI.

.. option:: --read <public|private>

    Read access mode (default: ``public`` — anyone can view).

.. option:: --write <public|private>

    Write access mode (default: ``private`` — token required to push
    events).

.. option:: --no-wait

    Return as soon as files are uploaded; don't wait for the Space
    rebuild to finish.


Reading runs
************

All commands below accept the shared `connection options`_
(``--url`` / ``--port`` / ``--api-token`` / ``--json``).

nebo runs
=========

.. program:: nebo runs

.. code-block:: bash

    nebo runs list
    nebo runs show run_1748_0
    nebo runs wait run_1748_0 --timeout 600 --min-level 30

.. option:: list

    List all runs with their summaries (script, timings, counts, latest
    step).

.. option:: show <run_id>

    Show one run's summary.

.. option:: wait <run_id> [--timeout <s>] [--min-level <n>]

    Block until an alert at or above ``--min-level`` fires on the run
    (default level ``20`` = INFO), or ``--timeout`` seconds pass
    (default ``300``). Prints ``{"status": "alert", ...}`` or
    ``{"status": "timeout"}`` — the building block for "tell me when
    the loss spikes" agent loops, paired with ``nebo alerts set``. To
    wait for the run to *finish*, pair with a heartbeat rule
    (``nebo alerts set --condition "last_event > 60" --run <id>``).

.. option:: mv <run_id> [<group> | --root]

    Move a run into a group (auto-created if needed), or ``--root`` to
    place it at the top level. See :doc:`nebo tree <cli>` below.

nebo tree / nebo groups
=======================

.. program:: nebo tree

Runs organize into a filesystem-like tree of **groups** (e.g.
``vision/detr/lr-sweep``). A run is born into a group via
``nb.init(group=...)`` / ``nb.start_run(group=...)`` / the ``NEBO_GROUP``
env var; reorganize afterward from here. Each group can hold markdown docs
(``README.md`` is rendered first in the UI).

.. code-block:: bash

    nebo tree                                   # render the whole tree
    nebo groups add vision/detr/lr-sweep        # create (with ancestors)
    nebo groups ls vision/detr                  # subgroups, runs, docs
    nebo groups mv vision/detr vision/detr-v2   # rename/move a subtree
    nebo groups rm vision/old                    # delete an EMPTY group
    nebo runs mv run_1748_0 vision/detr/lr-sweep
    nebo groups doc set vision/detr README.md --file findings.md
    nebo groups doc get vision/detr README.md

``nebo tree [--json]`` prints ``{groups: {path: {docs: [...]}}, runs:
{run_id: group}}`` (runs absent from ``runs`` are at the root).
``groups rm`` refuses if the group still has member runs or subgroups —
move them out first (nebo has no run deletion). Group docs support
canonical ``nebo://`` references — ``nebo://run/<id>``,
``nebo://run/<id>/<loggable>/<stream>``, any run form suffixed with
``@<step>``, and ``nebo://group/<path>`` — that the web UI turns into
clickable navigation (``?step=<n>`` is still accepted as a legacy
alias).

nebo graph
==========

.. program:: nebo graph

.. option:: show [--run <run_id>]

    Show the run's DAG nodes and edges (latest run if omitted).

nebo loggables
==============

.. program:: nebo loggables

.. option:: show <loggable_id> [--run <run_id>]

    Show a loggable's status: metadata, recent text entries, metrics,
    progress.
    Loggables are ``@nb.fn`` node ids (function qualnames), plus the
    implicit ``__global__`` and ``__agent__`` loggables.

nebo describe
=============

.. program:: nebo describe

Print the workflow description (set via ``nb.md``) and per-node
docstrings.

.. option:: --run <run_id>

    Run id (latest if omitted).

nebo text (read)
================

.. program:: nebo text ls

.. code-block:: bash

    nebo text ls
    nebo text ls --run run_1748_0 --node train --limit 50

.. option:: ls [--run <run_id>] [--node <loggable_id>] [--limit <n>]

    List text entries, newest last. Human output prints one line per
    entry as ``[loggable_id] name@step: message``.

    * ``--run`` — run ID (latest if omitted).
    * ``--node`` — filter to one loggable.
    * ``--limit`` — maximum entries to return (default: ``100``).

nebo metrics (read)
===================

.. program:: nebo metrics

.. code-block:: bash

    nebo metrics list
    nebo metrics get train --name train/loss --values-only
    nebo metrics get train --name train/loss --runs run_a,run_b --json

.. option:: list [--run <run_id>]

    List metric names per loggable.

.. option:: get <loggable_id> [--name <n>] [--tag <t>] [--step <n>] [--run <r>] [--runs <r1,r2>] [--values-only]

    Fetch metric entries for a loggable.

    * ``--name`` — only the named series.
    * ``--tag`` — keep only line/scatter entries carrying the tag.
    * ``--step`` — keep only entries at the exact step.
    * ``--run`` — run id (latest if omitted).
    * ``--runs`` — comma-separated run ids for a cross-run query; emits
      ``{run_id: series}`` keyed by run.
    * ``--values-only`` — with ``--name``: emit just the entries array
      ``[{step, value, tags, timestamp}, ...]``.

nebo alerts
===========

.. program:: nebo alerts

Alert rules are evaluated by the daemon on every incoming numeric
metric value and fire at most once per run; a fired alert wakes
``nebo runs wait``. Code-fired alerts (``nb.alert(...)``) appear in the
same listing.

.. code-block:: bash

    nebo alerts set --title "loss spiked" --condition "train/loss > 5" --level WARN
    nebo alerts set --title "run done" --condition "last_event > 60" --run 1f2e3d4c5b6a
    nebo alerts ls
    nebo alerts rm 1a2b3c4d

.. option:: ls [--run <run_id>]

    List alert rules and code-fired alerts (optionally scoped to one
    run).

.. option:: get <rule_id>

    Show one alert rule.

.. option:: set --title <t> --condition <expr> [--text <body>] [--level <l>] [--loggable <id>] [--run <run_id>]

    Create an alert rule on a metric condition.

    * ``--condition`` — ``'<metric> <op> <number>'``, e.g.
      ``'train/loss > 5'``. Ops: ``>``, ``>=``, ``<``, ``<=``, ``==``,
      ``!=``. The metric name ``last_event`` is reserved for heartbeat
      rules: the value is seconds since the run's last event, checked
      about once a second by the daemon (ops ``>``/``>=`` only,
      ``--loggable`` doesn't apply). ``'last_event > 60'`` fires once a
      run has been quiet for 60 seconds — nebo's run-completion signal,
      since runs have no status or end time.
    * ``--level`` — ``DEBUG``/``INFO``/``WARN``/``ERROR`` or an integer
      (default ``INFO``).
    * ``--loggable`` — only match the metric on this loggable id.
    * ``--run`` — only apply to this run id (default: all runs).

.. option:: rm <rule_id>

    Delete an alert rule.


Writing data
************

These commands push entries *into* a run — they exist so agents can
compute and deliver derived data (a smoothed metric, an annotated
image) straight to the UI. Entries default to the ``__agent__``
loggable so agent-authored data never mixes with your pipeline's own
streams.

nebo metrics log
================

.. program:: nebo metrics log

.. code-block:: bash

    nebo metrics log --entries-json '[
      {"name": "loss_ema", "value": 0.42, "step": 100},
      {"name": "loss_ema", "value": 0.41, "step": 101}
    ]'

.. option:: --entries-json <json>

    JSON list of metric entries. Each entry:
    ``{loggable_id?, name, value, type?, step?, tags?}`` — ``type`` is
    the chart type (``line`` default, or ``bar``/``pie``/``scatter``/
    ``histogram``), ``loggable_id`` defaults to ``__agent__``.

.. option:: --run <run_id>

    Target run (active run if omitted).

nebo actions ls / get
=====================

.. program:: nebo actions

Read-only view of a run's 3D scenes. Logging poses means shipping arrays of
per-body transforms, which belongs in the SDK rather than a shell.

.. code-block:: bash

    nebo actions ls --run abc123
    nebo actions get 7f3a91c2d4e5b6a7 --run abc123 -o arm.glb

``ls`` lists each scene with its instance labels, frame count and step range,
followed by the run's body models. ``get`` downloads one model's GLB and
prints the path, so an agent can chain into reading or attaching the file.

.. option:: --run <run_id>

    Target run (required).

.. option:: -o, --out <path>

    Output path for ``get`` (default: ``<model_id>.glb``).

nebo text / images / audio log
==============================

.. program:: nebo text log

.. code-block:: bash

    nebo text log --entries-json '[{"name": "analysis", "message": "analysis complete"}]'
    nebo images log --entries-json '[{"name": "annotated", "path": "./out.png"}]'
    nebo audio log --entries-json '[{"name": "sample", "path": "./clip.wav", "sr": 22050}]'

.. option:: --entries-json <json>

    JSON list of entries.

    * **text**: ``{loggable_id?, name?, message, step?}``
    * **images**: ``{loggable_id?, name, path? | url? | data?, step?,
      labels?}`` — exactly one of ``path`` (local file, read and
      encoded by the CLI), ``url`` (fetched server-side), or ``data``
      (already base64).
    * **audio**: same as images plus ``sr`` (sample rate, default
      ``16000``).

.. option:: --run <run_id>

    Target run (active run if omitted).
