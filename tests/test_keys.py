"""Selecting agents in the watch screen: the key parser, the selection, and opening a session."""

from __future__ import annotations

import io
from dataclasses import replace
from datetime import date, datetime, timezone
from pathlib import Path

import pytest
from rich.console import Console

from agentview import cli, keys
from agentview.cli import _move, attach_command
from agentview.keys import ESCAPE_WAIT, Decoder, Event, KeyReader
from agentview.model import Agent, Snapshot, Today
from agentview.render import render_layout


def parse(data: str) -> tuple[list[Event], str]:
    """Decode ``data`` in one go; returns the events and any unfinished trailing input.

    A trailing lone Escape counts as the Escape key here (there is nothing more to wait for).
    """
    decoder = Decoder()
    events = decoder.feed(data, 0.0)
    events += decoder.feed("", ESCAPE_WAIT)
    return events, decoder.pending


def test_arrows_vim_keys_enter_and_quit() -> None:
    events, rest = parse("\x1b[A\x1b[Bkj\rq")
    assert [e.name for e in events] == ["up", "down", "up", "down", "enter", "quit"]
    assert rest == ""


def test_left_click_gives_a_zero_based_cell() -> None:
    events, _ = parse("\x1b[<0;12;5M\x1b[<0;12;5m")  # press, then release (ignored)
    assert events == [Event("click", 11, 4)]


def test_other_buttons_and_unknown_sequences_are_skipped() -> None:
    events, rest = parse("\x1b[<2;3;3M\x1b[15~x\x1b[<64;1;1M")  # right button, F5, wheel
    assert events == [] and rest == ""


def test_a_split_sequence_waits_for_its_end() -> None:
    events, rest = parse("j\x1b[<0;4")
    assert [e.name for e in events] == ["down"] and rest == "\x1b[<0;4"
    events, rest = parse(rest + ";2M")
    assert events == [Event("click", 3, 1)] and rest == ""


def test_a_lone_escape_is_the_escape_key() -> None:
    assert parse("\x1b")[0] == [Event("escape")]


@pytest.mark.parametrize("sequence", ["\x1b[A", "\x1bOB", "\x1b[<0;12;5M"])
def test_every_split_point_of_a_sequence_is_rejoined(sequence: str) -> None:
    expected = parse(sequence)[0]
    for cut in range(1, len(sequence)):
        decoder = Decoder()
        events = decoder.feed(sequence[:cut], 0.0)
        events += decoder.feed(sequence[cut:], 0.01)  # the rest arrives a moment later
        assert events == expected, cut


def test_escape_waits_briefly_before_counting_as_the_escape_key() -> None:
    decoder = Decoder()
    assert decoder.feed("\x1b", 0.0) == []  # could still be the start of an arrow
    assert decoder.feed("", ESCAPE_WAIT / 2) == []
    assert decoder.feed("", ESCAPE_WAIT) == [Event("escape")]


def test_pasted_text_is_never_a_command() -> None:
    decoder = Decoder()
    events = decoder.feed("\x1b[200~jjq\r\x1b[2", 0.0)
    events += decoder.feed("01~k", 0.01)  # the end marker split across reads
    assert events == [Event("up")]  # only the k typed after the paste


def test_windows_arrow_codes_and_a_ctrl_c_byte() -> None:
    assert [e.name for e in parse("\xe0H\x00P\x03")[0]] == ["up", "down", "quit"]


def test_garbage_is_bounded() -> None:
    events, rest = parse("\x1b[<" + "9" * 40 + ";1;1M")  # absurd numbers: skipped, not parsed
    assert events == [] and rest == ""
    decoder = Decoder()
    decoder.feed("\x1b[<" + "1;" * 40, 0.0)  # an endless unfinished report
    assert len(decoder.pending) <= keys.MAX_PENDING


