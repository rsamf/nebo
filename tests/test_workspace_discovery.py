"""Workspace identity and cwd discovery (nebo/server/workspace.py)."""

from __future__ import annotations

from pathlib import Path

import pytest

from nebo.server.cache import resolve_cache_path
from nebo.server.workspace import (
    find_workspace,
    normalize_workspace,
    project_name,
    resolve_workspace,
    workspace_key,
)


@pytest.fixture(autouse=True)
def _discovery_on(monkeypatch, tmp_path):
    monkeypatch.delenv("NEBO_NO_DISCOVERY", raising=False)
    monkeypatch.delenv("NEBO_WORKSPACE", raising=False)
    monkeypatch.delenv("NEBO_DAEMONS_DIR", raising=False)
    # Keep the real ~/.nebo out of every walk-up.
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    return home


def _project(root: Path, name: str) -> Path:
    proj = root / name
    (proj / ".nebo").mkdir(parents=True)
    return proj


def test_key_matches_cache_path(tmp_path):
    logdir = tmp_path / "proj" / ".nebo"
    key = workspace_key(logdir)
    assert len(key) == 16
    assert resolve_cache_path(logdir).name == f"{key}.db"


def test_key_is_stable_across_spellings(tmp_path, monkeypatch):
    proj = _project(tmp_path, "proj")
    monkeypatch.chdir(proj)
    assert workspace_key(".nebo") == workspace_key(proj / ".nebo")


def test_finds_nearest_ancestor(tmp_path):
    proj = _project(tmp_path, "proj")
    deep = proj / "src" / "pkg"
    deep.mkdir(parents=True)
    assert find_workspace(deep) == normalize_workspace(proj / ".nebo")


def test_defaults_to_cwd(tmp_path, monkeypatch):
    proj = _project(tmp_path, "proj")
    monkeypatch.chdir(proj)
    assert find_workspace() == normalize_workspace(proj / ".nebo")


def test_nested_workspace_wins(tmp_path):
    outer = _project(tmp_path, "outer")
    inner = _project(outer, "inner")
    assert find_workspace(inner) == normalize_workspace(inner / ".nebo")
    assert find_workspace(outer) == normalize_workspace(outer / ".nebo")


def test_none_when_no_ancestor_has_one(tmp_path):
    plain = tmp_path / "plain" / "sub"
    plain.mkdir(parents=True)
    assert find_workspace(plain) is None


def test_a_file_named_dot_nebo_is_not_a_workspace(tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / ".nebo").write_text("not a directory")
    assert find_workspace(proj) is None


def test_home_state_dir_is_not_a_workspace(_discovery_on):
    home = _discovery_on
    (home / ".nebo" / "cache").mkdir(parents=True)
    sub = home / "code" / "thing"
    sub.mkdir(parents=True)
    assert find_workspace(sub) is None
    assert find_workspace(home) is None


def test_daemons_dir_parent_is_not_a_workspace(tmp_path, monkeypatch):
    state = tmp_path / "sandbox" / ".nebo"
    (state / "daemons").mkdir(parents=True)
    monkeypatch.setenv("NEBO_DAEMONS_DIR", str(state / "daemons"))
    sub = tmp_path / "sandbox" / "work"
    sub.mkdir()
    assert find_workspace(sub) is None


def test_no_discovery_env(tmp_path, monkeypatch):
    proj = _project(tmp_path, "proj")
    monkeypatch.setenv("NEBO_NO_DISCOVERY", "1")
    assert find_workspace(proj) is None


def test_resolve_order_explicit_env_cwd(tmp_path, monkeypatch):
    a = _project(tmp_path, "a")
    b = _project(tmp_path, "b")
    c = _project(tmp_path, "c")
    monkeypatch.chdir(c)
    assert resolve_workspace() == normalize_workspace(c / ".nebo")
    monkeypatch.setenv("NEBO_WORKSPACE", str(b / ".nebo"))
    assert resolve_workspace() == normalize_workspace(b / ".nebo")
    assert resolve_workspace(str(a / ".nebo")) == normalize_workspace(a / ".nebo")


def test_resolve_env_survives_no_discovery(tmp_path, monkeypatch):
    b = _project(tmp_path, "b")
    monkeypatch.setenv("NEBO_NO_DISCOVERY", "1")
    assert resolve_workspace() is None
    monkeypatch.setenv("NEBO_WORKSPACE", str(b / ".nebo"))
    assert resolve_workspace() == normalize_workspace(b / ".nebo")


def test_resolve_normalizes_hf():
    assert resolve_workspace("hf://buckets/acme/runs/") == "hf://buckets/acme/runs"


def test_project_name_local():
    assert project_name("/x/My Proj/.nebo", "abcd1234ef567890") == "my-proj-abcd"


def test_project_name_non_dotnebo_dir():
    assert project_name("/data/runs", "0123456789abcdef") == "runs-0123"


def test_project_name_hf():
    assert project_name("hf://buckets/acme/nebo-runs/sub", "fedc000000000000") == "nebo-runs-fedc"


def test_project_name_empty_slug_falls_back():
    assert project_name("/.nebo", "aaaa000000000000") == "nebo-aaaa"
    assert project_name("/x/!!!/.nebo", "bbbb000000000000") == "nebo-bbbb"


def test_project_name_is_capped():
    name = project_name("/x/" + "a" * 80 + "/.nebo", "cccc000000000000")
    assert name == "a" * 32 + "-cccc"


def test_resolve_expands_tilde_in_what_the_user_typed(tmp_path, monkeypatch):
    """`--workspace=~/proj/.nebo` and NEBO_WORKSPACE in an MCP config never
    pass through a shell, so nothing else would expand the tilde — and
    Path("~/x").resolve() quietly means <cwd>/~/x."""
    monkeypatch.setenv("HOME", str(tmp_path))
    expected = normalize_workspace(tmp_path / "proj" / ".nebo")
    assert resolve_workspace("~/proj/.nebo") == expected
    monkeypatch.setenv("NEBO_WORKSPACE", "~/proj/.nebo")
    assert resolve_workspace() == expected


def test_resolve_leaves_remote_uris_alone(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert resolve_workspace("hf://buckets/acme/~runs") == "hf://buckets/acme/~runs"


def test_served_workspace_prefers_exact_then_nested(tmp_path):
    import os

    from nebo.core.registry import Entry, Registration
    from nebo.server.workspace import served_workspace

    proj = _project(tmp_path, "proj")
    ws = normalize_workspace(proj / ".nebo")
    # Nothing running: a project dir still reports its real workspace.
    assert served_workspace(str(proj)) == (ws, None)
    assert served_workspace(ws) == (ws, None)
    plain = tmp_path / "plain"
    plain.mkdir()
    assert served_workspace(str(plain)) == (str(plain), None)
    reg = Registration.acquire(Entry(
        key=workspace_key(ws), name="p", workspace=ws, pid=os.getpid(), port=9001,
    ))
    try:
        found_ws, entry = served_workspace(str(proj))
        assert found_ws == ws and entry.port == 9001
    finally:
        reg.release()
