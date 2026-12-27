"""The demo's agentmanager session, drawn as a Claude Code terminal beside the readout.

``agentview manager`` runs Claude Code (as agentmanager) in one pane and the readout in the
other. The demo has no real Claude Code session, but its world writes agentmanager's whole
transcript, so this module reads that transcript back and draws it the way the Claude Code CLI
shows a conversation: sent prompts on a grey band, ``● Tool(args)`` calls with ``⎿`` output
collapsed to a couple of lines, replies, a spinner while it works, and the input box (with the
prompt being typed) above a status line. It is a simulation built from the transcript, not a
real Claude Code process.
"""

from __future__ import annotations

import io
import json
import re
import textwrap
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal

from rich.console import Console, Group, RenderableType
from rich.table import Table
from rich.text import Text

from agentview.model import Snapshot
from agentview.paths import sanitize_display

MIN_PANE = 40
CWD = "~/code/harbor"
ACCENT = "#d97757"  # the spinner
PROMPT = "#ffffff on #373737"  # a sent prompt's band
TYPED = "#ffffff"  # what the user is typing
GREY = "#999999"  # the spinner's brackets, time and tokens
THINKING = "#d7af5f"  # ... and what it says about the effort
GLYPHS = "✢✶✻✽"  # the spinner's star
CODE = "#b1b9f9"  # `inline code` in a reply: Claude Code's blue for text worth noticing
_MARKUP = re.compile(r"\*\*(.+?)\*\*|`([^`]+)`")
_WRAPPER = Console(file=io.StringIO(), width=500, color_system=None)
ASK = "AskUserQuestion"  # Claude Code's multiple-choice question tool, shown as a popup
CHOICE = "#b1b9f9"  # the highlighted answer in that popup


@dataclass(frozen=True)
class Entry:
    kind: Literal["prompt", "tool", "reply"]
    text: str
    tool: str = ""
    tool_id: str = ""
    output: str | None = None  # a tool's result, once it has one
    # An AskUserQuestion call: its chip and its (label, description) choices; text is the question.
    header: str = ""
    options: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class Conversation:
    entries: tuple[Entry, ...]
    working: bool
    draft: str = ""
    context_tokens: int | None = None  # for the status line, from the readout's snapshot
    worktrees: int = 0  # linked worktrees of the session's repository, for the status line
    color: str = "#22d3ee"  # the session's agent colour in the readout
    session: str = "agentmanager"  # whose session the pane shows (another one when attached)
    cwd: str = CWD
    repo: str = "harbor"
    repo_color: str = "#60a5fa"  # the repository's colour in the readout
    branch: str = "main"
    choice: int = 0  # the highlighted answer while a question is open
    elapsed: float = 0.0  # seconds since it started working, for the spinner
    names: tuple[tuple[str, str], ...] = ()  # (agent name, its colour): coloured in replies


def read_conversation(
    transcript: Path,
    *,
    working: bool,
    draft: str = "",
    pending: str | None = None,
    session: str = "agentmanager",
    cwd: str = CWD,
    choice: int = 0,
) -> Conversation:
    """A session's transcript as conversation entries, oldest first."""
    entries: list[Entry] = []
    outputs: dict[str, str] = {}
    try:
        lines = transcript.read_text(encoding="utf-8").splitlines()
    except OSError:
        lines = []
    for line in lines:
        try:
            record = json.loads(line)
        except ValueError:
            continue
        message = record.get("message") if isinstance(record, dict) else None
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        if record.get("type") == "user":
            if isinstance(content, str):
                entries.append(Entry("prompt", content))
            for block in content if isinstance(content, list) else []:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    outputs[str(block.get("tool_use_id"))] = str(block.get("content", ""))
            continue
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text" and str(block.get("text", "")).strip():
                entries.append(Entry("reply", str(block["text"])))
            elif block.get("type") == "tool_use":
                raw = block.get("input")
                tool_input: dict[str, Any] = raw if isinstance(raw, dict) else {}
                detail = tool_input.get("command") or tool_input.get("file_path") or ""
                header, options = "", tuple[tuple[str, str], ...]()
                if block.get("name") == ASK:
                    detail, header, options = _question(tool_input)
                entries.append(
                    Entry(
                        "tool",
                        str(detail),
                        tool=str(block.get("name", "?")),
                        tool_id=str(block.get("id", "")),
                        header=header,
                        options=options,
                    )
                )
    done = [
        replace(e, output=outputs.get(e.tool_id))
        if e.kind == "tool" and e.tool_id != pending
        else e
        for e in entries
    ]
    return Conversation(tuple(done), working, draft, session=session, cwd=cwd, choice=choice)


