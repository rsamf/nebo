# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Nebo is a modern logging SDK for multi-modal data. Users decorate functions with `@nb.fn()` and emit events with `nb.log_text(name, message, *, step=None)` (named text streams — name is a required first positional, exactly like the metric helpers; there is no level/severity; `nb.log(message, *, name=None, step=None)` survives only as a deprecated forwarding shim — old argument order, one-time FutureWarning, slated for removal — the sole backwards-compat exception in the codebase), `nb.log_line` / `log_bar` / `log_pie` / `log_scatter` / `log_histogram` (one helper per chart type), `nb.log_image` (with `nb.labels.{Points, Boxes, Circles, Polygons, Bitmasks}` overlays), `nb.log_audio`, `nb.log_body_model` / `nb.log_body_transform` (3D robot scenes, `nebo[robotics]`), `nb.log_cfg`, `nb.alert`, and `nb.track()`. Nebo infers a DAG from the call graph and surfaces everything through append-only `.nebo` files, a FastAPI daemon, a React web UI, and MCP tools. The repo contains the Python package (`nebo/`), the web UI (`ui/`), tests (`tests/`), docs (`docs/`), and runnable examples (`examples/`).

Nebo is a **logging** SDK — it does not run human-in-the-loop interactive features (no `nb.ask`, no pauseable nodes). Anything that needs to block on user input belongs outside the SDK.

## Commands

### Python (package is managed with `uv`, Python ≥3.10)

```bash
uv sync --all-groups            # install deps + dev tools
uv run pytest tests/ -v         # full test suite (CI matrix: 3.10, 3.11, 3.12)
uv run pytest tests/test_decorators.py -v         # single file
uv run pytest tests/test_decorators.py::test_bare_decorator -v   # single test
uv run nebo --help              # CLI entry point (defined in nebo/cli.py: main)
uv run nebo serve               # start this workspace's daemon (Unix socket; UI via the gateway on 7861)
uv run nebo serve --port 7861   # direct mode: one daemon on TCP, UI at / (what `npm run dev` proxies to by default)
uv run python examples/basic_pipeline.py   # run a pipeline (SDK auto-connects to the daemon)
```

### Web UI (`ui/`)

```bash
cd ui
npm install
npm run dev      # Vite dev server, proxies /health /events /runs /graph /text /nodes /resolve /stream → $NEBO_DEV_TARGET (default localhost:7861)
npm run build    # tsc -b && vite build
npm run lint     # eslint
```

The dev proxy targets `NEBO_DEV_TARGET` (default `http://localhost:7861`). Since 7861 is normally the gateway, either run a direct daemon (`nebo serve --port 7861`) or point at a project: `NEBO_DEV_TARGET=http://localhost:7861/p/<project> npm run dev`.

## Architecture

### Execution modes

Two transports share the same SDK surface, selected by the `uri=` arg
on `nb.init()` (or `NEBO_URI`):

- **File mode** (default, `uri=".nebo/"` or any path): the SDK writes
  events directly to an append-only `.nebo` file via
  `nebo/core/transport.py:FileTransport`. No daemon required. Each
  run lives at `<uri>/<timestamp>_<run_id>.nebo`.
- **Network mode** (`uri="http://…"` or `host:port`): the SDK pushes
  events to a long-lived FastAPI daemon (`nebo serve`) via
  `nebo/core/client.py:NetworkTransport`. The daemon fans events out
  to the web UI (WebSocket at `/stream`) and MCP tools.

Mode is resolved by `nebo.core.uri.resolve_uri()` in `nb.init()`. URIs
starting with `http(s)://` or matching `host:port` are network; anything
else is a directory path. `_ensure_init()` lazily auto-initializes on
first `nb.*` call, so pipelines never need an explicit `nb.init()`.

Daemon side: `nebo serve` watches `--logdir` (default `./.nebo`) for
files written by SDK file-mode runs and ingests them as they grow
(`nebo/server/watcher.py:DirectoryWatcher`). `--logdir` is the
**workspace root** in every mode — it anchors the cache identity, the
`meta/` tree, and the default remote dir. `--no-local` only disables the
watcher (the logdir still anchors everything); it errors unless a remote
flag is also given, since the daemon would then ingest nothing.

### Workspaces (`--logdir` is a URI, not a path)

`nebo/server/workspace.py` is the **only** module that decides what a
logdir string means. Two backends: `LocalWorkspace` (a directory —
byte-identical to pre-workspace nebo) and `HFWorkspace`
(`hf://[buckets|datasets|spaces|models/]<owner>/<name>[@rev][/prefix]`,
built directly on `huggingface_hub` — `HfFileSystem` for ranged reads,
lazily imported so a local daemon never touches the optional dep).
**Prefer `hf://buckets/...`**: Storage Buckets are S3-like unversioned
object storage, which is what the Hub recommends for logs and artifacts;
a dataset repo also works and adds git history, at the cost of that
history growing on every republish. Buckets are unversioned, so a bucket
URI carries no `@rev` (rejected at parse). `HfFileSystem` resolves
buckets and repos alike, so both share one read path.

An archive workspace decouples runs from the machine serving them: an
ephemeral host (a Space that scales to zero, a container, CI) can be
destroyed and recreated and still serve the same runs.

**A remote workspace is READ-ONLY** (`Workspace.writable`). A `.nebo`
file is an append-only event stream and object storage cannot append, so
the daemon never writes to an archive — `HFWorkspace.commit()`/`move()`
raise `WorkspaceReadOnly`. Publishing is a separate offline step: assemble
a workspace locally and sync it up (`huggingface_hub.sync_bucket`). Don't
reintroduce a daemon-side write path.

Two rules the whole feature rests on:

- **`normalize_workspace()` replaces every `Path(logdir).resolve()`.**
  `Path("hf://x").resolve()` silently yields `$CWD/hf:/x`, and cache
  identity is a sha1 of this string (`resolve_cache_path`) that
  `_meta_matches` uses to drop the entire db on mismatch — so
  `cli.py`, `cache.py`, and `daemon.py` must all derive it the same way.
- **Every file a workspace exposes is a self-describing URI** (an absolute
  path locally, a full `hf://` URI remotely). Those strings are persisted
  in `watch_files.path` and `media.src_path` and resolved much later by
  code holding no workspace, so `workspace.read_frame_bytes()` dispatches
  on the URI alone.

Remote specifics: all watcher I/O goes through `Workspace.run_io` (inline
locally, `asyncio.to_thread` remotely — blocking HTTP on the event loop
would stall the daemon); a poll first checks a cheap commit marker
(`change_token` — a repo's head sha; `None` for buckets, which have no
such marker, so the watcher always lists); reads fetch
`[offset, EOF]` in **one** ranged GET wrapped in `_OffsetStream` (which
rebases tell/seek to absolute) because `read_entries_incremental` reads
1+4+N bytes *per entry*; a tail over `REMOTE_INLINE_MAX` streams through
fsspec's block cache instead. Object storage replaces objects rather than
appending, so a backend that reports a `FileStat.token` gets replacement
semantics — a vanished file is reaped, a changed marker re-registers from
the header. `--remote` stays a **local** directory in every case (the
writer appends to an open stream); `nb.init(uri="hf://…")` is rejected
outright rather than creating a directory named `hf:`.

State lives on `DaemonState.workspace` (the old `_logdir` field is gone).
It is built in *every* mode; `_watch` separately gates the watcher, which
fixes a latent bug where `--no-local` gave `RunCache` a `None` logdir and
therefore the empty-string cache identity.

**Daemon persistence modes** (`DaemonState.mode`, reported on `/health`):

- **local** (default, plain `nebo serve`): watcher only. Network run
  creation is **rejected** — `POST /events` for a `run_start` or an
  unknown run_id returns `409 {"error": "daemon_local_only"}` whose
  detail names both remote flags (`_LOCAL_ONLY_ERROR`). Annotating a run
  the watcher already knows is still accepted.
- **remote** (`--remote [DIR]`, default `<logdir>/remote/`): accepts
  network runs and the daemon writes them as `.nebo` files in `DIR`
  (per-run `NeboFileWriter`, opened on `run_start`, closed on
  `run_completed`/shutdown). Media the daemon writes is stored by
  `(src_path, offset, length)` reference into that file — blob rows are
  now an ephemeral-only fallback.
- **remote-ephemeral** (`--remote-ephemeral`): accepts network runs but
  persists nothing (RAM + disposable cache only) — for CI, demos, tests.
  A bare `DaemonState()` (tests, embedders) defaults to this mode.

