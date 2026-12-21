"""Tests for nb.show() — the notebook iframe renderable."""

from __future__ import annotations

import os

import pytest

import nebo as nb
from nebo.core import registry
from nebo.core.registry import Entry, GatewayLock, Registration
from nebo.core.state import SessionState, get_state
from nebo.core.uri import Mode
from nebo.server.workspace import normalize_workspace, project_name, workspace_key


def _reset() -> None:
    SessionState.reset_singleton()


def _workspace(tmp_path) -> str:
    d = tmp_path / "proj" / ".nebo"
    d.mkdir(parents=True, exist_ok=True)
    return normalize_workspace(d)


def _register(ws: str, *, socket: bool = False, port: int | None = None) -> Registration:
    """Stand in for a daemon serving `ws`."""
    key = workspace_key(ws)
    return Registration.acquire(Entry(
        key=key, name=project_name(ws, key), workspace=ws, pid=os.getpid(),
        socket=str(registry.socket_path(key)) if socket else None, port=port,
    ))


def _log_to(ws: str) -> None:
    """As if nb.init(uri=<ws>) had run in file mode."""
    state = get_state()
    state._pending_mode = Mode.FILE
    state._pending_dest = ws


@pytest.fixture
def served(tmp_path):
    """A file-mode session whose workspace has a (direct-mode) daemon on
    port 9999 — the common "it just works" setup for the URL-shape tests."""
    _reset()
    ws = _workspace(tmp_path)
    reg = _register(ws, port=9999)
    _log_to(ws)
    yield ws
    reg.release()
    _reset()


@pytest.mark.usefixtures("served")
class TestShow:

    def test_no_active_run_returns_hint(self) -> None:
        handle = nb.show()
        assert handle.url is None
        html = handle._repr_html_()
        assert "No active run" in html
        # Doesn't render an iframe.
        assert "<iframe" not in html

    def test_default_url_is_run_view(self) -> None:
        state = get_state()
        state._active_run_id = "abc123"
        handle = nb.show()
        assert handle.url is not None
        # Bare `?run=...` is the full-run dashboard; no extra slice flags.
        assert "run=abc123" in handle.url
        assert "view=" not in handle.url
        assert "<iframe" in handle._repr_html_()

    def test_node_alone_is_node_detail(self) -> None:
        state = get_state()
        state._active_run_id = "r1"
        handle = nb.show(node="train")
        assert "run=r1" in handle.url
        assert "node=train" in handle.url

    def test_single_metric(self) -> None:
        state = get_state()
        state._active_run_id = "r1"
        handle = nb.show(node="train", metric="loss")
        assert "run=r1" in handle.url
        assert "node=train" in handle.url
        assert "metric=loss" in handle.url

    def test_metrics_gallery(self) -> None:
        state = get_state()
        state._active_run_id = "r1"
        handle = nb.show(metric=True)
        assert "run=r1" in handle.url
        assert "metrics" in handle.url
        # Gallery emits the bare flag, not metric=
        assert "metric=" not in handle.url

    def test_dag_flag(self) -> None:
        state = get_state()
        state._active_run_id = "r1"
        handle = nb.show(dag=True)
        assert "dag" in handle.url

    def test_text_flag_with_node_filter(self) -> None:
        state = get_state()
        state._active_run_id = "r1"
        handle = nb.show(node="train", text=True)
        # True emits the bare flag, not text=
        assert "text" in handle.url
        assert "text=" not in handle.url
        assert "node=train" in handle.url

    def test_image_and_audio_singular(self) -> None:
        state = get_state()
        state._active_run_id = "r1"
        h_img = nb.show(image="hero.png")
        assert "image=hero.png" in h_img.url
        h_aud = nb.show(audio="bell.wav")
        assert "audio=bell.wav" in h_aud.url

    def test_at_most_one_slice(self) -> None:
        state = get_state()
        state._active_run_id = "r1"
        with pytest.raises(ValueError):
            nb.show(metric=True, text=True)

    def test_explicit_run_overrides_active(self) -> None:
        state = get_state()
        state._active_run_id = "active"
        handle = nb.show(run="other")
        assert "run=other" in handle.url

    def test_iframe_dimensions(self) -> None:
        state = get_state()
        state._active_run_id = "r1"
        handle = nb.show(width=800, height=400)
        html = handle._repr_html_()
        assert 'width="800px"' in html
        assert 'height="400px"' in html

    def test_url_points_at_the_workspaces_daemon(self) -> None:
        get_state()._active_run_id = "r1"
        assert nb.show().url == "http://localhost:9999/?run=r1"

    def test_names_are_percent_encoded_but_stay_readable(self) -> None:
        """A stream name is free text; `&` or `#` in one must not cut the
        URL short. `/` is how streams nest and stays as is."""
        get_state()._active_run_id = "r1"
        assert nb.show(metric="train/loss").url.endswith("?run=r1&metric=train/loss")
        assert nb.show(metric="a b&c#d").url.endswith("?run=r1&metric=a%20b%26c%23d")
        assert nb.show(node="pkg.mod.step", text="notes & todo").url.endswith(
            "?run=r1&node=pkg.mod.step&text=notes%20%26%20todo"
        )


