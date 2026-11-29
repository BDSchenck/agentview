from __future__ import annotations

import os
from pathlib import Path

from agentview.paths import (
    claude_home,
    configured_roots,
    is_within,
    normalize_path,
    project_slug,
    sanitize_display,
)


def test_claude_home_prefers_env(tmp_path: Path) -> None:
    assert claude_home({"CLAUDE_CONFIG_DIR": str(tmp_path)}, Path("/home/x")) == tmp_path
    assert claude_home({}, tmp_path) == tmp_path / ".claude"
    assert claude_home({"CLAUDE_CONFIG_DIR": "  "}, tmp_path) == tmp_path / ".claude"


def test_roots_cli_replaces_env(tmp_path: Path) -> None:
    env = {"AGENTVIEW_ROOTS": os.pathsep.join([str(tmp_path / "a"), str(tmp_path / "b")])}
    assert configured_roots([], env, tmp_path) == (tmp_path / "a", tmp_path / "b")
    assert configured_roots(["c"], env, tmp_path) == (tmp_path / "c",)
    assert configured_roots([], {}, tmp_path) == ()


def test_windows_normalisation() -> None:
    assert normalize_path("C:\\Work\\App\\", windows=True) == "c:/work/app"
    assert normalize_path("c:/work/app/../app/src", windows=True) == "c:/work/app/src"
    assert normalize_path("C:\\", windows=True) == "c:/"
    assert normalize_path("\\\\server\\share\\x", windows=True) == "//server/share/x"


def test_posix_normalisation() -> None:
    assert normalize_path("/work/app/", windows=False) == "/work/app"
    assert normalize_path("/work/./app/../app", windows=False) == "/work/app"
    assert normalize_path("/Work/App", windows=False) == "/Work/App"  # case-sensitive


def test_is_within_uses_components() -> None:
    assert is_within("C:/work/app/src", "c:\\WORK\\app", windows=True)
    assert is_within("C:/work/app", "C:/work/app", windows=True)
    assert not is_within("C:/work/app-old", "C:/work/app", windows=True)
    assert not is_within("/work/app-old/x", "/work/app", windows=False)
    assert is_within("/anything", "/", windows=False)


def test_is_within_real_paths(tmp_path: Path) -> None:
    inner = tmp_path / "repo" / "src"
    inner.mkdir(parents=True)
    assert is_within(inner, tmp_path / "repo")
    assert not is_within(tmp_path / "repo2", tmp_path / "repo")


def test_project_slug() -> None:
    assert project_slug("C:\\Users\\me\\git\\demo") == "C--Users-me-git-demo"
    assert project_slug("/home/me/my_repo.v2") == "-home-me-my-repo-v2"


def test_sanitize_display() -> None:
    assert sanitize_display("a\nb\tc") == "a b c"
    assert sanitize_display("\x1b[2Jclear\x1b]0;title\x07me") == "clearme"
    assert sanitize_display("x\u202ey") == "xy"
    assert sanitize_display("[bold]markup[/bold]") == "[bold]markup[/bold]"
    assert sanitize_display("abcdefghij", limit=5) == "abcd…"
    assert sanitize_display("  héllo  wörld ") == "héllo wörld"