`--remote` and `--remote-ephemeral` are mutually exclusive; a remote dir
may not equal `--logdir` (watcher/writer feedback), though nesting under
it is fine (the watcher is non-recursive). A bucket `--logdir` has no
`<logdir>/remote/` to default to, so a bare `--remote` errors there and
an `hf://` value for `--remote` is rejected. The equality check is enforced
in **both** `cli.py:cmd_serve` (flag form) and `create_daemon_app` (env
form — covers the Dockerfile's `uvicorn --factory` launch and embedders);
with the watcher off (`--no-local`) the combination is allowed. Env
mirrors: `NEBO_REMOTE` (path, or `1` for the default dir),
`NEBO_REMOTE_EPHEMERAL`. There is no `--save-files` (removed).

**Ingest source gating**: `ingest_events`/`_process_event` carry the batch
source (`"network"` vs `"watcher"`). Only network events pass through a
remote-mode `_file_writer` (watcher/loaded events came *from* a file —
re-writing them would duplicate entries or feed the watcher its own
output), a non-network `run_start` never opens a writer, and a watcher
batch for a run whose `source == "network"` is dropped with a once-per-run
warning (a `.nebo` file in the watched logdir that aliases a network run —
e.g. a stray copy — must not double RAM state). `POST /load` ingests with
`source="watcher"`.

**SDK fail-fast**: `NetworkTransport.connect()` reads `/health.mode`; a
`"local"` daemon makes `nb.init()` (or the first `nb.*` emit) raise
`nb.DaemonLocalOnlyError` immediately instead of buffering events that
will never be accepted. A mid-run `409 daemon_local_only` (daemon
restarted into local mode) is treated as fatal — the transport stops
retrying, drops its buffer, and logs once — whereas ordinary connection
failures keep the retry-forever-with-backoff behavior.

### Projects: socket daemons, the registry, the gateway

Any number of daemons run on one host, one per workspace, with no port
bookkeeping. Identity is the cache's: `workspace_key(logdir) =
sha1(normalize_workspace(logdir))[:16]` (`nebo/server/workspace.py`) — one
key, three consumers (cache db, registry, discovery). Don't invent a second.

- **Registry** (`nebo/core/registry.py`, stdlib-only, imports nothing from
  `nebo.server`): `~/.nebo/daemons/` (`NEBO_DAEMONS_DIR`, mode 0700 — uvicorn
  chmods its sockets 0666, so the directory is the access control) holds
  `<key>.lock` (exclusive flock for the daemon's life), `<key>.json` (the
  `Entry`: pid, name, workspace, socket|port) and `<key>.sock`.
  `daemons_dir()` **fails closed**: a directory it creates is 0700; an
  existing one must be owned by you and closed to group/other or it raises,
  and it never chmods a directory it didn't create. **Liveness is
  the held lock, never the files** — the kernel drops it on death, so a crash
  can't wedge a restart and nothing probes ports or pids. The lock is on its
  own file because the json is replaced atomically. Readers probe with a
  momentary shared lock, so `Registration.acquire` retries for 0.5 s before
  concluding a real daemon holds it; `list_live()` sweeps dead daemons' files
  *while holding that shared lock*, so it can't delete a starting daemon's
  entry, and it scans `.json`/`.sock` only (an inert `.lock` is left behind
  by every workspace ever served). The gateway's own claim (`gateway.lock` +
  `gateway.json`) is the same `_Claim` mechanism — don't grow a second lock
  protocol. There is no `~/.nebo/server.pid`. Without `fcntl` (Windows, direct
  mode only) liveness is "the entry's port answers `/health` with this
  workspace key" — never a pid check (`os.kill(pid, 0)` is `CTRL_C_EVENT`
  there, and pids recycle), and `nebo stop` refuses to signal.
- **Socket mode is the default.** Plain `nebo serve` binds
  `~/.nebo/daemons/<key>.sock`; `--port`/`--host` select **direct mode** (TCP,
  UI at the root — the Dockerfile/Spaces shape, also the no-`fcntl`
  fallback). `cmd_serve` describes the bind once (`{"uds": …}` or
  `{"host": …, "port": …}`) and hands it to the launcher — as argv in the
  background, as kwargs in the foreground.
- **The launcher owns the claim** (`nebo/server/launch.py:run_daemon`). Every
  `nebo serve` daemon starts through it, and it registers the workspace
  (from `NEBO_LOGDIR` + its own bind arguments) **before building the app** —
  no env-var handoff, no dependence on uvicorn's lifespan ordering. That
  order is load-bearing: binding a Unix socket *unlinks whatever is at that
  path*, so a second daemon must lose before it gets anywhere near binding
  (`test_second_registration_leaves_live_socket`). The Dockerfile's bare
  `uvicorn --factory` launch doesn't go through the launcher and registers
  nothing; the app itself knows nothing about the registry.
- **Never start the daemon through `uvicorn.run` or `python -m uvicorn`.**
  Both end with `finally: os.remove(config.uds)`, on *every* exit path — so a
  daemon that lost the start race (two `nebo serve` passing the CLI pre-check
  together) deleted the winner's socket, leaving it alive, locked and
  unreachable. The launcher drives `uvicorn.Server` directly (no such
  cleanup); the socket is removed only by `Registration.release()`. It also
  installs a no-op SIGTERM handler: uvicorn re-raises the signal after its
  graceful shutdown, and the default handler would kill the process before
  the claim is released. `tests/test_daemon_process.py` spawns real daemons
  to hold all this — a TestClient or a stubbed launcher cannot see what the
  process does to the socket file.
- **Discovery** (`nebo/client.py:_resolve_url`): explicit `url`/`port`/
  `workspace` → `NEBO_CLI_URL`/`NEBO_CLI_PORT` → the workspace from
  `NEBO_WORKSPACE` or `find_workspace()` (nearest `.nebo/` dir upward;
  `~/.nebo` is nebo's own state and is never a workspace;
  `NEBO_NO_DISCOVERY=1` disables the walk) — and **nothing after that**.
  There is no default address: a resolved workspace with no live daemon, or
  no workspace at all, raises `NoDaemonError` (`workspace=None` for the
  latter) without making a request. Never reintroduce a fallback to 7861 —
  it is the gateway, or else some arbitrary project's daemon. A daemon
  outside the registry must be named: the Dockerfile sets `NEBO_CLI_PORT=7861`
  so `nebo` inside the container reaches its bare-uvicorn daemon. `/health`
  carries `workspace_key` and `project` so an address can be checked against
  a workspace (`registry.health_key`, used for liveness where there is no
  flock), and `workspace`, the path/URI, only when no API token is
  configured — the endpoint is ungated.
- **Addresses are URLs — on the CLI/MCP side.** A socket daemon is
  `unix://<percent-encoded path>` (`nebo/core/unixhttp.py`: `urlopen` is a
  drop-in that delegates every other scheme to `urllib.request.urlopen`).
  Parse the netloc by hand — `urlsplit().hostname` lowercases the path.
- **The SDK does not dial daemon sockets.** A local project is logged by
  writing files that its daemon watches — no address involved — and network
  mode is for a daemon reachable by URL: remote, or local in direct mode
  (`nebo serve --port N --remote`, `uri="localhost:N"`). A `daemon://`
  scheme and a `unix://` transport existed briefly on this branch and were
  removed as redundant with file mode; `nb.init(uri="unix://…")` raises
  rather than creating a directory named `unix:`. Don't add an SDK-side
  registry lookup back without a use file mode can't serve.
- **The MCP bridge resolves per call** (`server_url=None` end to end), so it
  survives daemon restarts; `nebo mcp` pins `NEBO_WORKSPACE` in the printed
  config because MCP clients choose the bridge's cwd.
- **Gateway** (`nebo/server/gateway.py`, `python -m nebo.server.gateway`): the
  only TCP listener in socket mode, port 7861 (`NEBO_GATEWAY_PORT`), for
  browsers. `/` lists projects, `/p/<project>/<rest>` → `/<rest>` on that
  socket (`registry.PROJECT_PREFIX`). Stdlib asyncio, **protocol-
  agnostic, and it must not import fastapi/uvicorn/the daemon** — projects
  install their own nebo, so it fronts daemons of any version
  (`Entry.from_json` is lenient for the same reason). **One request per
  connection**: every project shares the origin, so a browser may reuse a
  connection for another project; the gateway forces `Connection: close`
  upstream, forwards exactly `Content-Length` body bytes, and drops whatever
  follows. A chunked request body gets 411 (an undelimited body is how a
  second request would slip through). A `Upgrade: websocket` request is
  spliced **only after the daemon answers 101** (a refusal is relayed and the
  connection ends); any other `Upgrade` (`curl --http2` sends `h2c`) has the
  header dropped and is an ordinary request — splicing on the header alone
  hands the rest of the connection to the first project. Client
  EOF ends the exchange (nginx's default), so a vanished client can't pin a
  long-poll. Don't add keep-alive or response parsing without re-deriving
  that isolation. `ensure_gateway()` (called by `nebo
  serve`) spawns a detached `--exit-when-idle` gateway that leaves a minute
  after the last daemon; its single-owner flock is `gateway.lock`, and
  `gateway_port()` prefers a running gateway's real port.
- **Project names** (`workspace.py:project_name`) are one URL path segment
  and the gateway's routing key. Derived, a name is `<dir>-<key[:4]>` —
  always suffixed, so a URL never depends on start order. `nebo serve --name
  X` sets a **bare** one, remembered in `<workspace>/meta/project.json`
  (beside the run tree, outside the disposable cache; local workspaces only
  — an archive is read-only), which `project_name` then returns for every
  caller: CLI, launcher and `/health` agree with no handoff. Names are
  **unique among live daemons**: `Registration.acquire` checks after
  publishing and raises `NameInUseError` (so two daemons racing for one name
  both back off), and `cmd_serve` pre-checks for a friendly message. That
  uniqueness is what lets the gateway route by name alone. A refused or
  failed `serve --name` writes nothing; renaming a running daemon requires
  stopping it (its registry entry carries the old name).
- **UI mount path** (`ui/src/lib/base.ts`): `BASE_PATH` is read off the page
  URL (`/p/<project>` or `''`) — nothing is baked in, and Vite builds with
  `base: './'`, so one bundle serves at `/` and under the gateway. REST, media
  URLs, the WebSocket and copied embed links must all go through it. Behind
  the gateway all projects share localStorage, so the API token is keyed by
  mount path (with the gateway's origin-wide cookie as the fallback — next
  bullet); layout keys are deliberately shared.
- **One token: the gateway has none of its own.** A project's API token
  (`NEBO_API_TOKEN` + `NEBO_READ_MODE`/`NEBO_WRITE_MODE`, read in exactly one
  place — `nebo/core/access.py:from_env`, used by the daemon and the
  launcher) is also its token on the gateway. The launcher publishes two
  facts in the registry `Entry` — `token_sha256` (a digest, never the token)
  and `read_private` — and the gateway decides from those alone
  (`Entry.readable_with` / `Entry.accepts`), with no request to the daemon
  and no secret of its own, so there is no start-order problem and nothing
  for a user to keep in sync. **The daemons still enforce access; the
  gateway never checks a request it forwards.** What it adds is on its own
  surface: the project list and the `unknown_project` names omit a
  read-private project unless its token is presented (`X-Nebo-Token`,
  `?token=`, or the `nebo_token` cookie that `/?token=…` sets via a 303); a
  project with a token shows its workspace path only to a token holder (as
  `/health` does); and a gateway bound beyond loopback (`Gateway.local` is
  False) serves only projects that *have* a token — `403
  project_has_no_token` otherwise, since a tokenless daemon gates nothing,
  writes included. An entry from an older nebo has no digest and so counts
  as tokenless (fails closed off-loopback).
  **The cookie is never promoted to a credential** — the gateway does not
  turn it into `X-Nebo-Token` for the daemon. A cookie rides on any request
  a same-site page can cause, and every other port on localhost is the same
  site, so injecting it would let such a page write (and open the
  WebSocket) with the user's token. Instead the cookie is script-readable
  on purpose and `ui/src/lib/auth.ts` reads it as the fallback behind the
  per-mount localStorage copy, sending the token explicitly as before; it
  also writes every token it is given to the cookie, so the token is
  entered once per browser whether on the list or in a project. "Forget
  the token" on the list clears the cookie and the UI's localStorage
  copies. Don't add header injection, an HttpOnly cookie (the UI could no
  longer read it), or a separate gateway token.
