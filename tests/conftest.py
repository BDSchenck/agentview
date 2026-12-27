"""Shared fixtures. Everything is synthetic and lives under pytest's tmp_path."""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import tempfile
from collections.abc import Iterator, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from rich.console import Console, RenderableType

from agentview.demo.world import _remove_tree
from agentview.model import Agent, SessionRecord, Snapshot, Today, Worktree
from agentview.paths import project_slug

if TYPE_CHECKING:
    from rig import Rig

NOW = datetime(2026, 1, 15, 12, 0, 0, tzinfo=timezone.utc)
ESC = "\x1b[2J\x1b]0;pwned\x07"  # what no program may get onto the terminal


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


@pytest.fixture
def claude_home(tmp_path: Path) -> Path:
    home = tmp_path / "claude"
    (home / "sessions").mkdir(parents=True)
    (home / "projects").mkdir()
    return home


def write_session(home: Path, filename: str, **fields: Any) -> Path:
    payload = {
        "pid": os.getpid(),
        "sessionId": "00000000-0000-4000-8000-000000000001",
        "cwd": str(home.parent),
        "kind": "interactive",
        "status": "busy",
        "updatedAt": ms(NOW),
        "statusUpdatedAt": ms(NOW),
    }
    payload.update(fields)
    path = home / "sessions" / filename
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def transcript_path(home: Path, cwd: str, session_id: str) -> Path:
    path = home / "projects" / project_slug(cwd) / f"{session_id}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def write_jsonl(path: Path, records: list[dict[str, Any]], mode: str = "w") -> None:
    with path.open(mode, encoding="utf-8", newline="\n") as fh:
        for record in records:
            fh.write(json.dumps(record) + "\n")


def user_prompt(text: str, at: datetime = NOW, **extra: Any) -> dict[str, Any]:
    record = {
        "type": "user",
        "timestamp": iso(at),
        "message": {"role": "user", "content": text},
        "origin": {"kind": "human"},
    }
    record.update(extra)
    return record


def tool_use(
    name: str,
    tool_input: dict[str, Any],
    at: datetime = NOW,
    *,
    tool_id: str = "toolu_1",
    msg_id: str = "msg_1",
    cwd: str | None = None,
    usage: dict[str, int] | None = None,
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "type": "assistant",
        "timestamp": iso(at),
        "message": {
            "id": msg_id,
            "role": "assistant",
            "content": [{"type": "tool_use", "id": tool_id, "name": name, "input": tool_input}],
            "usage": usage
            or {
                "input_tokens": 10,
                "cache_creation_input_tokens": 20,
                "cache_read_input_tokens": 30,
                "output_tokens": 5,
            },
        },
    }
    if cwd:
        record["cwd"] = cwd
    return record


def tool_result(at: datetime = NOW, tool_id: str = "toolu_1") -> dict[str, Any]:
    return {
        "type": "user",
        "timestamp": iso(at),
        "message": {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": tool_id, "content": "ok"}],
        },
    }


# --------------------------------------------------------------------------- the model


def make_session(cwd: str, session_id: str) -> SessionRecord:
    """A live, busy session as the registry has it."""
    return SessionRecord(
        session_id=session_id,
        pid=1,
        cwd=Path(cwd),
        cwd_raw=cwd,
        name=None,
        kind="interactive",
        raw_status="busy",
        waiting_for=None,
        started_at=None,
        updated_at=None,
        status_updated_at=None,
        liveness="alive",
    )


def make_agent(**fields: Any) -> Agent:
    values = dict(
        id="a",
        pid=1,
        name="api",
        color="blue",
        kind="interactive",
        liveness="alive",
        status="busy",
        status_text="editing",
        status_since=None,
        waiting_for=None,
        cwd=Path("/r/api"),
        repo_id=None,
        worktree_id=None,
        latest_prompt=None,
        latest_prompt_at=None,
        last_activity_at=None,
        started_at=None,
        subagents=(),
    )
    return Agent(**{**values, **fields})


