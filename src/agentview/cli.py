"""Command-line entry point: ``agentview``, ``agentview manager``, ``spawn``, ``land``, ``send``,
``wait``, ``close`` and ``log``."""

from __future__ import annotations

import argparse
import io
import json
import math
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, cast

from rich.console import Console, RenderableType
from rich.live import Live
from rich.text import Text

from agentview import __version__
from agentview.codex import open_command
from agentview.errors import EXIT_INVALID, EXIT_OK
from agentview.managed import ManagedStore, changes_landing, codex_names, managed_directory
from agentview.model import MANAGER_NAME, Agent, Snapshot, snapshot_to_dict
from agentview.paths import (
    batch_file_unsafe,
    claude_home,
    codex_home,
    configured_roots,
    is_dir,
    sanitize_display,
)
from agentview.render import render_layout, render_snapshot
from agentview.snapshot import SnapshotBuilder
from agentview.sources.codex import CodexReader
from agentview.sources.github import PullRequestReader
from agentview.sources.jobs import JobReader

if TYPE_CHECKING:
    from agentview.demo import DemoWorld
    from agentview.demo.manager_pane import Conversation
    from agentview.keys import Event, KeyReader
    from agentview.lifecycle import Command


def parse_interval(value: str) -> float:
    """``--interval``: a finite number of seconds, at least 0.2."""
    try:
        seconds = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError("must be a number of seconds") from None
    if not math.isfinite(seconds):
        raise argparse.ArgumentTypeError("must be a finite number of seconds")
    if seconds < 0.2:
        raise argparse.ArgumentTypeError("must be at least 0.2 seconds")
    return seconds


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agentview",
        description="A live terminal readout for Claude Code agents and Git worktrees.",
        epilog=(
            "Subcommands: 'agentview manager' starts the agentmanager companion session; "
            "'agentview spawn' and 'agentview close' start and close agents in worktrees of "
            "their own; 'agentview land' has another agent review finished work and take it through "
            "a pull request; 'agentview send' gives a Codex agent more work; 'agentview wait' waits "
            "for an agent; 'agentview log' shows what was done. Add --help to any of them."
        ),
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="print one frame and exit (default)")
    mode.add_argument(
        "--watch",
        action="store_true",
        help="full-screen live view: arrow keys or a click select an agent, Enter opens it, q quits",
    )
    mode.add_argument("--json", action="store_true", help="print the whole snapshot as JSON")
    parser.add_argument(
        "--brief", action="store_true", help="with --json: leave out the list of recent tool calls"
    )
    parser.add_argument(
        "--all", action="store_true", help="also show other session kinds and ended sessions"
    )
    parser.add_argument(
        "--demo", action="store_true", help="show a synthetic demo (real readers, temporary data)"
    )
    parser.add_argument(
        "--root",
        action="append",
        default=[],
        metavar="DIR",
        help="also show repositories in DIR and its child folders (repeatable)",
    )
    parser.add_argument(
        "--interval",
        type=parse_interval,
        default=1.0,
        metavar="SECONDS",
        help="watch refresh interval (default 1.0)",
    )
    parser.add_argument(
        "--with-manager",
        action="store_true",
        help="with --demo: show agentmanager's conversation beside the readout",
    )
    parser.add_argument("--no-color", action="store_true", help="disable colour")
    parser.add_argument("--version", action="version", version=f"agentview {__version__}")
    return parser


def _console(no_color: bool) -> Console:
    if not sys.stdout.isatty() and isinstance(sys.stdout, io.TextIOWrapper):
        try:
            sys.stdout.reconfigure(encoding="utf-8")  # piped output is UTF-8 everywhere
        except ValueError:
            pass
    return Console(no_color=no_color or None, highlight=False)


def _print_json(snapshot: Snapshot, brief: bool = False) -> None:
    data = snapshot_to_dict(snapshot)
    if brief:
        del data["activity"]  # absent, not empty: an empty list would say that nothing happened
    # ASCII-escaped, so text that no encoding can represent (unpaired surrogates) still prints.
    sys.stdout.write(json.dumps(data) + "\n")
    sys.stdout.flush()


