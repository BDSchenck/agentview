"""The launcher is tested without ever starting Claude Code or a terminal."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from agentview import manager


def test_view_command_forwards_options() -> None:
    command = manager.view_command("py", [Path("/a b"), Path("/c")], 2.0, True)
    assert command == [
        "py",
        "-m",
        "agentview",
        "--watch",
        "--interval",
        "2.0",
        "--root",
        str(Path("/a b")),
        "--root",
        str(Path("/c")),
        "--all",
    ]


def test_claude_command_bypasses_permissions_unless_asked() -> None:
    brief = Path("/x/AGENTMANAGER.md")
    assert manager.claude_command("claude", brief) == [
        "claude",
        "-n",
        "agentmanager",
        "--dangerously-skip-permissions",
        "--append-system-prompt-file",
        str(brief),
        "/color red",
    ]
    asked = manager.claude_command("claude", brief, ask_permissions=True)
    assert "--dangerously-skip-permissions" not in asked
    assert asked[-3:] == ["--append-system-prompt-file", str(brief), "/color red"]


def test_tmux_preferred_inside_tmux(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(manager.shutil, "which", lambda name: f"/bin/{name}")
    terminal, commands = manager.split_commands({"TMUX": "1", "WT_SESSION": "x"}, tmp_path, ["v"])
    assert terminal == "tmux"
    assert commands == [
        ["/bin/tmux", "split-window", "-h", "-d", "-l", "45%", "-c", str(tmp_path), "v"]
    ]


def test_windows_terminal_split_and_focus(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(manager.shutil, "which", lambda name: f"C:/bin/{name}.exe")
    terminal, commands = manager.split_commands({"WT_SESSION": "x"}, tmp_path, ["py", "a;b"])
    assert terminal == "Windows Terminal"
    assert commands[0][:8] == [
        "C:/bin/wt.exe",
        "-w",
        "0",
        "split-pane",
        "-V",
        "--size",
        "0.45",
        "-d",
    ]
    assert commands[0][-2:] == ["py", "a\\;b"]
    assert commands[1] == ["C:/bin/wt.exe", "-w", "0", "move-focus", "left"]


def test_no_split_terminal(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(manager.shutil, "which", lambda name: None)
    assert manager.split_commands({"TMUX": "1"}, tmp_path, ["v"]) is None


def test_missing_claude(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys) -> None:
    monkeypatch.setattr(manager.shutil, "which", lambda name: None)
    code = manager.launch(
        roots=[], interval=1.0, include_all=False, no_split=False, env={}, cwd=tmp_path
    )
    assert code == manager.EXIT_UNAVAILABLE
    assert "claude" in capsys.readouterr().err


def test_launch_runs_claude_with_brief(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys
) -> None:
    monkeypatch.setattr(
        manager.shutil, "which", lambda name: "claude" if name == "claude" else None
    )
    seen: list[list[str]] = []

    class FakeProcess:
        def __init__(self, command, env=None):
            seen.append(command)
            assert env is not None and manager.ASK_PERMISSIONS_ENV not in env
            brief = Path(command[-2])
            assert brief.read_text(encoding="utf-8").startswith("# agentmanager")

        def wait(self):
            return 7

    monkeypatch.setattr(subprocess, "Popen", FakeProcess)
    code = manager.launch(
        roots=[], interval=1.0, include_all=False, no_split=True, env={}, cwd=tmp_path
    )
    assert code == 7
    assert seen[0][:5] == [
        "claude",
        "-n",
        "agentmanager",
        "--dangerously-skip-permissions",
        "--append-system-prompt-file",
    ]
    assert "agentview --watch" in capsys.readouterr().out


def test_failed_split_falls_back(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys) -> None:
    monkeypatch.setattr(manager.shutil, "which", lambda name: name)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 1))
    monkeypatch.setattr(subprocess, "Popen", lambda command, env=None: _Exits(0))
    code = manager.launch(
        roots=[], interval=1.0, include_all=False, no_split=False, env={"TMUX": "1"}, cwd=tmp_path
    )
    assert code == 0
    out = capsys.readouterr().out
    assert "could not open a tmux pane" in out and "agentview --watch" in out


def test_unsafe_batch_is_refused_before_any_pane(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys
) -> None:
    monkeypatch.setattr(manager.shutil, "which", lambda name: "C:/npm/claude.cmd")

    def forbidden(*args, **kwargs):
        raise AssertionError("nothing may run")

    monkeypatch.setattr(manager, "split_commands", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    monkeypatch.setattr(manager, "claude_command", lambda *a, **k: ["C:/npm/claude.cmd", "a&b"])
    code = manager.launch(
        roots=[], interval=1.0, include_all=False, no_split=False, env={}, cwd=tmp_path
    )
    assert code == manager.EXIT_UNAVAILABLE
    assert "batch file" in capsys.readouterr().err


class _Exits:
    def __init__(self, code: int, interrupts: int = 0) -> None:
        self.code, self.interrupts = code, interrupts

    def wait(self) -> int:
        if self.interrupts:
            self.interrupts -= 1
            raise KeyboardInterrupt
        return self.code

    def kill(self) -> None:
        raise AssertionError("Ctrl+C must never kill Claude Code")


def test_ask_permissions_reaches_the_workers_agentmanager_spawns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """agentview manager --ask-permissions marks agentmanager's environment; every
    `agentview spawn` run from that session inherits it and keeps the prompts too."""
    from agentview import commands, lifecycle

    marked = manager.manager_environment({"PATH": "x"}, ask_permissions=True)
    assert marked[manager.ASK_PERMISSIONS_ENV] == "1"
    assert manager.ASK_PERMISSIONS_ENV not in manager.manager_environment(marked, False)

    seen: dict[str, bool] = {}

    def fake_spawn(*args, ask_permissions: bool, **kwargs):
        seen["ask"] = ask_permissions
        raise SystemExit(0)

    monkeypatch.setattr(commands, "spawn", fake_spawn)
    monkeypatch.setattr(lifecycle.shutil, "which", lambda name: f"/usr/bin/{name}")
    argv = ["api", "--repo", ".", "--base", "main", "--task", "x"]
    for env, expected in (({manager.ASK_PERMISSIONS_ENV: "1"}, True), ({}, False)):
        monkeypatch.delenv(manager.ASK_PERMISSIONS_ENV, raising=False)
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        with pytest.raises(SystemExit):
            commands.main("spawn", argv)
        assert seen["ask"] is expected


def test_ctrl_c_is_left_to_claude_code() -> None:
    assert manager._wait(_Exits(3, interrupts=2)) == 3  # type: ignore[arg-type]


def test_brief_documents_the_managed_workflow() -> None:
    from importlib import resources

    brief = resources.files("agentview").joinpath("AGENTMANAGER.md").read_text(encoding="utf-8")
    assert "agentview --json --brief" in brief and "agentview log --since" in brief
    assert "--task-file - --json <<'END_TASK'" in brief and "git -C WORKTREE" in brief
    assert "agentview spawn NAME --repo PATH --base BRANCH --task" in brief
    assert "agentview close NAME_OR_SESSION_ID --repo PATH --merged-into BRANCH" in brief
    assert "claude attach" in brief
    assert "Never close agentmanager" in brief
    for taught in ("ListAgents", "SendMessage", "ToolSearch", "notify_when_idle: true"):
        assert taught in brief
    assert "--model NAME" in brief and "--effort LEVEL" in brief
    for taught in ("--agent codex", "--no-sandbox", "agentview wait NAME", "agentview send NAME"):
        assert taught in brief
    assert "Do not invent one" not in brief  # it used to say that there is no messaging
    # The brief must not suggest the shortcuts close is designed to refuse.
    for forbidden in ("--force", "branch -D", "reset --hard", "--discard-unpushed"):
        assert forbidden not in brief


@pytest.mark.parametrize("ask", [True, False])
def test_the_permission_choice_travels_from_the_manager_to_the_worker(
    monkeypatch: pytest.MonkeyPatch, tmp_path, ask: bool
) -> None:
    """The environment manager.launch gives Claude Code decides the worker's command line."""
    from types import SimpleNamespace

    from agentview import commands as command_line
    from agentview import lifecycle

    given: dict[str, str] = {}

    def popen(command, env):  # type: ignore[no-untyped-def]
        given.update(env)
        return SimpleNamespace(wait=lambda: 0)

    monkeypatch.setattr(manager.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(manager, "_open_view", lambda *args: None)
    monkeypatch.setattr(manager.subprocess, "Popen", popen)
    manager.launch(
        roots=(),
        interval=1.0,
        include_all=False,
        no_split=True,
        env={"PATH": "x"},
        cwd=tmp_path,
        ask_permissions=ask,
    )
    monkeypatch.delenv(manager.ASK_PERMISSIONS_ENV, raising=False)
    for key, value in given.items():
        if key.startswith("AGENTVIEW_"):
            monkeypatch.setenv(key, value)
    commands: list[list[str]] = []

    def spawn(name, *, task, claude, ask_permissions, **kwargs):  # type: ignore[no-untyped-def]
        commands.append(claude.background_command(name, task, ask_permissions=ask_permissions))
        return lifecycle.Outcome("spawn", error=lifecycle.LifecycleError(1, "x", "x"))

    monkeypatch.setattr(command_line, "spawn", spawn)
    command_line.main("spawn", ["api", "--repo", ".", "--base", "main", "--task", "x"])
    assert ("--dangerously-skip-permissions" in commands[0]) is not ask


def _conversation(
    home: Path, cwd: Path, session: str, age: int, *names: str, answered: bool = True
) -> None:
    folder = home / "projects" / manager.project_slug(str(cwd))
    folder.mkdir(parents=True, exist_ok=True)
    records: list[dict[str, str]] = [{"type": "agent-name", "agentName": n} for n in names]
    if answered:
        records.append({"type": "assistant"})
    path = folder / f"{session}.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    os.utime(path, (1_800_000_000 - age, 1_800_000_000 - age))


def test_last_conversation_is_the_newest_answered_agentmanager(tmp_path: Path) -> None:
    home, cwd = tmp_path / "home", tmp_path / "work"
    assert manager.last_conversation(home, cwd) is None
    _conversation(home, cwd, "older", 50, "agentmanager")
    _conversation(home, cwd, "wanted", 40, "agentmanager")
    _conversation(home, cwd, "renamed", 30, "agentmanager", "something-else")
    _conversation(home, cwd, "worker", 20, "api")
    _conversation(home, cwd, "blank", 10, "agentmanager", answered=False)
    _conversation(home, tmp_path / "elsewhere", "other", 0, "agentmanager")
    assert manager.last_conversation(home, cwd) == "wanted"


def test_claude_command_resumes_and_connects() -> None:
    command = manager.claude_command("claude", Path("/b"), resume="abc", remote_control="home pc")
    assert command[3:6] == ["--resume", "abc", "--remote-control=home pc"]
    assert command[-1] == "/color red"
    unnamed = manager.claude_command("claude", Path("/b"), remote_control="")
    assert "--remote-control" in unnamed and "--resume" not in unnamed


@pytest.mark.parametrize("already_open", [False, True])
def test_continue_never_opens_a_conversation_twice(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, already_open: bool
) -> None:
    home, cwd = tmp_path / "home", tmp_path / "work"
    _conversation(home, cwd, "wanted", 0, "agentmanager")
    if already_open:
        (home / "sessions").mkdir()
        entry = {"pid": os.getpid(), "sessionId": "wanted", "cwd": str(cwd)}
        (home / "sessions" / f"{os.getpid()}.json").write_text(json.dumps(entry), encoding="utf-8")
    monkeypatch.setattr(manager.shutil, "which", lambda name: "claude")
    seen: list[list[str]] = []

    class FakeProcess:
        def __init__(self, command, env=None):
            seen.append(command)

        def wait(self):
            return 0

    monkeypatch.setattr(subprocess, "Popen", FakeProcess)
    args = {"roots": [], "interval": 1.0, "include_all": False, "no_split": True}
    env = {"CLAUDE_CONFIG_DIR": str(home)}
    assert manager.launch(**args, env=env, cwd=cwd, continue_last=True) == 0
    assert ("--resume" in seen[0]) is not already_open


def test_batch_files_never_get_interpretable_arguments() -> None:
    brief = "--append-system-prompt-file"
    assert manager.batch_file_unsafe(["C:/npm/claude.cmd", brief, "C:/a&b/x.md"])
    assert manager.batch_file_unsafe(["C:/npm/CLAUDE.BAT", brief, "C:/100%/x.md"])
    assert not manager.batch_file_unsafe(["C:/npm/claude.cmd", brief, "C:/Program Files/x.md"])
    assert not manager.batch_file_unsafe(["C:/bin/claude.exe", brief, "C:/a&b/x.md"])


def test_batch_file_path_itself_is_checked() -> None:
    assert manager.batch_file_unsafe(["C:/tools/%BIN%/claude.cmd", "-n", "agentmanager"])


def test_launch_refuses_an_unsafe_batch_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys
) -> None:
    monkeypatch.setattr(manager.shutil, "which", lambda name: "C:/npm/claude.cmd")
    monkeypatch.setattr(manager, "batch_file_unsafe", lambda command: True)
    monkeypatch.setattr(subprocess, "Popen", lambda command: pytest.fail("must not start claude"))
    code = manager.launch(
        roots=[], interval=1.0, include_all=False, no_split=True, env={}, cwd=tmp_path
    )
    assert code == manager.EXIT_UNAVAILABLE
    assert "batch file" in capsys.readouterr().err


