"""Starting, resuming and stopping ``codex exec`` runs, against a fake ``codex``."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from agentview import codex
from agentview.codex import CodexClient, CodexError, CodexRun, is_running
from conftest import git, init_repo

SESSION = "01a00000-0000-7000-8000-000000000001"
FAKE = Path(__file__).with_name("fakecodex.py")
pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Codex agents are Linux-only")


class World:
    def __init__(self, tmp_path: Path) -> None:
        self.repo = init_repo(tmp_path / "harbor")
        self.worktree = tmp_path / "harbor-api"
        git(self.repo, "worktree", "add", "-q", "-b", "agentview/api", str(self.worktree))
        self.home = tmp_path / "codex"
        self.runs = tmp_path / "runs"
        self.log = tmp_path / "fake.json"
        self.fake = tmp_path / "codex-bin"
        self.fake.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE}" "$@"\n')
        self.fake.chmod(0o755)
        self.started: list[CodexRun] = []

    def client(self, **kwargs: Any) -> CodexClient:
        env = {**os.environ, "CODEX_HOME": str(self.home), "FAKE_CODEX_LOG": str(self.log)}
        kwargs = {"start_timeout": 20.0, "settle": 0.2, **kwargs}
        return CodexClient(str(self.fake), env=env, runs=self.runs, **kwargs)

    def launch(self, task: str, **kwargs: Any) -> CodexRun:
        run = self.client().launch(self.worktree, task, **kwargs)
        self.started.append(run)
        return run

    def call(self) -> dict[str, Any]:
        data = json.loads(self.log.read_text(encoding="utf-8"))
        assert isinstance(data, dict)
        return data


@pytest.fixture
def world(tmp_path: Path, git_env: None) -> Iterator[World]:
    made = World(tmp_path)
    yield made
    for run in made.started:
        if is_running(run.pid, run.process_start):
            os.kill(run.pid, signal.SIGKILL)


def test_launch(world: World) -> None:
    run = world.launch("slow -- work", model="gpt-5", effort="high")
    assert run.thread_id == SESSION
    assert is_running(run.pid, run.process_start)
    assert os.getsid(run.pid) == run.pid  # detached from this terminal
    call = world.call()
    argv = call["argv"]
    assert argv[:4] == ["exec", "--json", "-C", str(world.worktree)]
    assert argv[4:10] == ["-o", str(run.last_message), "--model", "gpt-5", "--effort", "high"]
    assert argv[-2:] == ["--", "slow -- work"]
    assert 'approval_policy="never"' in argv and 'default_permissions="agentview-worktree"' in argv
    assert call["stdin"] == ""
    assert not [key for key in call["env"] if key.startswith("GIT_")]
    assert call["env"]["XDG_CACHE_HOME"].startswith("/tmp/agentview-cache-")
    assert run.directory.stat().st_mode & 0o777 == 0o700
    assert all(p.stat().st_mode & 0o777 == 0o600 for p in run.directory.iterdir())


def test_a_quick_run_is_a_launch_too(world: World) -> None:
    run = world.launch("quick")
    deadline = time.monotonic() + 10
    while is_running(run.pid, run.process_start) and time.monotonic() < deadline:
        time.sleep(0.02)
    assert run.process_start is not None  # known even though it has ended
    assert run.last_message.read_text(encoding="utf-8") == "All done."


def test_a_model_that_takes_its_time(world: World) -> None:
    assert world.launch("quiet").thread_id == SESSION


def test_bypass_is_explicit(world: World) -> None:
    world.launch("quick", permissions="bypass")
    call = world.call()
    assert "--dangerously-bypass-approvals-and-sandbox" in call["argv"]
    assert "-c" not in call["argv"]


def test_the_permission_profile(world: World) -> None:
    tomllib = pytest.importorskip("tomllib")  # Python 3.11+
    common = world.repo / ".git"
    own = common / "worktrees" / "harbor-api"
    profile = tomllib.loads(f"p={codex.permission_profile(own, common)}")["p"]
    assert profile == {
        "extends": ":workspace",
        "network": {"enabled": True},
        "filesystem": {
            str(common): "write",
            **{
                str(common / name): "read"
                for name in ("config", "config.worktree", "hooks", "HEAD", "index", "worktrees")
            },
            str(own): "write",
            str(own / "config.worktree"): "read",
            str(own / "commondir"): "read",
            str(own / "gitdir"): "read",
        },
    }


@pytest.mark.parametrize(
    ("task", "code", "text"),
    [
        ("signed out", "codex_signed_out", "not signed in to Codex."),
        ("limit", "codex_usage_limit", "Codex usage limit reached."),
    ],
)
def test_failures_are_named(world: World, task: str, code: str, text: str) -> None:
    with pytest.raises(CodexError) as caught:
        world.launch(task)
    assert (caught.value.code, str(caught.value)) == (code, text)


def test_a_run_that_never_starts_is_ended(world: World) -> None:
    with pytest.raises(CodexError) as caught:
        world.client(start_timeout=1.0).launch(world.worktree, "silent")
    assert caught.value.code == "launch_timeout"
    listed = subprocess.run(["ps", "-eo", "args"], capture_output=True, text=True, check=True)
    assert str(world.runs) not in listed.stdout


def test_no_codex(world: World) -> None:
    world.fake.unlink()
    with pytest.raises(CodexError) as caught:
        world.launch("quick")
    assert caught.value.code == "codex_unavailable"


def test_bad_arguments_start_nothing(world: World) -> None:
    for task, kwargs in (("-x", {}), ("ok", {"model": "-m"}), ("ok", {"effort": "huge"})):
        with pytest.raises(CodexError) as caught:
            world.launch(task, **kwargs)
        assert caught.value.code == "invalid_argument"
    for place in (world.repo, world.worktree.parent):  # a main checkout, and no repository
        with pytest.raises(CodexError) as caught:
            world.client().launch(place, "quick")
        assert caught.value.code == "not_a_worktree"
    assert not world.log.exists()


def test_resume(world: World) -> None:
    run = world.client().resume(SESSION, world.worktree, "slow again")
    world.started.append(run)
    assert world.call()["argv"][-4:] == ["resume", SESSION, "--", "slow again"]
    other = SESSION[:-1] + "2"
    with pytest.raises(CodexError) as caught:  # Codex opened another one
        world.client().resume(other, world.worktree, "slow")
    assert caught.value.code == "launch_unconfirmed"


def test_a_running_session_is_not_resumed(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(codex.WriterLocks, "state", lambda self, thread_id: ("alive", 1))
    with pytest.raises(CodexError) as caught:
        world.client().resume(SESSION, world.worktree, "more")
    assert caught.value.code == "agent_busy"
    assert not world.log.exists()


def test_running_means_the_saved_process(world: World) -> None:
    run = world.launch("slow")
    assert run.process_start is not None
    assert is_running(run.pid, run.process_start)
    assert not is_running(run.pid, "another time")
    assert not is_running(run.pid, None)


def test_an_interrupted_launch_ends_the_run(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    spawned: list[subprocess.Popen[bytes]] = []
    client = world.client()
    spawn = client._spawn

    def remember(*args: Any) -> subprocess.Popen[bytes]:
        spawned.append(spawn(*args))
        return spawned[-1]

    def interrupted(*args: Any) -> str:
        raise KeyboardInterrupt

    monkeypatch.setattr(client, "_spawn", remember)
    monkeypatch.setattr(client, "_wait_started", interrupted)
    with pytest.raises(KeyboardInterrupt):
        client.launch(world.worktree, "slow")
    assert spawned[0].poll() is not None
