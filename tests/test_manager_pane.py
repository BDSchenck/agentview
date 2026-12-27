"""The demo's agentmanager pane: its transcript read back and drawn as a Claude Code session."""

from __future__ import annotations

import io

import pytest
from rich.console import Console

from agentview import cli
from agentview.demo import DemoWorld
from agentview.demo import timeline as script
from agentview.demo.manager_pane import (
    Conversation,
    Entry,
    _context_bar,
    pane_lines,
    render_with_manager,
    status_line,
)


@pytest.fixture(scope="module")
def frames():
    import shutil

    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    with DemoWorld() as world:
        builder = world.snapshot_builder()
        shown = {}
        for t in (0, 1, 1.9, 6.5, 7.5, 8, 8.75, 10.25, 11.5, 11.75, 24):
            world.advance_to(t)
            snapshot = builder.build(world.now, demo=True, refresh_all=True)
            shown[t] = (
                snapshot,
                world.manager_conversation(),
                world.attached_conversation(),
                world.selected,
            )
    return shown


def text(renderable, width: int = 156) -> str:
    console = Console(width=width, file=io.StringIO(), record=True, color_system=None)
    console.print(renderable)
    return console.export_text()


def test_conversation_follows_the_story(frames) -> None:
    assert frames[0][1].entries == () and frames[0][1].draft == ""
    typing = frames[1][1].draft  # being typed out...
    assert typing and len(typing) < len(script.PROMPT_1) and script.PROMPT_1.startswith(typing)
    assert frames[1.9][1].draft == script.PROMPT_1  # ...then all typed, not sent yet
    middle = frames[6.5][1]
    assert [e.text for e in middle.entries if e.kind == "prompt"] == [script.PROMPT_1]
    assert middle.working
    spawn = next(e for e in middle.entries if e.kind == "tool" and "spawn api" in e.text)
    assert spawn.output is not None and '"ok": true' in spawn.output
    end = frames[24][1]
    assert [e.text for e in end.entries if e.kind == "prompt"] == [script.PROMPT_1, script.PROMPT_2]
    assert not end.working


def screen(frames, t: float) -> str:
    snapshot, conversation, attached, selected = frames[t]
    shown = render_with_manager(
        snapshot, conversation, width=156, height=42, attached=attached, selected=selected
    )
    return text(shown)


def test_user_opens_docs_from_the_readout_and_answers_its_popup(frames) -> None:
    before = screen(frames, 6.5)
    assert "select it in the readout and press Enter" in before
    assert "↑↓ select · Enter open" in before  # the readout teaches its keys
    assert frames[7.5][3] == "agentmanager" and frames[8][3] == "docs"  # then down a row
    assert frames[8][2] is None  # highlighted, not open yet
    picked = frames[8.75][3]
    assert picked == "docs" and frames[8.75][2] is not None
    out = screen(frames, 8.75).splitlines()
    left = "\n".join(line[:77] for line in out)
    right = "\n".join(line[79:] for line in out)
    assert "Coordinating…" in left or "docs has a question" in left  # agentmanager stays put
    assert script.QUESTION in right and "☐  Docs" in right
    assert "❯ 1. Default only" in right and "2. Both" in right and "Enter to select" in right
    assert "orbit  agentview/docs" in right  # the status line follows the opened session
    assert "AGENTS" not in right  # the session has the readout's pane
    rows = [line[79:] for line in out]
    popup_end = next(i for i, line in enumerate(rows) if "Enter to select" in line)
    box = next(i for i, line in enumerate(rows) if line.rstrip().endswith(" docs ─"))  # input
    assert popup_end < box  # the question sits above the input box
    assert "❯ 2. Both" in screen(frames, 10.25)
    answered = screen(frames, 11.5)
    assert "User answered Claude's questions:" in answered and "→ Both" in answered
    assert "Enter to select" not in answered
    back = screen(frames, 11.75)
    assert frames[11.75][2] is None and "AGENTS" in back  # left the session: the readout is back


def test_the_highlight_lands_on_docs_before_it_opens(frames) -> None:
    from agentview.demo.manager_pane import layout_with_manager

    snapshot, conversation, _, selected = frames[6.5]
    assert selected is None
    docs = next(a for a in snapshot.agents if a.name == "docs")
    out, rows, left = layout_with_manager(
        snapshot, conversation, width=156, height=42, selected="docs"
    )
    assert left == 79 and docs.id in rows.values()
    row = next(r for r, agent_id in rows.items() if agent_id == docs.id)
    assert "docs" in text(out).splitlines()[row][79:]


def test_split_is_even_and_fits_1080p_cells(frames) -> None:
    snapshot, conversation, *_ = frames[6.5]
    out = text(render_with_manager(snapshot, conversation, width=156, height=42))
    lines = out.splitlines()
    assert len(lines) <= 42 and all(len(line) <= 156 for line in lines)
    assert all(line[77] == "│" for line in lines)  # the divider sits in the middle
    assert "Claude Code v2.1.332" in out and "Ran 5 shell commands" in out  # done: summed up
    assert "needs you" in out and "Coordinating…" in out


def test_a_running_command_shows_under_its_summary(frames) -> None:  # frames: git is there
    with DemoWorld() as world:
        world.advance_to(3.5)
        lines = [line.plain for line in pane_lines(world.manager_conversation(), 77, 42)]
    joined = "\n".join(lines)
    assert "● Running 3 shell commands…" in joined
    assert "⎿  $ agentview spawn tests --repo . --base main" in joined
    assert "Ran 1 shell command, read 2 files" in joined  # the earlier run, summed up


