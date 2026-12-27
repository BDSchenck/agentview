"""Turn a :class:`~agentview.model.Snapshot` into Rich text.

The screen has four sections, AGENTS, ACTIVITY, WORKTREES and TODAY, under a one-line header.
Layout adapts to width (wide >= 100 columns, narrow >= 60, tiny below that). In watch mode it
also fits the terminal height by clipping whole groups and saying how many were hidden.

Every string that came from outside agentview (names, paths, branches, tool names, targets)
passes through :func:`~agentview.paths.sanitize_display` here, so nothing read from a transcript
or a file name can put an escape sequence on the terminal.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from rich.cells import cell_len
from rich.console import Group, RenderableType
from rich.text import Text

from agentview.colors import AGENT_STYLES
from agentview.model import (
    ATTENTION_ORDER,
    MANAGER_NAME,
    QUIET_AFTER,
    Activity,
    Agent,
    Outcome,
    PullRequest,
    PullState,
    Repo,
    Snapshot,
    Worktree,
    asks_user,
    attention,
)
from agentview.paths import sanitize_display as _safe

WIDE = 100
NARROW = 60
MIN_WIDTH = 40
MIN_HEIGHT = 12
ROOMY_HEIGHT = 24  # below this, sections are not separated by blank lines
CONTEXT_WIDTH = 8  # the widest values: "990k ctx" and "1.2m ctx"
CONTEXT_FROM = 76  # narrower terminals leave the context column out

DIM = "dim"
WARN = "bold yellow"
SELECTED = "on #2f3550"  # the highlighted agent row
WATCH_HINT = "↑↓ select · Enter open · q quit"
ADDED = "green"
DELETED = "red"
# Shorter words for a status column too narrow for an agent's ``outcome_text``.
SHORT_OUTCOME: dict[Outcome, str] = {
    "uncommitted_work": "uncommitted work",
    "no_changes": "no changes",
    "merged": "merged, closable",
    "nothing_to_merge": "nothing to merge",
}
OUTCOME_STYLES: dict[Outcome, str] = {
    "needs_you": WARN,
    "failed": "bold red",
    "ready_to_review": "bold green",
    "uncommitted_work": "yellow",
}

OWN_TROUBLE: tuple[Outcome, ...] = ("working", "failed", "stopped", "uncommitted_work")
PULL_TEXT: dict[PullState, str] = {
    "in_review": "in review",
    "checks_running": "checks running",
    "checks_failed": "checks failed",
    "changes_requested": "changes requested",
    "ready_to_merge": "ready to merge",
    "needs_your_ok": "needs your OK",
}
PULL_STYLES: dict[PullState, str] = {
    "checks_failed": "red",
    "changes_requested": "yellow",
    "ready_to_merge": "green",
    "needs_your_ok": WARN,
}
OLD_AFTER = timedelta(minutes=5)  # GitHub is asked every minute: an older answer shows its age


@dataclass(frozen=True)
class _Layout:
    name: int
    status: int
    graph: int  # 0 = no graph (tiny layout)
    label: int
    branch: int
    act_agent: int
    act_tool: int
    act_rows: int
    untracked_word: str
    shared_word: str


def _layout(width: int) -> _Layout:
    if width >= WIDE:
        return _Layout(14, 26, 14, 18, 20, 14, 12, 8, "untracked", "shared worktree")
    if width >= NARROW:
        return _Layout(12, 21, 9, 14, 14, 10, 8, 5, "new", "shared")
    return _Layout(10, 16, 0, 12, 10, 8, 6, 5, "new", "shared")


# --------------------------------------------------------------------------- formatting


def format_age(timestamp: datetime | None, now: datetime) -> str:
    """``42s``, ``5m``, ``3h`` or ``2d``; ``?`` when unknown; future times read as ``0s``."""
    if timestamp is None:
        return "?"
    seconds = max(0, int((now - timestamp).total_seconds()))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 86400:
        return f"{seconds // 3600}h"
    return f"{seconds // 86400}d"


def format_count(value: int) -> str:
    """``950``, ``44.1k``, ``3m``."""
    if value < 1000:
        return str(value)
    # Integer arithmetic only: a transcript could hold a count too large for a float.
    scale, unit = (100, "k") if value < 1_000_000 else (100_000, "m")
    whole, tenth = divmod((value + scale // 2) // scale, 10)
    return f"{whole}{unit}" if tenth == 0 else f"{whole}.{tenth}{unit}"


def format_context(tokens: int | None) -> str:
    """An agent's context use rounded: ``<10k``, ``120k`` (nearest 10k), ``1.2m`` (nearest 100k,
    from a million)."""
    if tokens is None:
        return ""
    tens = (tokens + 5_000) // 10_000  # integer rounding: counts can exceed float precision
    if tens == 0:
        return "<10k"
    if tens < 100:
        return f"{tens * 10}k"
    whole, tenth = divmod((tokens + 50_000) // 100_000, 10)  # from 1m: nearest 0.1m, rounded once
    return f"{whole}m" if tenth == 0 else f"{whole}.{tenth}m"


def branch_graph(ahead: int | None, behind: int | None, *, compact: bool) -> tuple[str, str]:
    """A two-row schematic of a branch against trunk.

    The top row is trunk, ending in ``●`` (trunk's tip). A branch that is behind forks off
    earlier (``┬``) by two cells per commit; commits it is ahead by hang below as ``●``. A
    worktree that is only behind sits on trunk at ``○``. Counts beyond what fits are capped in
    the drawing; the exact numbers are always printed beside it.
    """
    width, tip = (9, 4) if compact else (14, 8)
    if ahead is None or behind is None:
        return ("─" * tip + "?").ljust(width), " " * width
    top = list(("─" * tip + "●").ljust(width))
    bottom = [" "] * width
    fork = tip - 2 * min(behind, tip // 2)
    if ahead > 0:
        top[fork] = "┬"
        bottom[fork] = "└"
        position, drawn = fork + 1, 0
        while drawn < ahead and position + 1 < width:
            bottom[position], bottom[position + 1] = "─", "●"
            position += 2
            drawn += 1
        if drawn < ahead and position < width:
            bottom[position] = "+"
    elif behind > 0:
        top[fork] = "○"
    return "".join(top), "".join(bottom)


def shorten_home(path: str, home: str | None = None) -> str:
    """Show a path under the user's home directory as ``~/...``."""
    home = str(Path.home()) if home is None else home
    if not home:
        return path
    windows = "\\" in home or ":" in home
    candidate, prefix = (path.casefold(), home.casefold()) if windows else (path, home)
    if candidate == prefix:
        return "~"
    for separator in ("/", "\\"):
        if candidate.startswith(prefix.rstrip("/\\") + separator):
            return "~" + path[len(home.rstrip("/\\")) :].replace("\\", "/")
    return path


def _cell(value: str | Text, width: int, style: str = "") -> Text:
    text = value.copy() if isinstance(value, Text) else Text(value, style=style)
    text.truncate(max(width, 0), overflow="ellipsis", pad=True)
    return text


def _clip(line: Text, width: int) -> Text:
    line = line.copy()
    line.no_wrap = True
    line.truncate(width, overflow="ellipsis")
    return line


def _rule(title: str, width: int) -> Text:
    return Text.assemble((title, "bold"), " ", ("─" * max(width - len(title) - 1, 0), DIM))


# --------------------------------------------------------------------------- sections


class _Renderer:
    def __init__(
        self,
        snapshot: Snapshot,
        width: int,
        height: int | None,
        watch: bool,
        header: bool,
        selected: str | None,
        hint: str | None,
        keys: bool,
        top: str | None,
    ) -> None:  # as in render_layout
        self.snap, self.width, self.height, self.watch = snapshot, width, height, watch
        self.show_header, self.hint, self.keys = header, hint, keys
        self.selected, self.top = selected, top
        # id() of each agent's first line -> (that line, kept alive so the id stays unique, agent id)
        self.agent_lines: dict[int, tuple[Text, str]] = {}
        self.rows: dict[int, str] = {}  # after render: screen row -> agent id
        self.layout = _layout(width)
        self.now = snapshot.generated_at
        self.worktrees: dict[str, tuple[Repo, Worktree]] = {
            wt.id: (repo, wt) for repo in snapshot.repos for wt in repo.worktrees
        }
        self.agents = {a.id: a for a in snapshot.agents}

    # ---------------------------------------------------------------- header / footer

    def header(self) -> Text:
        snap = self.snap
        # Ended sessions (--all) are not counted; finished agents still in Claude Code's list are.
        count = sum(1 for a in snap.agents if a.status != "dead" or a.job_state)
        wants = self.wants()
        parts = [wants] if wants else []
        parts += [
            Text("agentview", style="bold"),
            Text(_plural(count, "agent"), style=DIM),
            Text(_plural(len(snap.repos), "repo"), style=DIM),
        ]
        tz = timezone.utc if snap.demo else None
        right = Text(snap.generated_at.astimezone(tz).strftime("%H:%M:%S"), style=DIM)
        if snap.demo:
            right.append("  ·  ", style=DIM)
            right.append("DEMO", style=WARN)
        separator = Text("  ·  ", style=DIM)
        left = separator.join(parts)
        while len(parts) > 1 and left.cell_len + right.cell_len + 2 > self.width:
            parts.pop()  # the counts come first and go last
            left = separator.join(parts)
        if left.cell_len > self.width:
            left = self.wants(brief=True)
            if left.cell_len > self.width:  # drop whole counts, never cut one in two
                cut = left.plain.rfind(", ", 0, self.width - 1)
                left = Text.assemble(left[: cut + 2], ("…", DIM))
        gap = self.width - left.cell_len - right.cell_len
        if gap < 2:
            return _clip(left, self.width)
        return Text.assemble(left, " " * gap, right)

    def wants(self, brief: bool = False) -> Text:
        """``2 need you, 1 failed, 1 ready to review, 2 to check, 3 working, 1 to close``, without
        the zeros. agentmanager coordinates the work, so it is not counted as working."""
        counts = Counter(
            wanted
            for a in self.snap.agents
            if (wanted := attention(a)) != "working" or a.name != MANAGER_NAME
        )
        need = counts["needs_you"]
        shown = [
            (need, "needs you" if need == 1 else "need you", WARN),
            (counts["failed"], "failed", OUTCOME_STYLES["failed"]),
            (
                counts["ready_to_review"],
                "to review" if brief else "ready to review",
                OUTCOME_STYLES["ready_to_review"],
            ),
            (counts["to_check"], "to check", OUTCOME_STYLES["uncommitted_work"]),
            (counts["working"], "working", ""),
            (counts["to_close"], "to close", DIM),
        ]
        return Text(", ").join(Text(f"{n} {word}", style=style) for n, word, style in shown if n)

    def notice(self) -> Text | None:
        if not self.snap.notices:
            return None
        more = len(self.snap.notices) - 1
        text = "! " + _safe(self.snap.notices[0]) + (f"  (+{more} more)" if more else "")
        return _clip(Text(text, style=DIM), self.width)

    def today(self) -> Text:
        """Agents and calls on the left, tokens on the right."""
        t = self.snap.today
        narrow = self.width < WIDE
        calls = "calls" if narrow else "tool calls"
        # Totals cover every session active today, including agents that have since closed.
        when = "" if narrow else " today"
        left = Text(f"{_plural(t.agents, 'agent')}{when} · {t.tool_calls} {calls}")
        right = Text(f"{format_count(t.tokens_in)} in / {format_count(t.tokens_out)} out")
        gap = self.width - left.cell_len - right.cell_len
        if gap < 2:
            return _clip(Text.assemble(left, " · ", right), self.width)
        return Text.assemble(left, " " * gap, right)

    def _footer_rule(self) -> Text:
        """TODAY's rule; in watch mode it ends with the keys (or a short message) on the right."""
        rule = _rule("TODAY", self.width)
        if not self.watch:
            return rule
        if self.hint:
            note = Text(_safe(self.hint), style=WARN)
        else:
            note = Text(WATCH_HINT if self.keys else "Ctrl+C to exit", style=DIM)
        room = self.width - len("TODAY ─ ")
        if room < 8:
            return rule
        note.truncate(room, overflow="ellipsis")  # a long message is shortened, never dropped
        rule.truncate(self.width - note.cell_len - 1)
        return Text.assemble(rule, " ", note)

    # ---------------------------------------------------------------- agents

    def _where(self, agent: Agent) -> Text:
        if agent.worktree_id and agent.worktree_id in self.worktrees:
            repo, wt = self.worktrees[agent.worktree_id]
            where = Text(_safe(wt.label), style=repo.color)
            branch = wt.branch or ("detached" if wt.is_detached else None)
            if branch:
                where.append(" · ", style=DIM)
                where.append(_safe(branch), style=DIM)
            return where
        return Text(_safe(agent.cwd.name or str(agent.cwd)), style=DIM)

    def _status(self, agent: Agent) -> Text:
        text = _safe(agent.status_text)
        pull = agent.pull_request
        if pull is not None and not asks_user(agent):
            # What the agent itself does or left behind comes first; its details tell the rest.
            own = agent.status == "busy" or agent.outcome in OWN_TROUBLE
            if pull.state == "needs_your_ok" or not own:
                return self._pull_words(pull)
        if agent.outcome and agent.outcome_text and agent.status not in ("busy", "waiting"):
            words = "between steps" if agent.outcome == "working" else _safe(agent.outcome_text)
            style = OUTCOME_STYLES.get(agent.outcome, DIM)
            commits, uncommitted = self._left_behind(agent)
            if commits or uncommitted:
                words = self._ended_with(words, commits, uncommitted)
                style = "yellow" if agent.outcome == "stopped" else style
            elif len(words) > self.layout.status:
                words = SHORT_OUTCOME.get(agent.outcome, words)
            return Text(self._with_age(words, agent.status_since), style=style)
        if agent.status == "waiting":
            return Text(self._with_age(text, agent.status_since), style=WARN)
        if agent.status == "idle":
            return Text(f"idle {format_age(agent.status_since, self.now)}", style=DIM)
        if agent.status in ("dead", "unknown"):
            return Text(text, style=DIM)
        if agent.quiet_since and self.now - agent.quiet_since > QUIET_AFTER:
            # Not "stuck": a long build is just as silent.
            quiet = Text(f"quiet {format_age(agent.quiet_since, self.now)}", style="yellow")
            beside = Text.assemble(text, (" · ", DIM), quiet)
            return beside if beside.cell_len <= self.layout.status else quiet
        return Text(text)

    def _pull_words(self, pull: PullRequest) -> Text:
        words = PULL_TEXT[pull.state]
        if self.now - pull.read_at > OLD_AFTER:  # first, so that no column cuts it off
            words = f"{format_age(pull.read_at, self.now)} old: {words}"
        return Text(words, style=PULL_STYLES.get(pull.state, ""))

    def _with_age(self, words: str, since: datetime | None) -> str:
        """``words`` and how long ago that began, if it is known and there is room."""
        aged = f"{words} {format_age(since, self.now)}" if since else words
        return aged if len(aged) <= self.layout.status else words

    def _left_behind(self, agent: Agent) -> tuple[int, bool]:
        """What a stopped or failed agent's own worktree still holds: the number of unmerged
        commits, and whether there is uncommitted work."""
        found = self.worktrees.get(agent.worktree_id or "")
        if agent.outcome not in ("stopped", "failed") or found is None or found[1].is_main:
            return 0, False
        wt = found[1]
        return wt.unmerged or 0, bool(wt.changed or wt.untracked)

    def _ended_with(self, ended: str, commits: int, uncommitted: bool) -> str:
        """``stopped, 2 commits left``, in the most telling words that fit the status column."""
        counted = _plural(commits, "commit")
        if commits and uncommitted:
            options = [f"{ended}, commits + changes"]
        elif commits:
            options = [f"{ended}, {counted} left", f"{ended}, {counted}"]
        else:
            options = [f"{ended}, uncommitted work", f"{ended}, uncommitted"]
        options += [f"{ended}, work remains", f"{ended} w/ work"]
        return next((o for o in options if len(o) <= self.layout.status), options[-1])

    def _details_of(self, agent: Agent, brief: bool) -> list[Text]:
        """What an agent was asked, what it is asking and what it reported, a line each;
        ``brief`` keeps only the most useful line."""
        lines: list[Text] = []
        wants, asks, pull = attention(agent) == "needs_you", asks_user(agent), agent.pull_request
        if pull is not None and (not brief or (wants and not asks)):  # briefly, the status says it
            link = Text.assemble(
                f"  #{pull.number} ", self._pull_words(pull), f" · {_safe(pull.url)}"
            )
            if brief:
                return [link]
            lines.append(link)
        question = agent.waiting_for or agent.result
        if asks and question:
            lines.append(Text("  ? " + _safe(question), style="yellow"))
        elif agent.result:  # its own words, not a verdict on them
            lines.append(Text("  reported: " + _safe(agent.result)))
        commits, uncommitted = self._left_behind(agent)
        if (commits or uncommitted) and not brief:  # briefly, the status says it
            left = [_plural(commits, "unmerged commit")] if commits else []
            left += ["uncommitted work"] if uncommitted else []
            lines.append(Text("  left: " + ", ".join(left), style="yellow"))
        latest = agent.latest_prompt
        if agent.task:
            asked = [Text("  › " + _safe(agent.task), style=DIM)]
            if latest and not _same_prompt(latest, agent.task):
                asked.append(Text("  › latest: " + _safe(latest), style=DIM))
        else:
            asked = [Text("  › " + _safe(latest), style=DIM)] if latest else []
        if brief:
            return lines or asked[-1:]
        return [*lines, *asked] if wants else [*asked, *lines]

    def agent_groups(self, compact: bool = False, brief: bool = False) -> list[list[Text]]:
        lay = self.layout
        groups: list[list[Text]] = []
        for agent in self.snap.agents:
            color = AGENT_STYLES[agent.color]
            first = Text.assemble(
                ("○ " if agent.status == "dead" else "● ", color),  # hollow: not running
                _cell(_safe(agent.name), lay.name, f"bold {color}"),
                "  ",
                _cell(self._status(agent), lay.status),
                "  ",
            )
            if self.width >= CONTEXT_FROM:  # room to label it: "120k ctx"
                used = format_context(agent.context_tokens)
                first.append_text(_cell(f"{used} ctx" if used else "", CONTEXT_WIDTH, DIM))
                first.append("  ")
            if agent.provider == "codex":  # before the place, which narrow terminals cut short
                first.append("codex ", style=DIM)
            first.append_text(self._where(agent))
            first = _clip(first, self.width)
            if agent.id == self.selected:
                first.pad_right(self.width - first.cell_len)
                first.stylize(SELECTED)
            self.agent_lines[id(first)] = (first, agent.id)
            group = [first]
            if not compact:
                group += [_clip(line, self.width) for line in self._details_of(agent, brief)]
                for sub in agent.subagents:
                    indent = "  " * min(max(sub.spawn_depth, 1), 3)
                    line = Text.assemble(
                        (indent + "└─ ", DIM),
                        _cell(_safe(sub.name), lay.name + lay.status // 2, color),
                        "  ",
                        (_safe(sub.status_text), ""),
                    )
                    group.append(_clip(line, self.width))
            groups.append(group)
        return groups

    # ---------------------------------------------------------------- activity

    def _activity_name(self, act: Activity) -> str:
        """``agent/subagent``, or only the subagent's own name where both do not fit: the colour
        already says whose it is."""
        label = _safe(act.agent_name)
        parent = self.agents.get(act.session_id)
        if act.subagent_id is None or parent is None or cell_len(label) <= self.layout.act_agent:
            return label
        return label.removeprefix(_safe(parent.name) + "/")

    def activity_lines(self, limit: int) -> list[Text]:
        lay = self.layout
        lines: list[Text] = []
        for act in self.snap.activity[:limit]:
            if act.relative_target and act.worktree_id in self.worktrees:
                repo, wt = self.worktrees[act.worktree_id]
                target = Text.assemble(
                    (_safe(wt.label), repo.color), (":", DIM), _safe(act.relative_target)
                )
            elif act.target_kind == "file":
                target = Text(_safe(shorten_home(act.target)))
            else:
                target = Text(_safe(act.target))
            line = Text.assemble(
                (format_age(act.timestamp, self.now).rjust(4), DIM),
                "  ",
                _cell(self._activity_name(act), lay.act_agent, AGENT_STYLES[act.agent_color]),
                "  ",
                _cell(_safe(act.tool), lay.act_tool),
                "  ",
                target,
            )
            lines.append(_clip(line, self.width))
        return lines

    # ---------------------------------------------------------------- worktrees

    def _branch_text(self, wt: Worktree) -> str:
        if wt.is_prunable:
            return "missing"
        if wt.head_sha is None:
            return "unborn"
        if wt.is_detached or not wt.branch:
            return "detached"
        return _safe(wt.branch)

    def _markers(self, wt: Worktree) -> Text:
        markers = Text()
        for agent_id in wt.agent_ids:
            agent = self.agents.get(agent_id)
            if agent:
                markers.append("●", style=AGENT_STYLES[agent.color])
        if wt.shared:
            markers.append(("  " if markers else "") + self.layout.shared_word, style=WARN)
        return markers

    @staticmethod
    def _num(value: int | None) -> str:
        return "?" if value is None else str(value)

    def _arrows(self, wt: Worktree) -> Text:
        style = DIM if not wt.ahead and not wt.behind else ""
        return Text(f"↑{self._num(wt.ahead)} ↓{self._num(wt.behind)}", style=style)

    def _details(self, wt: Worktree) -> Text:
        parts = Text()

        def add(text: str, style: str) -> None:
            if parts:
                parts.append(" · ", style=DIM)
            parts.append(text, style=style)

        parts.append(f"+{self._num(wt.added)}", style=ADDED if wt.added else DIM)
        parts.append(" ")
        parts.append(f"-{self._num(wt.deleted)}", style=DELETED if wt.deleted else DIM)
        add(f"{self._num(wt.changed)} changed", "" if wt.changed else DIM)
        add(f"{self._num(wt.untracked)} {self.layout.untracked_word}", "" if wt.untracked else DIM)
        if wt.head_sha:
            add(wt.head_sha[:7], DIM)
        if wt.stale:
            add("stale", DIM)
        return parts

    def worktree_groups(self, compact: bool = False) -> list[list[Text]]:
        one_line = compact or self.layout.graph == 0
        groups: list[list[Text]] = []
        for repo in self.snap.repos:
            heading = Text(_safe(repo.label), style=f"bold {repo.color}")
            trunk = f"  ·  trunk {_safe(repo.trunk)}" if repo.trunk else "  ·  no trunk"
            heading.append(trunk, style=DIM)
            lines = [heading]
            for wt in repo.worktrees:
                lines += self._worktree(repo, wt, one_line)
            groups.append([_clip(line, self.width) for line in lines])
        return groups

    def _worktree(self, repo: Repo, wt: Worktree, one_line: bool) -> list[Text]:
        if wt.is_bare:
            return [Text("  bare repository", style=DIM)]
        label = _cell(_safe(wt.label), self.layout.label, repo.color)
        branch = _cell(self._branch_text(wt), self.layout.branch, DIM)
        cells = [label, branch, self._arrows(wt)]
        if one_line:
            dirty = f"~{self._num(wt.changed)} ?{self._num(wt.untracked)}"
            cells.append(Text(dirty, style="" if (wt.changed or wt.untracked) else DIM))
            return [Text.assemble("  ", Text(" ").join([*cells, self._markers(wt)]))]
        top, bottom = branch_graph(wt.ahead, wt.behind, compact=self.width < WIDE)
        graph = Text("  " + top, style=DIM)
        return [
            Text("  ").join([graph, *cells, self._markers(wt)]),
            Text.assemble(("  " + bottom, DIM), "  ", self._details(wt)),
        ]

    # ---------------------------------------------------------------- assembly

    def _too_small(self) -> RenderableType:
        return Group(
            _clip(Text("agentview", style="bold"), self.width),
            _clip(Text(f"Resize terminal to at least {MIN_WIDTH}×{MIN_HEIGHT}"), self.width),
        )

    def render(self) -> RenderableType:
        if self.width < MIN_WIDTH or (self.height is not None and self.height < MIN_HEIGHT):
            return self._too_small()

        header = [self.header()] if self.show_header else []
        notice = self.notice()
        if notice is not None:
            header.append(notice)
        roomy = self.height is None or self.height >= ROOMY_HEIGHT
        available = None
        if self.height is not None:
            # Fixed lines: a rule (and a blank line when roomy) per section, plus the TODAY line.
            fixed = len(header) + 4 * (2 if roomy else 1) + 1 - (0 if header or not roomy else 1)
            available = self.height - fixed
            if available < 3:  # AGENTS, ACTIVITY and WORKTREES need a line each
                return self._too_small()

        lines: list[Text] = [*header]
        for title, body in self._sections(available):
            if roomy and lines:
                lines.append(Text(""))
            lines += [_rule(title, self.width), *body]
        footer = [self._footer_rule(), self.today()]
        if roomy:
            footer.insert(0, Text(""))
        if self.height is not None:  # TODAY is a footer: pinned to the bottom row
            lines += [Text("")] * max(self.height - len(lines) - len(footer), 0)
        self.rows = {
            row: self.agent_lines[id(line)][1]
            for row, line in enumerate(lines)
            if id(line) in self.agent_lines and self.agent_lines[id(line)][0] is line
        }
        return Group(*lines, *footer)

    def _sections(self, available: int | None) -> list[tuple[str, list[Text]]]:
        """AGENTS, ACTIVITY and WORKTREES, which share ``available`` lines if that is limited."""
        agents, trees = self.agent_groups(), self.worktree_groups()
        calls = len(self.snap.activity)
        shown = min(calls, self.layout.act_rows)
        activity_title, more = "ACTIVITY", False
        if available is None:
            agent_lines, tree_lines = _lines(agents), _lines(trees)
        else:
            shown = min(shown, max(1, available // 5))
            shown = self._activity_rows(shown, available, agents, trees)
            more = calls > shown > 1 and available - shown - 1 >= 2
            if calls > shown and not more:  # no line to spare for it
                activity_title += f" · {calls - shown} more calls"
            available -= max(shown, 1) + (1 if more else 0)
            agent_lines, tree_lines = self._fit(agents, trees, available)
        activity = self.activity_lines(shown) or [Text("no recent tool calls", style=DIM)]
        if more:
            activity.append(Text(f"… {calls - shown} more calls", style=DIM))
        if not self.snap.agents:
            agent_lines = [Text("no agents running — try agentview --demo", style=DIM)]
        if not self.snap.repos:
            tree_lines = [Text("no repositories found — add --root DIR", style=DIM)]
        return [("AGENTS", agent_lines), (activity_title, activity), ("WORKTREES", tree_lines)]

    def _activity_rows(
        self, rows: int, available: int, agents: list[list[Text]], trees: list[list[Text]]
    ) -> int:
        """ACTIVITY's share: ``rows``, but when height is tight it gives way before agents lose
        the line saying what they need or did, and always has fewer lines than AGENTS."""
        if _size(agents) + _size(trees) + rows + 1 <= available:
            return rows
        brief = _size(self.agent_groups(brief=True))
        spare = available - brief - _size(self.worktree_groups(compact=True))
        return max(min(rows, spare - 1, brief - 2), min(rows, 1))  # - 1: "… more calls"

    def _most_urgent_in_brief(self, brief: list[list[Text]], budget: int) -> list[list[Text]]:
        """One line per agent, with the brief details of the most urgent ones in the lines that
        WORKTREES does not need."""
        groups = self.agent_groups(compact=True)
        spare = budget - _size(groups)
        urgency = [ATTENTION_ORDER[attention(a)] for a in self.snap.agents]
        for index in sorted(range(len(groups)), key=lambda i: urgency[i]):
            more = len(brief[index]) - len(groups[index])
            if more <= spare:
                groups[index] = brief[index]
                spare -= more
        return groups

    def _fit(
        self, agents: list[list[Text]], trees: list[list[Text]], available: int
    ) -> tuple[list[Text], list[Text]]:
        """Share ``available`` (at least 2) lines between AGENTS and WORKTREES."""

        if _size(agents) + _size(trees) > available:
            trees = self.worktree_groups(compact=True)
        if _size(agents) + _size(trees) > available:
            agents = self.agent_groups(brief=True)
        # WORKTREES gives up its lines, down to one, before any agent is hidden.
        agent_budget = max(available - _size(trees), available * 55 // 100, len(agents))
        agent_budget = min(max(agent_budget, 1), available - 1)
        if _size(agents) > agent_budget:
            agents = self._most_urgent_in_brief(agents, available - _size(trees))
        if _size(agents) > agent_budget:  # not even a line each
            agent_lines = self._scrolled([group[0] for group in agents], agent_budget)
        else:
            agent_lines = _lines(agents)
        tree_lines = _take(trees, available - max(len(agent_lines), 1), "repos")
        return agent_lines, tree_lines

    def _scrolled(self, rows: list[Text], budget: int) -> list[Text]:
        """The part of a list one line per agent that keeps the selected one on screen, moved as
        little as possible since the last frame. Without a selection: the most urgent."""
        ids = [a.id for a in self.snap.agents]
        chosen = ids.index(self.selected) if self.selected in ids else None
        if budget < 3:  # no room for a note at both ends
            shown = [rows[chosen or 0]] if chosen is not None or budget > 1 else []
            note = Text(f"… {len(rows) - len(shown)} more agents", style=DIM)
            return [*shown, note][:budget]
        start = ids.index(self.top) if chosen is not None and self.top in ids else 0
        start = min(start, chosen or 0, len(rows) - (budget - 1))
        while True:
            if start == 1:
                start = 0  # the note would take the only hidden agent's line
            room = budget - (1 if start else 0)
            end = len(rows) if len(rows) - start <= room else start + room - 1
            if chosen is None or chosen < end:
                break
            start += 1 if start else 2
        shown = rows[start:end]
        if start:
            shown.insert(0, Text(f"… {start} more above", style=DIM))
        if end < len(rows):
            shown.append(Text(f"… {len(rows) - end} more agents", style=DIM))
        return shown


def _plural(count: int, noun: str) -> str:
    return f"{count} {noun}{'' if count == 1 else 's'}"


def _lines(groups: list[list[Text]]) -> list[Text]:
    return [line for group in groups for line in group]


def _size(groups: list[list[Text]]) -> int:
    return max(sum(len(g) for g in groups), 1)  # an empty section still shows one line


def _same_prompt(latest: str, task: str) -> bool:
    """Is the latest prompt still the task? Either may have been cut short with an ellipsis."""
    return latest == task or (latest.endswith("…") and task.startswith(latest[:-1].rstrip()))


def _take(groups: list[list[Text]], budget: int, noun: str) -> list[Text]:
    """At most ``budget`` lines: whole groups, then a ``… N more`` line if any were cut."""
    total = sum(len(g) for g in groups)
    if total <= budget:
        return _lines(groups)
    lines: list[Text] = []
    shown = 0
    for group in groups:
        if len(lines) + len(group) > budget - 1:
            break
        lines += group
        shown += 1
    hidden = len(groups) - shown
    if shown == 0 and budget >= 2:
        lines += groups[0][: budget - 1]  # show the most important group, even partially
        hidden -= 1
    if budget >= 1:
        more = f"… {hidden} more {noun}" if hidden else "… resize to see more"
        lines.append(Text(more, style=DIM))
    return lines


def render_snapshot(
    snapshot: Snapshot, *, width: int, height: int | None = None, watch: bool = False
) -> RenderableType:
    """:func:`render_layout` for those who only show it."""
    return render_layout(snapshot, width=width, height=height, watch=watch)[0]


def render_layout(
    snapshot: Snapshot,
    *,
    width: int,
    height: int | None = None,
    watch: bool = False,
    header: bool = True,
    selected: str | None = None,
    hint: str | None = None,
    keys: bool = True,
    top: str | None = None,
) -> tuple[RenderableType, dict[int, str]]:
    """Render a snapshot for a terminal ``width`` columns wide. Also says which row (0-based) shows
    which agent, for clicks.

    With ``height`` set (watch mode and the demo recorder) the output is clipped to fit and TODAY
    is pinned to the bottom row. ``header=False`` drops the summary line, as the side-by-side demo
    does, so AGENTS comes first. ``selected`` is the id of the highlighted agent. When there are
    more agents than lines the list scrolls to it; ``top`` is the first agent the last frame
    showed, so that it scrolls no further than it must. In watch mode ``hint`` replaces the key hint
    with a short message, and ``keys=False`` says that keys cannot be read: only the exit key is shown.
    """
    renderer = _Renderer(snapshot, width, height, watch, header, selected, hint, keys, top)
    return renderer.render(), renderer.rows