@pytest.mark.parametrize("prefix", ["\x1b[", "\x1bO", "\x1b[<0;1", "\xe0", "\x1b]0;t"])
def test_an_unfinished_sequence_never_consumes_a_later_key(prefix: str) -> None:
    decoder = Decoder()
    assert decoder.feed(prefix, 0.0) == []
    assert decoder.feed("", keys.SEQUENCE_WAIT) == []  # its end never came
    assert decoder.feed("q", keys.SEQUENCE_WAIT) == [Event("quit")]


@pytest.mark.parametrize("cut", range(1, 6))
@pytest.mark.parametrize("delay", [0.05, 0.051, 0.2, 2.0])
def test_a_paste_is_recognised_however_its_start_is_split(cut: int, delay: float) -> None:
    """At the watch loop's real cadence (50 ms) and slower: a paste never becomes keys."""
    paste = "\x1b[200~look\r"
    decoder = Decoder()
    events = decoder.feed(paste[:cut], 0.0) + decoder.feed(paste[cut:], delay)
    assert events == [] and decoder.pasting


def test_a_paste_whose_escape_already_counted_as_the_key_is_still_a_paste() -> None:
    decoder = Decoder()
    events = decoder.feed("\x1b", 0.0) + decoder.feed("", 0.1) + decoder.feed("[200~k\r", 0.15)
    assert events == [Event("escape")] and decoder.pasting


def test_a_key_that_arrives_after_the_deadline_is_not_the_sequences_end() -> None:
    decoder = Decoder()
    assert decoder.feed("\x1b[", 0.0) == []
    assert decoder.feed("q", keys.SEQUENCE_WAIT) == [Event("quit")]
    assert decoder.feed("\x1b", 1.0) == []
    assert decoder.feed("j", 2.0) == [Event("escape"), Event("down")]


@pytest.mark.parametrize(
    "sequence",
    [
        "\x1b[1;5Cj",
        "\x1bO5Aj",
        "\x1b[Mqqqj",
        "\x1b[[Aj",
        "\x1b]0;q\x07j",
        "\x1bPq\x1b\\j",
        "\x1bqj",
    ],
)
def test_unsupported_sequences_are_skipped_whole_at_every_split(sequence: str) -> None:
    for cut in range(2, len(sequence)):
        decoder = Decoder()
        events = decoder.feed(sequence[:cut], 0.0) + decoder.feed(sequence[cut:], 0.01)
        assert events == [Event("down")], cut


def test_input_after_an_overlong_sequence_is_ignored_until_it_pauses() -> None:
    decoder = Decoder()
    assert decoder.feed("\x1b[" + "1;" * 60, 0.0) == []
    assert decoder.feed("qqq\r", 0.1) == []  # still the same garbage
    assert decoder.feed("q", 0.2 + keys.SEQUENCE_WAIT) == [Event("quit")]


class _Stream(io.StringIO):
    def __init__(self, fail_on: str | None = None) -> None:
        super().__init__()
        self.fail_on = fail_on

    def write(self, text: str) -> int:
        if self.fail_on and self.fail_on in text:
            raise OSError("terminal went away")
        return super().write(text)


