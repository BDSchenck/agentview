"""``agentview manager``: open agentview beside a Claude Code session named agentmanager.

The readout opens in a split pane when the terminal supports it (tmux, or Windows Terminal),
and Claude Code runs in the current pane with ``AGENTMANAGER.md`` appended to its system prompt.
agentmanager runs with permissions bypassed, like the agents it spawns, unless
``--ask-permissions`` is given. Two hooks, given to this one session on its command line, show it its
notes and say what a compaction has to keep (see ``notes.py``).
Every process is started from an argument list; nothing goes through a shell. The one
exception is Windows itself: it runs a ``.cmd`` wrapper (as npm installs ``claude``) through
``cmd.exe``, so such a command is refused if any part of it is something cmd.exe would interpret.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from collections.abc import Iterator, Mapping, Sequence
from importlib import resources
from pathlib import Path
from typing import BinaryIO

from agentview import notes
from agentview.cli import parse_interval
from agentview.colors import MANAGER_COLOR
from agentview.errors import EXIT_UNAVAILABLE
from agentview.model import MANAGER_NAME, SessionRecord
from agentview.paths import (
    batch_file_unsafe,
    claude_home,
    configured_roots,
    exists,
    normalize_path,
    project_slug,
    sanitize_display,
)
from agentview.sources.sessions import SESSION_ID, SessionReader
from agentview.sources.transcripts import (
    MAX_LINE_BYTES,
    TAIL_WINDOWS,
    complete_lines,
    open_regular,
    parse_record,
)

_POWERSHELL_PLAIN = re.compile(r"[A-Za-z0-9_\-./:\\=]+")
CARRY_ON = "Reconcile the open work in ~/.agentview/now.md with the tools, and go on with what is authorised."


def view_command(
    python: str, roots: Sequence[Path], interval: float, include_all: bool
) -> list[str]:
    """The command that runs the readout, using the same interpreter as this process."""
    command = [python, "-m", "agentview", "--watch", "--interval", str(interval)]
    for root in roots:
        command += ["--root", str(root)]
    if include_all:
        command.append("--all")
    return command


def _wt_escape(argument: str) -> str:
    """Windows Terminal treats a bare ``;`` in any argument as a command separator."""
    return argument.replace(";", "\\;")


def split_commands(
    env: Mapping[str, str], cwd: Path, view: Sequence[str]
) -> tuple[str, list[list[str]]] | None:
    """How to open ``view`` in a split pane here, as ``(terminal name, commands)``."""
    tmux = shutil.which("tmux")
    if env.get("TMUX") and tmux:
        return "tmux", [[tmux, "split-window", "-h", "-d", "-l", "45%", "-c", str(cwd), *view]]
    wt = shutil.which("wt")
    if env.get("WT_SESSION") and wt:
        pane = ["split-pane", "-V", "--size", "0.45", "-d", str(cwd), *view]
        return "Windows Terminal", [
            [wt, "-w", "0", *(_wt_escape(part) for part in pane)],
            [wt, "-w", "0", "move-focus", "left"],
        ]
    return None


ASK_PERMISSIONS_ENV = "AGENTVIEW_ASK_PERMISSIONS"


def manager_environment(env: Mapping[str, str], ask_permissions: bool) -> dict[str, str]:
    """agentmanager's environment. With ``--ask-permissions`` it carries a marker that every
    ``agentview spawn`` run from that session inherits, so its workers ask too."""
    result = dict(env)
    if ask_permissions:
        result[ASK_PERMISSIONS_ENV] = "1"
    else:
        result.pop(ASK_PERMISSIONS_ENV, None)
    return result


def _blocks_from_end(fh: BinaryIO) -> Iterator[bytes]:
    """Read backwards, keeping a split line with the block where it starts."""
    position = fh.seek(0, os.SEEK_END)
    suffix = b""
    while position:
        size = min(position, TAIL_WINDOWS[0])
        position -= size
        fh.seek(position)
        data = fh.read(size)
        if len(data) != size:
            raise OSError("transcript shortened while reading")
        data += suffix
        if position:
            first, newline, data = data.partition(b"\n")
            # Drop the newline too so complete_lines skips the rest of an oversized line.
            suffix = first + newline if newline and len(first) <= MAX_LINE_BYTES else b""
        yield data


def _answered_manager(fh: BinaryIO) -> bool:
    """The last name decides. An answer can come before or after it."""
    named = answered = False
    for data in _blocks_from_end(fh):
        # Skip whole blocks of unrelated records. JSON can spell either type with escapes.
        if (
            b'"agent-name"' not in data
            and (answered or b'"assistant"' not in data)
            and b"\\u" not in data
        ):
            continue
        for line in reversed(complete_lines(data)):
            record = parse_record(line) if len(line) <= MAX_LINE_BYTES else None
            if record is None:
                continue
            if not named and record.get("type") == "agent-name":
                if record.get("agentName") != MANAGER_NAME:
                    return False
                named = True
            elif record.get("type") == "assistant":
                answered = True
            if named and answered:
                return True
    return False


def _transcripts(home: Path, cwd: Path) -> Path:
    return home / "projects" / project_slug(str(cwd))


def last_conversation(home: Path, cwd: Path) -> str | None:
    """The session id of the newest agentmanager conversation held in ``cwd``.

    A session that never got an answer has nothing to continue, so it is passed over.
    """
    candidates: list[tuple[float, Path]] = []
    try:
        for path in _transcripts(home, cwd).glob("*.jsonl"):
            if SESSION_ID.fullmatch(path.stem) and path.is_file():
                candidates.append((path.stat().st_mtime, path))
    except OSError:
        return None
    for _, path in sorted(candidates, reverse=True):
        try:
            with open_regular(path) as fh:
                if _answered_manager(fh):
                    return path.stem
        except OSError:
            continue
    return None


def is_red(transcript: Path) -> bool:
    """Whether a conversation is known to have agentmanager's colour, which it then keeps when it is
    resumed. One that ``/clear`` began has none."""
    try:
        with open_regular(transcript) as fh:
            for data in _blocks_from_end(fh):
                if b'"agent-color"' not in data:
                    continue
                for line in reversed(complete_lines(data)):
                    record = parse_record(line) if len(line) <= MAX_LINE_BYTES else None
                    if record is not None and record.get("type") == "agent-color":
                        return record.get("agentColor") == MANAGER_COLOR
    except OSError:
        pass
    return False


def open_managers(home: Path, conversation: str | None) -> list[SessionRecord]:
    """The running sessions that may be agentmanager, in any directory: by their name, which they
    keep through a ``/clear``, or because they have ``conversation`` open."""
    records, _notices = SessionReader(home).read_all()
    return [
        r
        for r in records
        if r.liveness != "dead" and (r.name == MANAGER_NAME or r.session_id == conversation)
    ]


def _is_from(session: SessionRecord, home: Path, cwd: Path) -> bool:
    """Whether a session belongs to ``cwd``: its transcript stays there when it works elsewhere."""
    return normalize_path(session.cwd) == normalize_path(cwd) or exists(
        _transcripts(home, cwd) / f"{session.session_id}.jsonl"
    )


def hook_settings(python: str) -> str:
    """agentmanager's hooks, as JSON for ``--settings``: for one session, and in no settings file.
    Claude Code starts them without a shell, and goes on without one that fails or takes too long."""

    def hook(event: str) -> list[dict[str, object]]:
        arguments = ["-I", notes.__file__, event]
        return [{"type": "command", "command": python, "args": arguments, "timeout": 5}]

    start = {"matcher": "startup|resume|clear|compact", "hooks": hook("start")}
    return json.dumps(
        {"hooks": {"SessionStart": [start], "PreCompact": [{"hooks": hook("compact")}]}}
    )


def claude_command(
    claude: str,
    brief: Path,
    *,
    ask_permissions: bool = False,
    resume: str | None = None,
    remote_control: str | None = None,
    settings: str | None = None,
    carry_on: bool = False,
) -> list[str]:
    """The foreground agentmanager session. There is room for one opening prompt: ``/color``, which
    Claude Code runs locally, without a model request, or with ``carry_on`` the one that makes it go
    on with its open work. ``remote_control`` is the name to show on other devices; an empty string
    leaves the name to Claude Code."""
    command = [claude, "-n", MANAGER_NAME]
    if resume is not None:
        command += ["--resume", resume]
    if remote_control is not None:
        command.append(
            f"--remote-control={remote_control}" if remote_control else "--remote-control"
        )
    if not ask_permissions:
        command.append("--dangerously-skip-permissions")
    command += ["--append-system-prompt-file", str(brief)]
    if settings is not None:
        command += ["--settings", settings]
    return [*command, CARRY_ON if carry_on else f"/color {MANAGER_COLOR}"]


def display_command(command: Sequence[str], *, windows: bool | None = None) -> str:
    """A command line safe to paste into the user's shell (PowerShell on Windows, else POSIX)."""
    windows = (os.name == "nt") if windows is None else windows
    if not windows:
        return shlex.join(command)
    quoted = [
        part if _POWERSHELL_PLAIN.fullmatch(part) else "'" + part.replace("'", "''") + "'"
        for part in command
    ]
    prefix = "& " if quoted and quoted[0] != command[0] else ""
    return prefix + " ".join(quoted)