def test_sent_prompts_are_a_white_band_and_the_readout_has_no_header(frames) -> None:
    snapshot, conversation, *_ = frames[6.5]
    lines = pane_lines(conversation, 77, 400)  # tall enough that the prompt has not scrolled off
    sent = next(line for line in lines if line.plain.startswith("❯ Spin up"))
    assert str(sent.style) == "#ffffff on #373737" and len(sent.plain) == 77
    out = text(render_with_manager(snapshot, conversation, width=156, height=42))
    rows = out.splitlines()
    assert rows[0][79:].startswith("AGENTS")  # the readout starts with AGENTS: no header
    assert "DEMO" not in out
    assert rows[-2][79:].startswith("TODAY") and rows[-1].rstrip().endswith("out")


def test_status_line_reports_the_session(frames) -> None:
    snapshot, conversation, *_ = frames[6.5]
    out = text(render_with_manager(snapshot, conversation, width=156, height=42))
    assert "harbor  main  wt3" in out  # four agents, three of them in harbor
    assert "Opus 5.5 xhigh" in out and "k left" in out
    assert "› Spin up four agents" in out
    assert "bypass permissions" not in out


def test_replies_set_apart_what_matters_and_colour_agent_names() -> None:
    from agentview.demo.manager_pane import CODE, _reply

    names = (("docs", "#f472b6"), ("tests", "#4ade80"))
    text = "tests is done. Tests pass.\n\n**docs needs you:** press `Enter` in docs-two."
    inside = _reply("Run `close docs` now.", names, 60)[0]
    lines = _reply(text, names, 60)
    assert [line.plain for line in lines] == [
        "● tests is done. Tests pass.",
        "",
        "  docs needs you: press Enter in docs-two.",
        "",
    ]

    def style_at(line, offset: int) -> str:
        return " ".join(str(s.style) for s in line.spans if s.start <= offset < s.end)

    last = [str(s.style) for s in inside.spans if s.start <= inside.plain.index("docs") < s.end][-1]
    assert last == CODE  # a name inside code stays blue
    first, alone = lines[0], lines[2]
    assert "#4ade80" in style_at(first, 2)  # "tests", the agent
    assert "#4ade80" not in style_at(first, 17)  # "Tests" in a sentence is not the agent
    assert "#f472b6" in style_at(alone, 2) and "bold" in style_at(alone, 2)
    assert CODE in style_at(alone, alone.plain.index("Enter"))
    assert "#f472b6" not in style_at(alone, alone.plain.index("docs-two"))  # whole names only


def test_a_short_pane_keeps_its_input_and_never_overflows(frames) -> None:
    *_, attached, _ = frames[8.75]  # docs' popup open: the tallest footer
    for height in (8, 12, 20):
        lines = pane_lines(attached, 77, height)
        assert len(lines) == height
        assert lines[-4].plain == "docs"  # the status line (and the input above it) stay


def test_context_bar_has_eighth_resolution() -> None:
    assert _context_bar(0) == "░" * 10
    assert _context_bar(100_000) == "█" + "░" * 9
    assert _context_bar(112_500) == "█▏" + "░" * 8
    assert _context_bar(2_000_000) == "█" * 10


def test_status_line_stays_dark_when_nominal() -> None:
    rows = [r.plain for r in status_line(Conversation((), False, context_tokens=0), 60)]
    assert rows[1] == "harbor  main"  # no worktree count without worktrees
    assert len(rows) == 3  # no last message before the first prompt


def test_too_narrow_shows_the_readout_alone(frames) -> None:
    snapshot, conversation, *_ = frames[6.5]
    out = text(render_with_manager(snapshot, conversation, width=70, height=42), width=70)
    assert out.startswith("1 needs you, 3 working  ·  agentview")


def test_pane_shows_the_newest_lines_and_strips_escapes() -> None:
    entries = tuple(Entry("reply", f"line {i}") for i in range(100)) + (
        Entry("prompt", "evil \x1b[31mred\x1b[0m prompt"),
    )
    lines = [line.plain for line in pane_lines(Conversation(entries, False), 60, 20)]
    assert len(lines) == 20
    assert "line 99" in "\n".join(lines) and "line 0" not in lines
    assert not any("\x1b" in line for line in lines)


def test_with_manager_needs_demo(capsys) -> None:
    with pytest.raises(SystemExit):
        cli.main(["--with-manager"])
    assert "--with-manager only works with --demo" in capsys.readouterr().err


def test_the_spinner_looks_like_claude_codes() -> None:
    from agentview.demo.manager_pane import ACCENT, GREY, THINKING, _spinner

    line = _spinner(Conversation((), True, elapsed=24.5), 77)
    expected = "✢ Coordinating… (24s · ↓ 1.1k tokens · still thinking with xhigh effort)"
    assert line.plain == expected and len(expected) <= 77
    assert [str(s.style) for s in line.spans] == [ACCENT, GREY, THINKING, GREY]
    early = _spinner(Conversation((), True, session="docs", elapsed=3), 77).plain
    assert early == "✽ Working… (3s · ↓ 135 tokens · thinking with xhigh effort)"


def test_the_manager_pane_strips_escapes_everywhere() -> None:
    from agentview.demo.manager_pane import Conversation, Entry, pane_lines

    evil = "x\x1b[31my\x07"
    question = Entry("tool", evil, tool="AskUserQuestion", header=evil, options=((evil, evil),))
    entries = (
        Entry("prompt", evil),
        Entry("reply", evil),
        Entry("tool", evil, tool="Bash"),
        question,
    )
    pane = pane_lines(
        Conversation(entries, True, evil, session=evil, cwd=evil, repo=evil, branch=evil), 77, 80
    )
    text = "\n".join(line.plain for line in pane)
    assert "\x1b" not in text and "\x07" not in text and "xy" in text