class _Terminal:
    """A terminal whose mode is a string; counts how often it was read, and can fail."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.mode = "original"
        self.log: list[str] = []
        self.failures = 0  # how many restores fail
        self.interrupt_raw = False
        monkeypatch.setattr(keys, "input_is_terminal", lambda: True)
        monkeypatch.setattr(keys, "_foreground", lambda: True)
        monkeypatch.setattr(keys, "_read_mode", lambda: self.mode)
        monkeypatch.setattr(keys, "_set_raw", self.set_raw)
        monkeypatch.setattr(keys, "_set_mode", self.set_mode)
        monkeypatch.setattr(keys, "_read_available", lambda: "")

    def set_raw(self, baseline: str) -> None:
        self.log.append(f"raw from {baseline}")
        self.mode = "raw"
        if self.interrupt_raw:
            raise KeyboardInterrupt

    def set_mode(self, mode: str) -> None:
        if self.failures:
            self.failures -= 1
            raise OSError("no")
        self.mode = mode


@pytest.fixture
def terminal(monkeypatch: pytest.MonkeyPatch) -> _Terminal:
    return _Terminal(monkeypatch)


def test_the_terminal_mode_is_restored_even_if_the_modes_cannot_be_written(
    terminal: _Terminal,
) -> None:
    with pytest.raises(OSError):
        with KeyReader(_Stream(fail_on=keys.MODES_ON)):
            pass
    assert terminal.log and terminal.mode == "original"  # entering failed half way
    with KeyReader(_Stream(fail_on=keys.MODES_OFF)) as reader:
        assert reader.active and terminal.mode == "raw"
    assert terminal.mode == "original"  # leaving failed half way


def test_an_interrupt_while_entering_restores_the_mode(terminal: _Terminal) -> None:
    terminal.interrupt_raw = True
    with pytest.raises(KeyboardInterrupt):
        with KeyReader(_Stream()):
            pass
    assert terminal.mode == "original"


def test_an_interrupt_just_after_the_mode_was_taken_restores_it(
    terminal: _Terminal, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = KeyReader._start

    def start(reader: KeyReader) -> None:
        real(reader)
        raise KeyboardInterrupt  # before __enter__ returns, so __exit__ never runs

    monkeypatch.setattr(KeyReader, "_start", start)
    with pytest.raises(KeyboardInterrupt):
        with KeyReader(_Stream()):
            pass
    assert terminal.log and terminal.mode == "original"


def test_a_child_program_never_changes_the_mode_that_is_restored(terminal: _Terminal) -> None:
    with KeyReader(_Stream()) as reader:
        with reader.suspend():
            assert terminal.mode == "original" and not reader.active
            reader._start()  # as a continue signal would
            assert terminal.mode == "original"  # the child has the terminal
            terminal.mode = "no echo"  # the child leaves a mess
        assert reader.active and terminal.mode == "raw"
    assert terminal.log == ["raw from original", "raw from original"]
    assert terminal.mode == "original"


def test_no_child_runs_while_the_mouse_modes_may_be_on(terminal: _Terminal) -> None:
    stream = _Stream()
    with KeyReader(stream) as reader:
        stream.fail_on = keys.MODES_OFF
        with pytest.raises(OSError):
            with reader.suspend():
                pytest.fail("the child ran")


def test_an_interrupted_child_keeps_the_terminal(terminal: _Terminal) -> None:
    with pytest.raises(KeyboardInterrupt):
        with KeyReader(_Stream()) as reader:
            with reader.suspend():
                terminal.mode = "the child's"
                raise KeyboardInterrupt  # it may still be running
    assert terminal.mode == "the child's"


def test_a_failed_restore_is_retried_then_reported(
    terminal: _Terminal, capsys: pytest.CaptureFixture[str]
) -> None:
    with KeyReader(_Stream()):
        terminal.failures = 1
    assert terminal.mode == "original" and capsys.readouterr().err == ""
    with KeyReader(_Stream()) as reader:
        terminal.failures = 2
        with pytest.raises(OSError):  # no child is run in a terminal that is still raw
            with reader.suspend():
                pytest.fail("the child ran")
        terminal.failures = 99
    assert "could not restore" in capsys.readouterr().err


def test_no_keys_without_an_interactive_stdin(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(keys, "input_is_terminal", lambda: False)
    with KeyReader(_Stream()) as reader:
        assert not reader.active and reader.poll() == []


def agent(name: str, kind: str = "bg", status: str = "busy", job: str | None = "") -> Agent:
    session = f"{name.encode().hex()[:8]:0<8}-0000-4000-8000-000000000000"
    return Agent(
        id=session,
        job_id=session[:8] if job == "" else job,
        pid=1,
        name=name,
        color="cyan",
        kind=kind,
        liveness="alive",
        status=status,  # type: ignore[arg-type]
        status_text=status,
        status_since=None,
        waiting_for=None,
        cwd=Path("/tmp"),
        repo_id=None,
        worktree_id=None,
        latest_prompt=None,
        latest_prompt_at=None,
        last_activity_at=None,
        started_at=None,
        subagents=(),
    )


def test_enter_opens_a_codex_session_only_once_it_has_ended(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(cli.shutil, "which", lambda name: f"/usr/bin/{name}")
    running = replace(agent("api", job=None), provider="codex", cwd=tmp_path)
    assert "a running codex exec cannot be opened" in str(attach_command(running))
    ended = replace(running, liveness="dead", status="dead")
    resume = ["/usr/bin/codex", "resume", "--sandbox", "workspace-write"]
    resume += ["--ask-for-approval", "on-request", "--no-daemon"]
    assert attach_command(ended) == [*resume, "-C", str(tmp_path), ended.id]
    gone = replace(ended, cwd=tmp_path / "gone")
    assert attach_command(gone) == [*resume, ended.id]
    assert "already open" in str(attach_command(replace(running, status="idle")))
    doubtful = replace(running, liveness="unknown", status="unknown")
    assert "cannot tell" in str(attach_command(doubtful))
    mine = replace(ended, kind="interactive")
    assert "not a background agent" in str(attach_command(mine))
    monkeypatch.setattr(cli.shutil, "which", lambda name: None)
    assert attach_command(ended) == "codex is not on PATH"


def test_a_session_that_fails_names_its_command() -> None:
    said = cli._run_attached(["/nonexistent/codex", "resume", "x"])  # the reason is the system's
    assert said is not None and said.startswith("could not start codex resume: ")


def test_attach_command_opens_background_agents_only() -> None:
    docs = agent("docs")
    assert docs.job_id is not None and docs.id.startswith(docs.job_id)
    assert attach_command(docs, claude="claude") == ["claude", "attach", docs.job_id]
    assert "no usable job id" in str(attach_command(agent("docs", job=None), claude="claude"))
    stranger = attach_command(agent("docs", job="0badc0de"), claude="claude")
    assert isinstance(stranger, str) and "inconsistent" in stranger  # never the wrong session
    assert "own pane" in str(attach_command(agent("agentmanager", "interactive")))
    assert "not a background agent" in str(attach_command(agent("mine", "interactive")))
    assert "has ended" in str(attach_command(agent("old", status="dead"), claude="claude"))
    unsafe = attach_command(docs, claude=r"C:\tools\claude&evil.cmd")
    assert isinstance(unsafe, str) and "batch file" in unsafe


def test_selection_moves_through_the_list_and_stops_at_the_ends() -> None:
    rows = ["a", "b", "c"]
    assert _move(rows, None, 1) == "a" and _move(rows, None, -1) == "c"
    assert _move(rows, "a", 1) == "b" and _move(rows, "c", 1) == "c"
    assert _move(rows, "a", -1) == "a" and _move([], "a", 1) is None


def test_layout_maps_rows_to_agents_and_highlights_one() -> None:
    agents = (agent("agentmanager", "interactive"), agent("api"), agent("docs"))
    snapshot = Snapshot(
        schema_version=1,
        generated_at=datetime(2026, 1, 15, 12, tzinfo=timezone.utc),
        demo=True,
        agents=agents,
        activity=(),
        repos=(),
        today=Today(date(2026, 1, 15), agents=3, tool_calls=0, tokens_in=0, tokens_out=0),
        notices=(),
    )
    docs = agents[2]
    renderable, rows = render_layout(snapshot, width=80, height=30, watch=True, selected=docs.id)
    console = Console(width=80, file=io.StringIO(), record=True, color_system=None)
    console.print(renderable)
    lines = console.export_text().splitlines()
    assert sorted(rows.values()) == sorted(a.id for a in agents)
    for row, agent_id in rows.items():
        name = next(a.name for a in agents if a.id == agent_id)
        assert name in lines[row]
    assert "↑↓ select · Enter open · q quit" in lines[-2]  # on TODAY's rule
    selected_row = next(r for r, a in rows.items() if a == docs.id)
    styled = renderable.renderables[selected_row]  # type: ignore[attr-defined]
    assert "#2f3550" in str(styled.spans[-1].style) or "#2f3550" in str(styled.style)
    _, rows_again = render_layout(replace(snapshot), width=80, height=30, hint="docs has ended")
    assert rows_again == rows


def test_hints_shorten_instead_of_vanishing_and_keys_are_only_offered_when_readable() -> None:
    snapshot = Snapshot(
        schema_version=1,
        generated_at=datetime(2026, 1, 15, 12, tzinfo=timezone.utc),
        demo=True,
        agents=(agent("docs"),),
        activity=(),
        repos=(),
        today=Today(date(2026, 1, 15), agents=1, tool_calls=0, tokens_in=0, tokens_out=0),
        notices=(),
    )

    def footer(**options) -> str:
        renderable, _ = render_layout(snapshot, width=60, height=20, watch=True, **options)
        console = Console(width=60, file=io.StringIO(), record=True, color_system=None)
        console.print(renderable)
        return console.export_text().splitlines()[-2]

    long = footer(hint="claude attach ended with exit code 1 after a very long explanation")
    assert (
        long.startswith("TODAY") and "claude attach ended" in long and long.rstrip().endswith("…")
    )
    assert "Ctrl+C to exit" in footer(keys=False) and "Enter open" not in footer(keys=False)


class _Reader:
    """KeyReader's stand-in for the watch loop: scripted events per poll."""

    active = True
    foreground = True
    script: list = []

    def __init__(self, stream: object) -> None: ...
    def __enter__(self) -> _Reader:
        return self

    def __exit__(self, *exc: object) -> None: ...
    def poll(self) -> list[Event]:
        step = self.script.pop(0)
        return step() if callable(step) else step