- **The gateway is not a daemon, and says so.** Every response the gateway
  generates itself — never one it relays — carries the `X-Nebo-Gateway`
  header (`registry.GATEWAY_HEADER`), set in the one place it writes replies
  (`gateway._Client.reply`). `gateway_refusal()` (`nebo/core/client.py`) is
  the one detector, and reads the body only on a hit:
  `NetworkTransport.connect()` treats it as fatal and `nb.init()` raises
  `nb.NotADaemonError` (pointing at file mode, or a daemon with its own port)
  instead of "could not reach… / connected run"; `nebo/client.py:_open` — the
  single choke point for CLI/MCP requests — raises the same error instead of
  "daemon returned HTTP 404" + raw JSON (reached with an explicit
  `--port 7861`/`--url`, or a stale `NEBO_CLI_*`). The transport keeps
  one `_policy_error` exception (local-only daemon, or the gateway) that
  `init()` raises as is.
- **A user-typed workspace may be the project directory, and may start with
  `~`** — the same for `--workspace` and `NEBO_WORKSPACE`, because both go
  through `workspace.py`: `resolve_workspace` → `expand_workspace` (tilde;
  these values often never see a shell, e.g. an MCP config's env block) and
  `served_workspace` (if nothing serves the path as given and it isn't a
  `.nebo`, `<path>/.nebo` is tried and is the workspace named in errors; an
  exact match always wins). `normalize_workspace` itself does **not** expand
  `~` — it stays a pure identity function.
- **`nebo serve -d` logs to `<daemons dir>/<key>.log`** (truncated per
  start); a failed start prints the daemon's own error line and the log path.
- **`nebo --help` is grouped** by `_COMMAND_GROUPS` in `cli.py`; top-level
  commands register through `add_command`, which records their one-line
  help, and a registered command must be in a group or in `_HIDDEN_COMMANDS`
  (tests enforce it).
- **`--idle-timeout`** (`idle_expired` in `daemon.py`): nothing in flight
  (`state.inflight`, counted by `ActivityMiddleware` for requests and
  WebSockets alike — a `nebo runs wait` long-poll must hold the daemon up,
  since a daemon that SIGTERMs itself under one stops accepting while still
  holding its claim) and no request (`/health` excluded, so `nebo projects`
  and healthchecks don't count) or ingest finished within N seconds → the
  daemon SIGTERMs itself. Off by default.
- **CLI**: `nebo serve` on an already-served workspace reports it and exits 0;
  `nebo stop [--workspace|--all]` kills only a pid from a registry entry whose
  lock is held; `nebo projects`; `nebo gateway [stop]`.
- **`nb.show()` resolves its iframe URL per call** (`notebook.py:_ui_base`):
  network mode → the transport's base URL; file mode → the registry entry
  for the run's directory (`Entry.ui_url`: the gateway's `/p/<project>/` for
  a socket daemon, its own port in direct mode). It never starts a daemon or
  gateway — with nothing serving, it returns a hint naming what to start. The
  run's directory comes from `FileTransport.logdir`, pinned absolute when the
  run opens, because the default uri is relative and notebooks `chdir`.
  There is no `SessionState.port`.

### Daemon SQLite cache & RAM eviction

`.nebo` files remain the sole source of truth; the daemon keeps a
**disposable, rebuildable** SQLite cache (`nebo/server/cache.py:RunCache`,
default `~/.nebo/cache/<sha1(logdir)[:16]>.db`, WAL) written *behind* the
RAM ingest path by a single writer thread (typed ops, one transaction per
~0.25 s batch, `flush()` barrier). Ingest hot path is unchanged — RAM
writes stay synchronous; the cache interaction is a `queue.put`.

- **Read routing**: every endpoint goes through `DaemonState.run_*`
  accessors. RAM serves a run only while it is resident with
  `Run.ram_complete=True`; evicted/demoted runs read from SQL. Never read
  `state.runs` directly in an endpoint.
- **Eviction janitor** (60 s lifespan task, no-op without a cache): a
  single idle threshold — idle > `EVICT_IDLE_S` (30 min) → evict from RAM
  (there is no completed/crashed distinction; a resumed run just rehydrates
  from the cache); resident points over budget (`--ram-budget`, default
  384 MB at 372 B/point) → evict runs idlest-`last_event_at` first; a
  single recently-active run that alone exceeds budget is *demoted* —
  read-state dropped, ingest-state (type locks, counters, edge dedup)
  kept, `ram_complete=False`, one-way.
- **Rehydration**: ingest for a run_id absent from RAM but present in the
  cache rebuilds ingest-state only (`_rehydrate_run`) — no duplicate runs
  after restarts, reads stay on SQL.
- **Media**: decoded once at ingest to bytes; `media_id =
  sha256(bytes)[:16]` (content-addressed, stable across restarts). Bytes
  live in a byte-budgeted LRU (`--media-lru`, default 256 MB) and durably
  either as `(src_path, offset, length)` refs into the `.nebo` file
  (watcher runs, and remote-mode runs that the daemon writes itself) or
  blob rows (`--remote-ephemeral` runs, which have no file to reference).
  `src_path` is a workspace URI, so `_read_media_ref` resolves it through
  `workspace.read_frame_bytes` — one ranged GET for a bucket file.
  `GET /runs/{id}/media/{media_id}` returns **raw bytes** with sniffed
  Content-Type, `ETag: media_id`, `Cache-Control: immutable` (304 on
  If-None-Match); the UI points `<img>/<audio>` straight at it.
- **Shallow ingest**: the watcher registers an unknown file by reading only
  its **header** (synthesizing a `run_start` so the run lists via the normal
  ingest/cache/WS path), then freezes the file's size as a baseline. A static
  historical file **stays shallow** (its body is never read) — cold-starting on
  1000 runs costs ~1 KB each, not a full replay. The body is deep-ingested
  lazily: when the file grows (a live run — `_deepen`) or on the first detail
  read of that run (`DaemonState.ensure_deep` → the watcher, under a per-run
  lock, called by every run-scoped read endpoint but **never** the run list).
  Deep ingest is chunked (`_INGEST_CHUNK`) so a huge file isn't buffered whole.
  The `shallow` flag lives in `watch_files`, so restarts keep shallow files
  shallow. This is possible with no file-format change because there is no
  `ended_at` — the header alone fully populates a run-list row.
- **Watcher offsets persist** in the cache (`watch_files` table, keyed by
  the file's workspace URI): daemon restarts resume tailing instead of
  replaying. Reads use `NeboFileReader.read_entries_incremental`, which
  parks at a torn tail frame — offsets only advance past complete entries.
  `watch_files.token` holds the content marker used for replacement
  detection, and a `watch_file_drop` op forgets a vanished path so one that
  reappears is registered from its header rather than resumed mid-file.
- **Single owner**: `RunCache.start()` takes an exclusive flock on
  `<db>.lock` and raises `CacheLockedError` if another live process holds
  it — two daemons sharing one cache duplicate history rows and clobber
  each other's `watch_files` offsets. `nebo serve` pre-probes the lock
  (`cache_lock_holder`) for a friendly error naming the holder pid. The
  kernel drops a flock on process death, so crashes never wedge a restart.
- **Idempotent history inserts**: `texts`/`metrics`/`media`/`alerts`/
  `significant_events` carry unique indexes over one event's identity
  (COALESCE sentinels for nullable step/ts — NULLs are distinct in SQLite
  unique indexes) and insert with `OR IGNORE`, so re-ingesting
  already-cached events (re-scanned file, replayed batch) is a no-op —
  matching the upsert semantics of `runs`/`loggables`/`media_blobs`.
- **Read-path decimation**: `GET /runs/{id}/metrics?points=N` (default
  2000, `points=0` = full) caps accumulating series server-side —
  min/max-per-bucket for line (spikes survive), uniform stride for
  scatter — annotating each series with `total_points`/`downsampled`.
  The policy lives in **`nebo/server/decimate.py:keep_indices`** with
  exactly two callers: `daemon.downsample_series` for RAM-resident runs
  and `cache._metrics_for` for cached ones, so a run returns the same
  points before and after eviction. Neither mutates RAM state.
  - **The cap must be applied before points become Python objects.** The
    SQL path converts only the rows that survive decimation; parsing every
    stored point and *then* thinning cost more than the scan itself
    (measured on a 1.5M-point run: 11.4 s, of which 4.3 s was `json.loads`
    twice per row for points immediately discarded — now 4.8 s).
    `_fast_float` reads a line point's value with `float()` rather than
    `json.loads` for the same reason.
  - **The read runs in a worker thread** (`asyncio.to_thread`). It is
    O(stored points) even when decimating, so on the event loop one heavy
    run made every other request — including `/health` — queue behind it,
    and the daemon looked hung. Regression-tested in
    `tests/test_metrics_decimation.py`; don't move it back onto the loop.
  - The UI hydrates in two phases: the decimated default paints charts
    immediately, then a `points=0` fetch delivers every datapoint —
    **unless the run exceeds `FULL_FIDELITY_LIMIT` (250k points)**, where
    the full payload is ~123 MB of JSON to draw charts a few hundred
    pixels wide. Those runs keep the decimated series; line decimation is
    min/max per bucket, so no spike is lost. The per-chart "N of M pts"
    badge and the run-level "loading history…" hint (`hydratingRuns`) show
    during that window; CLI/MCP read via the loggable endpoint and stay
    full-fidelity.
- **Deep-ingest never floods**: `ingest_events(..., broadcast=False)` is
  used by the watcher's deepen catch-up (a file's whole history — browsers
  hydrate via REST instead); live tailing (`_read_appended`) still
  broadcasts. Ingest also slices batches (~1000 events) and releases the
  lock + yields between slices so a 111 MB catch-up can't starve other
  requests. The UI store pools accumulating-metric appends per series per
  WS batch (one spread each, not one per event).
- **Escape hatches**: `--no-cache` (pure-RAM daemon, janitor disabled) and
  `--cache-path`. A `DaemonState()` constructed directly (tests) has
  `cache=None` and behaves exactly like the pre-cache daemon. Stale cache
  dbs are swept at startup after `--cache-retention-days` (default 30).
  `nebo cache ls|clear` manages the cache dir from the CLI.
- Env mirrors of the flags: `NEBO_CACHE_PATH`, `NEBO_NO_CACHE`,
  `NEBO_RAM_BUDGET_MB`, `NEBO_MEDIA_LRU_MB`, `NEBO_CACHE_RETENTION_DAYS`.

Env vars: `NEBO_URI` overrides the constructor arg.
`NEBO_RUN_ID`, `NEBO_FLUSH_INTERVAL`, `NEBO_API_TOKEN` are unchanged.
`NEBO_QUIET=1` suppresses the startup banner.
`NEBO_NO_STORE=1` makes file mode a no-op (used by the test suite).
Daemon side, `HF_TOKEN` authenticates a bucket `--logdir` (`--hf-token`)
and `NEBO_POLL_INTERVAL` overrides the scan cadence (`--poll-interval`).

Two process-wide escape hatches let headless contexts (CI, embedders,
tests) suppress side-effects:
- `NEBO_NO_STORE=1` — SDK file mode opens no file; events are dropped.
- A `--remote-ephemeral` daemon accepts network runs but persists none of
  them (RAM + disposable cache only).

### Run tree (groups)

Runs organize into a filesystem-like hierarchy of **groups** — a *virtual*
tree over run_ids (`.nebo` files never move; the physical layout stays flat).
`nebo/server/tree.py:TreeStore` owns it, persisted to `<logdir>/meta/tree.json`
(the workspace root's `meta/`, **outside** the disposable cache, so it survives
`nebo cache clear`). The daemon holds it in RAM and rewrites the whole tiny JSON
on every mutation, guarded by a `threading.RLock` (mutations come from both
async endpoints and the sync ingest seed). Group docs are real markdown files
under `meta/docs/<group-path>/`.

Storage goes through the `Workspace` seam, so the tree follows the workspace
root. Locally it stays fully writable (atomic tmp + fsync + `os.replace`;
`move_group` is a directory rename via `Workspace.move`). **On a remote
workspace the tree is read-only** — the six user-facing mutations
(`create_group`, `move_group`, `delete_group`, `set_run_group`, `set_doc`,
`delete_doc`) raise `TreeReadOnly`, which the daemon maps to 409.

`seed_run` is the exception and stays allowed: it restates what the `.nebo`
header already says, so it updates the in-memory map and skips the write. That
costs nothing — the group lives in the header (`fileformat.py`), the watcher
re-reads it on every scan, and `tree.json` is a *derived index* whose only job
beyond the header is recording placements that **differ** from it. Setting
`NEBO_GROUP` at log time is therefore enough to organize an archive, with no
`meta/` published at all. A publisher that curates locally can still sync its
`meta/` up: `_load` reads it and `seed_run` then returns False, so archived
curation wins over the header (seed-once, unchanged).

Doc **names** are indexed in RAM for remote workspaces because `to_payload()`
lists every group's docs on every `GET /tree` and every `tree_updated`
broadcast (doc contents stay lazy).

- **Single placement store, seed-once.** `tree.json`'s `runs` map (run_id →
  group) is the *only* placement store — no birth-placement fallback, no
  override layer. The `group` recorded at run start (SDK `run_start` data, and
  the `.nebo` header for shallow watcher runs) only *seeds* the map **if the
  run_id is absent** (`TreeStore.seed_run`). Because `tree.json` survives cache
  clears, a moved run stays moved when its file is re-scanned — the header never
  re-wins. This is the load-bearing invariant (`test_move_survives_rescan`).
