from __future__ import annotations

import io
import json
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path

import pytest
from rich.console import Console

from agentview.model import Activity, Agent, Repo, Snapshot, Subagent, Today, Worktree
from agentview.render import (
    branch_graph,
    format_age,
    format_count,
    render_layout,
    render_snapshot,
    shorten_home,
)
from conftest import ESC, NOW


def worktree(label: str, **kw) -> Worktree:
    fields = dict(
        id=f"/r/{label}",
        repo_id="/r/.git",
        path=Path(f"/r/{label}"),
        label=label,
        branch=f"feat/{label}",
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
    fields.update(kw)
    return Worktree(**fields)


def agent(name: str, status: str = "busy", text: str = "editing", **kw) -> Agent:
    fields = dict(
        id=f"id-{name}",
        pid=1,
        name=name,
        color="blue",
        kind="interactive",
        liveness="alive",
        status=status,
        status_text=text,
        status_since=NOW - timedelta(minutes=4),
        waiting_for=None,
        cwd=Path("/r/api"),
        repo_id="/r/.git",
        worktree_id="/r/api",
        latest_prompt=f"prompt for {name}",
        latest_prompt_at=NOW,
        last_activity_at=NOW,
        started_at=NOW,
        subagents=(),
    )
    fields.update(kw)
    return Agent(**fields)


def snapshot(agents=(), repos=None, activity=(), notices=()) -> Snapshot:
    if repos is None:
        repos = (
            Repo(
                "/r/.git",
                Path("/r"),
                "harbor",
                "#60a5fa",
                "main",
                (
                    worktree("harbor", is_main=True, ahead=0, behind=0, branch="main"),
                    worktree("api", agent_ids=tuple(a.id for a in agents), shared=len(agents) > 1),
                ),
            ),
        )
    return Snapshot(
        1,
        NOW,
        False,
        tuple(agents),
        tuple(activity),
        tuple(repos),
        Today(date(2026, 1, 15), len(agents), 28, 44_100, 3_200),
        tuple(notices),
    )


def text_of(snap: Snapshot, width: int, height: int | None = None, watch: bool = False) -> str:
    console = Console(width=width, record=True, file=io.StringIO(), color_system=None)
    console.print(render_snapshot(snap, width=width, height=height, watch=watch))
    return console.export_text()


def test_format_age() -> None:
    assert format_age(None, NOW) == "?"
    assert format_age(NOW + timedelta(seconds=5), NOW) == "0s"
    assert format_age(NOW - timedelta(seconds=42), NOW) == "42s"
    assert format_age(NOW - timedelta(minutes=5), NOW) == "5m"
    assert format_age(NOW - timedelta(hours=3), NOW) == "3h"
    assert format_age(NOW - timedelta(days=2), NOW) == "2d"


def test_format_count() -> None:
    assert format_count(950) == "950"
    assert format_count(44_100) == "44.1k"
    assert format_count(3_000) == "3k"
    assert format_count(2_500_000) == "2.5m"


@pytest.mark.parametrize(
    ("ahead", "behind", "top", "bottom"),
    [
        (0, 0, "────────●     ", "              "),
        (2, 0, "────────┬     ", "        └─●─● "),
        (0, 2, "────○───●     ", "              "),
        (1, 1, "──────┬─●     ", "      └─●     "),
        (9, 0, "────────┬     ", "        └─●─●+"),
        (1, 99, "┬───────●     ", "└─●           "),
        (None, 3, "────────?     ", "              "),
    ],
)
def test_branch_graph(ahead, behind, top, bottom) -> None:
    assert branch_graph(ahead, behind, compact=False) == (top, bottom)


def test_compact_branch_graph_width() -> None:
    top, bottom = branch_graph(3, 3, compact=True)
    assert len(top) == len(bottom) == 9


def test_shorten_home() -> None:
    assert shorten_home("C:\\Users\\me\\x\\y.py", "C:\\Users\\me") == "~/x/y.py"
    assert shorten_home("c:\\users\\ME\\x", "C:\\Users\\me") == "~/x"
    assert shorten_home("/home/me/a", "/home/me") == "~/a"
    assert shorten_home("/home/meow/a", "/home/me") == "/home/meow/a"


def test_all_sections_and_states() -> None:
    sub = Subagent("id-api/a1", "id-api", "audit", None, None, 1, None, None, "reading", NOW)
    agents = [
        agent("api", subagents=(sub,)),
        agent("docs", "waiting", "needs you", waiting_for="Approve the command?", color="green"),
        agent("rev", "idle", "idle", color="pink"),
    ]
    act = Activity(
        "a",
        "id-api",
        None,
        NOW,
        "api",
        "blue",
        "Edit",
        "/r/api/src/x.py",
        "file",
        "/r/.git",
        "/r/api",
        "src/x.py",
    )
    out = text_of(snapshot(agents, activity=[act]), 110)
    for heading in ("AGENTS", "ACTIVITY", "WORKTREES", "TODAY"):
        assert heading in out
    assert "needs you" in out and "? Approve the command?" in out
    assert "idle 4m" in out
    assert "└─ audit" in out
    assert "api:src/x.py" in out
    assert "shared worktree" in out
    assert "↑2 ↓1" in out and "+8 -1" in out and "abcdef1" in out
    assert "44.1k in / 3.2k out" in out


@pytest.mark.parametrize("width", [110, 70, 50])
def test_no_line_exceeds_width(width: int) -> None:
    long_name = agent("an-extremely-long-agent-name-that-goes-on", latest_prompt="x" * 300)
    out = text_of(snapshot([long_name, agent("b")]), width)
    assert max(len(line) for line in out.splitlines()) <= width


def test_narrow_and_tiny_wording() -> None:
    narrow = text_of(snapshot([agent("a"), agent("b")]), 70)
    assert "shared" in narrow and "shared worktree" not in narrow and " new" in narrow
    tiny = text_of(snapshot([agent("a")]), 50)
    assert "┬" not in tiny and "~1 ?0" in tiny


def test_too_small() -> None:
    assert "Resize terminal" in text_of(snapshot(), 30)
    assert "Resize terminal" in text_of(snapshot(), 80, height=8)


def test_empty_states() -> None:
    out = text_of(snapshot(repos=()), 100)
    assert "no agents running — try agentview --demo" in out
    assert "no recent tool calls" in out
    assert "no repositories found — add --root DIR" in out


def test_watch_height_is_respected() -> None:
    agents = [agent(f"agent{i}") for i in range(12)]
    acts = [
        Activity(f"a{i}", "id", None, NOW, "agent0", "blue", "Read", "x", "text", None, None, None)
        for i in range(20)
    ]
    out = text_of(snapshot(agents, activity=acts), 100, height=30, watch=True)
    lines = out.rstrip("\n").splitlines()
    assert len(lines) <= 30
    assert "more agents" in out or "more calls" in out
    assert "↑↓ select · Enter open · q quit" in out


def test_untrusted_text_is_not_markup() -> None:
    out = text_of(snapshot([agent("x", latest_prompt="[bold red]hi[/bold red]")]), 100)
    assert "[bold red]hi[/bold red]" in out


def test_notice_line() -> None:
    out = text_of(snapshot(notices=("git was not found", "other")), 100)
    assert "! git was not found  (+1 more)" in out


def finished(name: str, outcome: str, **kw) -> Agent:
    from agentview.snapshot import OUTCOME_TEXT

    fields = dict(
        kind="bg", outcome=outcome, outcome_text=OUTCOME_TEXT[outcome], job_state="done",
        task=f"task for {name}", latest_prompt=f"task for {name}", result=f"{name} did it",
    )  # fmt: skip
    return replace(agent(name, "idle", "idle"), **{**fields, **kw})


def test_header_starts_with_what_needs_the_user() -> None:
    agents = [
        agent("a", "waiting", "needs you"),
        finished("b", "needs_you"),
        finished("c", "failed"),
        finished("d", "ready_to_review"),
        *(agent(f"w{i}") for i in range(3)),
        finished("e", "merged"),
    ]
    header = text_of(snapshot(agents), 110).splitlines()[0]
    assert header.startswith(
        "2 need you, 1 failed, 1 ready to review, 3 working, 1 to close  ·  agentview  ·  8 agents"
    )
    tight = text_of(snapshot(agents), 62).splitlines()[0]
    assert tight.startswith("2 need you, 1 failed, 1 ready to review, 3 working, 1 to close")
    assert "agentview" not in tight
    assert text_of(snapshot([agent("a", "waiting")]), 80).startswith("1 needs you  ·")
    assert text_of(snapshot([agent("a", "idle")]), 80).startswith("agentview  ·  1 agent")


@pytest.mark.parametrize("width", [110, 70, 50])
def test_every_outcome_is_legible_without_colour(width: int) -> None:
    from agentview.snapshot import OUTCOME_TEXT

    seen = set()
    for outcome in OUTCOME_TEXT:
        row = text_of(snapshot([finished("x", outcome)]), width).splitlines()[3]
        words = row[row.index("x") + 1 : row.index("api")]
        assert "…" not in words
        seen.add(" ".join(words.split()))
    assert len(seen) == len(OUTCOME_TEXT)


def test_task_result_and_a_later_prompt() -> None:
    out = text_of(snapshot([finished("api", "ready_to_review")]), 100)
    assert "› task for api" in out and "reported: api did it" in out and "latest:" not in out
    out = text_of(snapshot([finished("api", "merged", latest_prompt="now this")]), 100)
    assert "› task for api" in out and "› latest: now this" in out
    out = text_of(snapshot([finished("api", "needs_you", result="Which one?")]), 100)
    assert "? Which one?" in out and "reported" not in out


def test_an_agent_that_is_not_running_is_drawn_hollow() -> None:
    gone = finished("api", "ready_to_review", status="dead", liveness="dead", pid=None)
    lines = text_of(snapshot([gone]), 100).splitlines()
    assert lines[0].startswith("1 ready to review  ·  agentview  ·  1 agent")
    assert any(line.startswith("○ api") and "ready to review" in line for line in lines)


def test_activity_gives_way_to_agents_when_height_is_tight() -> None:
    agents = [agent("ask", "waiting", waiting_for="Approve?")]
    agents += [finished(f"done{i}", "ready_to_review") for i in range(5)]
    acts = [
        Activity(f"a{i}", "id", None, NOW, "ask", "blue", "Read", "x", "text", None, None, None)
        for i in range(20)
    ]

    def sections(height: int) -> tuple[int, int, str]:
        out = text_of(snapshot(agents, activity=acts), 100, height=height, watch=True)
        lines = [line for line in out.splitlines() if line.strip()]
        assert len(out.rstrip("\n").splitlines()) <= height
        at = [next(i for i, x in enumerate(lines) if x.startswith(t)) for t in ("AGENTS", "ACTIVITY", "WORKTREES")]  # fmt: skip
        return at[1] - at[0] - 1, at[2] - at[1] - 1, out

    roomy = sections(60)
    assert roomy[1] == 9 and roomy[2].count("reported:") == 5
    for height in range(12, 40):
        shown, activity, out = sections(height)
        assert activity < shown or activity == 1, height
        assert "more calls" in out  # always says how many it left out
        if height >= 26:
            assert "? Approve?" in out and out.count("reported:") == 5, height
    assert sections(26)[1] < roomy[1]


def status_cell(agents, width: int, **tree) -> str:
    """The first agent's status column."""
    trees = (worktree("api", **tree),)
    repos = (Repo("/r/.git", Path("/r"), "harbor", "#60a5fa", "main", trees),)
    row = text_of(snapshot(agents, repos), width).splitlines()[3]
    return " ".join(row[row.index("x") + 1 : row.index("api")].split())


@pytest.mark.parametrize("width", [105, 70, 50])
def test_how_long_an_agent_has_needed_the_user(width: int) -> None:
    since = NOW - timedelta(hours=6)
    asks = agent("x", "waiting", "needs you", status_since=since)
    assert status_cell([asks], width) == "needs you 6h"
    assert status_cell([replace(asks, status_since=None)], width) == "needs you"
    assert status_cell([finished("x", "needs_you", status_since=since)], width) == "needs you 6h"


def test_a_silent_busy_agent_is_quiet() -> None:
    silent = agent("x", text="editing", quiet_since=NOW - timedelta(minutes=25))
    for width, expected in ((105, "editing · quiet 25m"), (75, "editing · quiet 25m"), (50, "quiet 25m")):  # fmt: skip
        assert status_cell([silent], width) == expected
    long = replace(silent, status_text="waiting on a subagent")
    assert status_cell([long], 105) == "quiet 25m"
    recent = replace(silent, quiet_since=NOW - timedelta(minutes=9))
    assert status_cell([recent], 105) == "editing"


def test_loose_ends_are_counted_and_agentmanager_is_not_work() -> None:
    ends = ("uncommitted_work", "stopped", "no_changes", "nothing_to_merge", "merged", "merged")
    agents = [agent("agentmanager"), agent("w")]
    agents += [finished(f"{end}{i}", end) for i, end in enumerate(ends)]
    assert text_of(snapshot(agents), 100).startswith("4 to check, 1 working, 2 to close  ·")
    assert text_of(snapshot([agent("agentmanager")]), 100).startswith("agentview  ·  1 agent")
    asking = agent("agentmanager", "waiting", "needs you")
    assert text_of(snapshot([asking]), 100).startswith("1 needs you  ·")
    crowd = [*agents, asking, finished("f", "failed"), finished("r", "ready_to_review")]
    tight = text_of(snapshot(crowd), 50).splitlines()[0]
    assert tight.rstrip() == "1 needs you, 1 failed, 1 to review, 4 to check, …"


@pytest.mark.parametrize(
    ("tree", "words", "line"),
    [
        (dict(unmerged=2, changed=0), ("stopped, 2 commits left 4m", "stopped, 2 commits", "stopped w/ work"), "left: 2 unmerged commits"),
        (dict(unmerged=0, changed=3), ("stopped, uncommitted work", "stopped, uncommitted", "stopped w/ work"), "left: uncommitted work"),
        (dict(unmerged=1, untracked=1), ("stopped, commits + changes", "stopped, work remains", "stopped w/ work"), "left: 1 unmerged commit, uncommitted work"),
        (dict(unmerged=0, changed=0), ("stopped 4m", "stopped 4m", "stopped 4m"), None),
        (dict(unmerged=None, changed=None, untracked=None), ("stopped 4m", "stopped 4m", "stopped 4m"), None),
        (dict(is_main=True, changed=3), ("stopped 4m", "stopped 4m", "stopped 4m"), None),
    ],
)  # fmt: skip
def test_a_stopped_or_failed_agent_says_what_it_left(tree, words, line) -> None:
    for outcome in ("stopped", "failed"):
        for width, expected in zip((105, 70, 50), words, strict=True):
            ended = [finished("x", outcome)]
            shown = status_cell(ended, width, **tree)
            assert shown.removesuffix(" 4m") == expected.replace("stopped", outcome).removesuffix(" 4m")  # fmt: skip
            repos = (Repo("/r/.git", Path("/r"), "harbor", "#60a5fa", "main", (worktree("api", **tree),)),)  # fmt: skip
            out = text_of(snapshot(ended, repos), width)
            assert line in out if line else "left:" not in out


def test_a_subagents_own_name_is_shown_when_both_do_not_fit() -> None:
    def shown(name: str, width: int, sub: str | None = "id-api/1") -> str:
        act = Activity("a", "id-api", sub, NOW, name, "blue", "Read", "x", "text", None, None, None)
        lines = text_of(snapshot([agent("api")], activity=[act]), width).splitlines()
        return lines[next(i for i, x in enumerate(lines) if x.startswith("ACTIVITY")) + 1]

    assert " api/audit " in shown("api/audit", 105)
    assert " audit " in shown("api/audit", 50) and "api/" not in shown("api/audit", 50)
    assert " check the… " in shown("api/check the endpoints", 70)
    assert "a/very-…" in shown("a/very-long-agent", 50, None)  # not a subagent


def test_worktrees_give_way_before_agents_are_hidden() -> None:
    agents = [agent(f"w{i}") for i in range(9)]
    trees = tuple(worktree(f"t{i}") for i in range(9))
    repos = (Repo("/r/.git", Path("/r"), "harbor", "#60a5fa", "main", trees),)
    out = text_of(snapshot(agents, repos), 80, height=24, watch=True)
    assert all(f"● w{i}" in out for i in range(9)) and "more agents" not in out
    assert "WORKTREES" in out and "harbor  ·  trunk main" in out


@pytest.mark.parametrize("height", range(12, 32))
def test_the_selected_agent_is_always_on_screen(height: int) -> None:
    agents = [agent(f"w{i:02d}") for i in range(20)]
    ids = [a.id for a in agents]
    top, previous_last = None, 0
    for chosen in [*ids, *reversed(ids)]:
        console = Console(width=80, file=io.StringIO(), color_system=None)
        shown, rows = render_layout(
            snapshot(agents), width=80, height=height, watch=True, selected=chosen, top=top
        )
        with console.capture() as captured:
            console.print(shown)
        lines = captured.get().splitlines()
        assert len(lines) <= height and chosen in rows.values()
        assert all(lines[row].startswith("● " + i.removeprefix("id-")) for row, i in rows.items())
        first, last = ids.index(rows[min(rows)]), ids.index(rows[max(rows)])
        assert (f"… {first} more above" in lines) == (first > 0)
        hidden = 19 - last
        assert any(x.startswith(f"… {hidden} more agents") for x in lines) == (hidden > 0)
        if top is not None and ids.index(top) <= ids.index(chosen) <= previous_last:
            assert rows[min(rows)] == top  # still on screen: nothing moved
        top, previous_last = rows[min(rows)], last


@pytest.mark.parametrize("width", [40, 50, 75, 80, 105, 140])
def test_codex_agents_are_marked_at_every_width(width: int) -> None:
    mine = agent("a-long-agent-name", provider="codex", context_tokens=120_000)
    snap = snapshot([mine, agent("other")])
    text = text_of(snap, width)
    (row,) = [line for line in text.splitlines() if line.startswith("● a-long")]
    assert " codex " in row
    assert text.count("codex") == 1


def hostile_snapshot() -> Snapshot:
    wt = Worktree(
        id="/r/x",
        repo_id="/r/.git",
        path=Path("/r/x"),
        label=f"wt{ESC}",
        branch=f"feat{ESC}",
        head_sha="abcdef1234567",
        is_main=False,
        is_bare=False,
        is_detached=False,
        is_prunable=False,
        ahead=1,
        behind=0,
        added=1,
        deleted=0,
        changed=0,
        untracked=0,
        last_commit_at=NOW,
        agent_ids=("a",),
        shared=False,
        stale=False,
    )
    agent = Agent(
        id="a",
        pid=1,
        name=f"name{ESC}",
        color="blue",
        kind="interactive",
        liveness="alive",
        status="busy",
        status_text=f"running Evil{ESC}",
        status_since=NOW,
        waiting_for=None,
        cwd=Path(f"/elsewhere/dir{ESC}"),
        repo_id=None,
        worktree_id=None,
        latest_prompt=None,
        latest_prompt_at=None,
        last_activity_at=NOW,
        started_at=NOW,
        subagents=(),
    )
    activity = (
        Activity(
            "1", "a", None, NOW, "n", "blue", f"Tool{ESC}", f"/f{ESC}", "file", None, None, None
        ),
        Activity(
            "2", "a", None, NOW, "n", "blue", "Read", "/r/x/f", "file", "/r/.git", "/r/x", f"f{ESC}"
        ),
    )
    repo = Repo("/r/.git", Path("/r"), f"repo{ESC}", "#60a5fa", f"main{ESC}", (wt,))
    return Snapshot(
        1, NOW, False, (agent,), activity, (repo,), Today(date(2026, 1, 15), 1, 0, 0, 0), (ESC,)
    )


@pytest.mark.parametrize("width", [110, 70, 50])
def test_no_escape_sequence_reaches_the_terminal(width: int) -> None:
    # color_system=None: any ESC in the output could only have come from the data.
    console = Console(width=width, record=True, file=io.StringIO(), color_system=None)
    console.print(render_snapshot(hostile_snapshot(), width=width))
    out = console.export_text()
    assert "\x1b" not in out and "\x07" not in out
    assert "pwned" not in out  # the whole OSC sequence goes, payload included
    assert "name" in out and "repo" in out  # the surrounding text survives


def test_unpaired_surrogates_are_safe(claude_home: Path, capsys) -> None:
    from agentview.cli import _print_json
    from agentview.paths import sanitize_display

    assert sanitize_display("a\ud800b") == "a\ufffdb"
    snap = replace(hostile_snapshot(), notices=("lone \ud800 surrogate",))
    _print_json(snap)
    out = capsys.readouterr().out
    assert json.loads(out)["notices"] == ["lone \ud800 surrogate"]
    assert out.isascii()


def test_huge_token_counts_render() -> None:
    from agentview.render import format_count

    assert format_count(10**400).endswith("m")
    assert [format_count(v) for v in (999, 1_000, 44_100, 999_949, 2_500_000)] == [
        "999",
        "1k",
        "44.1k",
        "999.9k",
        "2.5m",
    ]


def _lines(snapshot: Snapshot, width: int, height: int) -> list[str]:
    console = Console(width=width, record=True, file=io.StringIO(), color_system=None)
    console.print(render_snapshot(snapshot, width=width, height=height, watch=True))
    return console.export_text().rstrip("\n").splitlines()


def _busy_snapshot(notices: tuple[str, ...] = ()) -> Snapshot:
    base = hostile_snapshot()
    template = base.repos[0].worktrees[0]
    worktrees = tuple(replace(template, id=f"/r/w{i}", label=f"w{i}") for i in range(12))
    repo = Repo("/r/.git", Path("/r"), "big", "#60a5fa", "main", worktrees)
    agents = tuple(replace(base.agents[0], id=f"a{i}") for i in range(10))
    return replace(base, agents=agents, activity=base.activity * 10, repos=(repo,), notices=notices)


EMPTY = Snapshot(1, NOW, False, (), (), (), Today(date(2026, 1, 15), 0, 0, 0, 0), ())


@pytest.mark.parametrize("height", range(12, 41))
@pytest.mark.parametrize(
    "snap",
    [EMPTY, replace(EMPTY, notices=("n",)), _busy_snapshot(), _busy_snapshot(("n",))],
    ids=["empty", "empty-notice", "busy", "busy-notice"],
)
def test_output_never_exceeds_the_height(snap: Snapshot, height: int) -> None:
    lines = _lines(snap, 100, height)
    assert len(lines) <= height
    assert not any("… 0 more" in line for line in lines)
