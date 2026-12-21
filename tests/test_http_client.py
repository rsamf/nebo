# tests/test_http_client.py
import json
from unittest.mock import patch

from nebo.client import _resolve_url, _get


def test_resolve_url_prefers_explicit_url():
    assert _resolve_url(url="http://example.test:1234") == "http://example.test:1234"


def test_resolve_url_uses_port_when_no_url():
    assert _resolve_url(port=9999) == "http://localhost:9999"


def test_resolve_url_reads_env(monkeypatch):
    monkeypatch.setenv("NEBO_CLI_URL", "http://daemon.local")
    assert _resolve_url() == "http://daemon.local"


def test_resolve_url_defaults(monkeypatch):
    # No args, no env (NEBO_CLI_URL/NEBO_CLI_PORT unset via monkeypatch).
    monkeypatch.delenv("NEBO_CLI_URL", raising=False)
    monkeypatch.delenv("NEBO_CLI_PORT", raising=False)
    assert _resolve_url() == "http://localhost:7861"


def test_get_sends_auth_header_when_token_set(monkeypatch):
    captured: dict = {}

    class FakeResp:
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
        def read(self):
            return b'{"ok": true}'

    def fake_urlopen(req, timeout=5.0):
        captured["url"] = req.full_url
        captured["headers"] = dict(req.header_items())
        return FakeResp()

    with patch("nebo.client.urllib.request.urlopen", fake_urlopen):
        result = _get("/health", url="http://h", api_token="secret")

    assert result == {"ok": True}
    assert captured["url"] == "http://h/health"
    assert captured["headers"].get("X-nebo-token") == "secret"


from nebo.client import (
    get_run_history,
    get_run_status,
    get_description,
    get_graph,
    get_loggable_status,
    get_metrics,
    get_text,
    load_file,
    _post,
)


def _stub_urlopen(monkeypatch, expected_body: bytes) -> dict:
    captured: dict = {"calls": []}

    class FakeResp:
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
        def read(self):
            return expected_body

    def fake_urlopen(req, timeout=5.0):
        captured["calls"].append({
            "url": req.full_url,
            "method": req.get_method(),
            "data": req.data,
            "headers": dict(req.header_items()),
        })
        return FakeResp()

    monkeypatch.setattr("nebo.client.urllib.request.urlopen", fake_urlopen)
    return captured


def test_get_run_history_hits_runs_endpoint(monkeypatch):
    cap = _stub_urlopen(monkeypatch, b'{"runs": []}')
    result = get_run_history(url="http://h")
    assert result == {"runs": []}
    assert cap["calls"][0]["url"] == "http://h/runs"


def test_get_metrics_passes_filter_query_params(monkeypatch):
    cap = _stub_urlopen(monkeypatch, b'{"metrics": {}}')
    get_metrics(
        "node_a",
        name="loss",
        tag="train",
        step=5,
        run_id="abc123",
        url="http://h",
    )
    qs = cap["calls"][0]["url"].split("?", 1)[1]
    parts = dict(p.split("=", 1) for p in qs.split("&"))
    assert parts["name"] == "loss"
    assert parts["tag"] == "train"
    assert parts["step"] == "5"


def test_get_text_run_scoped(monkeypatch):
    cap = _stub_urlopen(monkeypatch, b'{"texts": []}')
    get_text(run_id="abc", url="http://h")
    assert cap["calls"][0]["url"] == "http://h/runs/abc/text"

def test_get_text_latest_run(monkeypatch):
    cap = _stub_urlopen(monkeypatch, b'{"texts": []}')
    get_text(url="http://h")
    assert cap["calls"][0]["url"] == "http://h/text"


def test_post_sends_json_body(monkeypatch):
    cap = _stub_urlopen(monkeypatch, b'{"status": "ok"}')
    result = _post("/events", [{"type": "metric"}], url="http://h", api_token="t")
    assert result == {"status": "ok"}
    assert cap["calls"][0]["method"] == "POST"
    assert json.loads(cap["calls"][0]["data"]) == [{"type": "metric"}]
    assert cap["calls"][0]["headers"]["Content-type"] == "application/json"
    assert cap["calls"][0]["headers"]["X-nebo-token"] == "t"


def test_load_file_posts_filepath(monkeypatch):
    cap = _stub_urlopen(monkeypatch, b'{"status": "loaded"}')
    load_file("/tmp/x.nebo", url="http://h")
    assert cap["calls"][0]["url"] == "http://h/load"
    assert json.loads(cap["calls"][0]["data"]) == {"filepath": "/tmp/x.nebo"}


import base64
from pathlib import Path

from nebo.client import log_metric, log_text