def make_worktree(name: str, **fields: Any) -> Worktree:
    values = dict(
        id=f"/r/{name}",
        repo_id="/r/.git",
        path=Path(f"/r/{name}"),
        label=name,
        branch=f"feat/{name}",
        head_sha="abcdef1234567",
        is_main=False,
        is_bare=False,
        is_detached=False,
        is_prunable=False,
        ahead=2,
        behind=1,
        added=8,
        deleted=1,
        changed=1,
        untracked=0,
        last_commit_at=NOW,
        agent_ids=(),
        shared=False,
        stale=False,
    )
    return Worktree(**{**values, **fields})


def make_snapshot(agents: Sequence[Agent] = (), **fields: Any) -> Snapshot:
    values = dict(
        schema_version=1,
        generated_at=NOW,
        demo=False,
        agents=tuple(agents),
        activity=(),
        repos=(),
        today=Today(NOW.date(), len(agents), 0, 0, 0),
        notices=(),
    )
    return Snapshot(**{**values, **fields})


def plain(renderable: RenderableType, width: int) -> str:
    """What a terminal without colours shows. Any escape in it can only have come from the data."""
    console = Console(width=width, record=True, file=io.StringIO(), color_system=None)
    console.print(renderable)
    return console.export_text()


# --------------------------------------------------------------------------- git helpers

GIT_ENV = {
    "GIT_AUTHOR_NAME": "Test Author",
    "GIT_AUTHOR_EMAIL": "test@example.invalid",
    "GIT_COMMITTER_NAME": "Test Author",
    "GIT_COMMITTER_EMAIL": "test@example.invalid",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_TERMINAL_PROMPT": "0",
}


@pytest.fixture
def git_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR"):
        monkeypatch.delenv(key, raising=False)
    for key, value in GIT_ENV.items():
        monkeypatch.setenv(key, value)
    yield


def git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-c", "core.autocrlf=false", "-c", "commit.gpgsign=false", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def commit_file(repo: Path, name: str, content: str, message: str) -> str:
    target = repo / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(content.encode("utf-8"))
    git(repo, "add", name)
    git(repo, "commit", "-q", "-m", message)
    return git(repo, "rev-parse", "HEAD")


def init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-q", "-b", "main")
    commit_file(path, "README.md", "hello\n", "initial")
    return path


@pytest.fixture(autouse=True)
def _no_real_codex_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A test must never read the user's own Codex sessions."""
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "no-codex"))


@pytest.fixture(autouse=True)
def _no_real_claude_list(monkeypatch: pytest.MonkeyPatch) -> None:
    """The readout must never ask the real ``claude`` for its agents during a test."""
    from agentview.sources import jobs

    monkeypatch.setattr(jobs, "find_claude", lambda: None)


@pytest.fixture(autouse=True)
def _no_real_gh(monkeypatch: pytest.MonkeyPatch) -> None:
    """No test may ask GitHub anything."""
    from agentview.sources import github

    monkeypatch.setattr(github, "find_gh", lambda: None)


@pytest.fixture(autouse=True)
def history_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Tests must never write to the user's own history."""
    from agentview import history

    path = tmp_path / "history" / "test.jsonl"
    monkeypatch.setattr(history, "history_file", lambda claude_home: path)
    return path


@pytest.fixture(autouse=True)
def notes_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Tests must never read the user's own notes, or change their mode."""
    from agentview import notes

    path = tmp_path / "now.md"
    monkeypatch.setattr(notes, "notes_file", lambda: path)
    return path


@pytest.fixture
def rig(git_env: None) -> Iterator[Rig]:
    from rig import Rig

    # A short root: transcript paths under pytest's deep tmp_path exceed Windows MAX_PATH.
    root = Path(tempfile.mkdtemp(prefix="av-")).resolve()
    try:
        yield Rig(root)
    finally:
        _remove_tree(root)


@pytest.fixture
def cli_rig(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> Rig:
    """The command line wired to the rig's fake claude."""
    from agentview import commands, lifecycle

    monkeypatch.setattr(lifecycle.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(commands, "claude_home", lambda: rig.home)
    monkeypatch.setattr(commands, "ManagedStore", lambda directory: rig.store)
    monkeypatch.setattr(lifecycle, "ClaudeClient", lambda executable: rig.claude)
    monkeypatch.delenv("AGENTVIEW_ASK_PERMISSIONS", raising=False)
    return rig