class _Collection:
    """One snapshot collected on a daemon thread, so Ctrl+C never waits for slow Git queries."""

    def __init__(self, collect: Callable[[], Snapshot]) -> None:
        self.snapshot: Snapshot | None = None
        self.error: Exception | None = None
        self.done = threading.Event()
        threading.Thread(
            target=self._run, args=(collect,), name="agentview-collect", daemon=True
        ).start()

    def _run(self, collect: Callable[[], Snapshot]) -> None:
        try:
            self.snapshot = collect()
        except Exception as error:  # noqa: BLE001 - reported by the watch loop
            self.error = error
        finally:
            self.done.set()


@dataclass
class View:
    """What the user has done to the watch screen: the highlighted agent and a short message."""

    selected: str | None = None  # an agent id
    hint: str | None = None
    top: str | None = None  # the first agent on screen: the scroll position
    keys: bool = True  # whether keys can be read at all (not when stdin is redirected)


@dataclass
class Screen:
    """One drawn frame, and where its agents are, so a click can find the one under it."""

    renderable: RenderableType
    rows: dict[int, str] = field(default_factory=dict)  # screen row (0-based) -> agent id
    left: int = 0  # the readout's first column: clicks left of it are not on the readout


Frame = Callable[[Snapshot, int, int, View], Screen]
# How to open an agent's session: the command to run in this terminal, or why it can't be.
Opener = Callable[[Agent], "list[str] | str"]
HINT_SECONDS = 3.0
WATCH_PAUSE = 0.05  # between two looks at the keyboard


def _readout(snapshot: Snapshot, width: int, height: int, view: View) -> Screen:
    renderable, rows = render_layout(
        snapshot,
        width=width,
        height=height,
        watch=True,
        selected=view.selected,
        hint=view.hint,
        keys=view.keys,
        top=view.top,
    )
    return Screen(renderable, rows)


def attach_command(agent: Agent, claude: str | None = None) -> list[str] | str:
    """``claude attach <job id>`` for a background agent, or ``codex resume <id>`` for a Codex one
    that has finished; or why its session can't be opened."""
    if agent.kind != "bg":
        if agent.name == MANAGER_NAME:
            return "agentmanager is already open in its own pane"
        return f"{agent.name} is not a background agent: switch to its own terminal"
    if agent.provider == "codex":
        return _resume_command(agent)
    # One whose process Claude Code ended is still in its job list, and attach restarts it.
    if agent.status == "dead" and agent.job_state is None:
        return f"{agent.name} has ended"
    # The job id Claude Code recorded, never one derived here; and it must belong to this
    # session (a job id is the prefix of its session id), or the wrong session could open.
    job = agent.job_id
    if job is None:  # none recorded, or (see SessionReader) not unique to this session
        return f"{agent.name} has no usable job id in its registry entry; run claude agents"
    if not agent.id.startswith(job):
        return f"{agent.name}'s registry entry is inconsistent; run claude agents"
    found = claude if claude is not None else shutil.which("claude")
    if found is None:
        return "claude is not on PATH"
    if batch_file_unsafe([found]):
        return "claude resolves to a batch file; run claude attach yourself"
    return [found, "attach", job]


def _resume_command(agent: Agent) -> list[str] | str:
    """Codex can open a session only once no process is writing it."""
    if agent.status == "busy":
        return f"{agent.name} is still running: a running codex exec cannot be opened"
    if agent.liveness == "alive":
        return f"{agent.name} is already open in another Codex process"
    if agent.liveness != "dead":
        return f"cannot tell whether {agent.name} is still running, so it was not opened"
    found = shutil.which("codex")
    if found is None:
        return "codex is not on PATH"
    folder = agent.cwd if is_dir(agent.cwd) else None
    return open_command(agent.id, executable=found, folder=folder)