def _question(tool_input: dict[str, Any]) -> tuple[str, str, tuple[tuple[str, str], ...]]:
    """The first question of an AskUserQuestion call: its text, chip and choices."""
    questions = tool_input.get("questions")
    first = questions[0] if isinstance(questions, list) and questions else {}
    if not isinstance(first, dict):
        return "", "", ()
    options = tuple(
        (str(o.get("label", "")), str(o.get("description", "")))
        for o in first.get("options", [])
        if isinstance(o, dict)
    )
    return str(first.get("question", "")), str(first.get("header", "")), options


def _answer(output: str) -> str:
    """The chosen label from an AskUserQuestion result (``"question"="answer"``)."""
    match = re.search(r'="([^"]*)"', output)
    return match.group(1) if match else output


def _wrap(text: str, width: int, first: str = "", rest: str = "") -> list[str]:
    return textwrap.wrap(
        sanitize_display(text),
        width=max(width, 10),
        initial_indent=first,
        subsequent_indent=rest,
        break_on_hyphens=False,
        break_long_words=True,
    ) or [first.rstrip()]


def _clip(line: str, width: int) -> str:
    return line if len(line) <= width else line[: width - 1] + "…"


def _input(typed: list[Text], session: str, color: str, width: int) -> list[Text]:
    """Claude Code's input area: the prompt between two rules in the session's colour (as
    Claude Code's ``/color`` sets them), with the session's name on the top one."""
    label = f" {sanitize_display(session)} ─"
    top = Text("─" * max(width - len(label), 0) + label, style=color)
    lines = []
    for line in typed:
        line = line.copy()
        line.truncate(width, overflow="ellipsis")
        lines.append(line)
    return [top, *lines, Text("─" * width, style=color)]


VERSION = "v2.1.332"


def _welcome(width: int, cwd: str) -> list[Text]:
    """Claude Code's start-up banner, as text: version, model and folder. (No logo: this is
    a simulation in someone else's project, not Anthropic's artwork.)"""
    facts = [
        Text.assemble(("Claude Code ", "bold"), (VERSION, "dim")),
        Text("Opus 5.5 with xhigh effort", style="dim"),
        Text(sanitize_display(cwd), style="dim"),
    ]
    lines = []
    for fact in facts:
        line = Text(" ")
        line.append_text(fact)
        line.truncate(width, overflow="ellipsis")
        lines.append(line)
    return [Text(""), *lines, Text(""), Text("")]


# How Claude Code sums up a run of tool calls: (noun, plural, done verb, doing verb).
_TOOL_WORDS = {
    "Bash": ("shell command", "shell commands", "ran", "running"),
    "Read": ("file", "files", "read", "reading"),
    "Edit": ("file", "files", "edited", "editing"),
    "Write": ("file", "files", "wrote", "writing"),
    "Grep": ("pattern", "patterns", "searched for", "searching for"),
    "Glob": ("pattern", "patterns", "searched for", "searching for"),
}


def _summary(group: list[Entry], doing: bool) -> str:
    """'Read 2 files, ran 1 shell command' (or 'Reading …, running …' while one still runs)."""
    counts: dict[tuple[str, str, str], int] = {}
    for entry in group:
        noun, plural, done, ing = _TOOL_WORDS.get(entry.tool, ("tool", "tools", "used", "using"))
        key = (ing if doing else done, noun, plural)
        counts[key] = counts.get(key, 0) + 1
    parts = [
        f"{verb} {count} {noun if count == 1 else plural}"
        for (verb, noun, plural), count in counts.items()
    ]
    text = ", ".join(parts)
    return text[:1].upper() + text[1:]


