"""The launcher is tested without ever starting Claude Code or a terminal."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from contextlib import nullcontext
from pathlib import Path

import pytest

from agentview import manager
from agentview.sources.transcripts import MAX_LINE_BYTES
from conftest import transcript_path, write_jsonl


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
            brief = Path(command[5])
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
    assert seen[0][6:] == ["--settings", manager.hook_settings(sys.executable), "/color red"]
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


def test_ask_permissions_marks_the_environment() -> None:
    marked = manager.manager_environment({"PATH": "x"}, ask_permissions=True)
    assert marked[manager.ASK_PERMISSIONS_ENV] == "1"
    assert manager.ASK_PERMISSIONS_ENV not in manager.manager_environment(marked, False)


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
    for taught in ("agentview wait NAME --repo PATH --timeout 2h", "codex login", "/clear"):
        assert taught in brief
    assert "`~/.agentview/now.md`" in brief and "~/.agentview/briefs/DATE-NAME.md" in brief
    assert "agentview land NAME --repo PATH --brief-file FILE --weight WEIGHT --json" in brief
    assert len(brief.splitlines()) < 240  # it is part of every request agentmanager makes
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
    # agentmanager's hooks are its own: neither the environment nor the command passes them on.
    assert "--settings" not in commands[0]
    assert given == {"PATH": "x", **({manager.ASK_PERMISSIONS_ENV: "1"} if ask else {})}


def _conversation(
    home: Path,
    cwd: Path,
    session: str,
    age: int,
    *names: str,
    answered: bool = True,
    colors: tuple[str, ...] = ("red",),
) -> None:
    folder = home / "projects" / manager.project_slug(str(cwd))
    folder.mkdir(parents=True, exist_ok=True)
    records: list[dict[str, str]] = [{"type": "agent-name", "agentName": n} for n in names]
    records += [{"type": "agent-color", "agentColor": color} for color in colors]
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


def test_last_conversation_finds_a_name_more_than_four_mib_back(tmp_path: Path) -> None:
    home, cwd = tmp_path / "home", tmp_path / "work"
    _conversation(home, cwd, "older", 50, "agentmanager")
    path = transcript_path(home, str(cwd), "newest")
    name = {"type": "agent-name", "agentName": "agentmanager"}
    filler = [{"type": "user", "message": "x" * (512 * 1024)}] * 8
    write_jsonl(path, [name, *filler, {"type": "assistant"}])
    os.utime(path, (1_800_000_000, 1_800_000_000))
    assert manager.last_conversation(home, cwd) == "newest"

    write_jsonl(path, [{"type": "agent-name", "agentName": "worker"}], mode="a")
    os.utime(path, (1_800_000_000, 1_800_000_000))
    assert manager.last_conversation(home, cwd) == "older"


def test_last_conversation_skips_bad_names_and_finds_an_earlier_answer(tmp_path: Path) -> None:
    home, cwd = tmp_path / "home", tmp_path / "work"
    path = transcript_path(home, str(cwd), "wanted")
    name = {"type": "agent-name", "agentName": "agentmanager", "pad": "x" * 600_000}
    rename = {"type": "agent-name", "agentName": "worker"}
    huge = {**rename, "pad": "x" * MAX_LINE_BYTES}
    write_jsonl(path, [{"type": "assistant"}, rename, name, huge])
    with path.open("ab") as fh:
        fh.write(b'{"type":"agent-name",\xff}\n')
        fh.write(json.dumps(rename).encode())  # no newline yet
    assert manager.last_conversation(home, cwd) == "wanted"


def test_a_recent_name_and_answer_need_only_the_tail() -> None:
    class Transcript(io.BytesIO):
        def read(self, size: int = -1) -> bytes:
            assert self.tell() > 0  # the start is never read
            return super().read(size)

    tail = b'{"type":"agent-name","agentName":"agentmanager"}\n{"type":"assistant"}\n'
    with Transcript(b'{"type":"user"}\n' * 100_000 + tail) as fh:
        assert manager._answered_manager(fh)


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


def _launched(
    monkeypatch: pytest.MonkeyPatch, cwd: Path, home: Path, claude: str = "claude", **options: bool
) -> list[str]:
    """The command that ``agentview manager`` starts Claude Code with."""
    seen: list[list[str]] = []

    def popen(command, env):  # type: ignore[no-untyped-def]
        seen.append(command)
        return _Exits(0)

    monkeypatch.setattr(manager.shutil, "which", lambda name: claude)
    monkeypatch.setattr(subprocess, "Popen", popen)
    env = {"CLAUDE_CONFIG_DIR": str(home)}
    manager.launch(
        roots=[], interval=1.0, include_all=False, no_split=True, env=env, cwd=cwd, **options
    )
    return seen[0]


@pytest.mark.parametrize(
    ("written", "goes_on"),
    [(None, False), (b"", False), (b" \n\n", False), (b"- land api\n", True), (b"\xff", True)],
)
def test_continue_goes_on_with_open_work(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, notes_path: Path, written, goes_on: bool
) -> None:
    home, cwd = tmp_path / "home", tmp_path / "work"
    _conversation(home, cwd, "wanted", 0, "agentmanager")
    if written is not None:
        notes_path.write_bytes(written)
    command = _launched(monkeypatch, cwd, home, continue_last=True)
    assert command[command.index("--resume") + 1] == "wanted"
    assert command[-1] == (manager.CARRY_ON if goes_on else "/color red")
    assert _launched(monkeypatch, cwd, home)[-1] == "/color red"  # nobody asked it to go on


@pytest.mark.parametrize(
    ("colors", "red"),
    [
        (None, False),
        ((), False),
        (("red",), True),
        (("red", "blue"), False),
        (("blue", "red"), True),
    ],
)
def test_going_on_in_a_conversation_that_is_not_red_says_so(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, notes_path: Path, capsys, colors, red: bool
) -> None:
    """Claude Code takes one prompt, and keeps the last colour of a conversation that it resumes: a
    new one (``None``) and one that ``/clear`` began have none."""
    home, cwd = tmp_path / "home", tmp_path / "work"
    notes_path.write_text("- land api\n", encoding="utf-8")
    if colors is not None:
        _conversation(home, cwd, "wanted", 0, "agentmanager", colors=colors)
    command = _launched(monkeypatch, cwd, home, continue_last=True)
    assert ("--resume" in command) is (colors is not None)
    assert command[-1] == manager.CARRY_ON
    assert ("/color red" in capsys.readouterr().out) is not red


def test_a_colour_far_back_is_found(tmp_path: Path) -> None:
    path = transcript_path(tmp_path, "/work", "long")
    filler = [{"type": "user", "message": "x" * (512 * 1024)}] * 8
    write_jsonl(path, [{"type": "agent-color", "agentColor": "red"}, *filler])
    assert manager.is_red(path)
    assert not manager.is_red(path.with_name("missing.jsonl"))


def _running(home: Path, cwd: Path, session: str, name: str, pid: int | None = None) -> None:
    pid = os.getpid() if pid is None else pid
    (home / "sessions").mkdir(parents=True, exist_ok=True)
    entry = {"pid": pid, "sessionId": session, "name": name, "cwd": str(cwd)}
    (home / "sessions" / f"{pid}.json").write_text(json.dumps(entry), encoding="utf-8")


@pytest.mark.parametrize(("folder", "recorded"), [("work", True), ("else", True), ("work", False)])
def test_an_agentmanager_open_here_after_a_clear_keeps_its_work(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, notes_path: Path, capsys, folder, recorded
) -> None:
    """``/clear`` gives it a new session id, whose conversation has no answer yet. It may work in
    another folder, or have no transcript yet."""
    home, cwd = tmp_path / "home", tmp_path / "work"
    notes_path.write_text("- land api\n", encoding="utf-8")
    _conversation(home, cwd, "before", 10, "agentmanager")
    if recorded:
        _conversation(home, cwd, "cleared", 0, "agentmanager", answered=False, colors=())
    _running(home, tmp_path / folder, "cleared", "agentmanager")
    command = _launched(monkeypatch, cwd, home, continue_last=True)
    assert "--resume" not in command and command[-1] == "/color red"
    out = capsys.readouterr().out
    assert "already open in this directory" in out and "open work is left to" in out


@pytest.mark.parametrize("held_here", [False, True])
def test_an_agentmanager_open_in_another_directory_keeps_its_work(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, notes_path: Path, capsys, held_here: bool
) -> None:
    home, harbor, lighthouse = (tmp_path / name for name in ("home", "harbor", "lighthouse"))
    notes_path.write_text("- land api\n", encoding="utf-8")
    _running(home, harbor, "theirs", "agentmanager")
    if held_here:
        _conversation(home, lighthouse, "ours", 0, "agentmanager")
    command = _launched(monkeypatch, lighthouse, home, continue_last=True)
    assert ("--resume" in command) is held_here and command[-1] == "/color red"
    assert f"left to the agentmanager that is open in {harbor}" in capsys.readouterr().out
    notes_path.unlink()
    _launched(monkeypatch, lighthouse, home, continue_last=True)
    assert "left to" not in capsys.readouterr().out


def test_other_sessions_and_a_crashed_agentmanager_do_not_keep_it_from_going_on(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, notes_path: Path
) -> None:
    home, cwd = tmp_path / "home", tmp_path / "work"
    notes_path.write_text("- land api\n", encoding="utf-8")
    _conversation(home, cwd, "wanted", 0, "agentmanager")
    _running(home, cwd, "worker", "api")
    ended = subprocess.Popen([sys.executable, "-c", ""])
    ended.wait()
    _running(home, cwd, "wanted", "agentmanager", pid=ended.pid)
    command = _launched(monkeypatch, cwd, home, continue_last=True)
    assert "--resume" in command and command[-1] == manager.CARRY_ON


def test_a_batch_file_starts_without_the_hooks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys
) -> None:
    monkeypatch.setattr(manager.resources, "as_file", lambda brief: nullcontext(Path("C:/x.md")))
    command = _launched(monkeypatch, tmp_path, tmp_path, claude="C:/npm/claude.cmd")
    assert "--settings" not in command and not manager.batch_file_unsafe(command)
    assert "without its hooks" in capsys.readouterr().out


def test_batch_files_never_get_interpretable_arguments() -> None:
    brief = "--append-system-prompt-file"
    assert manager.batch_file_unsafe(["C:/npm/claude.cmd", brief, "C:/a&b/x.md"])
    assert manager.batch_file_unsafe(["C:/npm/CLAUDE.BAT", brief, "C:/100%/x.md"])
    assert not manager.batch_file_unsafe(["C:/npm/claude.cmd", brief, "C:/Program Files/x.md"])
    assert not manager.batch_file_unsafe(["C:/bin/claude.exe", brief, "C:/a&b/x.md"])
    assert manager.batch_file_unsafe(["C:/tools/%BIN%/claude.cmd", "-n", "agentmanager"])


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