def test_log_metric_defaults_loggable_id_to_agent(monkeypatch):
    posted: list = []

    def fake_post(path, body, **conn):
        posted.append((path, body))
        return {"status": "ok"}

    monkeypatch.setattr("nebo.client._post", fake_post)
    log_metric([{"name": "loss", "value": 0.1}], run_id="r1")
    assert posted
    _, body = posted[0]
    metric = next(e for e in body if e["type"] == "metric")
    assert metric["loggable_id"] == "__agent__"
    reg = next(e for e in body if e["type"] == "loggable_register")
    assert reg["data"]["kind"] == "agent"


def test_log_text_routes_default_to_agent(monkeypatch):
    posted: list = []
    monkeypatch.setattr(
        "nebo.client._post",
        lambda path, body, **c: posted.append((path, body)) or {"status": "ok"},
    )
    log_text([{"message": "hi"}], run_id="r1")
    text_event = next(e for e in posted[0][1] if e["type"] == "text")
    assert text_event["loggable_id"] == "__agent__"
    assert "level" not in text_event


def test_log_text_forwards_name(monkeypatch):
    posted: list = []
    monkeypatch.setattr(
        "nebo.client._post",
        lambda path, body, **c: posted.append((path, body)) or {"status": "ok"},
    )
    log_text([{"message": "hi", "name": "status"}], run_id="r1")
    text_event = next(e for e in posted[0][1] if e["type"] == "text")
    assert text_event["name"] == "status"


import pytest
from nebo.client import log_image, log_audio


def test_log_image_reads_path_and_submits_base64(monkeypatch, tmp_path):
    raw = b"\x89PNG\r\n\x1a\nfake"
    img_path: Path = tmp_path / "x.png"
    img_path.write_bytes(raw)

    posted: list = []
    monkeypatch.setattr(
        "nebo.client._post",
        lambda path, body, **c: posted.append((path, body)) or {"status": "ok"},
    )
    log_image([{"name": "img", "path": str(img_path)}], run_id="r1")
    img_evt = next(e for e in posted[0][1] if e["type"] == "image")
    assert img_evt["data"] == base64.b64encode(raw).decode("ascii")


def test_log_image_passes_url_unchanged(monkeypatch):
    posted: list = []
    monkeypatch.setattr(
        "nebo.client._post",
        lambda path, body, **c: posted.append((path, body)) or {"status": "ok"},
    )
    log_image([{"name": "img", "url": "https://example.com/x.png"}], run_id="r1")
    img_evt = next(e for e in posted[0][1] if e["type"] == "image")
    assert img_evt["url"] == "https://example.com/x.png"


def test_log_image_rejects_two_sources(tmp_path):
    f = tmp_path / "x.png"
    f.write_bytes(b"x")
    with pytest.raises(ValueError):
        log_image([{"name": "img", "path": str(f), "url": "https://x"}])


def test_log_audio_defaults_sr(monkeypatch, tmp_path):
    f = tmp_path / "a.wav"
    f.write_bytes(b"RIFFfake")
    posted: list = []
    monkeypatch.setattr(
        "nebo.client._post",
        lambda path, body, **c: posted.append((path, body)) or {"status": "ok"},
    )
    log_audio([{"name": "snd", "path": str(f)}], run_id="r1")
    audio_evt = next(e for e in posted[0][1] if e["type"] == "audio")
    assert audio_evt["sr"] == 16000


from nebo.client import wait_for_alert


def test_wait_for_alert_hits_alerts_wait_endpoint(monkeypatch):
    cap = _stub_urlopen(monkeypatch, b'{"status": "timeout"}')
    result = wait_for_alert(run_id="r1", timeout=5, min_level=30, url="http://h")
    assert result == {"status": "timeout"}
    url = cap["calls"][0]["url"]
    assert "/runs/r1/alerts/wait" in url
    qs = dict(p.split("=", 1) for p in url.split("?", 1)[1].split("&"))
    assert qs["timeout"] == "5"
    assert qs["min_level"] == "30"


# ─── Workspace-scoped resolution ────────────────────────────────────────────

import io
import os
import urllib.error
from pathlib import Path
import urllib.request

import pytest

from nebo import client as nebo_client
from nebo.client import NoDaemonError
from nebo.core.registry import Entry, Registration
from nebo.core.unixhttp import unix_url
from nebo.server.workspace import normalize_workspace, project_name, workspace_key
from tests.unixserver import unix_http_server


@pytest.fixture
def project(tmp_path, monkeypatch) -> str:
    ws = tmp_path / "proj" / ".nebo"
    ws.mkdir(parents=True)
    monkeypatch.delenv("NEBO_CLI_URL", raising=False)
    monkeypatch.delenv("NEBO_CLI_PORT", raising=False)
    return normalize_workspace(ws)


def _register(ws: str, *, socket=None, port=None) -> Registration:
    key = workspace_key(ws)
    return Registration.acquire(Entry(
        key=key, name=project_name(ws, key), workspace=ws, pid=os.getpid(),
        socket=socket, port=port,
    ))