- **Group paths** (`nebo/core/groups.py:validate_group_path`, shared SDK+daemon)
  are `/`-delimited, no `.`/`..`/reserved chars, depth ≤ 16. SDK: `nb.init(group=)`
  / `nb.start_run(group=)` / `NEBO_GROUP` (env > start_run > init), validated at
  the call site.
- **HTTP**: `GET /tree` (payload filtered to known runs — dangling placements
  and placements to deleted groups read as root), `POST /groups`, `PATCH/DELETE
  /groups/{path:path}` (docs routes declared **before** the catch-all so
  `{path:path}` doesn't swallow them), `PUT /runs/{id}/group`, and
  `GET/PUT/DELETE /groups/{path:path}/docs/{name}`. `MessageType.TREE_UPDATED`
  broadcasts the full tree over WS after every mutation (and after an ingest
  seeds a group). Deleting a group with known member runs or subgroups → 409
  (`TreeConflict`); nebo has no run deletion, so groups can't sneak one in.
- **Surfaces**: CLI `nebo tree` / `groups add|ls|mv|rm` / `groups doc
  ls|get|set|rm` / `runs mv`; MCP `nebo_get_tree` / `nebo_{create,move,delete}_group`
  / `nebo_move_run` / `nebo_{get,set}_group_doc`. Group docs support `nebo://`
  deep links that the UI intercepts. Agents are the primary doc authors — the
  skills carry the what/why/how/findings curation contract.

### Canonical `nebo://` references

Every resource has a canonical, unambiguous ID (`nebo/core/refs.py` +
`ui/src/lib/refs.ts` — twin parsers, keep in lockstep):
`nebo://run/<run_id>[/<loggable_id>[/<name...>]][@<step>]` and
`nebo://group/<path>`. The loggable segment is always exactly one path
segment (`__global__`, `__agent__`, or a node's qualname id — dots, never
slashes); everything after it is the stream name, which may contain `/`.
`@<step>` addresses a datapoint; `?step=N` is a legacy alias. Consumers:
markdown deep links (`NeboMarkdown` → `store.navigateNebo`), iframe embeds
(`?ref=<uri>`), and the daemon's `GET /resolve?ref=` (parsed components +
`exists`).

**Deep-link navigation is deterministic** — a link naming a loggable or
stream must never depend on which view/tab the user happened to leave open.
`navigateNebo` selects the run, applies `@step`, forces `viewMode: 'flat'`
(every loggable has a card there; the DAG may not show it), and sets
`pendingNavTarget: {loggableId, name}`. Both flat surfaces then land it the
same way — switch to the container that owns the card, drop any filter that
would hide it, scroll it into view, and flash it for 3 s (`motion/react`
box-shadow ring):

- **Desktop** `LoggableGridView` resolves against its built `tabs`
  structure (`resolveNavTarget`), switches tab, clears the search box and
  section chip. Anchors: `card-<cardId>` on every card, plus the older
  `loggable-card-<loggableId>` on each loggable's first card (that one is
  the tracker's stream-selection target).
- **Mobile** `MobileFeed` resolves against run state, sets the type-filter
  segment (text → Text, metric → Metrics, image/audio → Media), clears a
  stage chip pinned to another loggable. Anchor: `mcard-<cardId>` where
  cardId is the feed's own `t|m|i|a:<loggableId>:<name>` key.
  `MobileRunView` closes its sheets on a pending target, since a link can
  be followed from the notes markdown inside one.

`lib/navTarget.ts` holds the shared `NAV_MODALITY_ORDER`
(text→metric→image→audio) both resolvers key off, so the two can't drift on
which container owns a name; desktop derives its `TAB_ORDER` from it. Both
effects run with no dep array and retry per render because the target's
data may still be hydrating, and every state write happens inside their rAF
callback, never synchronously in the effect body.
- **UI is read-only** for the tree (no write-access model for UI users): the
  sidebar renders a collapsible group tree (`ui/src/components/runs/RunTree.tsx`)
  over the store's `runTree` slice (`{groups, runs}`), hydrated from `GET /tree`
  and replaced wholesale on `tree_updated`. Desktop has **no group page**:
  clicking a group only toggles its collapse, and its markdown docs are tree
  leaves — clicking one opens the dedicated viewer
  (`components/layout/DocViewer.tsx`, store key `selectedDoc`) in place of the
  run detail view. A `nebo://group/...` link expands the group (+ ancestors)
  in the tree. Mobile keeps its group page (`MobileGroupPage`, `selectedGroup`).
  `nebo://` links are handled by `components/shared/NeboMarkdown.tsx` (a
  `urlTransform` that passes `nebo:` through the v10 sanitizer + a custom `a`
  renderer → `store.navigateNebo`). Reorganization happens through the
  CLI/MCP, never the UI.

### DAG inference

Edges are inferred at runtime, not declared. `nebo/core/decorators.py` wraps every `@nb.fn()` call; `nebo/core/dag.py` and `nebo/core/state.py` track which node produced each return value (`return_origins`) and which node is currently on the call stack. Node ids are qualnames and must be **unique**: two different functions that would decorate to the same id (e.g. top-level `step()` in two modules) don't merge — `_resolve_node_id` module-qualifies the newcomer (`pkg_b.eval.step`, `#N` suffix for same-module duplicates) with a one-time warning. When a wrapped callee receives an argument that was produced by another node, a data-flow edge is added; otherwise the edge falls back to the calling parent. `depends_on=[...]` declares edges that can't be inferred (shared state, globals, class attrs). `dag_strategy` switches between `object` (data-flow, default), `stack` (caller→callee only), `both`, `linear` (chain nodes in first-execution order), or `none`.

### .nebo format v4 + transport coalescing

`fileformat.py`'s module docstring is the format spec of record. v4 adds:

