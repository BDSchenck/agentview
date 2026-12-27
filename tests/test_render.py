from __future__ import annotations

import io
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
    render_snapshot,
    shorten_home,
)
from conftest import NOW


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
        "2 need you, 1 failed, 1 ready to review, 3 working  ·  agentview  ·  8 agents  ·  1 repo"
    )
    tight = text_of(snapshot(agents), 62).splitlines()[0]
    assert tight.startswith("2 need you, 1 failed, 1 ready to review, 3 working  ")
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