def _reply(text: str, names: tuple[tuple[str, str], ...], width: int) -> list[Text]:
    """A reply as Claude Code renders it: ``**bold**``, ```code``` in blue, a blank line between
    paragraphs (so a line that matters stands alone), and agent names in their colours."""
    lines: list[Text] = []
    for index, raw in enumerate(text.split("\n\n")):
        paragraph = sanitize_display(raw)
        styled = Text()
        code: list[tuple[int, int]] = []
        last = 0
        for match in _MARKUP.finditer(paragraph):
            styled.append(paragraph[last : match.start()])
            if match.group(1) is not None:
                styled.append(match.group(1), style="bold")
            else:
                code.append((len(styled), len(styled) + len(match.group(2))))
                styled.append(match.group(2))
            last = match.end()
        styled.append(paragraph[last:])
        for name, color in names:
            styled.highlight_regex(rf"(?<![\w-]){re.escape(name)}(?![\w-])", color)
        for start, end in code:  # last, so a name inside `code` stays blue
            styled.stylize(CODE, start, end)
        for number, line in enumerate(styled.wrap(_WRAPPER, max(width - 2, 10))):
            bullet = "● " if index == 0 and number == 0 else "  "
            lines.append(Text.assemble(bullet, line))
        lines.append(Text(""))
    return lines


def _tools(group: list[Entry], width: int) -> list[Text]:
    """A run of tool calls: one dim summary line once done; while the last still runs, the
    summary in progress and that call's command (or file) under it."""
    current = group[-1]
    if current.output is not None:
        return [Text(_clip(f"  {_summary(group, doing=False)}", width), style="dim"), Text("")]
    head = Text()
    head.append("● ", style="dim")
    head.append(f"{_summary(group, doing=True)}…", style="bold")
    detail = f"$ {current.text}" if current.tool == "Bash" else current.text
    lines = _wrap(detail, width - 5, "  ⎿  ", "     ")[:3]
    return [head, *[Text(line, style="dim") for line in lines], Text("")]


# The status line under the input box is the author's own Claude Code status line, redrawn
# here: nominal state shows nothing, so every segment that appears is news. The model, effort
# and context window shown are demo settings.
_BRANCH, _WORKTREES, _MODEL, _EFFORT, _OK, _DIM = 114, 109, 81, 245, 114, 247
_BAR_CELLS = 10
_EIGHTHS = "▏▎▍▌▋▊▉"
WINDOW = 1_000_000  # agentmanager runs with a 1M context window