class TestWhereTheUiLives:
    """nb.show() used to embed http://localhost:7861/ unconditionally. That
    port is now the gateway's project list, and a daemon may be on a socket
    (reached through the gateway), on its own port, or remote."""

    def setup_method(self) -> None:
        _reset()

    def teardown_method(self) -> None:
        _reset()

    def test_socket_daemon_is_embedded_through_the_gateway(self, tmp_path) -> None:
        ws = _workspace(tmp_path)
        reg = _register(ws, socket=True)
        gateway = GatewayLock.acquire()
        gateway.publish("localhost", 17861)
        try:
            _log_to(ws)
            get_state()._active_run_id = "r1"
            name = project_name(ws, workspace_key(ws))
            assert nb.show().url == f"http://localhost:17861/p/{name}/?run=r1"
        finally:
            gateway.release()
            reg.release()

    def test_socket_daemon_without_a_gateway_says_how_to_get_one(self, tmp_path) -> None:
        ws = _workspace(tmp_path)
        reg = _register(ws, socket=True)
        try:
            _log_to(ws)
            get_state()._active_run_id = "r1"
            handle = nb.show()
        finally:
            reg.release()
        assert handle.url is None
        assert "nebo gateway" in handle.hint
        assert "<iframe" not in handle._repr_html_()

    def test_no_daemon_names_the_workspace_and_the_fix(self, tmp_path) -> None:
        ws = _workspace(tmp_path)
        _log_to(ws)
        get_state()._active_run_id = "r1"
        handle = nb.show()
        assert handle.url is None
        assert ws in handle.hint and "nebo serve" in handle.hint
        assert "<iframe" not in handle._repr_html_()

    def test_relative_file_uri_is_resolved(self, tmp_path, monkeypatch) -> None:
        ws = _workspace(tmp_path)
        reg = _register(ws, port=9001)
        try:
            monkeypatch.chdir(tmp_path / "proj")
            _log_to(".nebo/")  # nb.init()'s default
            get_state()._active_run_id = "r1"
            assert nb.show().url == "http://localhost:9001/?run=r1"
        finally:
            reg.release()

    def test_the_open_run_files_directory_wins_over_the_cwd(self, tmp_path, monkeypatch) -> None:
        """A notebook may chdir after the run started; the run's own file
        says which workspace it is in."""
        from pathlib import Path

        ws = _workspace(tmp_path)
        reg = _register(ws, port=9002)

        class FileTransportStandIn:
            logdir = Path(ws)

        try:
            state = get_state()
            state._pending_mode = Mode.FILE
            state._pending_dest = ".nebo/"
            state._transport = FileTransportStandIn()
            state._active_run_id = "r1"
            monkeypatch.chdir(tmp_path)  # elsewhere now
            assert nb.show().url == "http://localhost:9002/?run=r1"
        finally:
            get_state()._transport = None
            reg.release()

    def test_network_mode_embeds_the_daemon_it_logs_to(self) -> None:
        state = get_state()
        state._pending_mode = Mode.NETWORK
        state._pending_dest = "https://me-runs.hf.space"
        state._active_run_id = "r1"
        assert nb.show(dag=True).url == "https://me-runs.hf.space/?run=r1&dag"

    def test_network_mode_keeps_a_path_prefix(self) -> None:
        state = get_state()
        state._pending_mode = Mode.NETWORK
        state._pending_dest = "http://localhost:7861/p/proj-ab12/"
        state._active_run_id = "r1"
        assert nb.show().url == "http://localhost:7861/p/proj-ab12/?run=r1"

    def test_without_init_the_ambient_workspace_is_used(self, tmp_path, monkeypatch) -> None:
        """nb.show(run=...) in a fresh kernel: look where nb.init() would."""
        ws = _workspace(tmp_path)
        reg = _register(ws, port=9003)
        try:
            monkeypatch.delenv("NEBO_URI", raising=False)
            monkeypatch.chdir(tmp_path / "proj")
            assert nb.show(run="old-run").url == "http://localhost:9003/?run=old-run"
        finally:
            reg.release()

    def test_without_init_nebo_uri_is_honored(self, monkeypatch) -> None:
        monkeypatch.setenv("NEBO_URI", "https://me-runs.hf.space")
        assert nb.show(run="r9").url == "https://me-runs.hf.space/?run=r9"

    def test_state_no_longer_carries_a_port(self) -> None:
        assert not hasattr(get_state(), "port")


def test_show_follows_a_real_file_run_after_chdir(tmp_path, monkeypatch) -> None:
    """End to end with the real FileTransport: nb.init() with the default
    relative uri, log, chdir (as notebooks do), then nb.show()."""
    _reset()
    nb._auto_init_done = False
    ws = _workspace(tmp_path)
    reg = _register(ws, port=9004)
    monkeypatch.delenv("NEBO_NO_STORE", raising=False)
    monkeypatch.delenv("NEBO_URI", raising=False)
    monkeypatch.chdir(tmp_path / "proj")
    try:
        nb.init()
        nb.log_text("notes", "materialize the run")
        run_id = get_state()._active_run_id
        elsewhere = tmp_path / "proj" / "notebooks"
        elsewhere.mkdir()
        monkeypatch.chdir(elsewhere)
        assert nb.show().url == f"http://localhost:9004/?run={run_id}"
    finally:
        transport = get_state()._transport
        if transport is not None:
            transport.close()
        reg.release()
        _reset()
        nb._auto_init_done = False