def launch(
    *,
    roots: Sequence[Path],
    interval: float,
    include_all: bool,
    no_split: bool,
    env: Mapping[str, str],
    cwd: Path,
    ask_permissions: bool = False,
    continue_last: bool = False,
    remote_control: str | None = None,
) -> int:
    claude = shutil.which("claude")
    if claude is None:
        print("agentview manager: the 'claude' command was not found on PATH.", file=sys.stderr)
        print(
            "Install Claude Code first: https://docs.claude.com/en/docs/claude-code",
            file=sys.stderr,
        )
        return EXIT_UNAVAILABLE

    resume = None
    carry_on = red = False
    if continue_last:
        home = claude_home(env)
        resume = last_conversation(home, cwd)
        others = open_managers(home, resume)
        if any(_is_from(other, home, cwd) for other in others):
            print("agentmanager is already open in this directory; starting a new conversation.")
            resume = None
        carry_on = notes.has_open_work()
        if carry_on and others:  # there is one now.md, and two would start its work twice
            where = sanitize_display(str(others[0].cwd))
            print(f"The open work is left to the agentmanager that is open in {where}.")
            carry_on = False
        red = (
            carry_on and resume is not None and is_red(_transcripts(home, cwd) / f"{resume}.jsonl")
        )

    # A batch file cannot be given JSON safely: cmd.exe interprets its quotes.
    settings = hook_settings(sys.executable)
    hooked = not batch_file_unsafe([claude, settings])
    brief = resources.files("agentview").joinpath("AGENTMANAGER.md")
    with resources.as_file(brief) as brief_path:
        command = claude_command(
            claude,
            brief_path,
            ask_permissions=ask_permissions,
            resume=resume,
            remote_control=remote_control,
            settings=settings if hooked else None,
            carry_on=carry_on,
        )
        if batch_file_unsafe(command):
            print(
                f"agentview manager: {sanitize_display(claude)} is a batch file, and its path or the path to the "
                "brief contains characters cmd.exe would interpret. Install the native Claude "
                "Code binary, or use paths without those characters.",
                file=sys.stderr,
            )
            return EXIT_UNAVAILABLE
        _open_view(roots, interval, include_all, no_split, env, cwd)
        print("Continuing agentmanager here." if resume else "Starting agentmanager here.")
        if carry_on and not red:  # the one opening prompt is taken
            print(f"It goes on with its open work first; /color {MANAGER_COLOR} makes it red.")
        if not hooked:
            print("It starts without its hooks, which a Windows batch file cannot be given.")
        try:
            process = subprocess.Popen(command, env=manager_environment(env, ask_permissions))
        except OSError:
            print("agentview manager: could not start Claude Code.", file=sys.stderr)
            return EXIT_UNAVAILABLE
        return _wait(process)