def test_display_command_quotes_for_the_shell() -> None:
    posix = manager.display_command(["agentview", "--root", "/tmp/a;b $(x)"], windows=False)
    assert posix == "agentview --root '/tmp/a;b $(x)'"
    windows = manager.display_command(
        ["agentview", "--root", "C:\\it's here", "--root", "C:\\plain"], windows=True
    )
    assert windows == "agentview --root 'C:\\it''s here' --root C:\\plain"
    assert (
        manager.display_command(["C:\\a b\\x.exe", "-v"], windows=True) == "& 'C:\\a b\\x.exe' -v"
    )


def test_windows_terminal_escapes_the_directory_too(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(manager.shutil, "which", lambda name: f"C:/bin/{name}.exe")
    odd = tmp_path / "work;new-tab"
    _, commands = manager.split_commands({"WT_SESSION": "x"}, odd, ["py"])
    directory = commands[0][commands[0].index("-d") + 1]
    assert directory.endswith("work\\;new-tab")


@pytest.mark.parametrize("value", ["nan", "inf", "-1", "0.1"])
def test_manager_rejects_bad_intervals(value: str) -> None:
    with pytest.raises(SystemExit):
        manager.build_parser().parse_args(["--interval", value])


def test_the_manager_prints_no_escapes(capsys, monkeypatch: pytest.MonkeyPatch) -> None:
    from agentview import manager

    manager._open_view([Path("/code/\x1b[31mred")], 1.0, False, True, {}, Path("/code"))
    monkeypatch.setattr(manager.shutil, "which", lambda name: "/x\x1b[31m&/claude.cmd")
    manager.launch(
        roots=(), interval=1.0, include_all=False, no_split=True, env={}, cwd=Path("/code")
    )
    out, err = capsys.readouterr()
    assert "red" in out and "claude.cmd" in err and "\x1b" not in out + err