- **`metric_batch` (entry code 20)** — a columnar batch of accumulating
  (line/scatter) points: parallel `steps`/`timestamps`/`values` arrays with
  whole-batch `tags`/`colors`. **Equivalence rule:** a batch of length N ≡ N
  consecutive `metric` events with the shared fields copied onto each
  (`nebo/core/coalesce.py:expand_metric_batch` is the inverse). Plain
  `metric` events stay legal; snapshot types are never batched.
- **Media as raw bytes.** `log_image`/`log_audio` put PNG/WAV bytes in
  `event["data"]` (msgpack bin on disk, ~25% smaller). Base64 exists only at
  the JSON wire boundary (`NetworkTransport._jsonable`); the daemon accepts
  both str and bytes.
- **Text entries write as `text` (code 9).** The legacy spelling `log`
  (code 0) stays in `ENTRY_TYPES` read-side and every ingest path
  normalizes `log` → `text`, so older files decode unchanged. No level
  field exists anywhere in the text pipeline.

Batching happens in the **transports**, not the logger: both flush loops
drain their queue per tick and run `coalesce()` (`nebo/core/coalesce.py`) —
same-series points group per `(loggable_id, name)`, cut on any
`(metric_type, tags, colors)` change or at `MAX_BATCH_POINTS=5000`;
singletons pass through as plain `metric`. The coalescer also keeps only
the **last** snapshot metric per series and the last `progress` event per
loggable within a window (they overwrite on ingest anyway), and folds
`node_executed` ticks into one event per `(loggable, caller)` carrying
`data.count` (absent = 1; daemon and UI add the delta). Per-series order
is preserved; cross-type order within a flush window is best-effort
(timestamps are authoritative). Coalescing is an optimization, never
required — every consumer (daemon `_process_event`, UI `processWsEvents`,
readers) accepts both shapes, so degraded paths may skip it. FileTransport
also flushes the stream once per drain tick (not per entry) and its
`flush()` is a barrier event, not a queue-empty poll. Measured: ~21 B/point
on disk (was 116), ~156k scalar events/s end-to-end in file mode (was ~91k).

### SDK write-path costs (deferred media, throttles, backpressure)