def _wait(process: subprocess.Popen[bytes]) -> int:
    """Wait for Claude Code to exit. Ctrl+C is Claude Code's to handle, never a reason to kill it.

    The terminal delivers Ctrl+C to this process too; ``subprocess.call`` would answer it by
    killing Claude. Here it is ignored and the wait simply continues.
    """
    while True:
        try:
            return process.wait()
        except KeyboardInterrupt:
            continue


def _open_view(
    roots: Sequence[Path],
    interval: float,
    include_all: bool,
    no_split: bool,
    env: Mapping[str, str],
    cwd: Path,
) -> None:
    view = view_command(sys.executable, roots, interval, include_all)
    split = None if no_split else split_commands(env, cwd, view)
    opened = False
    if split is not None:
        terminal, commands = split
        try:
            first = subprocess.run(commands[0], check=False, timeout=15)
            opened = first.returncode == 0
            for extra in commands[1:]:
                if opened:
                    subprocess.run(extra, check=False, timeout=15)
        except (OSError, subprocess.SubprocessError):
            opened = False
        if not opened:
            print(f"agentview manager: could not open a {terminal} pane.")
    if not opened:
        print("Open another terminal in this directory and run:")
        print("  " + sanitize_display(display_command(["agentview", *view[3:]])))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agentview manager",
        description=(
            "Start agentmanager: a Claude Code session that coordinates your other agents, "
            "with the agentview readout open beside it."
        ),
    )
    parser.add_argument(
        "--root",
        action="append",
        default=[],
        metavar="DIR",
        help="passed to the readout (repeatable)",
    )
    parser.add_argument(
        "--interval",
        type=parse_interval,
        default=1.0,
        metavar="SECONDS",
        help="readout refresh interval (default 1.0)",
    )
    parser.add_argument("--all", action="store_true", help="passed to the readout")
    parser.add_argument(
        "--no-split",
        action="store_true",
        help="do not open a pane; just print how to run the readout",
    )
    parser.add_argument(
        "--continue",
        dest="continue_last",
        action="store_true",
        help="reopen this directory's last agentmanager conversation, if there is one",
    )
    parser.add_argument(
        "--remote-control",
        nargs="?",
        const="",
        metavar="NAME",
        help="connect the session to Claude Code's Remote Control, under NAME if given",
    )
    parser.add_argument(
        "--ask-permissions",
        action="store_true",
        help="keep Claude Code's permission prompts (default: bypassed)",
    )
    return parser


def main(argv: list[str]) -> int:
    args = build_parser().parse_args(argv)
    cwd = Path.cwd()
    return launch(
        roots=configured_roots(args.root, cwd=cwd),
        interval=args.interval,
        include_all=args.all,
        no_split=args.no_split,
        env=os.environ,
        cwd=cwd,
        ask_permissions=args.ask_permissions,
        continue_last=args.continue_last,
        remote_control=args.remote_control,
    )