def _move(order: list[str], selected: str | None, step: int) -> str | None:
    """The agent ``step`` places from ``selected`` in the whole list, on screen or not: the next
    frame scrolls to it."""
    if not order:
        return None
    if selected not in order:
        return order[0] if step > 0 else order[-1]
    index = order.index(selected) + step
    return order[min(max(index, 0), len(order) - 1)]


def _run_attached(command: list[str]) -> str | None:
    """Run a session in this terminal until the user leaves it; Ctrl+C belongs to it.

    Returns a short message when it could not start or ended with an error."""
    from agentview.manager import _wait

    what = "codex resume" if "resume" in command[1:2] else "claude attach"
    try:
        process = subprocess.Popen(command)
    except OSError as error:
        return f"could not start {what}: {error.strerror or error}"
    code = _wait(process)
    return None if code in (0, 130) else f"{what} ended with exit code {code}"


def run_watch(
    console: Console,
    collect: Callable[[], Snapshot],
    interval: float,
    frame: Frame = _readout,
    opener: Opener = attach_command,
) -> int:
    """Full-screen loop: collect on a background thread, render and read keys on the main one.

    Up/down (or j/k) and clicks move the highlight; Enter, or clicking an agent's row, opens
    its session in this terminal (:func:`attach_command`) and the readout returns when it ends.
    """
    from agentview.keys import KeyReader

    if not console.is_terminal:
        console.print("--watch needs an interactive terminal", style="red")
        return EXIT_INVALID
    watch = _Watch(console, collect, interval, frame, opener)
    try:
        with (
            Live(console=console, screen=True, auto_refresh=False, transient=True) as live,
            KeyReader(console.file) as keys,
        ):
            watch.view.keys = keys.active
            live.update(Text("agentview  ·  collecting…", style="dim"), refresh=True)
            while watch.turn(live, keys):
                time.sleep(WATCH_PAUSE)
    except KeyboardInterrupt:
        pass
    return EXIT_OK