def _fake_7861(monkeypatch, *, health=None, error=None) -> list[str]:
    """Stand in for whatever is (or isn't) on the legacy default port."""
    probed: list[str] = []

    def fake_urlopen(req, timeout=None):
        url = req if isinstance(req, str) else req.full_url
        probed.append(url)
        if error is not None:
            raise error
        return io.BytesIO(json.dumps(health).encode("utf-8"))

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    return probed


def test_resolves_registry_socket_for_workspace(project):
    reg = _register(project, socket="/tmp/nb-test/a.sock")
    try:
        assert _resolve_url(workspace=project) == unix_url("/tmp/nb-test/a.sock")
    finally:
        reg.release()


def test_resolves_registry_port_entry(project):
    reg = _register(project, port=9001)
    try:
        assert _resolve_url(workspace=project) == "http://localhost:9001"
    finally:
        reg.release()


def test_env_workspace_is_used(project, monkeypatch):
    monkeypatch.setenv("NEBO_WORKSPACE", project)
    reg = _register(project, port=9002)
    try:
        assert _resolve_url() == "http://localhost:9002"
    finally:
        reg.release()


def test_cwd_discovery_is_used(project, monkeypatch):
    sub = Path(project).parent / "src" / "deep"
    sub.mkdir(parents=True)
    monkeypatch.delenv("NEBO_NO_DISCOVERY", raising=False)
    monkeypatch.chdir(sub)
    reg = _register(project, port=9003)
    try:
        assert _resolve_url() == "http://localhost:9003"
    finally:
        reg.release()


def test_explicit_url_and_port_beat_registry(project, monkeypatch):
    monkeypatch.setenv("NEBO_WORKSPACE", project)
    reg = _register(project, port=9004)
    try:
        assert _resolve_url(url="http://x.test:1") == "http://x.test:1"
        assert _resolve_url(port=9999) == "http://localhost:9999"
    finally:
        reg.release()


def test_explicit_kwargs_beat_env(project, monkeypatch):
    monkeypatch.setenv("NEBO_CLI_URL", "http://env.test")
    assert _resolve_url(port=9999) == "http://localhost:9999"
    reg = _register(project, port=9005)
    try:
        assert _resolve_url(workspace=project) == "http://localhost:9005"
    finally:
        reg.release()


def test_env_url_beats_env_workspace(project, monkeypatch):
    monkeypatch.setenv("NEBO_WORKSPACE", project)
    monkeypatch.setenv("NEBO_CLI_URL", "http://env.test")
    assert _resolve_url() == "http://env.test"


def test_no_fallback_when_health_key_mismatches(project, monkeypatch):
    """A workspace with no daemon must not reach another project's daemon
    that happens to hold the default port."""
    probed = _fake_7861(monkeypatch, health={"status": "ok", "workspace_key": "f" * 16})
    with pytest.raises(NoDaemonError) as exc:
        _resolve_url(workspace=project)
    assert probed == ["http://localhost:7861/health"]
    assert project in str(exc.value) and "nebo serve" in str(exc.value)
    assert exc.value.workspace == project


def test_no_fallback_when_health_has_no_identity(project, monkeypatch):
    _fake_7861(monkeypatch, health={"status": "ok"})  # an older daemon
    with pytest.raises(NoDaemonError):
        _resolve_url(workspace=project)


def test_no_fallback_when_nothing_listens(project, monkeypatch):
    _fake_7861(monkeypatch, error=urllib.error.URLError("refused"))
    with pytest.raises(NoDaemonError):
        _resolve_url(workspace=project)


def test_fallback_accepted_when_health_key_matches(project, monkeypatch):
    _fake_7861(monkeypatch, health={"workspace_key": workspace_key(project)})
    assert _resolve_url(workspace=project) == "http://localhost:7861"


def test_default_when_no_workspace(monkeypatch):
    monkeypatch.delenv("NEBO_CLI_URL", raising=False)
    monkeypatch.delenv("NEBO_CLI_PORT", raising=False)
    probed = _fake_7861(monkeypatch, error=AssertionError("must not probe"))
    assert _resolve_url() == "http://localhost:7861"
    assert probed == []


def test_get_over_registered_socket(project):
    with unix_http_server() as (sock, seen):
        reg = _register(project, socket=sock)
        try:
            assert nebo_client.get_run_history(workspace=project) == {"ok": True}
        finally:
            reg.release()
    assert seen.requests[0]["path"] == "/runs"