- **Media encoding is deferred.** `log_image`/`log_audio` only validate
  (TypeError still raises at the call site) and copy on the caller thread
  (~9 ms for a 1080p frame, was ~300 ms); `event["data"]` holds a
  `PendingMedia` (`nebo/logging/serializers.py`) that PNG/WAV-encodes in
  the transport flush thread via `resolve_media`. Encode failures log +
  drop (background threads can't raise). `serialize_image/serialize_audio`
  are eager wrappers over the same `prepare_*` path.
- **`nb.track` throttles wire emissions** to one per `min_interval`
  (default 0.1 s; first and final always emit). Local `node.progress`
  still updates every iteration.
- **`track_return` doesn't pin user data**: weakrefs where the type
  supports them (arrays/tensors/objects); non-weakrefable builtins keep
  strong refs in a 4096-entry recency window (`RETURN_ORIGINS_MAX`).
- **Network wire is msgpack**: `NetworkTransport` POSTs
  `application/msgpack` bodies — a concatenation of individually-packed
  event maps (daemon splits with `msgpack.Unpacker`; JSON bodies still
  accepted for MCP/CLI writers). Each event packs exactly once
  (`_prepare_packed`); chunking sums pre-encoded sizes; media bytes ride
  natively (no base64 anywhere). Keep-alive `http.client` connections are
  **per-thread** (`_conn_local`) — the flush loop and explicit `flush()`
  post concurrently and `http.client` is not thread-safe.
- **Shutdown drains to completion, progress-based.** Deferred encoding
  means seconds of backlog can legally exist at exit, so neither
  transport uses a fixed drain deadline. `FileTransport.close()` (and
  the atexit hook, which now *always* closes — only the duplicate
  `run_completed` emission is guarded) waits while the worker makes
  progress and gives up only after `NEBO_SHUTDOWN_TIMEOUT` (default
  10 s) with zero events resolved/written — then warns to stderr and
  leaves the stream open rather than closing it under the worker; if
  the worker died, the residue is drained synchronously.
  `NetworkTransport._flush_remaining` drains the fallback buffer too
  (exit-while-disconnected events get a final send attempt and are
  counted in the drop warning), and `disconnect()` joins the flush loop
  long enough to cover one in-flight POST. Don't reintroduce fixed
  short timeouts on these paths — that's the v0.3.0 missing-logs bug.
- **Backpressure**: `send_event` charges an approximate byte budget
  (`NEBO_BUFFER_BUDGET_MB`, default 128) across queue+buffer+fallback;
  over budget, non-structural events drop (progress first at 90%) with a
  one-time warning + shutdown summary. `STRUCTURAL_TYPES` (run_start,
  run_completed, loggable_register, edge, node_executed, …) always get
  through. While disconnected, the flush loop retries `connect()` with
  1 s → 30 s backoff forever and replays the fallback buffer on success.
- **WS broadcast never blocks ingest**: the daemon serializes each batch
  once and enqueues it into bounded per-client queues (`_WsClient`,
  256 batches, drop-oldest); per-client sender tasks own the sockets.

### Metrics model (line + scatter accumulate, bar/pie/histogram snapshot)

Two chart types accumulate — `log_line` and `log_scatter`. The other three (`log_bar`, `log_pie`, `log_histogram`) are snapshots: the SDK still sends an event over the wire on each call, but the daemon (`nebo/server/daemon.py` metric handler) and the UI store (`ui/src/store/index.ts:appendMetric`) **overwrite** the prior entry instead of appending. The chart type locks on first emission per `(loggable, name)` pair via `SessionState._metric_cursors[loggable][name]` (a `MetricCursor(type, next_step)` — that's the only metric metadata the SDK keeps in process, by design).

Per chart type:

- `log_line(name, value, *, step=None, tags=None)` — accumulating; `step` auto-increments via the cursor; `tags` partition emissions for the UI tag-chip filter.
- `log_bar(name, value)`, `log_pie(name, value)` — `value` is `{label: number}`; no step, no tags. Re-emitting overwrites.
- `log_scatter(name, value, *, step=None, tags=None, colors=False)` — accumulating; each emission's `value` is `{label: list[(x, y)]}` (stored on the wire as `{label: {"x": [...], "y": [...]}}`). The chart shows the union of all emissions' points; `step` auto-increments per emission. UI varies labels by shape (`shapeForLabel`).
- `log_histogram(name, value, *, colors=False)` — `value` is `{label: list[number]}`. UI bins all labels against a shared min/max so overlapping distributions line up. Bin count and per-label EMA smoothing are global settings (see "Chart settings" below).
- `colors=False` (default) draws labels in the run color; `colors=True` switches to `RUN_COLOR_PALETTE`. Document warning: not recommended in comparison views, where the palette is reserved for run identity.

Step/tags only flow on the wire for accumulating types (line, scatter). `_emit_metric` in `nebo/logging/logger.py` strips them to `None`/`[]` for snapshot types (bar/pie/histogram) so stale values can't leak.

Step filter: clicking a datapoint on a line or scatter chart sets `timeline.step` (and auto-flips `timeline.mode` to `'step'`) via the chart's `onClick`. `useTimelineFilter` (`src/hooks/useTimelineFilter.ts`) then narrows logs/images/audio panels to entries whose `step` matches; metric charts ignore the entry-level filter and instead mark the active step inline (LineMetric draws a vertical guideline + value bubble via an inline chart.js plugin; ScatterMetric dims non-matching points). **Don't filter metric entries by step at the parent level** (e.g. in `LoggableGridView.MetricCardBody`) — doing so collapses the chart and breaks the in-chart highlight.

**Tracker (bottom panel).** The bottom of the UI is the **Tracker** — a full-width, resizable and collapsible panel that replaces the old timeline scrubber. It is built around **streams**: a stream is a named series of datapoints within a loggable. Full stream paths are `/<func_name>/<name>` for `@nb.fn` nodes, `/agent/<name>` for the `__agent__` loggable, and `/<name>` (root) for the global loggable. `nb.log_text` entries appear under their required stream name. Names split on `/` to form a searchable tree. Key sub-components (`ui/src/components/timeline/`):

- `StreamTree.tsx` — desktop-only left pane: a searchable `/`-delimited tree of text/image/audio/action streams (metrics are NOT in the tree), capped at 15% of the tracker width. Its sticky header stacks the stream search field and the modality chips (text/image/audio/action) — both hidden while the tracker is collapsed; the ruler matches the taller desktop header height so rows stay aligned. Clicking a leaf highlights it (`timeline.selectedStream`) and scrolls the main view to that loggable's card — it does **not** filter the content panels. On mobile the tree is hidden and each stream's full path is drawn left-aligned on its canvas row instead (dimmed to 30% while the user is touching the canvas).
- `TrackerControls.tsx` — Step/Time mode dropdown, numeric step input, prev/next step arrows, **play/pause + an fps input**, a **Reset zoom** icon button, and a **Clear all filters** button. It owns the tracker's keyboard shortcuts — Ctrl/⌘+←/→ step, **Space** plays/pauses, **Ctrl/⌘+Backspace** clears filters — each named in the matching button's tooltip. The handler skips while typing (input/textarea/select/contenteditable) *and* while focus is inside an open Radix surface (`[role=dialog|listbox|menu]`, `[aria-expanded=true]`, popper content), since those use Space for their own selection. Below 768px these fold into a single **Filters** popover (which holds the stream search + modality chips on mobile; `ModalityChips` is the shared component).
- **Playback** (`hooks/usePlayback.ts`) advances the shared `timeline.step` at `timeline.fps` via a rAF accumulator, auto-flipping `timeline.mode` to `'step'` (the same flip clicking a chart datapoint performs) and stopping at the max step. It lives on the tracker, not on a card, precisely because every panel follows that one playhead. The step domain in `Tracker.tsx` is computed **independently of the active mode** so play and the step arrows stay reachable from Time mode. While `timeline.playing`, `useTimelineFilter` and `MobileDagCanvas` pin media to `timeline.playbackFrom` — every image/audio entry is its own HTTP fetch, so tracking a 30 fps playhead would issue 30 requests/s per panel; 3D scenes animate anyway since their poses are already in RAM. Media prefetch is deliberately out of scope.
- `TimelineGrid.tsx` — per-stream datapoint rows with a single playhead for both step and time modes (time mode is a single playhead, not the old two-handle range). Collapsing a tree branch does NOT drop its dots: the collapsed branch row renders every visible descendant leaf's datapoints merged (per-dot modality colors via `FlatRow.mergedLeaves`). A branch that is itself a stream (`/a/b` logged alongside `/a/b/c`) renders its own datapoints on the branch row. Left-drag scrubs the playhead; **zoom is ctrl/⌘+wheel (trackpad pinch)**, pan is middle-drag or shift/horizontal wheel, and a plain vertical wheel scrolls the row list. A constant horizontal pad keeps the first/last tick and edge datapoints from clipping; the playhead carries a downward triangle handle. `ticks.ts` holds the tick-generation helper.
- `Tracker.tsx` — top-level shell that owns the single shared vertical scroll (so the tree column and canvas render one flattened row list at matching heights and scroll together, staying row-aligned), plus collapse/search state, drag-to-resize, the collapse toggle, and the mobile flat-label rendering. Invariant: `useStreams(id, true)` stays enabled while collapsed — step navigation (Ctrl/⌘+arrows, prev/next, the step input) derives its domain from the stream model and must keep working with the panel collapsed.

Supporting modules: `ui/src/lib/streams.ts` (stream path + tree-flatten helpers), `ui/src/hooks/useStreams.ts` (stream data hook), `ui/src/hooks/useAxisTransform.ts` (zoom/pan math via a native non-passive wheel listener). The store `timeline` slice is `{ mode, step, time, selectedStream, playing, fps, playbackFrom }`.

The old `ui/src/components/timeline/TimelineScrubber.tsx` was removed.

UI perf: line charts (`LineMetric`, `ComparisonLine`) run with
`parsing: false` + sorted `{x, y}` data and Chart.js **LTTB decimation**
(500 samples past 1000 points, re-decimated on zoom) — keep data sorted by
x and don't reintroduce `parsing: true` there. The tracker dedupes
datapoints per row by quantized x (bucket resolution scales with zoom) and
scrub commits to the store at most once per animation frame. `useStreams`
keeps a per-run incremental accumulator (only newly-appended logs are
walked per WS batch) and computes nothing while the tracker is collapsed.
Run-list/status polls pause while `document.hidden`.

UI invariant: chart components index palette colors by `allLabels.indexOf(label)` (the full vocabulary), never by the iteration index over the filtered list — otherwise toggling a label off via the chip row reshuffles the remaining colors. `ScatterMetric` and `HistogramMetric` both follow this rule.

UI invariant: chart components must NOT early-return `null` for empty data while their canvas is conditionally mounted by a parent that re-mounts on data changes. `useChartJs`'s mount effect uses `[]` deps; if the canvas remounts, the Chart instance keeps a reference to the old detached canvas and subsequent `chart.update()` calls are invisible. Always render the canvas (an empty Chart.js plot is fine); guard via the parent component's "no data" placeholder if needed.

### Action modality (3D scenes)

A fifth modality: per-body **world** poses of an articulated body, rendered
in three.js. `nb.log_body_model(name, *, mjcf=|urdf=)` compiles a robot
description **once, SDK-side** (`nebo[robotics]` = mujoco + yourdfpy +
trimesh) into one self-contained GLB and returns a frozen `BodyModelRef`;
`nb.log_body_transform(name, model, pos_quat_xyzw, *, step=None)` then logs
one scene frame. Load-bearing decisions:

- **World transforms, never joint coordinates.** A frame carries `7 * N`
  floats per instance — `[x, y, z, qx, qy, qz, qw]` per body in the model's
  body order — so nothing downstream implements forward kinematics for two
  robot description formats. Quaternions are **vector-scalar (xyzw)**, the
  sole accepted convention, named in every parameter and wire field.
  `nebo/logging/bodies.py:normalize_instances` accepts `(N,7)`, `(N,4,4)`,
  or a `{label: poses}` dict (the `log_bar`/`log_scatter` convention), and
  emits `{instance: <7N little-endian float32 bytes>}` — msgpack has no
  float32 for Python floats, so a list costs 9 B/value against 4. It also
  brings framework tensors home (`.detach().cpu()`) and rejects non-unit
  quaternions, which otherwise render silently sheared. Every consumer
  decodes through `decode_poses`, which accepts bytes, base64 or a plain
  list (pre-float32 files); the daemon decodes once at ingest so RAM, the
  cache's JSON column, HTTP and the UI all see a list.
- **`log_body_model` is eager**, unlike the deferred `log_image`/`log_audio`
  path, because the returned ref must carry the GLB's content address
  (`model_id == media_id == sha256(glb)[:16]`). It is a one-shot setup call;
  re-publishing identical bytes within a run returns the cached ref and
  emits nothing — but under a *new* name it registers an alias and returns
  a ref carrying that name, since publishing one robot twice is how you
  compare two policies. `_body_models` is **per-run** state (a new run must
  re-publish, since the GLB rode in the old run's event stream).
- **A model is ordinary content-addressed media**, so it rides in the
  `.nebo` file, dedupes across runs, resolves by `(src_path, offset, length)`
  into that file, and streams from a bucket in one ranged GET. The media
  file-ref gates in `daemon.py` and `watcher.py:_read_chunk` list
  `body_model` alongside `image`/`audio`; `_sniff_mime` maps the `glTF`
  magic to `model/gltf-binary`. `body_model` is in `STRUCTURAL_TYPES` (a
  pose frame without its model is unrenderable); `body_transform` is not.
- **Node-naming contract**, `nebo/extras/robotics/gltf.py` ⇄
  `ui/src/components/actions/sceneNodes.ts` — twin parsers, keep in lockstep
  like `refs.py`/`refs.ts`:
  `nebo__body__<idx>__<name>` with `nebo__geom__{visual,collision}__<n>`
  children. The separator is `__` because three's GLTFLoader
  (`PropertyBinding.sanitizeNodeName`) **deletes** `[ ] . : /` from every
  node name — a colon-delimited name arrives as `nebobody1pelvis` and
  nothing is ever posed. Body nodes export at identity and are placeholders
  the viewer overwrites each frame; geom nodes carry fixed body-local poses.
- **Visual/collision split**: MJCF has no explicit one, so a geom that
  collides (`contype`/`conaffinity` nonzero) is collision geometry and one
  that cannot is visual — MuJoCo Menagerie's classes follow exactly this.
  Two exceptions: ground **planes** are always visual (a floor collides but
  never has a visual twin, and hiding it empties the scene), and a model
  with *no* visual geoms has its collision geometry promoted to visual
  (`gltf.classify`) rather than rendering nothing.
- Entry codes `body_model` (21) / `body_transform` (22) are **additive, with
  no `FORMAT_VERSION` bump** — see the fileformat docstring. Daemon side:
  `LoggableState.actions`, run-level `Run.body_models`, `actions` +
  `body_models` cache tables, and `GET /runs/{id}/actions?limit=` with
  per-scene **uniform stride** decimation (a scene is sampled like scatter;
  every frame matters equally). Frames charge the RAM budget by float count,
  and both `action_count` and action-derived `latest_step` are computed on
  the SQL read path so a summary is identical before and after eviction.

UI: `ui/src/components/actions/`. `SceneViewer.tsx` is the **only** module
that imports `three` and is reached solely through `React.lazy`, so the
~160 KB gzip 3D stack ships as its own chunk — never import it eagerly.
It is handed fully-resolved instances (which GLB, where each body is, how to
tint) and owns nothing about steps or runs; `sceneSources.ts` builds that
list, `glbCache.ts` parses each GLB once and clones per instance (shared
geometry, per-instance materials). Camera framing **excludes body 0** (the
world frame holds the ground plane, which would shrink a 0.5 m arm to a
speck) and runs once, and body-0 geometry is drawn by only the first visible
instance and never tinted — otherwise two instances mean two coincident
z-fighting floors. Models load asynchronously, so a `loadedVersion` counter
re-triggers the pose/appearance effects; an in-flight load must **not** be
cancelled by an effect-scoped flag (the effect re-runs every frame and would
strand the claimed slot as an empty placeholder). Instance tinting is on
when a scene has more than one instance, off for a lone model; **comparison
views merge every run into ONE scene**, keyed `<run>·<instance>` and tinted
by run identity, rather than a grid of viewers (browsers cap live WebGL
contexts). Opacity / show-collision / collision-opacity / tint / model-offset-x/y live
in the global `Settings` slice and are surfaced in `RightPanelSettings` and
`MobileSettingsSheet` only — there is deliberately **no per-card control
popover**. `sceneSources.ts:gridOffset` lays instances out on a centred
2-column grid spaced by the offsets (n=2 horizontal, n=3 a pair plus one,
n=4 a 2x2), applied to every body **except body 0** so the ground stays put
under the grid; slots are assigned over *visible* instances so hiding one
re-packs. Visual body-0 geometry is also exempt from the opacity slider —
fading the floor just lets you see through it. Embeds: `?actions` /
`?action=NAME`.

### Image labels (`nb.labels.*`)

`nb.log_image` accepts geometric overlays only as instances of the dataclasses in `nebo/labels.py`: `Points`, `Boxes`, `Circles`, `Polygons`, `Bitmasks`. Each pairs raw geometry (list / ndarray / tensor) with a CSS color string. Each kwarg on `log_image` accepts a single instance OR a `list[Class]` so one image can carry multiple groups of the same kind in different colors (e.g. predictions vs. ground truth boxes). Raw lists/tensors are rejected with a `TypeError` pointing at the matching `nb.labels.*` class — there is no backwards-compat path. `_serialize_labels` in `nebo/logging/serializers.py` flattens each kwarg to `[{data, color}, ...]` on the wire; `ImageWithLabels.tsx` renders each group with its own color.

`Polygons` carries an extra `fill: bool = True` flag (filled interior vs. outline only) which lands as `{data, color, fill}` on the wire. No other label kind has an analogue.

Bitmasks are tinted via CSS `mask-image` + `background-color` + `mask-mode: luminance`. The SDK emits a single-channel grayscale PNG (color type 0, no alpha channel); without `mask-mode: luminance` the browser would default to `mask-mode: alpha` and treat every pixel as opaque, flooding the entire image with the group color.

Note the kwarg is `bitmasks=` (plural) — matches the dataclass name and parallels the other four kinds.

### Chart interactivity (zoom/pan/reset, smoothing, tag mute)

`ui/src/components/charts/zoomBindings.ts` is the shared zoom/pan glue, used by both `LineMetric` and `ScatterMetric`. The interaction model is fixed:

- Left click (no drag) → existing `onClick` (sets timeline step). Never overridden.
- Mouse wheel (integer `deltaY`, no `deltaX`) → zoom (chartjs-plugin-zoom).
- Trackpad pinch (`wheel` event with `ctrlKey`) → zoom.
- Middle-mouse drag → pan. Plain left-click drag is gated off via `pan.onPanStart` returning `false` unless `event.button === 1`.
- Trackpad two-finger drag → pan via a custom capture-phase wheel listener (`attachWheelHandler`) that detects fractional/horizontal `deltaY` with no `ctrlKey` and routes to `chart.pan()` before the plugin sees the event.

Line charts pan/zoom on `'x'` only (Y is locked); scatter is `'xy'`. Both expose a "Reset zoom" button calling `chart.resetZoom()`. Stroke and point pixel sizes are fixed; do not introduce data-driven sizing — that breaks the constant-size-during-zoom contract.

### Chart settings (global, in `Settings`)

`ui/src/store/index.ts:Settings` carries three global chart knobs surfaced in `SettingsPanel.tsx`:
- `lineSmoothing: number` (0–1, EMA factor) — `LineMetric` runs an EMA over each dataset's data at render time.
- `histogramSmoothing: number` (0–1, EMA factor) — `HistogramMetric` smooths bin counts per-label after binning.
- `histogramBinCount: number` — replaces the previously-hardcoded bin count. `DEFAULT_HISTOGRAM_BIN_COUNT` is exported from the store.

Smoothed values are rendered, not persisted: raw entries in the store remain untouched.

### Tag mute on line charts

`LineMetric` accepts `tags?: string[]` and `inactiveTags?: Set<string>`. When `tags` is provided, the chart renders one dataset per tag (each tag's emissions filtered by `entry.tags.includes(tag)`; untagged entries map to `UNTAGGED_KEY`). Tags in `inactiveTags` render in soft gray (`rgba(156, 163, 175, 0.45)`) instead of being filtered out. `NodeMetrics::MetricBlock` now passes `entries` + `allTags` + `inactiveTags` for line metrics instead of pre-filtering with `entriesMatchingTags()` — that helper is still used for non-line types.

### Alerts (code-fired + condition rules)

`nb.alert(title, text, level)` fires a webhook (if configured) and emits an `alert` wire event stamped `triggered_by: "code"`; the daemon appends it to `run.alerts`. **Alert rules** are set without code changes (`nebo alerts set --condition "train/loss > 5"`, MCP `nebo_set_alert`): they live in `DaemonState.alert_rules` (in-memory) and are evaluated in `_process_event`'s metric branch (`_evaluate_alert_rules`) against numeric metric values only. A rule fires at most once per run; the fired alert lands in `run.alerts` with `triggered_by: "cli"` plus a `condition` display string (and is cache-persisted via `_fire_rule_alert`), so `/runs/{id}/alerts/wait` (`nebo runs wait`, `nebo_wait_for_alert`) wakes on it with no extra wiring. Rule CRUD: `GET/POST /alerts`, `GET/DELETE /alerts/{id}`; condition strings (`<metric> <op> <number>`) are parsed by `nebo/client.py:parse_condition`. `GET /runs/{id}/alerts` lists one run's fired alerts (code- and rule-fired) — the mobile alerts sheet hydrates from it, and live `alert` WS events append to the store's per-run `alerts` slice. The metric name `last_event` is **reserved for heartbeat rules** (`"last_event > 60"` = fire once the run has been idle 60 s — nebo's run-completion signal): evaluated by an always-on ~1 s lifespan task (`evaluate_heartbeat_rules`, `HEARTBEAT_TICK_S`) that notifies `_event_notify` itself (a quiet run has no ingest to wake waiters); ops `>`/`>=` only, no `loggable_id`; run-scoped rules fall back to the cache for RAM-evicted runs and fire immediately for already-idle runs, global rules skip runs whose last activity predates the rule. File-mode `alert` entries are intentionally **not** in `ENTRY_TYPES` (byte 255); the watcher's payload-type recovery ingests them — don't make the type byte authoritative.

### Global state singleton

`SessionState` in `nebo/core/state.py` is a threadsafe singleton holding nodes, edges, the daemon client, the terminal display, and per-run snapshots (`_run_snapshots`). `_current_node` is a `ContextVar` so concurrent node scopes work under threads. When working on anything involving run lifecycle, read `state.py` first — `save_run_state` / `restore_run_state` / `clear_run_state` are the primitives `start_run()` uses to multiplex multiple runs in one process.

### Package layout

- `nebo/core/` — decorators, DAG builder, session state, `DaemonClient`, config, tracker, `.nebo` file format, `groups.py` (`validate_group_path` — shared SDK/daemon group-path validation), `refs.py` (`parse_ref`/`format_ref` for canonical `nebo://` references; TS twin at `ui/src/lib/refs.ts` — keep in lockstep), `registry.py` (flock-held per-workspace daemon registry + the gateway's lock), `unixhttp.py` (`unix://` URLs, HTTP over Unix sockets) and `access.py` (a daemon's API-token settings, read from the environment once, plus the token digest the registry stores) — all stdlib-only.
- `nebo/logging/` — user-facing `log`/`log_line`/`log_bar`/`log_pie`/`log_scatter`/`log_histogram`/`log_image`/`log_audio`/`log_body_model`/`log_body_transform`/`md`, plus the serializer/queue that batches events to the daemon, `bodies.py` (`BodyModelRef` + pose normalization for the action modality), and `png.py` (pure-stdlib numpy+zlib PNG encoder — see the Pillow convention below).
- `nebo/labels.py` — public dataclasses (`Points`, `Boxes`, `Circles`, `Polygons`, `Bitmasks`) for `nb.log_image` overlays. Re-exported as `nb.labels`.
- `nebo/server/` — `daemon.py` (FastAPI app, created via `create_daemon_app` factory), `workspace.py` (`--logdir` backends: writable `LocalWorkspace` / read-only `HFWorkspace`, `normalize_workspace`, `parse_hf_uri`, `read_frame_bytes` — the sole owner of what a logdir string means), `cache.py` (`RunCache` write-behind SQLite cache, `MediaLRU`, `media_id_for`, cache-path/sweep helpers), `watcher.py` (workspace watcher with persisted offsets + shallow header-only registration), `tree.py` (`TreeStore` — run-tree groups/placements/docs over `meta/tree.json`), `gateway.py` (the stdlib browser gateway fronting every socket daemon on port 7861 — never imports the web stack), `runner.py` (vestigial subprocess manager), `protocol.py` (`MessageType` enum + `decode_batch`).
- `nebo/mcp/` — MCP tools (`tools.py`) and stdio/server entry points. Split into observation (graph, text, metrics, description, run summary/history — `nebo_get_text`; media reads via `nebo_list_images` + `nebo_get_image`, which returns a real MCP image content block that the stdio bridge passes through verbatim — the `_mcp_content` escape hatch in `stdio.py` — so images render inline in MCP clients; audio has no MCP read, only `nebo audio get`), alerts (`wait_for_alert`, `list_alerts`, `set_alert`, `delete_alert`), utility (`load_file`), and write (`log_metric/text/image/audio` — `nebo_log_text` entries are `{run_id?, loggable_id?, name?, message, step?}`). Run lifecycle is NOT exposed — pipelines start/stop via the user's shell.
- `nebo/client.py` — single HTTP client shared by `nebo/mcp/tools.py` and `nebo/cli.py`. Owns all daemon-bound `urllib` traffic; resolves `--url`/`--port`/`--workspace`/`--api-token` from kwargs → env → the registry entry for the cwd's workspace, with no default address after that (see "Projects").
- `nebo/core/transport.py` — `Transport` Protocol shared by the two SDK transports. `FileTransport` (this module) writes append-only `.nebo` files in file mode; `NetworkTransport` (in `nebo/core/client.py`) POSTs events to a daemon in network mode.
- `nebo/cli.py` — subcommands split into two groups:
  - **Server/admin:** `serve`, `cache ls|clear`, `status`, `stop`, `projects`, `gateway`, `mcp`, `mcp-stdio`, `skills`, `deploy`. No PID file — live daemons are in the registry (see "Projects").
  - **Agent-callable Q&A:** `runs list|show|wait`, `graph show`, `loggables show`, `describe`, `metrics list|get|log`, `alerts ls|get|set|rm`, `text ls|log`, `images|audio log|ls|get` (`ls` lists a run's media with content-addressed media_ids; `get <media_id>` downloads one object to a file and prints the path, so agents can Read/attach it — each `get` is kind-scoped and refuses the other kind's media), `actions ls|get` (read-only: scenes with instances/frames/step ranges, and GLB download by model_id), `load`. Each takes `--url`/`--port`/`--api-token`/`--json` via the shared `_common_conn_parser()` and routes through `nebo/client.py`. `metrics get` supports `--values-only` (emit just the entries array; requires `--name`) and `--runs R1,R2` (client-side cross-run fan-out). There is no `nebo logs` — text reads are `nebo text ls`.
- `nebo/extras/cv/` — optional computer-vision helpers. `nebo/extras/robotics/` — optional MJCF/URDF → GLB compilation for the action modality (`compile.py` front door, `mjcf.py`, `urdf.py`, `gltf.py` scene assembly + the node-naming contract, `mj_pose` helper). `nebo/extensions/` — extension hook point.

### Web UI (`ui/`)

React 19 + Vite 7 + TypeScript + Tailwind v4 + shadcn-style components. State via `zustand` (`src/store/index.ts`). WebSocket handled in `src/hooks/useWebSocket.ts`, connecting to the daemon's `/stream` endpoint. Graph rendering uses `@xyflow/react` with `@dagrejs/dagre` layout (`src/components/graph/DagGraph.tsx`). Metrics charts use **Chart.js 4** (registered in `src/components/charts/registerChartJs.ts`) with `chartjs-plugin-zoom` for pan/zoom; the shared lifecycle hook is `src/components/charts/useChartJs.ts`. The bottom panel is the **Tracker** (`src/components/timeline/`); see "Tracker" under the Metrics model section. The default view is "Flat" (store key `'flat'`, wire value `nb.ui(view="flat")`); the DAG view is opt-in. The `@/` import alias maps to `ui/src/`. shadcn registry is configured via `.mcp.json` (the `shadcn` MCP server).

Desktop specifics: the DAG defaults to a **horizontal** layout (`dagDirection: 'LR'`; mobile's canvas hardcodes top-to-bottom), there is no pane context menu (DAG⇄Flat switching is the header tabs only), and edges are always solid — no liveness animation. Flat-view cards are ≥380px wide × 360px tall (`LoggableGridView`). The run tooltip (`RunHoverInfo`) shows only run id + start time (node/metric counts read 0 for shallow runs). There is **no client-side run rename** — display names resolve `run_name` → script basename (`runDisplayName`). The top bar shows `<group path>/<run name> <run id> <date>` only. A run's markdown and config live in the **right panel** (`layout/RightPanel.tsx`): three tabs — Markdown, Config (full recursive structured view, not chips), Settings — open by default (`rightPanelOpen: true`), resizable by dragging its left edge (width persisted to localStorage). There is no `DescriptionOverlay` and no top-bar markdown button.

**Text display**: text streams render like metrics/images — one card per stream name (`NodeText.tsx`'s `TextBlock`), in the node **Text** tab, the flat view's per-name text cards, and mobile per-name `TextFeedCard`s. Each entry mirrors `NodeImages`'s `ImageItem` exactly: one header row (`<name>  step N · timestamp` on the left, `HeaderActions` — expand + copy-iframe-URL — on the right) with the message underneath at `font-mono text-sm`. `TextBlock` deliberately has **no** block-level header: entries label themselves the way image items do, so the stream name isn't printed twice. There is no level UI and no message-content search anywhere (the tracker's stream search matches stream *paths*, not content). Embeds: `?text` (panel) / `?text=NAME` (one stream).

**Mobile experience** (`src/components/mobile/`, <768px via `useIsDesktop`): a dedicated touch UI rendered by `MobileApp` from App.tsx's mobile branch — the desktop layout is untouched. Screens: `MobileRunList` (uniform cards; group tap opens the group page; the search field segues to a flat search screen) → `MobileRunView` (header: group crumb / title → `MobileRunInfoSheet` with notes + config + copyable identifiers; bell → `MobileAlertsSheet`, severity-filterable, tap jumps to the node sheet; gear → `MobileSettingsSheet` sliders over the shared `Settings` keys). Body toggles DAG ⇄ Feed via the shared `viewMode` store key ('graph'/'flat', so `nb.ui(view=)` still applies): `MobileDagCanvas` is a custom dagre + pan/pinch canvas (not ReactFlow; no explicit `setPointerCapture` — it would retarget the derived click and swallow node taps), `MobileFeed` is a stage-rail + type-filter card feed whose expanded charts reuse `SingleRunChart` (exported from `NodeMetrics`). `MobileTracker` renders the persistent heat-strip bar + scrub sheet over `useStreams`. Node taps and alerts open `MobileNodeSheet`, which wraps the desktop `LoggableTabContainer` for full tab parity. Store invariant: **every run mutator clones the run object** (`runs.set(id, { ...run, field })` — see the comment above `setRuns`), so `s.runs.get(id)` selectors are sound and fire only for that run; never mutate a stored run in place. Components that read one slice should select the leaf field (`s.runs.get(id)?.logs`) so unrelated mutations don't re-render them. Phone-width embeds (`?run=`, `&dag`, `&flat`) render the mobile layout via `EmbeddedMobileLayout`.

### Tests

Plain `pytest` + `pytest-asyncio`. Tests are self-contained and exercise the public surface (`test_decorators.py`, `test_client.py`, `test_daemon.py`, `test_mcp_tools.py`, `test_fileformat.py`, …). There is no separate lint/type-check step in CI — only the pytest matrix in `.github/workflows/ci.yml`.

`tests/conftest.py` carries an autouse `monkeypatch.setenv` fixture that pins `NEBO_NO_STORE=1` for every test, plus `NEBO_NO_DISCOVERY=1` and a per-test `NEBO_DAEMONS_DIR` under a short `/tmp` path (a Unix socket path must fit `sun_path`; pytest's `tmp_path` doesn't) so no test resolves the repo's own `.nebo/` or touches `~/.nebo/daemons`. `tests/unixserver.py` is a throwaway HTTP server on a Unix socket. This keeps the suite from creating real `.nebo` files in the working directory. Tests that specifically exercise the file writer import `FileTransport` directly.

## Conventions to preserve

- **Auto-init is load-bearing.** Any new public SDK function that touches state must call `_ensure_init()` before reading/writing it (see `ui()` and `start_run()` for examples). Breaking this makes nebo require an explicit `nb.init()`, which it is explicitly designed not to need. Data-emitting surfaces (`log_*`, `alert`, `@fn` execution) additionally call `_ensure_run()` — materializing a run is reserved for real events.
- **`nb.md()`/`nb.ui()` are declarative.** Outside a live run they write a script-level template on `SessionState` (`_script_description`/`_script_ui_config`) — no run, no file, no event; the template is applied (state + `description`/`ui_config` events) at every *new*-run materialization, never on `start_run(run_id=)` resume, and is only cleared by `reset()`. Inside a live run they keep per-run semantics (append/overwrite + emit). One-line rule: metadata outside a run describes every run the script opens; inside a run, that run only. Corollaries: an implicit run only materializes on the first real event (so an event-less implicit run persists nothing), and `start_run` **adopts** a materialized-but-virgin implicit run in place (same run_id/transport, re-emitted `run_start` carries the name; no `run_completed`, no sibling — see `IDENTITY_EVENT_TYPES` in `state.py`) while an implicit run with real events still closes-and-rolls.
- **Run lifecycle flows through events.** The daemon only opens a `.nebo` writer after receiving a `run_start` event — so any code path that connects a client in network mode must also emit `run_start` (see the comment block in `init()` around `script_name`).
- **No run states, no end times.** There is no `status` (running/crashed/completed) anywhere, and no `ended_at` either — a logging SDK can't keep either in sync (a crashed run never reports it). The only temporal facts are `started_at` and `last_event_at` (max observed event timestamp); recency is the sole liveness signal (the UI shows "last active Xs ago", not a completed/duration verdict). `run_completed` survives as a **writer-finalization marker only** — the SDK's `FileTransport` writes its final frame on it and the remote-mode daemon closes its per-run writer on it; it sets no field and has no read-side meaning. Don't reintroduce `ended_at`, run status, or any derived lifecycle field.
- **No error reporting, period.** `@nb.fn()` lets exceptions propagate untouched — no error event, no excepthook. There is no `error` event type anywhere: incoming `error` wire events are silently ignored by the daemon, entry code 6 is retired in the file format, and there are no error read paths (no `/errors`, no `nebo errors`, no UI error panel). Don't reintroduce any of it.
- **`MessageType` is the source of truth for protocol events.** Add new event kinds to `nebo/server/protocol.py` and handle them in the daemon, not ad-hoc strings.
- **The Global loggable is always present.** `SessionState.loggables["__global__"]` is seeded on init/reset/clear. `nb.log*` calls outside any `@nb.fn()` context route there. Any code that iterates loggables and assumes node-only fields (`func_name`, `exec_count`, etc.) must filter by `isinstance(l, NodeInfo)` or `kind == "node"`.
- **`@nb.fn(ui={})` keys.** Production code reads `color` and `default_tab`. `default_tab` values are `"info"` / `"text"` / `"metrics"` / `"images"` / `"audio"` / `"actions"` (no `"ask"` — that tab was removed along with `nb.ask`; `"logs"` was renamed to `"text"`). Unknown keys are forwarded to the UI verbatim so adding a new hint requires only a UI consumer, no SDK change.
- **No interactive blocking from the SDK.** `nb.ask` and pauseable nodes are intentionally absent — the SDK is for logging, not orchestration. Don't reintroduce wire-level events that block the running pipeline; if a feature needs that, it belongs outside nebo.
- **`nb.log_image` only takes `nb.labels.*` instances.** Raw lists/tensors raise a `TypeError`. The kwarg names are `points`, `boxes`, `circles`, `polygons`, `bitmasks` (note plural for the last). Each kwarg accepts one instance or a list of them — don't reintroduce a "single raw geometry" path.
- **The robotics extra is SDK-side only.** `mujoco`, `yourdfpy` and `trimesh` are imported lazily inside functions in `nebo/extras/robotics/`; neither `import nebo` nor the daemon may pull one in (`tests/test_import_isolation.py` enforces it). A model is compiled to GLB before it leaves the SDK, so a daemon — including the Space image — serves 3D scenes with no robotics dependency at all, and a read-only remote workspace needs no write path.
- **Pillow and httpx are dev-only dependencies — never runtime deps.** PNGs are encoded by `nebo/logging/png.py` (stdlib + numpy); PIL *inputs* to `log_image` still work via a guarded import of the caller's own Pillow (exotic modes convert to RGB/RGBA at `prepare_image` time). All daemon-bound HTTP is stdlib (`urllib`/`http.client`); httpx exists only because `fastapi.testclient` needs it. `tests/test_png.py` + `tests/conftest.py:blocked_import` enforce both.