@pytest.mark.parametrize("event", [Event("enter"), Event("click", 1, 3)])
def test_a_press_that_arrives_with_a_resize_opens_nothing(
    monkeypatch: pytest.MonkeyPatch, event: Event
) -> None:
    """The row map is the old screen's: the agent under the pointer may not be shown any more."""
    from agentview import cli

    console = Console(width=80, height=24, file=io.StringIO(), force_terminal=True)
    snapshot = object()
    opened: list[str] = []
    agent_id = agent("docs").id

    def frame(shown: object, width: int, height: int, view: cli.View) -> cli.Screen:
        view.selected = agent_id
        return cli.Screen("x", {3: agent_id})

    def resize() -> list[Event]:
        console.size = (60, 10)
        return [event]

    monkeypatch.setattr(keys, "KeyReader", _Reader)
    monkeypatch.setattr(_Reader, "script", [[], [], [], [], resize, [], [Event("quit")]])
    monkeypatch.setattr(
        cli, "_run_attached", lambda command: pytest.fail("opened the wrong session")
    )
    cli.run_watch(
        console,
        lambda: snapshot,  # type: ignore[arg-type,return-value]
        1000,
        frame,
        lambda a: opened.append(a.name) or "opened",  # type: ignore[arg-type,func-returns-value]
    )
    assert opened == []