class _Watch:
    """The watch screen between two turns of its loop."""

    def __init__(
        self,
        console: Console,
        collect: Callable[[], Snapshot],
        interval: float,
        frame: Frame,
        opener: Opener,
    ) -> None:
        self.console, self.collect, self.interval = console, collect, interval
        self.frame, self.opener = frame, opener
        self.view = View()
        self.hint_until = 0.0
        self.snapshot: Snapshot | None = None
        self.screen = Screen(Text(""))
        self.size = (0, 0)  # of the terminal, when ``screen`` was drawn
        self.pending: _Collection | None = _Collection(collect)
        self.started = time.monotonic()  # when the last collection was

    def turn(self, live: Live, keys: KeyReader) -> bool:
        """Take in whatever happened, and draw it. False once the user quits."""
        now, view = time.monotonic(), self.view
        changed = self._collected(now)
        if view.hint is not None and now >= self.hint_until:
            view.hint = None
            changed = True
        events = keys.poll()
        if view.keys != keys.active:
            view.keys = keys.active
            changed = True
        # After a resize the row map belongs to a screen that is gone: whatever was pressed or
        # clicked on it is dropped, and the next frame maps the new one.
        resized = (self.console.width, self.console.height) != self.size
        to_open: str | None = None
        for event in events:
            if event.name == "quit":
                return False
            if not resized:
                to_open = self._pressed(event) or to_open
        if to_open is not None and self.snapshot is not None:
            self._open(to_open, self.snapshot, live, keys)
        size = (self.console.width, self.console.height)
        # A background job must not draw over the shell; it catches up in front.
        if keys.foreground and self.snapshot is not None:
            if changed or events or size != self.size:
                self.size = size
                self._draw(self.snapshot, live)
        return True

    def _collected(self, now: float) -> bool:
        """Whether a collection has ended, after starting one if it is time."""
        if self.pending is None and now - self.started >= self.interval:
            self.pending, self.started = _Collection(self.collect), now
        if self.pending is None or not self.pending.done.is_set():
            return False
        if self.pending.error is not None:  # keep showing the last good frame
            error = sanitize_display(str(self.pending.error))
            self.console.log(Text(f"collection failed: {error}"))
        else:
            self.snapshot = self.pending.snapshot
        self.pending = None
        return True

    def _pressed(self, event: Event) -> str | None:
        """Move the highlight. Returns the agent to open, which is always one the user can see."""
        view, rows = self.view, self.screen.rows
        if event.name in ("up", "down"):
            # Nothing to move through while the readout itself is not shown.
            listed = self.snapshot.agents if self.snapshot is not None and rows else ()
            step = -1 if event.name == "up" else 1
            view.selected = _move([a.id for a in listed], view.selected, step)
        elif event.name == "escape":
            view.selected = None
        elif event.name == "enter" and view.selected in rows.values():
            return view.selected
        elif event.name == "click" and event.column >= self.screen.left and event.row in rows:
            view.selected = rows[event.row]
            return view.selected
        return None

    def _open(self, agent_id: str, snapshot: Snapshot, live: Live, keys: KeyReader) -> None:
        agent = next((a for a in snapshot.agents if a.id == agent_id), None)
        command = self.opener(agent) if agent is not None else "that agent has gone"
        if isinstance(command, str):
            problem: str | None = command
        else:
            live.stop()
            try:
                with keys.suspend():
                    problem = _run_attached(command)
            except OSError:
                problem = "could not hand the terminal over"
            live.start()
            self.view.keys = keys.active
            if self.pending is None:  # refresh now; never two collectors at once
                self.pending, self.started = _Collection(self.collect), time.monotonic()
            else:
                self.started = time.monotonic() - self.interval  # right after this one
        if problem:
            self.view.hint, self.hint_until = problem, time.monotonic() + HINT_SECONDS

    def _draw(self, snapshot: Snapshot, live: Live) -> None:
        view = self.view
        self.screen = self.frame(snapshot, *self.size, view)
        if view.selected is not None and view.selected not in self.screen.rows.values():
            view.selected = None  # it left, or no longer fits: nothing is highlighted
            self.screen = self.frame(snapshot, *self.size, view)
        rows = self.screen.rows
        view.top = rows[min(rows)] if rows else None
        live.update(self.screen.renderable, refresh=True)


class _LiveDemo:
    """Plays the demo timeline in real time on a background thread, looping forever."""

    def __init__(self, world: DemoWorld, make_builder: Callable[[], SnapshotBuilder]) -> None:
        from agentview.demo import LOOP_SECONDS, START_HOLD

        self.world = world
        self.make_builder = make_builder
        self.builder = make_builder()
        # The snapshot, and the demo's panes read at the same moment: agentmanager's session,
        # the session opened from the readout (if any) and the highlighted agent.
        self.latest: tuple[Snapshot | None, Conversation | None, Conversation | None, str | None]
        self.latest = (None, None, None, None)
        self.loop = LOOP_SECONDS + START_HOLD
        self.hold = START_HOLD
        self.lock = threading.RLock()
        self.started = time.monotonic()
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._run, name="agentview-demo", daemon=True)
        self.thread.start()

    def _run(self) -> None:
        while not self.stop.is_set():
            elapsed = time.monotonic() - self.started
            try:
                with self.lock:
                    if self.stop.is_set():
                        break  # closing: never touch (or rebuild) a world being deleted
                    if elapsed >= self.loop:
                        self.world.restart()
                        self.builder = self.make_builder()
                        self.started = time.monotonic()
                    else:
                        self.world.advance_to(max(elapsed - self.hold, 0.0))
            except Exception:  # noqa: BLE001 - a demo hiccup must not kill the view
                pass
            self.stop.wait(0.1)

    def snapshot(self) -> Snapshot:
        with self.lock:
            if self.stop.is_set():
                raise RuntimeError("the demo is closing")
            snapshot = self.builder.build(self.world.now, demo=True, refresh_all=True)
            world = self.world
            self.latest = (
                snapshot,
                world.manager_conversation(),
                world.attached_conversation(),
                world.selected,
            )
            return snapshot

    def with_manager(self, snapshot: Snapshot, width: int, height: int, view: View) -> Screen:
        from agentview.demo.manager_pane import layout_with_manager

        shown, conversation, attached, scripted = self.latest
        if shown is not snapshot or conversation is None:  # fall back to the readout alone
            return _readout(snapshot, width, height, view)
        renderable, rows, left = layout_with_manager(
            snapshot,
            conversation,
            width=width,
            height=height,
            attached=attached,
            selected=None if view.selected else scripted,  # the user's own choice wins
            selected_id=view.selected,
            hint=view.hint,
            keys=view.keys,
            top=view.top,
        )
        return Screen(renderable, rows, left)

    @staticmethod
    def opener(agent: Agent) -> list[str] | str:
        """The demo has no real sessions: say what would run instead."""
        command = attach_command(agent, claude="claude")
        return f"demo: this would run {' '.join(command)}" if isinstance(command, list) else command

    def close(self) -> None:
        """Stop the timeline and wait for any step or snapshot in progress to finish."""
        self.stop.set()
        self.thread.join(timeout=10)
        with self.lock:
            pass  # a snapshot started before stop was set holds the lock until it is done


