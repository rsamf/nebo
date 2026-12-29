"""Tests for the CLI module."""

from __future__ import annotations

import argparse
import json

import pytest

from nebo.cli import _get_version, cmd_mcp, main


class TestVersion:
    """Tests for the -v/--version flag."""

    def test_get_version_returns_string(self) -> None:
        """The installed package version resolves to a non-empty string."""
        v = _get_version()
        assert isinstance(v, str) and v

    @pytest.mark.parametrize("flag", ["--version", "-v"])
    def test_version_flag_prints_and_exits(
        self, flag: str, capsys: pytest.CaptureFixture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`nebo --version` / `-v` prints `nebo <version>` and exits 0."""
        monkeypatch.setattr("sys.argv", ["nebo", flag])
        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == 0
        out = capsys.readouterr().out
        assert out.strip() == f"nebo {_get_version()}"


class TestCLI:
    """Tests for CLI commands."""

    def _parse_mcp_config(self, captured: str) -> dict:
        lines = captured.strip().split("\n")
        assert lines[0].startswith("#")
        return json.loads("\n".join(lines[1:]))

    def test_mcp_outputs_valid_json(self, capsys: pytest.CaptureFixture) -> None:
        """nebo mcp should output valid JSON config."""
        args = argparse.Namespace(port=None)
        cmd_mcp(args)
        config = self._parse_mcp_config(capsys.readouterr().out)
        assert "mcpServers" in config
        assert "nebo" in config["mcpServers"]
        assert config["mcpServers"]["nebo"]["command"] == "nebo"
        assert "mcp-stdio" in config["mcpServers"]["nebo"]["args"]

    def test_mcp_without_port_omits_port_flag(self, capsys: pytest.CaptureFixture) -> None:
        """With no --port the bridge resolves its daemon per call, so no
        port may be baked into the config."""
        args = argparse.Namespace(port=None)
        cmd_mcp(args)
        config = self._parse_mcp_config(capsys.readouterr().out)
        nebo_args = config["mcpServers"]["nebo"]["args"]
        assert nebo_args == ["mcp-stdio"]

    def test_mcp_explicit_default_port_is_kept(self, capsys: pytest.CaptureFixture) -> None:
        """7861 is the gateway unless a daemon was started with --port 7861;
        asking for it explicitly must pin it."""
        cmd_mcp(argparse.Namespace(port=7861))
        config = self._parse_mcp_config(capsys.readouterr().out)
        assert config["mcpServers"]["nebo"]["args"] == ["mcp-stdio", "--port", "7861"]

    def test_mcp_config_pins_workspace(
        self, capsys: pytest.CaptureFixture, tmp_path, monkeypatch
    ) -> None:
        """An MCP client launches the bridge from wherever it likes, so the
        config carries the project's workspace rather than relying on cwd."""
        from nebo.server.workspace import normalize_workspace

        ws = tmp_path / "proj" / ".nebo"
        ws.mkdir(parents=True)
        monkeypatch.delenv("NEBO_NO_DISCOVERY", raising=False)
        monkeypatch.chdir(tmp_path / "proj")
        cmd_mcp(argparse.Namespace(port=None))
        server = self._parse_mcp_config(capsys.readouterr().out)["mcpServers"]["nebo"]
        assert server["env"] == {"NEBO_WORKSPACE": normalize_workspace(ws)}
        assert server["args"] == ["mcp-stdio"]

    def test_mcp_explicit_workspace_flag(self, capsys: pytest.CaptureFixture, tmp_path) -> None:
        from nebo.server.workspace import normalize_workspace

        cmd_mcp(argparse.Namespace(port=None, workspace=str(tmp_path / "w")))
        server = self._parse_mcp_config(capsys.readouterr().out)["mcpServers"]["nebo"]
        assert server["env"] == {"NEBO_WORKSPACE": normalize_workspace(tmp_path / "w")}

    def test_mcp_port_wins_over_workspace(self, capsys: pytest.CaptureFixture, tmp_path) -> None:
        cmd_mcp(argparse.Namespace(port=9000, workspace=str(tmp_path / "w")))
        server = self._parse_mcp_config(capsys.readouterr().out)["mcpServers"]["nebo"]
        assert server["env"] == {} and "--port" in server["args"]

    def test_mcp_custom_port_forwarded_to_args(self, capsys: pytest.CaptureFixture) -> None:
        """`nebo mcp --port 9000` must embed --port 9000 in the printed MCP config.

        Without this, a daemon on a non-default port is unreachable from
        the MCP server the printed config instantiates.
        """
        args = argparse.Namespace(port=9000)
        cmd_mcp(args)
        config = self._parse_mcp_config(capsys.readouterr().out)
        nebo_args = config["mcpServers"]["nebo"]["args"]
        assert nebo_args == ["mcp-stdio", "--port", "9000"]


class TestLoadRemote:
    """`nebo load --url ...` reads the file locally and replays its
    events through /events on the remote daemon — covers the case
    where the daemon (e.g. a Hugging Face Space) can't see the user's
    filesystem so the legacy POST /load with a server-side path won't
    work."""

    def _proxy_urllib(self, monkeypatch, client) -> None:
        """Route the replay helper's urllib traffic into a TestClient so
        the replay path doesn't actually hit the network."""
        import urllib.request

        class FakeResp:
            status = 200
            def __enter__(self): return self
            def __exit__(self, *a): pass
            def read(self): return b""

        def fake_urlopen(req, timeout=None):
            # TestClient understands relative paths only; strip the
            # base URL we pass to the replay helper.
            assert req.full_url.startswith("http://daemon")
            path = req.full_url[len("http://daemon"):]
            resp = client.post(
                path, content=req.data,
                headers=dict(req.headers),
            )
            assert resp.status_code == 200, resp.text
            return FakeResp()

        monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    def test_replay_pushes_events_to_remote(self, tmp_path, monkeypatch) -> None:
        from fastapi.testclient import TestClient
        from nebo.server.daemon import DaemonState, create_daemon_app
        from nebo.core.fileformat import NeboFileWriter
        from nebo.cli import _replay_nebo_file_to_remote

        # Write a small .nebo file with one node + two metric points.
        run_id = "replay_test_run"
        nebo_path = tmp_path / "sample.nebo"
        with nebo_path.open("wb") as f:
            writer = NeboFileWriter(f, run_id=run_id, script_path="x.py", args=[])
            writer.write_header()
            writer.write_entry("loggable_register", {
                "loggable_id": "train", "kind": "node", "func_name": "train",
            })
            writer.write_entry("metric", {
                "loggable_id": "train", "name": "loss",
                "metric_type": "line", "value": 0.9, "step": 0, "tags": [],
            })
            writer.write_entry("metric", {
                "loggable_id": "train", "name": "loss",
                "metric_type": "line", "value": 0.4, "step": 1, "tags": [],
            })
            writer.close()

        state = DaemonState()
        client = TestClient(create_daemon_app(state=state))
        self._proxy_urllib(monkeypatch, client)

        _replay_nebo_file_to_remote(str(nebo_path), "http://daemon", api_token=None)

        # Confirm the run + metric landed in the daemon's state.
        assert run_id in state.runs
        run = state.runs[run_id]
        assert "train" in run.loggables
        loss = run.loggables["train"].metrics["loss"]
        assert [e["value"] for e in loss["entries"]] == [0.9, 0.4]

    def test_replay_run_with_media(self, tmp_path, monkeypatch) -> None:
        """Format v4 media entries carry raw PNG/WAV bytes in `data`.
        The replay wire must move them intact — a JSON body can't
        (`Object of type bytes is not JSON serializable`), which is
        exactly how every media-bearing demo run broke CI uploads."""
        from fastapi.testclient import TestClient
        from nebo.server.daemon import DaemonState, create_daemon_app
        from nebo.core.fileformat import NeboFileWriter
        from nebo.server.cache import media_id_for
        from nebo.cli import _replay_nebo_file_to_remote

        png = b"\x89PNG\r\n\x1a\n" + bytes(range(256))
        wav = b"RIFF$\x00\x00\x00WAVE" + bytes(64)

        run_id = "replay_media_run"
        nebo_path = tmp_path / "media.nebo"
        with nebo_path.open("wb") as f:
            writer = NeboFileWriter(f, run_id=run_id, script_path="x.py", args=[])
            writer.write_header()
            writer.write_entry("image", {
                "type": "image", "loggable_id": "__global__",
                "name": "sample", "data": png, "step": None,
                "timestamp": 123.0,
            })
            writer.write_entry("audio", {
                "type": "audio", "loggable_id": "__global__",
                "name": "clip", "data": wav, "sr": 16000, "step": None,
                "timestamp": 124.0,
            })
            writer.close()

        state = DaemonState()
        client = TestClient(create_daemon_app(state=state))
        self._proxy_urllib(monkeypatch, client)

        _replay_nebo_file_to_remote(str(nebo_path), "http://daemon", api_token=None)

        run = state.runs[run_id]
        images = run.loggables["__global__"].images
        assert [i["media_id"] for i in images] == [media_id_for(png)]
        audio = run.loggables["__global__"].audio
        assert [a["media_id"] for a in audio] == [media_id_for(wav)]
        # The bytes must survive the wire byte-for-byte.
        resp = client.get(f"/runs/{run_id}/media/{media_id_for(png)}")
        assert resp.status_code == 200 and resp.content == png
        resp = client.get(f"/runs/{run_id}/media/{media_id_for(wav)}")
        assert resp.status_code == 200 and resp.content == wav

    def test_replay_forwards_header_metadata(self, tmp_path, monkeypatch) -> None:
        """The file body has no run_start entry — run metadata lives in
        the header. The synthesized run_start must forward it (like the
        watcher's shallow registration) or the uploaded run lists with
        the upload time and loses its name/group/args."""
        from fastapi.testclient import TestClient
        from nebo.server.daemon import DaemonState, create_daemon_app
        from nebo.server.tree import TreeStore
        from nebo.core.fileformat import NeboFileWriter
        from nebo.cli import _replay_nebo_file_to_remote

        run_id = "replay_meta_run"
        nebo_path = tmp_path / "meta.nebo"
        with nebo_path.open("wb") as f:
            writer = NeboFileWriter(
                f, run_id=run_id, script_path="train.py",
                args=["--epochs", "2"], run_name="exp-1",
                group="demos/vision",
            )
            writer._started_at = 1_600_000_000.0
            writer.write_header()
            writer.close()

        state = DaemonState()
        state.tree = TreeStore(tmp_path / "meta_dir")
        client = TestClient(create_daemon_app(state=state))
        self._proxy_urllib(monkeypatch, client)

        _replay_nebo_file_to_remote(str(nebo_path), "http://daemon", api_token=None)

        run = state.runs[run_id]
        assert run.script_path == "train.py"
        assert run.run_name == "exp-1"
        assert run.args == ["--epochs", "2"]
        assert run.started_at.timestamp() == 1_600_000_000.0
        assert state.tree.to_payload({run_id})["runs"][run_id] == "demos/vision"


# ---------------------------------------------------------------------------
# nebo runs list|show|wait
# ---------------------------------------------------------------------------

import io
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch


def _run_cli(argv: list[str]) -> str:
    """Run nebo.cli.main with argv (excluding the program name) and return stdout."""
    buf = io.StringIO()
    from nebo.cli import main
    with redirect_stdout(buf), patch("sys.argv", ["nebo"] + argv):
        main()
    return buf.getvalue()


def test_runs_list_json(monkeypatch):
    monkeypatch.setattr(
        "nebo.client.get_run_history",
        lambda **c: {"runs": [{"id": "abc", "run_name": "exp1"}]},
    )
    out = _run_cli(["runs", "list", "--json"])
    assert json.loads(out)["runs"][0]["id"] == "abc"


def test_runs_show_json(monkeypatch):
    monkeypatch.setattr(
        "nebo.client.get_run_status",
        lambda rid, **c: {"id": rid, "node_count": 3},
    )
    out = _run_cli(["runs", "show", "abc", "--json"])
    assert json.loads(out) == {"id": "abc", "node_count": 3}


def test_runs_wait_passes_args(monkeypatch):
    received: dict = {}
    def fake_wait(run_id, **kwargs):
        received["run_id"] = run_id
        received.update(kwargs)
        return {"status": "alert", "alert": {"title": "x"}}
    monkeypatch.setattr("nebo.client.wait_for_alert", fake_wait)
    out = _run_cli(["runs", "wait", "abc", "--timeout", "10", "--min-level", "30", "--json"])
    assert json.loads(out)["status"] == "alert"
    assert received["run_id"] == "abc"
    assert received["timeout"] == 10.0
    assert received["min_level"] == 30


# ---------------------------------------------------------------------------
# nebo graph show | loggables show | describe
# ---------------------------------------------------------------------------


def test_graph_show_json(monkeypatch):
    monkeypatch.setattr(
        "nebo.client.get_graph",
        lambda **c: {"nodes": {"a": {}}, "edges": []},
    )
    out = _run_cli(["graph", "show", "--run", "abc", "--json"])
    parsed = json.loads(out)
    assert "nodes" in parsed
    assert "edges" in parsed


def test_loggables_show_json(monkeypatch):
    monkeypatch.setattr(
        "nebo.client.get_loggable_status",
        lambda lid, **c: {"loggable_id": lid, "kind": "node"},
    )
    out = _run_cli(["loggables", "show", "node_a", "--run", "abc", "--json"])
    assert json.loads(out)["loggable_id"] == "node_a"


def test_describe_json(monkeypatch):
    monkeypatch.setattr(
        "nebo.client.get_description",
        lambda **c: {"workflow_description": "hello"},
    )
    out = _run_cli(["describe", "--json"])
    assert json.loads(out)["workflow_description"] == "hello"


# ---------------------------------------------------------------------------
# nebo metrics list|get|log
# ---------------------------------------------------------------------------


def test_metrics_get_passes_filters(monkeypatch):
    received: dict = {}
    def fake(lid, **kw):
        received["loggable_id"] = lid
        received.update(kw)
        return {"loggable_id": lid, "metrics": {"loss": {"type": "line", "entries": []}}}
    monkeypatch.setattr("nebo.client.get_metrics", fake)
    _run_cli([
        "metrics", "get", "node_a",
        "--name", "loss",
        "--tag", "train",
        "--step", "5",
        "--run", "abc",
        "--json",
    ])
    assert received["loggable_id"] == "node_a"
    assert received["name"] == "loss"
    assert received["tag"] == "train"
    assert received["step"] == 5
    assert received["run_id"] == "abc"


def test_metrics_get_values_only_emits_entries(monkeypatch):
    entries = [
        {"step": 0, "value": 1.0, "tags": [], "timestamp": 1.0},
        {"step": 1, "value": 0.5, "tags": [], "timestamp": 2.0},
    ]
    monkeypatch.setattr(
        "nebo.client.get_metrics",
        lambda lid, **kw: {"metrics": {"loss": {"type": "line", "entries": entries}}},
    )
    out = _run_cli([
        "metrics", "get", "node_a", "--name", "loss", "--values-only", "--json",
    ])
    assert json.loads(out) == entries


def test_metrics_get_values_only_requires_name(monkeypatch):
    monkeypatch.setattr("nebo.client.get_metrics", lambda lid, **kw: {"metrics": {}})
    with pytest.raises(SystemExit):
        _run_cli(["metrics", "get", "node_a", "--values-only", "--json"])


def test_metrics_get_cross_run_fanout(monkeypatch):
    calls: list = []
    def fake(lid, **kw):
        calls.append(kw.get("run_id"))
        return {"metrics": {"loss": {"type": "line", "entries": [
            {"step": 0, "value": float(len(calls)), "tags": [], "timestamp": 0.0},
        ]}}}
    monkeypatch.setattr("nebo.client.get_metrics", fake)
    out = _run_cli([
        "metrics", "get", "node_a", "--name", "loss",
        "--runs", "r1,r2,r3", "--values-only", "--json",
    ])
    data = json.loads(out)
    assert calls == ["r1", "r2", "r3"]
    assert set(data["runs"]) == {"r1", "r2", "r3"}
    assert data["runs"]["r1"][0]["value"] == 1.0
    assert data["name"] == "loss"


# ---------------------------------------------------------------------------
# nebo alerts ls|get|set|rm
# ---------------------------------------------------------------------------


def test_alerts_set_parses_condition(monkeypatch):
    received: dict = {}
    def fake(title, condition, **kw):
        received["title"] = title
        received["condition"] = condition
        received.update(kw)
        return {"id": "abc12345", "title": title}
    monkeypatch.setattr("nebo.client.set_alert", fake)
    _run_cli([
        "alerts", "set",
        "--title", "loss diverged",
        "--condition", "train/loss > 5",
        "--level", "WARN",
        "--loggable", "__global__",
        "--run", "r1",
        "--json",
    ])
    assert received["title"] == "loss diverged"
    assert received["condition"] == {"metric": "train/loss", "op": ">", "value": 5.0}
    assert received["level"] == 30
    assert received["loggable_id"] == "__global__"
    assert received["run_id"] == "r1"


def test_alerts_set_rejects_bad_condition(monkeypatch):
    monkeypatch.setattr("nebo.client.set_alert", lambda *a, **k: {})
    with pytest.raises(SystemExit):
        _run_cli(["alerts", "set", "--title", "t", "--condition", "loss soars"])


def test_alerts_ls_json(monkeypatch):
    monkeypatch.setattr(
        "nebo.client.list_alerts",
        lambda **kw: {"alerts": [{"id": "a1", "triggered_by": "cli", "title": "t"}]},
    )
    out = _run_cli(["alerts", "ls", "--json"])
    assert json.loads(out)["alerts"][0]["id"] == "a1"


def test_alerts_rm(monkeypatch):
    received: dict = {}
    def fake(rule_id, **kw):
        received["rule_id"] = rule_id
        return {"status": "deleted", "id": rule_id}
    monkeypatch.setattr("nebo.client.delete_alert", fake)
    out = _run_cli(["alerts", "rm", "a1", "--json"])
    assert received["rule_id"] == "a1"
    assert json.loads(out)["status"] == "deleted"


def test_metrics_log_passes_entries(monkeypatch):
    received: dict = {}
    def fake(entries, **kw):
        received["entries"] = entries
        received.update(kw)
        return {"status": "ok"}
    monkeypatch.setattr("nebo.client.log_metric", fake)
    payload = '[{"name":"x","value":0.1,"type":"line"}]'
    _run_cli(["metrics", "log", "--entries-json", payload, "--run", "abc", "--json"])
    assert received["entries"] == [{"name": "x", "value": 0.1, "type": "line"}]
    assert received["run_id"] == "abc"


def test_metrics_list_derives_from_run_status(monkeypatch):
    monkeypatch.setattr(
        "nebo.client.get_run_status",
        lambda rid, **c: {"metrics_index": {"node_a": ["loss", "accuracy"]}},
    )
    out = _run_cli(["metrics", "list", "--run", "abc", "--json"])
    parsed = json.loads(out)
    assert parsed["node_a"] == ["loss", "accuracy"]


# ---------------------------------------------------------------------------
# nebo text log | images log | audio log
# ---------------------------------------------------------------------------


def test_text_log_passes_entries(monkeypatch):
    received: dict = {}

    def fake_log_text(entries, **kw):
        received["entries"] = entries
        received.update(kw)
        return {"status": "ok"}

    monkeypatch.setattr("nebo.client.log_text", fake_log_text)
    _run_cli([
        "text", "log",
        "--entries-json", '[{"message":"hello"}]',
        "--run", "abc",
        "--json",
    ])
    assert received["entries"] == [{"message": "hello"}]
    assert received["run_id"] == "abc"


def test_images_log_passes_entries(monkeypatch, tmp_path):
    f = tmp_path / "x.png"
    f.write_bytes(b"PNGfake")
    received: dict = {}
    monkeypatch.setattr(
        "nebo.client.log_image",
        lambda entries, **kw: received.setdefault("entries", entries) or {"status": "ok"},
    )
    _run_cli([
        "images", "log",
        "--entries-json", json.dumps([{"name": "x", "path": str(f)}]),
        "--run", "abc",
        "--json",
    ])
    assert received["entries"][0]["path"] == str(f)


def test_audio_log_passes_entries(monkeypatch, tmp_path):
    f = tmp_path / "x.wav"
    f.write_bytes(b"RIFFfake")
    received: dict = {}
    monkeypatch.setattr(
        "nebo.client.log_audio",
        lambda entries, **kw: received.setdefault("entries", entries) or {"status": "ok"},
    )
    _run_cli([
        "audio", "log",
        "--entries-json", json.dumps([{"name": "snd", "path": str(f)}]),
        "--run", "abc",
        "--json",
    ])
    assert received["entries"][0]["name"] == "snd"


# ---------------------------------------------------------------------------
# nebo text ls | load | status  (Task 20 — --json + nebo.client routing)
# ---------------------------------------------------------------------------


def test_text_ls_json(monkeypatch):
    monkeypatch.setattr(
        "nebo.client.get_text",
        lambda **c: {"texts": [{"timestamp": 1, "loggable_id": "n", "message": "m"}]},
    )
    out = _run_cli(["text", "ls", "--json"])
    assert json.loads(out)["texts"][0]["message"] == "m"


def test_text_ls_human(monkeypatch, capsys):
    monkeypatch.setattr(
        "nebo.client.get_text",
        lambda **c: {"texts": [
            {"loggable_id": "node_a", "name": "status", "message": "hello", "step": 3},
            {"loggable_id": "node_a", "name": "text", "message": "plain", "step": None},
        ]},
    )
    buf = io.StringIO()
    with redirect_stdout(buf), patch("sys.argv", ["nebo", "text", "ls"]):
        from nebo.cli import main
        main()
    out = buf.getvalue()
    # Per-entry format:   [loggable_id] name@step: message  (step tag omitted
    # when step is None).
    assert "  [node_a] status@3: hello" in out
    assert "  [node_a] text: plain" in out


def test_text_ls_no_entries(monkeypatch):
    monkeypatch.setattr(
        "nebo.client.get_text",
        lambda **c: {"texts": []},
    )
    out = _run_cli(["text", "ls"])
    assert "No text entries found" in out




def test_load_json(monkeypatch, tmp_path):
    f = tmp_path / "x.nebo"
    f.write_bytes(b"fake")
    monkeypatch.setattr(
        "nebo.client.load_file",
        lambda fp, **c: {"status": "loaded", "filepath": fp},
    )
    out = _run_cli(["load", str(f), "--json"])
    parsed = json.loads(out)
    assert parsed["status"] == "loaded"


def test_load_human(monkeypatch, tmp_path):
    f = tmp_path / "y.nebo"
    f.write_bytes(b"fake")
    monkeypatch.setattr(
        "nebo.client.load_file",
        lambda fp, **c: {"run_id": "abc"},
    )
    out = _run_cli(["load", str(f)])
    assert "Loaded" in out


def test_status_json(monkeypatch):
    monkeypatch.setattr(
        "nebo.client.get_run_history",
        lambda **c: {"runs": [{"id": "r1", "status": "completed", "script_path": "x.py"}]},
    )
    out = _run_cli(["status", "--json"])
    parsed = json.loads(out)
    assert parsed["daemon"] == "running"
    assert parsed["runs"][0]["id"] == "r1"


def test_status_daemon_down(monkeypatch):
    def boom(**c):
        raise ConnectionError("refused")

    monkeypatch.setattr("nebo.client.get_run_history", boom)
    out = _run_cli(["status"])
    assert "not running" in out


def test_text_ls_passes_run_and_node(monkeypatch):
    received: dict = {}

    def fake_get_text(**c):
        received.update(c)
        return {"texts": []}

    monkeypatch.setattr("nebo.client.get_text", fake_get_text)
    _run_cli(["text", "ls", "--run", "r1", "--node", "train", "--limit", "5"])
    assert received["run_id"] == "r1"
    assert received["loggable_id"] == "train"
    assert received["limit"] == 5



def _run_cli_with_stderr(argv: list[str]) -> tuple[int, str]:
    """Invoke nebo.cli.main with argv (no program name); return (exit_code, stderr)."""
    from nebo.cli import main
    err = io.StringIO()
    code = 0
    with redirect_stderr(err), patch("sys.argv", ["nebo"] + argv):
        try:
            main()
        except SystemExit as e:
            code = int(e.code or 0)
    return code, err.getvalue()


def test_serve_refuses_remote_equal_to_logdir(tmp_path, monkeypatch):
    code, err = _run_cli_with_stderr([
        "serve",
        "--logdir", str(tmp_path),
        "--remote", str(tmp_path),
    ])
    assert code == 2
    assert "cannot be the watched --logdir" in err


def test_serve_no_local_without_remote_errors(tmp_path, monkeypatch):
    code, err = _run_cli_with_stderr([
        "serve", "--logdir", str(tmp_path), "--no-local",
    ])
    assert code == 2
    assert "needs --remote" in err


def test_serve_remote_and_ephemeral_mutually_exclusive(tmp_path, monkeypatch):
    code, err = _run_cli_with_stderr([
        "serve", "--logdir", str(tmp_path),
        "--remote", str(tmp_path / "r"), "--remote-ephemeral",
    ])
    assert code == 2  # argparse mutually-exclusive group


def test_serve_rejects_removed_no_store():
    code, err = _run_cli_with_stderr(["serve", "--no-store"])
    # argparse rejects unknown --no-store. Either exit 2 with argparse
    # error, or exit 2 with our explicit removal-error message.
    assert code == 2


def _make_cache_db(cache_dir, logdir):
    from nebo.server.cache import RunCache, resolve_cache_path

    path = cache_dir / resolve_cache_path(logdir).name
    c = RunCache(path, logdir=logdir)
    c.start()
    c.close()
    return path


class TestCacheCommands:
    def test_cache_ls_json(self, tmp_path):
        cache_dir = tmp_path / "cachedir"
        cache_dir.mkdir()
        _make_cache_db(cache_dir, tmp_path / "logs_a")
        _make_cache_db(cache_dir, tmp_path / "logs_b")
        out = _run_cli(["cache", "ls", "--json", "--cache-dir", str(cache_dir)])
        caches = json.loads(out)["caches"]
        assert len(caches) == 2
        logdirs = {c["logdir"] for c in caches}
        assert str((tmp_path / "logs_a").resolve()) in logdirs
        assert all(c["size_bytes"] > 0 for c in caches)

    def test_cache_ls_empty(self, tmp_path):
        out = _run_cli(["cache", "ls", "--cache-dir", str(tmp_path / "none")])
        assert "no cache databases" in out

    def test_cache_clear_by_logdir(self, tmp_path):
        cache_dir = tmp_path / "cachedir"
        cache_dir.mkdir()
        keep = _make_cache_db(cache_dir, tmp_path / "logs_a")
        gone = _make_cache_db(cache_dir, tmp_path / "logs_b")
        _run_cli([
            "cache", "clear", str(tmp_path / "logs_b"),
            "--cache-dir", str(cache_dir),
        ])
        assert keep.exists()
        assert not gone.exists()

    def test_cache_clear_all(self, tmp_path):
        cache_dir = tmp_path / "cachedir"
        cache_dir.mkdir()
        a = _make_cache_db(cache_dir, tmp_path / "logs_a")
        b = _make_cache_db(cache_dir, tmp_path / "logs_b")
        _run_cli(["cache", "clear", "--all", "--cache-dir", str(cache_dir)])
        assert not a.exists() and not b.exists()

    def test_cache_clear_requires_target(self, tmp_path):
        code, err = _run_cli_with_stderr(
            ["cache", "clear", "--cache-dir", str(tmp_path)]
        )
        assert code == 2
        assert "--all" in err


class TestIsAlive:
    """The daemon liveness probe must work without httpx installed."""

    @staticmethod
    def _health_server():
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/health":
                    body = b'{"status": "ok"}'
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self.send_error(404)

            def log_message(self, *args):  # keep pytest output pristine
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server

    def test_daemon_answers_without_httpx(self, block_import):
        from nebo.cli import _daemon_answers

        server = self._health_server()
        try:
            with block_import("httpx"):
                assert _daemon_answers(
                    f"http://127.0.0.1:{server.server_address[1]}"
                ) is True
        finally:
            server.shutdown()

    def test_daemon_answers_false_on_dead_port(self):
        import socket

        from nebo.cli import _daemon_answers

        with socket.socket() as s:  # grab a port that is definitely closed
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        assert _daemon_answers(f"http://127.0.0.1:{port}") is False


class TestMediaCli:
    """`images ls` / `audio ls` list a run's media; `images get` /
    `audio get` download one object so an agent can Read/attach it."""

    def test_images_ls_json(self, monkeypatch):
        calls = {}

        def fake(run_id, **conn):
            calls["run_id"] = run_id
            return {"images": {"train": [
                {"node": "train", "media_id": "m1", "name": "sample",
                 "step": 3, "timestamp": 1.0, "labels": None},
            ]}}

        monkeypatch.setattr("nebo.client.list_images", fake)
        out = _run_cli(["images", "ls", "--run", "r1", "--json"])
        assert calls["run_id"] == "r1"
        assert json.loads(out)["images"]["train"][0]["media_id"] == "m1"

    def test_images_ls_human_lists_media_ids(self, monkeypatch):
        monkeypatch.setattr(
            "nebo.client.list_images",
            lambda run_id, **conn: {"images": {"train": [
                {"node": "train", "media_id": "m1", "name": "sample",
                 "step": 3, "timestamp": 1.0, "labels": None},
            ]}},
        )
        out = _run_cli(["images", "ls", "--run", "r1"])
        assert "m1" in out and "sample" in out and "train" in out

    def test_audio_ls_json(self, monkeypatch):
        monkeypatch.setattr(
            "nebo.client.list_audio",
            lambda run_id, **conn: {"audio": {"__global__": [
                {"node": "__global__", "media_id": "a1", "name": "clip",
                 "sr": 16000, "step": None, "timestamp": 2.0},
            ]}},
        )
        out = _run_cli(["audio", "ls", "--run", "r1", "--json"])
        assert json.loads(out)["audio"]["__global__"][0]["media_id"] == "a1"

    def test_images_get_writes_file_and_prints_path(self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            "nebo.client.get_media",
            lambda run_id, media_id, **conn: (b"\x89PNGdata", "image/png"),
        )
        target = tmp_path / "x.png"
        out = _run_cli(["images", "get", "m1", "--run", "r1", "-o", str(target)])
        assert target.read_bytes() == b"\x89PNGdata"
        assert str(target) in out

    def test_audio_get_default_name_uses_content_type(self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            "nebo.client.get_media",
            lambda run_id, media_id, **conn: (b"RIFFdata", "audio/wav"),
        )
        monkeypatch.chdir(tmp_path)
        _run_cli(["audio", "get", "a1", "--run", "r1"])
        assert (tmp_path / "a1.wav").read_bytes() == b"RIFFdata"

    def test_images_get_json_reports_path_and_type(self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            "nebo.client.get_media",
            lambda run_id, media_id, **conn: (b"\x89PNGdata", "image/png"),
        )
        target = tmp_path / "y.png"
        out = _run_cli(["images", "get", "m1", "--run", "r1", "-o", str(target), "--json"])
        info = json.loads(out)
        assert info["path"] == str(target)
        assert info["content_type"] == "image/png"
        assert info["bytes"] == len(b"\x89PNGdata")

    def test_images_get_rejects_audio_media(self, tmp_path, monkeypatch):
        """The kind-specific command refuses the other kind's media and
        points at the right command instead of writing a mislabeled file."""
        monkeypatch.setattr(
            "nebo.client.get_media",
            lambda run_id, media_id, **conn: (b"RIFFdata", "audio/wav"),
        )
        monkeypatch.chdir(tmp_path)
        code, err = _run_cli_with_stderr(["images", "get", "a1", "--run", "r1"])
        assert code == 1
        assert "audio/wav" in err and "nebo audio get" in err
        assert not list(tmp_path.iterdir())  # nothing written

    def test_no_top_level_media_command(self):
        code, _err = _run_cli_with_stderr(["media", "get", "m1", "--run", "r1"])
        assert code == 2  # argparse: unknown command


class TestSkillsCli:
    """`nebo skills install` installs every skill by default; installing
    a subset is explicit via positional names."""

    def test_install_default_installs_all(self, tmp_path, monkeypatch):
        monkeypatch.setenv("NEBO_CLAUDE_HOME", str(tmp_path))
        out = _run_cli(["skills", "install"])
        assert (tmp_path / "skills" / "nebo-runs-qa" / "SKILL.md").exists()
        assert (tmp_path / "skills" / "nebo-instrumentation" / "SKILL.md").exists()
        assert "wrote" in out

    def test_install_single_skill_is_explicit(self, tmp_path, monkeypatch):
        monkeypatch.setenv("NEBO_CLAUDE_HOME", str(tmp_path))
        _run_cli(["skills", "install", "runs-qa"])
        assert (tmp_path / "skills" / "nebo-runs-qa" / "SKILL.md").exists()
        assert not (tmp_path / "skills" / "nebo-instrumentation").exists()

    def test_install_several_named_skills(self, tmp_path, monkeypatch):
        monkeypatch.setenv("NEBO_CLAUDE_HOME", str(tmp_path))
        _run_cli(["skills", "install", "runs-qa", "instrumentation"])
        assert (tmp_path / "skills" / "nebo-runs-qa" / "SKILL.md").exists()
        assert (tmp_path / "skills" / "nebo-instrumentation" / "SKILL.md").exists()

    def test_install_unknown_skill_errors(self, tmp_path, monkeypatch):
        monkeypatch.setenv("NEBO_CLAUDE_HOME", str(tmp_path))
        code, err = _run_cli_with_stderr(["skills", "install", "nope"])
        assert code == 2
        assert "runs-qa" in err  # error names the available skills

    def test_list_shows_available_skills(self):
        out = _run_cli(["skills", "list"])
        assert "runs-qa" in out and "instrumentation" in out

    def test_install_platform_codex(self, tmp_path, monkeypatch):
        monkeypatch.setenv("NEBO_CODEX_HOME", str(tmp_path))
        _run_cli(["skills", "install", "--platform", "codex"])
        assert (tmp_path / "skills" / "nebo-runs-qa" / "SKILL.md").exists()
        assert (tmp_path / "skills" / "nebo-instrumentation" / "SKILL.md").exists()

    def test_singular_skill_command_removed(self):
        code, _err = _run_cli_with_stderr(["skill", "list"])
        assert code == 2


# ─── Projects: socket daemons, the registry, the gateway ────────────────────

import os
import signal
import subprocess
import sys
import time


@pytest.fixture
def serve_env(monkeypatch):
    """cmd_serve configures the daemon through os.environ; put it back."""
    saved = dict(os.environ)
    yield
    os.environ.clear()
    os.environ.update(saved)


@pytest.fixture
def fake_launch(monkeypatch, serve_env):
    """Record how the daemon and gateway would be started, start neither."""
    calls = {"uvicorn": [], "gateway": [], "gateway_result": (True, "http://localhost:7861")}

    def fake_run(**kwargs):
        calls["uvicorn"].append(kwargs)
        return 0

    def fake_ensure(port=None, **kw):
        calls["gateway"].append(port)
        return calls["gateway_result"]

    monkeypatch.setattr("nebo.server.launch.run_daemon", fake_run)
    monkeypatch.setattr("nebo.server.gateway.ensure_gateway", fake_ensure)
    monkeypatch.setattr("nebo.server.gateway.port_in_use", lambda port: False)
    return calls


from tests.conftest import register_daemon


def _ws(tmp_path) -> str:
    from nebo.server.workspace import normalize_workspace

    d = tmp_path / "proj" / ".nebo"
    d.mkdir(parents=True, exist_ok=True)
    return normalize_workspace(d)


def _names(ws: str) -> tuple[str, str]:
    from nebo.server.workspace import project_name, workspace_key

    return workspace_key(ws), project_name(ws)


def test_serve_socket_mode_binds_the_workspaces_socket(tmp_path, fake_launch):
    from nebo.core import registry

    ws = _ws(tmp_path)
    key, name = _names(ws)
    out = _run_cli(["serve", "--logdir", ws, "--no-cache"])
    run = fake_launch["uvicorn"][0]
    assert run["uds"] == str(registry.socket_path(key))
    assert "host" not in run and "port" not in run
    assert os.environ["NEBO_LOGDIR"] == ws
    assert fake_launch["gateway"] == [None]
    assert f"http://localhost:7861/p/{name}/" in out


def test_serve_port_flag_selects_direct_mode(tmp_path, fake_launch):
    ws = _ws(tmp_path)
    out = _run_cli(["serve", "--logdir", ws, "--no-cache", "--port", "7999"])
    run = fake_launch["uvicorn"][0]
    assert (run["host"], run["port"]) == ("localhost", 7999)
    assert "uds" not in run
    assert fake_launch["gateway"] == []  # a direct daemon serves its own UI
    assert "http://localhost:7999/" in out


def test_serve_host_flag_selects_direct_mode(tmp_path, fake_launch):
    ws = _ws(tmp_path)
    _run_cli(["serve", "--logdir", ws, "--no-cache", "--host", "0.0.0.0"])
    run = fake_launch["uvicorn"][0]
    assert (run["host"], run["port"]) == ("0.0.0.0", 7861)


def test_serve_direct_mode_reports_a_taken_port(tmp_path, fake_launch, monkeypatch):
    monkeypatch.setattr("nebo.server.gateway.port_in_use", lambda port: True)
    code, err = _run_cli_with_stderr(
        ["serve", "--logdir", _ws(tmp_path), "--no-cache", "--port", "7999"]
    )
    assert code == 2 and "7999" in err
    assert fake_launch["uvicorn"] == []


def test_serve_refuses_when_workspace_already_served(tmp_path, fake_launch):
    """Scoped to this workspace: it names the live daemon and starts nothing.
    Exit 0 — for an agent running `nebo serve -d`, 'already up' is success."""
    from nebo.core import registry
    from nebo.core.registry import Entry, Registration

    ws = _ws(tmp_path)
    key, name = _names(ws)
    reg = Registration.acquire(Entry(
        key=key, name=name, workspace=ws, pid=os.getpid(),
        socket=str(registry.socket_path(key)),
    ))
    try:
        out = _run_cli(["serve", "--logdir", ws, "--no-cache"])
    finally:
        reg.release()
    assert "already" in out and str(os.getpid()) in out
    assert f"/p/{name}/" in out
    assert fake_launch["uvicorn"] == []


def test_serve_other_workspace_is_not_refused(tmp_path, fake_launch):
    """The whole point: project B starts while project A is running."""
    from nebo.core.registry import Entry, Registration

    other = _ws(tmp_path / "a")
    key, name = _names(other)
    reg = Registration.acquire(Entry(
        key=key, name=name, workspace=other, pid=os.getpid(), port=7861,
    ))
    try:
        _run_cli(["serve", "--logdir", _ws(tmp_path / "b"), "--no-cache"])
    finally:
        reg.release()
    assert len(fake_launch["uvicorn"]) == 1


def test_serve_default_logdir_walks_up(tmp_path, fake_launch, monkeypatch):
    ws = _ws(tmp_path)
    sub = tmp_path / "proj" / "src" / "deep"
    sub.mkdir(parents=True)
    monkeypatch.delenv("NEBO_NO_DISCOVERY", raising=False)
    monkeypatch.chdir(sub)
    _run_cli(["serve", "--no-cache"])
    assert os.environ["NEBO_LOGDIR"] == ws


def test_serve_default_logdir_falls_back_to_cwd(tmp_path, fake_launch, monkeypatch):
    from nebo.server.workspace import normalize_workspace

    monkeypatch.chdir(tmp_path)
    _run_cli(["serve", "--no-cache"])
    assert os.environ["NEBO_LOGDIR"] == normalize_workspace(tmp_path / ".nebo")


def test_serve_idle_timeout_env(tmp_path, fake_launch):
    _run_cli(["serve", "--logdir", _ws(tmp_path), "--no-cache", "--idle-timeout", "900"])
    assert float(os.environ["NEBO_IDLE_TIMEOUT"]) == 900.0


def test_serve_no_gateway_flag(tmp_path, fake_launch):
    out = _run_cli(["serve", "--logdir", _ws(tmp_path), "--no-cache", "--no-gateway"])
    assert fake_launch["gateway"] == []
    assert "nebo gateway" in out  # says how to get a browser URL later


def test_serve_warns_when_gateway_unavailable(tmp_path, fake_launch):
    fake_launch["gateway_result"] = (False, "port 7861 is in use by another program")
    out = _run_cli(["serve", "--logdir", _ws(tmp_path), "--no-cache"])
    assert "port 7861 is in use" in out and "nebo gateway --port" in out
    assert len(fake_launch["uvicorn"]) == 1  # the daemon still starts


def _held_registration(ws: str) -> subprocess.Popen:
    """A child process that holds a workspace's registration, like a daemon."""
    key, name = _names(ws)
    code = (
        "import os, time\n"
        "from nebo.core.registry import Entry, Registration\n"
        f"reg = Registration.acquire(Entry(key={key!r}, name={name!r}, "
        f"workspace={ws!r}, pid=os.getpid(), port=7999))\n"
        "print('held', flush=True)\n"
        "time.sleep(60)\n"
    )
    proc = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
    assert proc.stdout.readline().strip() == "held"
    return proc


def test_stop_signals_registered_pid_only(tmp_path):
    from nebo.core import registry

    ws_a, ws_b = _ws(tmp_path / "a"), _ws(tmp_path / "b")
    a, b = _held_registration(ws_a), _held_registration(ws_b)
    try:
        out = _run_cli(["stop", "--workspace", ws_a])
        assert a.wait(timeout=5) == -signal.SIGTERM
        assert b.poll() is None, "stopping one project must not touch another"
        assert "stopped" in out.lower()
        assert registry.lookup(_names(ws_a)[0]) is None
        assert registry.lookup(_names(ws_b)[0]) is not None
    finally:
        for proc in (a, b):
            if proc.poll() is None:
                proc.kill()


def test_stop_resolves_workspace_from_cwd(tmp_path, monkeypatch):
    ws = _ws(tmp_path)
    proc = _held_registration(ws)
    try:
        monkeypatch.delenv("NEBO_NO_DISCOVERY", raising=False)
        monkeypatch.chdir(tmp_path / "proj")
        _run_cli(["stop"])
        assert proc.wait(timeout=5) == -signal.SIGTERM
    finally:
        if proc.poll() is None:
            proc.kill()


def test_stop_nothing_running(tmp_path):
    out = _run_cli(["stop", "--workspace", _ws(tmp_path)])
    assert "not running" in out


def test_stop_without_a_workspace_says_so(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    out = _run_cli(["stop"])
    assert "--workspace" in out and "--all" in out


def test_stop_all(tmp_path):
    a, b = _held_registration(_ws(tmp_path / "a")), _held_registration(_ws(tmp_path / "b"))
    try:
        _run_cli(["stop", "--all"])
        assert a.wait(timeout=5) == -signal.SIGTERM
        assert b.wait(timeout=5) == -signal.SIGTERM
    finally:
        for proc in (a, b):
            if proc.poll() is None:
                proc.kill()


def test_projects_lists_live(tmp_path):
    from nebo.core import registry
    from nebo.core.registry import Entry, Registration

    ws = _ws(tmp_path)
    key, name = _names(ws)
    reg = Registration.acquire(Entry(
        key=key, name=name, workspace=ws, pid=os.getpid(),
        socket=str(registry.socket_path(key)),
    ))
    try:
        out = _run_cli(["projects"])
        assert name in out and ws in out and f"/p/{name}/" in out
        assert "gateway: not running" in out.lower()
        parsed = json.loads(_run_cli(["projects", "--json"]))
    finally:
        reg.release()
    assert parsed["gateway"] is None
    assert parsed["projects"] == [{
        "name": name, "workspace": ws, "pid": os.getpid(),
        "address": registry.Entry(key=key, name=name, workspace=ws, pid=1,
                                  socket=str(registry.socket_path(key))).address,
        "ui_url": f"http://localhost:7861/p/{name}/",
    }]


def test_projects_empty():
    assert "No nebo daemons are running" in _run_cli(["projects"])


def test_status_reports_project_and_ui_url(monkeypatch):
    monkeypatch.setattr("nebo.client.get_run_history", lambda **c: {"runs": []})
    monkeypatch.setattr("nebo.client.daemon_info", lambda **c: {
        "address": "unix://%2Ftmp%2Fa.sock", "project": "proj-ab12",
        "workspace": "/w/proj/.nebo", "mode": "local",
        "ui_url": "http://localhost:7861/p/proj-ab12/",
    })
    out = _run_cli(["status"])
    assert "proj-ab12" in out and "http://localhost:7861/p/proj-ab12/" in out
    parsed = json.loads(_run_cli(["status", "--json"]))
    assert parsed["project"] == "proj-ab12"
    assert parsed["ui_url"] == "http://localhost:7861/p/proj-ab12/"
    assert parsed["mode"] == "local"


def test_conn_kwargs_forward_workspace(monkeypatch):
    received: dict = {}

    def fake(**c):
        received.update(c)
        return {"runs": []}

    monkeypatch.setattr("nebo.client.get_run_history", fake)
    _run_cli(["runs", "list", "--workspace", "/some/ws", "--json"])
    assert received["workspace"] == "/some/ws"


def test_no_daemon_error_is_a_clean_message(tmp_path, monkeypatch):
    import urllib.error
    import urllib.request

    def refuse(req, timeout=None):
        raise urllib.error.URLError("refused")

    monkeypatch.setattr(urllib.request, "urlopen", refuse)
    monkeypatch.delenv("NEBO_CLI_URL", raising=False)
    monkeypatch.delenv("NEBO_CLI_PORT", raising=False)
    ws = _ws(tmp_path)
    code, err = _run_cli_with_stderr(["graph", "show", "--workspace", ws])
    assert code == 1
    assert "no nebo daemon is serving" in err and ws in err
    assert "Traceback" not in err


def test_gateway_stop_when_not_running():
    assert "not running" in _run_cli(["gateway", "stop"])


def test_daemon_command_never_goes_through_uvicorns_entry_point():
    """`python -m uvicorn` / `uvicorn.run` delete the socket file on every
    exit, including a failed start — see nebo/server/launch.py."""
    from nebo.cli import _daemon_command

    cmd = _daemon_command({"uds": "/tmp/x.sock"}, log_level="warning")
    assert cmd[1:3] == ["-m", "nebo.server.launch"]
    assert "uvicorn" not in " ".join(cmd)
    assert cmd[3:] == ["--uds", "/tmp/x.sock", "--log-level", "warning"]
    direct = _daemon_command({"host": "0.0.0.0", "port": 7999}, log_level="info")
    assert direct[3:] == ["--host", "0.0.0.0", "--port", "7999", "--log-level", "info"]


def test_serve_exits_nonzero_when_the_daemon_fails_to_start(tmp_path, fake_launch, monkeypatch):
    monkeypatch.setattr("nebo.server.launch.run_daemon", lambda **kw: 3)
    code, _ = _run_cli_with_stderr(["serve", "--logdir", _ws(tmp_path), "--no-cache"])
    assert code == 3


def test_stop_without_flock_never_signals(tmp_path, monkeypatch):
    """Without a held lock nothing proves the recorded pid is still the
    daemon, so `nebo stop` names it and leaves the stopping to the user."""
    from nebo.core import registry
    from nebo.core.registry import Entry

    ws = _ws(tmp_path)
    key, name = _names(ws)
    entry = Entry(key=key, name=name, workspace=ws, pid=4321, port=9001)
    monkeypatch.setattr(registry, "fcntl", None)
    monkeypatch.setattr(registry, "lookup", lambda k: entry if k == key else None)

    def never(*a, **k):
        raise AssertionError("must not signal an unverified pid")

    monkeypatch.setattr(os, "kill", never)
    out = _run_cli(["stop", "--workspace", ws])
    assert "4321" in out and "Stopped" not in out


# ─── Top-level help: grouped commands ───────────────────────────────────────


def _top_help(argv: list[str]) -> str:
    buf = io.StringIO()
    with redirect_stdout(buf), patch("sys.argv", ["nebo"] + argv):
        try:
            main()
        except SystemExit:
            pass
    return buf.getvalue()


def _registered_commands() -> set[str]:
    from nebo.cli import _build_parser

    parser = _build_parser()
    (sub,) = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]
    return set(sub.choices)


def test_top_level_help_groups_commands_under_headings():
    out = _top_help(["--help"])
    headings = ["Daemon:", "Runs:", "Run data:", "Agents and deployment:"]
    positions = [out.index(h) for h in headings]  # ValueError if one is missing
    assert positions == sorted(positions)
    # Each command sits under its heading, indented, with its one-line help.
    assert "\n  serve " in out and "Start the persistent daemon server" in out
    assert out.index("Daemon:") < out.index("\n  projects ") < out.index("Runs:")
    assert out.index("Run data:") < out.index("\n  metrics ") < out.index("Agents and deployment:")
    assert "nebo <command> --help" in out


def test_top_level_help_has_no_brace_list_of_commands():
    out = _top_help(["--help"])
    assert "{serve" not in out and "positional arguments" not in out
    assert out.splitlines()[0] == "usage: nebo [-h] [-v] <command> [options]"


def test_help_lists_every_public_command_exactly_once():
    from nebo.cli import _COMMAND_GROUPS, _HIDDEN_COMMANDS

    grouped = [name for _, names in _COMMAND_GROUPS for name in names]
    assert len(grouped) == len(set(grouped)), "a command is in two groups"
    # A new subcommand must be placed in a group (or deliberately hidden) —
    # otherwise it would silently vanish from `nebo --help`.
    assert set(grouped) | _HIDDEN_COMMANDS == _registered_commands()
    assert not set(grouped) & _HIDDEN_COMMANDS
    out = _top_help(["--help"])
    for name in grouped:
        assert out.count(f"\n  {name} ") == 1, name


def test_internal_command_is_hidden_from_help_but_still_registered():
    out = _top_help(["--help"])
    assert "mcp-stdio" not in out
    assert "mcp-stdio" in _registered_commands()


def test_bare_nebo_prints_the_same_grouped_help():
    assert _top_help([]) == _top_help(["--help"])


def test_subcommand_usage_is_not_polluted_by_the_top_level_usage():
    out = _top_help(["stop", "--help"])
    assert out.splitlines()[0].startswith("usage: nebo stop [-h]")
    out = _top_help(["runs", "list", "--help"])
    assert out.splitlines()[0].startswith("usage: nebo runs list [-h]")


def test_unknown_command_error_is_short_and_suggests_a_match():
    code, err = _run_cli_with_stderr(["project"])
    assert code == 2
    assert "unknown command 'project'" in err
    assert "did you mean 'projects'?" in err
    assert "nebo --help" in err
    assert "choose from" not in err and "mcp-stdio" not in err


def test_unknown_command_without_a_close_match():
    code, err = _run_cli_with_stderr(["zzzzzz"])
    assert code == 2 and "unknown command 'zzzzzz'" in err
    assert "did you mean" not in err


def test_subcommand_argument_errors_are_untouched():
    code, err = _run_cli_with_stderr(["serve", "--read", "sometimes"])
    assert code == 2 and "invalid choice: 'sometimes'" in err


# ─── Messages: the gateway, project directories, failed background starts ───


def test_gateway_reply_is_a_clean_cli_error(monkeypatch):
    import urllib.request

    from tests.conftest import gateway_refusal

    monkeypatch.setattr(urllib.request, "urlopen", gateway_refusal())
    code, err = _run_cli_with_stderr(["graph", "show", "--port", "7861"])
    assert code == 1
    assert "is the nebo gateway, not a daemon" in err and "nebo projects" in err
    assert "HTTP 404" not in err and "Traceback" not in err


def test_status_aimed_at_the_gateway_says_so(monkeypatch):
    import urllib.request

    from tests.conftest import gateway_refusal

    monkeypatch.setattr(urllib.request, "urlopen", gateway_refusal())
    out = _run_cli(["status", "--port", "7861"])
    assert "is the nebo gateway, not a daemon" in out and "nebo projects" in out
    assert "Nebo daemon is not running." not in out


def _outside_any_project(monkeypatch, tmp_path) -> None:
    import urllib.request

    def forbidden(req, timeout=None):
        raise AssertionError("no request may be made without a target")

    monkeypatch.delenv("NEBO_CLI_URL", raising=False)
    monkeypatch.delenv("NEBO_CLI_PORT", raising=False)
    monkeypatch.setattr(urllib.request, "urlopen", forbidden)
    monkeypatch.chdir(tmp_path)


def test_command_outside_a_project_names_the_problem(tmp_path, monkeypatch):
    """No project here and nothing named: say that, and guess at nothing —
    there is no default daemon address any more."""
    _outside_any_project(monkeypatch, tmp_path)
    code, err = _run_cli_with_stderr(["graph", "show"])
    assert code == 1
    assert "no nebo project here" in err
    assert "--workspace" in err and "nebo projects" in err
    assert "Traceback" not in err


def test_status_outside_a_project_names_the_problem(tmp_path, monkeypatch):
    _outside_any_project(monkeypatch, tmp_path)
    out = _run_cli(["status"])
    assert "no nebo project here" in out and "nebo projects" in out
    assert "Nebo daemon is not running." not in out


def test_stop_accepts_the_project_directory(tmp_path):
    ws = _ws(tmp_path)
    proc = _held_registration(ws)
    try:
        out = _run_cli(["stop", "--workspace", str(tmp_path / "proj")])
        assert proc.wait(timeout=5) == -signal.SIGTERM
        assert "Stopped" in out
    finally:
        if proc.poll() is None:
            proc.kill()


def test_serve_already_running_makes_sure_the_printed_url_works(tmp_path, fake_launch):
    """The gateway exits a minute after the last daemon it saw, and a daemon
    may have been started with --no-gateway. The URL we print must be live."""
    ws = _ws(tmp_path)
    reg = register_daemon(ws)
    try:
        out = _run_cli(["serve", "--logdir", ws, "--no-cache"])
    finally:
        reg.release()
    assert fake_launch["gateway"] == [None]
    assert f"UI: http://localhost:7861/p/{_names(ws)[1]}/" in out
    assert fake_launch["uvicorn"] == []


def test_serve_already_running_says_when_the_gateway_is_unavailable(tmp_path, fake_launch):
    fake_launch["gateway_result"] = (False, "port 7861 is in use by another program")
    ws = _ws(tmp_path)
    reg = register_daemon(ws)
    try:
        out = _run_cli(["serve", "--logdir", ws, "--no-cache"])
    finally:
        reg.release()
    assert "already running" in out
    assert "port 7861 is in use" in out and "nebo gateway --port" in out
    assert f"UI: http://localhost:7861/p/" not in out


def test_serve_already_running_respects_no_gateway(tmp_path, fake_launch):
    ws = _ws(tmp_path)
    reg = register_daemon(ws)
    try:
        out = _run_cli(["serve", "--logdir", ws, "--no-cache", "--no-gateway"])
    finally:
        reg.release()
    assert fake_launch["gateway"] == [] and "nebo gateway" in out


def test_background_start_failure_shows_the_daemons_own_error(tmp_path, serve_env, monkeypatch):
    """A real `nebo serve -d` whose daemon dies during startup. Its stderr
    used to go to /dev/null, leaving only "run without -d to see why"."""
    from nebo.core import registry

    ws = _ws(tmp_path)
    key, _ = _names(ws)
    # Both remote modes at once is a startup error raised inside the daemon.
    monkeypatch.setenv("NEBO_REMOTE_EPHEMERAL", "1")
    code, err = _run_cli_with_stderr([
        "serve", "-d", "--logdir", ws, "--no-cache", "--no-gateway",
        "--remote", str(tmp_path / "remote"),
    ])
    log = registry.daemons_dir() / f"{key}.log"
    assert code == 1
    assert "failed to start" in err
    assert "mutually exclusive" in err          # the daemon's actual reason
    assert 'File "' not in err and "Traceback" not in err  # ...not its stack
    assert str(log) in err and log.exists()
    assert registry.lookup(key) is None


# ─── nebo serve --name ───────────────────────────────────────────────────────


def _stored_name(ws: str):
    from nebo.server.workspace import stored_project_name

    return stored_project_name(ws)


def test_serve_name_is_used_and_remembered(tmp_path, fake_launch):
    ws = _ws(tmp_path)
    out = _run_cli(["serve", "--logdir", ws, "--no-cache", "--name", "vision"])
    assert "http://localhost:7861/p/vision/" in out
    assert "project vision" in out
    assert _stored_name(ws) == "vision"
    # Next time, with no flag — e.g. an agent starting the daemon.
    out = _run_cli(["serve", "--logdir", ws, "--no-cache"])
    assert "http://localhost:7861/p/vision/" in out


def test_serve_rejects_an_invalid_name(tmp_path, fake_launch):
    ws = _ws(tmp_path)
    code, err = _run_cli_with_stderr(["serve", "--logdir", ws, "--no-cache", "--name", "My Proj"])
    assert code == 2
    assert "lowercase" in err and "'My Proj'" in err
    assert _stored_name(ws) is None and fake_launch["uvicorn"] == []


def test_serve_refuses_a_name_another_project_is_using(tmp_path, fake_launch):
    from nebo.core.registry import Entry, Registration

    other = _ws(tmp_path / "other")
    reg = Registration.acquire(Entry(
        key=_names(other)[0], name="vision", workspace=other, pid=os.getpid(), port=9001,
    ))
    ws = _ws(tmp_path / "mine")
    try:
        code, err = _run_cli_with_stderr(["serve", "--logdir", ws, "--no-cache", "--name", "vision"])
    finally:
        reg.release()
    assert code == 2
    assert "'vision' is already used" in err and other in err
    assert _stored_name(ws) is None, "a refused name must not be remembered"
    assert fake_launch["uvicorn"] == []


def test_serve_refuses_to_start_when_its_remembered_name_is_taken(tmp_path, fake_launch):
    from nebo.core.registry import Entry, Registration
    from nebo.server.workspace import set_project_name

    ws = _ws(tmp_path / "mine")
    set_project_name(ws, "vision")
    other = _ws(tmp_path / "other")
    reg = Registration.acquire(Entry(
        key=_names(other)[0], name="vision", workspace=other, pid=os.getpid(), port=9001,
    ))
    try:
        code, err = _run_cli_with_stderr(["serve", "--logdir", ws, "--no-cache"])
    finally:
        reg.release()
    assert code == 2 and "'vision' is already used" in err and "--name" in err
    assert fake_launch["uvicorn"] == []


def test_serve_name_on_a_running_daemon_asks_for_a_restart(tmp_path, fake_launch):
    """The running daemon is registered — and routed — under its old name;
    a rename can only take effect on the next start."""
    ws = _ws(tmp_path)
    reg = register_daemon(ws)
    old = _names(ws)[1]
    try:
        code, err = _run_cli_with_stderr(["serve", "--logdir", ws, "--no-cache", "--name", "vision"])
    finally:
        reg.release()
    assert code == 2
    assert old in err and "nebo stop" in err and "--name vision" in err
    assert _stored_name(ws) is None


def test_serve_with_the_name_it_already_has_is_just_already_running(tmp_path, fake_launch):
    from nebo.server.workspace import set_project_name

    ws = _ws(tmp_path)
    set_project_name(ws, "vision")
    reg = register_daemon(ws)
    try:
        out = _run_cli(["serve", "--logdir", ws, "--no-cache", "--name", "vision"])
    finally:
        reg.release()
    assert "already running" in out and "/p/vision/" in out


def test_serve_name_is_refused_for_a_bucket_workspace(fake_launch):
    code, err = _run_cli_with_stderr(
        ["serve", "--logdir", "hf://buckets/acme/runs", "--no-cache", "--name", "vision"]
    )
    assert code == 2 and "read-only" in err
    assert fake_launch["uvicorn"] == []


@pytest.mark.parametrize("host, warned", [("0.0.0.0", True), ("localhost", False), ("127.0.0.1", False)])
def test_gateway_says_what_it_serves_beyond_loopback(monkeypatch, capsys, host, warned):
    from nebo.server import gateway

    monkeypatch.setattr(gateway, "run", lambda host, port: 0)
    monkeypatch.setattr(sys, "argv", ["nebo", "gateway", "--host", host, "--port", "17999"])
    with pytest.raises(SystemExit) as exit_info:
        main()
    assert exit_info.value.code == 0
    assert ("only projects that have an API token" in capsys.readouterr().out) is warned


@pytest.mark.parametrize("host, token, served", [
    ("100.64.0.7", None, False),        # beyond this machine, no token: refused there
    ("100.64.0.7", "nb_t", True),
    ("localhost", None, True),
])
def test_serve_says_when_the_gateway_will_not_serve_the_project(
    tmp_path, fake_launch, monkeypatch, host, token, served
):
    """The gateway serves a project with no token on loopback only, so the
    `UI:` line must not hand out a link that answers 403."""
    from nebo.core import registry

    monkeypatch.delenv("NEBO_API_TOKEN", raising=False)
    lock = registry.GatewayLock.acquire()
    try:
        lock.publish(host, 7861)
        argv = ["serve", "--logdir", _ws(tmp_path), "--no-cache"]
        out = _run_cli(argv + (["--api-token", token] if token else []))
    finally:
        lock.release()  # (serve_env puts back the token cmd_serve exported)
    ui = next(line for line in out.splitlines() if line.strip().startswith("UI:"))
    assert ("--api-token <token>" not in out) is served
    assert ("not served" not in ui) is served
    if served:
        assert ui.strip().startswith(f"UI: http://{host}:7861/p/")