def _context_bar(used: int) -> str:
    """Ten cells with eighth-block resolution (80 steps), like the original."""
    eighths = min(max(used * _BAR_CELLS * 8 // WINDOW, 0), _BAR_CELLS * 8)
    full, part = divmod(eighths, 8)
    bar = "█" * full + (_EIGHTHS[part - 1] if part else "")
    return bar + "░" * (_BAR_CELLS - len(bar))


def _left(tokens: int) -> str:
    if tokens >= 1_000_000:
        return f"{tokens / 1_000_000:.1f}M left"
    return f"{tokens // 1000}k left"


def status_line(conversation: Conversation, width: int) -> list[Text]:
    """Session name; repo, branch and worktrees; model, context bar and headroom; last message."""
    title = Text(sanitize_display(conversation.session), style=f"bold {conversation.color}")
    git = Text(sanitize_display(conversation.repo), style=conversation.repo_color)
    git.append("  ")
    git.append(sanitize_display(conversation.branch), style=f"color({_BRANCH})")
    if conversation.worktrees:
        git.append("  ")
        git.append(f"wt{conversation.worktrees}", style=f"color({_WORKTREES})")
    used = conversation.context_tokens or 0
    percent = used * 100 // WINDOW
    session = Text("Opus 5.5", style=f"color({_MODEL})")
    session.append(" xhigh", style=f"color({_EFFORT})")
    session.append("  ")
    session.append(f"{_context_bar(used)} {percent}%", style=f"color({_OK})")
    session.append("  ")
    session.append(_left(WINDOW - used), style=f"color({_DIM})")
    rows = [title, git, session]
    last = next((e.text for e in reversed(conversation.entries) if e.kind == "prompt"), None)
    if last:
        rows.append(Text(_clip(f"› {sanitize_display(last)}", width), style=f"color({_DIM})"))
    return rows


def _asked(entry: Entry, width: int) -> list[Text]:
    """An answered question, as Claude Code records it in the conversation."""
    first = Text()
    first.append("● ", style="green")
    first.append("User answered Claude's questions:")
    answer = _answer(entry.output or "")
    lines = _wrap(f"· {entry.text} → {answer}", width - 5, "  ⎿  ", "       ")
    return [first, *[Text(line, style="dim") for line in lines], Text("")]


def _popup(entry: Entry, choice: int, width: int) -> list[Text]:
    """An open AskUserQuestion, drawn just above the input box."""
    lines = [Text("─" * width, style="dim")]
    chip = Text()
    chip.append(" ☐ ", style="dim")
    chip.append(f" {sanitize_display(entry.header)} ", style="bold #000000 on #b1b9f9")
    lines += [chip, Text("")]
    lines += [Text(line, style="bold") for line in _wrap(entry.text, width - 1, " ", " ")]
    lines.append(Text(""))
    choices = [*entry.options, ("Type something.", "")]
    for index, (label, description) in enumerate(choices):
        picked = index == choice
        row = Text()
        row.append("❯ " if picked else "  ", style=CHOICE)
        row.append(f"{index + 1}. {sanitize_display(label)}", style=CHOICE if picked else "")
        lines.append(row)
        if description:
            lines.append(Text(_clip(f"     {sanitize_display(description)}", width), style="dim"))
    lines += [Text(""), Text(" Enter to select · ↑/↓ to navigate · Esc to cancel", style="dim")]
    return lines


def _spinner(conversation: Conversation, width: int) -> Text:
    """``✢ Coordinating… (22s · ↓ 1.0k tokens · still thinking with xhigh effort)``, loosely as
    Claude Code draws it: the token count is only a plausible one for the time."""
    verb = "Coordinating" if conversation.session == "agentmanager" else "Working"
    seconds = int(max(conversation.elapsed, 0.0))
    count = seconds * 45
    tokens = str(count) if count < 1000 else f"{count / 1000:.1f}k"
    line = Text()
    line.append(f"{GLYPHS[seconds % len(GLYPHS)]} {verb}…", style=ACCENT)
    line.append(f" ({seconds}s · ↓ {tokens} tokens · ", style=GREY)
    still = "still " if seconds >= 10 else ""
    line.append(f"{still}thinking with xhigh effort", style=THINKING)
    line.append(")", style=GREY)
    line.truncate(width, overflow="ellipsis")
    return line


def pane_lines(conversation: Conversation, width: int, height: int) -> list[Text]:
    """The session's visible lines, newest at the bottom, exactly ``height`` long."""
    body = _welcome(width, conversation.cwd)
    question: Entry | None = None
    group: list[Entry] = []
    for entry in [*conversation.entries, None]:
        if entry is not None and entry.kind == "tool" and entry.tool != ASK:
            group.append(entry)
            continue
        if group:
            body += _tools(group, width)
            group = []
        if entry is None:
            break
        if entry.kind == "tool":  # a question
            if entry.output is None:
                question = entry  # still open: drawn as the popup above the input
            else:
                body += _asked(entry, width)
        elif entry.kind == "prompt":  # a sent prompt: white on a grey band, as Claude Code shows it
            lines = _wrap(entry.text, width - 1, "❯ ", "  ")
            body += [Text(line.ljust(width), style=PROMPT) for line in lines]
            body.append(Text(""))
        else:
            body += _reply(entry.text, conversation.names, width)
    if conversation.working:
        body += [_spinner(conversation, width), Text("")]
    typed = [Text(line, style=TYPED) for line in _wrap(conversation.draft, width - 3, "❯ ", "  ")]
    if not conversation.draft:
        typed = [Text("❯ ", style=TYPED)]
    typed[-1].append(" ", style="reverse")  # the cursor
    popup = _popup(question, conversation.choice, width) if question else []
    prompt = [
        *popup,
        *_input(typed, conversation.session, conversation.color, width),
    ]  # a question sits above
    footer = [*prompt, *status_line(conversation, width)]
    if len(footer) > height - 1:  # a short pane: keep the bottom (input and status) in view
        footer = footer[len(footer) - max(height - 1, 0) :]
    room = max(height - len(footer), 0)
    visible = body[-room:] if room else []
    return [*visible, *([Text("")] * (room - len(visible))), *footer]


def render_with_manager(
    snapshot: Snapshot,
    conversation: Conversation,
    *,
    width: int,
    height: int | None,
    attached: Conversation | None = None,
    selected: str | None = None,
    watch: bool = True,
) -> RenderableType:
    """agentmanager's session and the readout, side by side in two equal panes."""
    return layout_with_manager(
        snapshot,
        conversation,
        width=width,
        height=height,
        attached=attached,
        selected=selected,
        watch=watch,
    )[0]


def layout_with_manager(
    snapshot: Snapshot,
    conversation: Conversation,
    *,
    width: int,
    height: int | None,
    attached: Conversation | None = None,
    selected: str | None = None,
    selected_id: str | None = None,
    hint: str | None = None,
    keys: bool = True,
    watch: bool = True,
    top: str | None = None,
) -> tuple[RenderableType, dict[int, str], int]:
    """The two panes, which screen row shows which agent, and the readout's first column.

    agentmanager stays on the left. The right pane is the readout, with ``selected`` (an agent
    name) or ``selected_id`` highlighted, or, while the user has opened an agent from it,
    that agent's session (``attached``), as ``claude attach`` shows it in the same pane.
    """
    from agentview.render import render_layout

    pane = (width - 1) // 2
    readout_width = width - pane - 1
    if selected is not None:
        selected_id = next((a.id for a in snapshot.agents if a.name == selected), selected_id)
    if pane < MIN_PANE:  # too narrow for two panes: the readout alone
        alone, alone_rows = render_layout(
            snapshot,
            width=width,
            height=height,
            watch=watch,
            selected=selected_id,
            hint=hint,
            keys=keys,
            top=top,
        )
        return alone, alone_rows, 0
    lines = height if height is not None else 42
    conversation = _with_snapshot(conversation, snapshot)
    grid = Table.grid(padding=0)
    grid.add_column(width=pane, no_wrap=True)
    grid.add_column(width=1, no_wrap=True)
    grid.add_column(width=readout_width, no_wrap=True)
    left = Group(*[_padded(line, pane) for line in pane_lines(conversation, pane - 1, lines)])
    divider = Text("\n".join(["│"] * lines), style="dim")
    rows: dict[int, str] = {}
    if attached is not None:
        session = _with_snapshot(attached, snapshot)
        shown = pane_lines(session, readout_width - 1, lines)
        right: RenderableType = Group(*[_padded(line, readout_width) for line in shown])
    else:
        right, rows = render_layout(
            snapshot,
            width=readout_width - 1,
            height=lines,
            header=False,
            watch=watch,
            selected=selected_id,
            hint=hint,
            keys=keys,
            top=top,
        )
    grid.add_row(left, divider, _indent(right))
    return grid, rows, pane + 2


def _with_snapshot(conversation: Conversation, snapshot: Snapshot) -> Conversation:
    """Fill the status line's live facts from the same snapshot the readout shows."""
    from agentview.colors import AGENT_STYLES

    agent = next((a for a in snapshot.agents if a.name == conversation.session), None)
    if agent is None:
        return conversation
    found = next(
        (
            (repo, wt)
            for repo in snapshot.repos
            for wt in repo.worktrees
            if wt.id == agent.worktree_id
        ),
        None,
    )
    changes: dict[str, Any] = {
        "context_tokens": agent.context_tokens,
        "color": AGENT_STYLES[agent.color],
    }
    if found is not None:
        repo, wt = found
        changes["repo"] = repo.label
        changes["repo_color"] = repo.color
        changes["branch"] = wt.branch or "HEAD"
        changes["worktrees"] = sum(1 for w in repo.worktrees if not w.is_main)
    return replace(conversation, **changes)


def _padded(line: Text, width: int) -> Text:
    line = line.copy()
    line.truncate(width - 1, overflow="ellipsis", pad=True)
    return line


def _indent(renderable: RenderableType) -> RenderableType:
    from rich.padding import Padding

    return Padding(renderable, (0, 0, 0, 1))