def run_demo(args: argparse.Namespace, console: Console) -> int:
    from agentview.demo import SNAPSHOT_TIME, DemoWorld

    interactive = console.is_terminal and not (args.once or args.json)
    with DemoWorld() as world:

        def make_builder() -> SnapshotBuilder:
            return world.snapshot_builder(include_all=args.all)

        if not interactive:
            world.advance_to(SNAPSHOT_TIME)
            snapshot = make_builder().build(world.now, demo=True, refresh_all=True)
            if args.json:
                _print_json(snapshot, args.brief)
            elif args.with_manager:
                from agentview.demo.manager_pane import render_with_manager

                conversation = world.manager_conversation()
                console.print(
                    render_with_manager(
                        snapshot, conversation, width=console.width, height=None, watch=False
                    )
                )
            else:
                console.print(render_snapshot(snapshot, width=console.width))
            return EXIT_OK
        demo = _LiveDemo(world, make_builder)
        try:
            frame = demo.with_manager if args.with_manager else _readout
            return run_watch(console, demo.snapshot, min(args.interval, 1.0), frame, demo.opener)
        finally:
            demo.close()  # before the world is deleted


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "manager":
        from agentview.manager import main as manager_main

        return manager_main(argv[1:])
    if argv and argv[0] in ("spawn", "land", "send", "close"):
        from agentview.commands import main as command_main

        return command_main(cast("Command", argv[0]), argv[1:])
    if argv and argv[0] == "wait":
        from agentview.commands import wait_main

        return wait_main(argv[1:])
    if argv and argv[0] == "log":
        from agentview.history import main as log_main

        return log_main(argv[1:])

    parser = build_parser()
    args = parser.parse_args(argv)
    if args.brief and not args.json:
        parser.error("--brief only works with --json")
    if args.demo and args.root:
        parser.error("--demo uses its own synthetic repositories; drop --root")
    if args.with_manager and not args.demo:
        parser.error("--with-manager only works with --demo")
    console = _console(args.no_color)

    if args.demo:
        return run_demo(args, console)

    store = ManagedStore(managed_directory(claude_home()))
    builder = SnapshotBuilder(
        claude_home=claude_home(),
        roots=configured_roots(args.root, cwd=Path.cwd()),
        include_all=args.all,
        jobs=JobReader(),
        codex=CodexReader(codex_home()),
        codex_names=lambda: codex_names(store),
        pulls=PullRequestReader(lambda: changes_landing(store)),
    )

    def collect(refresh_all: bool) -> Snapshot:
        return builder.build(datetime.now(timezone.utc), refresh_all=refresh_all)

    if args.json:
        _print_json(collect(True), args.brief)
        return EXIT_OK
    if args.watch:
        return run_watch(console, lambda: collect(False), args.interval)
    console.print(render_snapshot(collect(True), width=console.width))
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