def test_every_agent_can_be_selected_and_clicked_on_a_small_screen(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agentview import cli

    agents = tuple(agent(f"w{i:02d}") for i in range(20))
    snapshot = Snapshot(
        schema_version=1,
        generated_at=datetime(2026, 1, 15, 12, tzinfo=timezone.utc),
        demo=True,
        agents=agents,
        activity=(),
        repos=(),
        today=Today(date(2026, 1, 15), agents=20, tool_calls=0, tokens_in=0, tokens_out=0),
        notices=(),
    )
    ids = [a.id for a in agents]
    assert len(set(ids)) == 20
    screens: list[tuple[str | None, cli.Screen]] = []
    opened: list[str] = []

    def frame(shown: Snapshot, width: int, height: int, view: cli.View) -> cli.Screen:
        screens.append((view.selected, cli._readout(shown, width, height, view)))
        return screens[-1][1]

    def click_the_first_row() -> list[Event]:
        return [Event("click", 1, min(screens[-1][1].rows))]

    down, up = [Event("down")], [Event("up")]
    script = [*[[]] * 10, *[down] * 20, up, click_the_first_row, [Event("escape")], [Event("quit")]]
    monkeypatch.setattr(keys, "KeyReader", _Reader)
    monkeypatch.setattr(_Reader, "script", script)
    console = Console(width=80, height=24, file=io.StringIO(), force_terminal=True)
    cli.run_watch(
        console, lambda: snapshot, 1000, frame, lambda a: opened.append(a.id) or "no"  # type: ignore[func-returns-value]
    )  # fmt: skip
    chosen = [selected for selected, _ in screens if selected]
    assert list(dict.fromkeys(chosen))[:20] == ids  # each in turn, with nothing skipped
    for selected, screen in screens:
        assert selected is None or selected in screen.rows.values()
        shown = [screen.rows[row] for row in sorted(screen.rows)]
        first = ids.index(shown[0])
        assert shown == ids[first : first + len(shown)]
    clicked = screens[-3][1]  # the frame that was clicked on, after going up one
    assert ids[0] not in clicked.rows.values()
    assert opened == [clicked.rows[min(clicked.rows)]]
    assert screens[-1][1].rows[min(screens[-1][1].rows)] == ids[0]  # Escape: the top again


def test_coming_back_from_a_session_never_runs_two_collectors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading
    from contextlib import nullcontext
    from types import SimpleNamespace

    from agentview import cli

    docs = agent("docs")
    release = threading.Event()
    running = peak = calls = 0
    lock = threading.Lock()

    def collect() -> SimpleNamespace:
        nonlocal running, peak, calls
        with lock:
            running, calls = running + 1, calls + 1
            peak = max(peak, running)
            first = calls == 1
        if not first:
            release.wait(5)
        with lock:
            running -= 1
        return SimpleNamespace(agents=(docs,))

    def until_collecting() -> list[Event]:
        for _ in range(200):
            if calls >= 2:
                break
            threading.Event().wait(0.01)
        return [Event("click", 1, 3)]  # while the second collector is blocked

    reader = type("R", (_Reader,), {"suspend": lambda self: nullcontext()})
    reader.script = [*[[]] * 10, until_collecting, [], [], [Event("quit")]]  # type: ignore[attr-defined]
    monkeypatch.setattr(keys, "KeyReader", reader)
    monkeypatch.setattr(cli, "_run_attached", lambda command: None)  # returns at once
    console = Console(width=80, height=24, file=io.StringIO(), force_terminal=True)
    cli.run_watch(
        console,
        collect,  # type: ignore[arg-type]
        0.2,
        lambda *a: cli.Screen("x", {3: docs.id}),
        lambda a: ["claude"],
    )
    release.set()
    assert calls == 2 and peak == 1


def test_keys_are_not_offered_in_the_split_demo_when_they_cannot_be_read() -> None:
    from agentview.demo.manager_pane import Conversation, layout_with_manager

    snapshot = Snapshot(
        schema_version=1,
        generated_at=datetime(2026, 1, 15, 12, tzinfo=timezone.utc),
        demo=True,
        agents=(agent("docs"),),
        activity=(),
        repos=(),
        today=Today(date(2026, 1, 15), agents=1, tool_calls=0, tokens_in=0, tokens_out=0),
        notices=(),
    )
    for width in (156, 70):  # split, and the narrow fallback
        shown, *_ = layout_with_manager(
            snapshot, Conversation((), False), width=width, height=30, keys=False
        )
        console = Console(width=width, file=io.StringIO(), record=True, color_system=None)
        console.print(shown)
        assert "Enter open" not in console.export_text()
