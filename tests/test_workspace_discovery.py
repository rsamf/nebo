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


def _suffix(workspace: str) -> str:
    return workspace_key(workspace)[:4]


def test_project_name_local():
    ws = "/x/My Proj/.nebo"
    assert project_name(ws) == f"my-proj-{_suffix(ws)}"


def test_project_name_non_dotnebo_dir():
    assert project_name("/data/runs") == f"runs-{_suffix('/data/runs')}"


def test_project_name_hf():
    ws = "hf://buckets/acme/nebo-runs/sub"
    assert project_name(ws) == f"nebo-runs-{_suffix(ws)}"


def test_project_name_empty_slug_falls_back():
    assert project_name("/.nebo") == f"nebo-{_suffix('/.nebo')}"
    assert project_name("/x/!!!/.nebo") == f"nebo-{_suffix('/x/!!!/.nebo')}"


def test_project_name_is_capped():
    ws = "/x/" + "a" * 80 + "/.nebo"
    assert project_name(ws) == "a" * 32 + f"-{_suffix(ws)}"


def test_same_named_projects_get_different_names():
    assert project_name("/a/proj/.nebo") != project_name("/b/proj/.nebo")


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


# ─── A project can be given a name, remembered in its workspace ─────────────

import json

from nebo.server.workspace import (
    WorkspaceError,
    set_project_name,
    stored_project_name,
    valid_project_name,
)


def test_a_set_name_replaces_the_derived_one_and_is_remembered(tmp_path):
    proj = _project(tmp_path, "My Proj")
    ws = normalize_workspace(proj / ".nebo")
    assert project_name(ws) == f"my-proj-{_suffix(ws)}"
    set_project_name(ws, "vision")
    assert project_name(ws) == "vision"  # bare: no hash suffix
    assert stored_project_name(ws) == "vision"
    # It lives with the workspace's other curation, outside the disposable
    # cache, so it survives `nebo cache clear` and travels with the project.
    assert json.loads((proj / ".nebo" / "meta" / "project.json").read_text()) == {"name": "vision"}


@pytest.mark.parametrize("name", ["v", "vision", "detr-lr-sweep", "a1", "0x", "a" * 48])
def test_valid_project_names(name):
    assert valid_project_name(name)


@pytest.mark.parametrize(
    "name", ["", "Vision", "my proj", "-lead", "under_score", "a/b", "a.b", "é", "a" * 49, None, 7]
)
def test_invalid_project_names(name, tmp_path):
    assert not valid_project_name(name)
    ws = normalize_workspace(_project(tmp_path, "p") / ".nebo")
    with pytest.raises(ValueError, match="lowercase"):
        set_project_name(ws, name)
    assert stored_project_name(ws) is None


@pytest.mark.parametrize("content", ["not json", "[]", '{"name": "Bad Name"}', '{"name": 7}', "{}"])
def test_a_damaged_or_invalid_stored_name_is_ignored(tmp_path, content):
    proj = _project(tmp_path, "proj")
    ws = normalize_workspace(proj / ".nebo")
    (proj / ".nebo" / "meta").mkdir()
    (proj / ".nebo" / "meta" / "project.json").write_text(content)
    assert stored_project_name(ws) is None
    assert project_name(ws) == f"proj-{_suffix(ws)}"


def test_a_name_cannot_be_remembered_in_a_read_only_archive():
    with pytest.raises(WorkspaceError, match="read-only"):
        set_project_name("hf://buckets/acme/runs", "vision")
    assert stored_project_name("hf://buckets/acme/runs") is None