def test_every_low_level_helper_accepts_workspace(project):
    def respond(seen):
        return 200, {"Content-Type": "application/json"}, b"{}"

    with unix_http_server(respond) as (sock, seen):
        reg = _register(project, socket=sock)
        try:
            nebo_client.get_health(workspace=project)                       # _get
            nebo_client.load_file("/x.nebo", workspace=project)             # _post
            nebo_client.delete_alert("r1", workspace=project)               # _request_json
            nebo_client.get_group_doc("g", "notes.md", workspace=project)   # _raw
            nebo_client.get_media("r1", "abc", workspace=project)           # get_media
        finally:
            reg.release()
    assert [r["method"] for r in seen.requests] == ["GET", "POST", "DELETE", "GET", "GET"]


def test_daemon_info_for_socket_daemon(project, monkeypatch):
    name = project_name(project, workspace_key(project))
    monkeypatch.setenv("NEBO_GATEWAY_PORT", "9100")

    def respond(seen):
        body = {"status": "ok", "project": name, "workspace": project, "mode": "local"}
        return 200, {"Content-Type": "application/json"}, json.dumps(body).encode()

    with unix_http_server(respond) as (sock, _):
        reg = _register(project, socket=sock)
        try:
            info = nebo_client.daemon_info(workspace=project)
        finally:
            reg.release()
    assert info["address"] == unix_url(sock)
    assert info["project"] == name
    assert info["workspace"] == project
    assert info["mode"] == "local"
    assert info["ui_url"] == f"http://localhost:9100/p/{name}/"


def test_daemon_info_for_direct_daemon(monkeypatch):
    _fake_7861(monkeypatch, health={"status": "ok", "project": "p-1", "mode": "local"})
    info = nebo_client.daemon_info(port=9001)
    assert info["address"] == "http://localhost:9001"
    assert info["ui_url"] == "http://localhost:9001/"


# ─── The gateway is not a daemon; a project dir is not its workspace ────────


def test_gateway_reply_raises_not_a_daemon_error(monkeypatch):
    from nebo.client import NotADaemonError
    from tests.conftest import gateway_refusal

    monkeypatch.delenv("NEBO_CLI_URL", raising=False)
    monkeypatch.delenv("NEBO_CLI_PORT", raising=False)
    monkeypatch.setattr(urllib.request, "urlopen", gateway_refusal())
    with pytest.raises(NotADaemonError) as exc:
        nebo_client.get_run_history()
    message = str(exc.value)
    assert "http://localhost:7861 is the nebo gateway, not a daemon" in message
    assert "--workspace" in message and "nebo projects" in message


def test_unknown_project_reply_names_the_running_projects(monkeypatch):
    from nebo.client import NotADaemonError
    from tests.conftest import gateway_refusal

    monkeypatch.setattr(
        urllib.request, "urlopen", gateway_refusal("unknown_project", projects=["alpha-aaaa"])
    )
    with pytest.raises(NotADaemonError, match="no running project.*alpha-aaaa"):
        nebo_client.get_run_history(url="http://localhost:7861/p/gone-0000")


def test_other_http_errors_pass_through_with_their_body(monkeypatch):
    """Looking inside an error for the gateway marker must not eat the body
    that the CLI prints for real daemon errors."""
    def unprocessable(req, timeout=None):
        raise urllib.error.HTTPError(
            "http://x/runs", 422, "Unprocessable", {}, io.BytesIO(b'{"detail": "bad points"}')
        )

    monkeypatch.setattr(urllib.request, "urlopen", unprocessable)
    with pytest.raises(urllib.error.HTTPError) as exc:
        nebo_client.get_run_history(url="http://x")
    assert exc.value.code == 422
    assert exc.value.read() == b'{"detail": "bad points"}'


def test_workspace_given_as_project_dir_finds_its_daemon(project):
    """`--workspace ~/proj` is the natural thing to type; the workspace is
    ~/proj/.nebo."""
    reg = _register(project, port=9010)
    try:
        project_dir = str(Path(project).parent)
        assert _resolve_url(workspace=project_dir) == "http://localhost:9010"
        assert nebo_client.find_daemon(project_dir)[0] == project
    finally:
        reg.release()


def test_no_daemon_error_names_the_real_workspace(project, monkeypatch):
    _fake_7861(monkeypatch, error=urllib.error.URLError("refused"))
    with pytest.raises(NoDaemonError) as exc:
        _resolve_url(workspace=str(Path(project).parent))
    assert exc.value.workspace == project


def test_a_directory_served_as_its_own_workspace_wins(tmp_path, monkeypatch):
    """`nebo serve --logdir /data/runs` makes /data/runs the workspace even
    if it happens to contain a .nebo/ — an exact match is never second-guessed."""
    monkeypatch.delenv("NEBO_CLI_URL", raising=False)
    monkeypatch.delenv("NEBO_CLI_PORT", raising=False)
    runs = tmp_path / "runs"
    (runs / ".nebo").mkdir(parents=True)
    ws = normalize_workspace(runs)
    reg = _register(ws, port=9011)
    try:
        assert _resolve_url(workspace=str(runs)) == "http://localhost:9011"
    finally:
        reg.release()
