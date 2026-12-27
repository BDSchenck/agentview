"""The demo drives the real readers; these tests walk its timeline once and check each beat."""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from agentview.cli import _LiveDemo
from agentview.commands import build_parser
from agentview.demo import DemoWorld
from agentview.demo import timeline as script
from agentview.model import Snapshot
from conftest import NOW

CHECKPOINTS = (
    0, 2.75, 3, 3.25, 3.5, 3.75, 5.5, 6.5, 11, 12.25, 12.5, 14.25, 18, 18.5, 19.75, 20.25, 20.75, 21.25, 24,
)  # fmt: skip
WORKERS = ("api", "ui", "tests", "docs")


@pytest.fixture(scope="module")
def git_available() -> None:
    import shutil

    if shutil.which("git") is None:
        pytest.skip("git is not installed")


@pytest.fixture(scope="module")
def run(git_available: None):
    """Play the whole loop once, capturing what each checkpoint shows."""
    # The system temp dir keeps paths short; pytest's is too deep for Windows MAX_PATH.
    with DemoWorld() as world:
        builder = world.snapshot_builder()

        snapshots: dict[float, Snapshot] = {}
        registry: dict[float, list[dict]] = {}
        for t in CHECKPOINTS:
            world.advance_to(t)
            snapshots[t] = builder.build(world.now, demo=True, refresh_all=True)
            registry[t] = [
                json.loads(p.read_text()) for p in (world.claude_home / "sessions").glob("*.json")
            ]
        manager_records = [
            json.loads(line) for line in world.transcript("agentmanager").read_text().splitlines()
        ]
        final = {name: world.worktree_paths[name] for name in ("harbor", "orbit")}
        harbor_tests = _run_python(final["harbor"], "-m", "unittest", "discover", "-s", "tests")
        orbit_short = _run_python(final["orbit"], "src/orbit.py", "--short")
        quickstart = (final["orbit"] / "docs" / "quickstart.md").read_text()
        branches = world.git(final["harbor"], "branch", "--format=%(refname:short)").split()
        root = world.root
    yield {
        "snap": snapshots,
        "registry": registry,
        "manager": manager_records,
        "harbor_tests": harbor_tests,
        "orbit_short": orbit_short,
        "quickstart": quickstart,
        "branches": branches,
        "root": root,
    }


def _run_python(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    return subprocess.run(
        [sys.executable, *args], cwd=cwd, capture_output=True, text=True, env=env, check=False
    )


def agent(snap: Snapshot, name: str):
    return next(a for a in snap.agents if a.name == name)


def names(snap: Snapshot) -> list[str]:
    return [a.name for a in snap.agents]


def trees(snap: Snapshot) -> dict[str, object]:
    return {wt.label: wt for repo in snap.repos for wt in repo.worktrees}


def graph(snap: Snapshot, label: str) -> tuple[int | None, int | None]:
    wt = trees(snap)[label]
    return wt.ahead, wt.behind


def test_starts_with_agentmanager_alone(run) -> None:
    snap = run["snap"][0]
    assert names(snap) == ["agentmanager"]
    assert set(trees(snap)) == {"harbor", "orbit"}
    assert snap.agents[0].kind == "interactive"


def test_four_spawns_in_one_turn_arrive_one_after_another(run) -> None:
    times = (2.75, 3, 3.25, 3.5, 3.75)
    counts = [(len(run["snap"][t].agents), len(trees(run["snap"][t]))) for t in times]
    assert counts == [(1, 2), (2, 3), (3, 4), (4, 5), (5, 6)]
    snap = run["snap"][3.75]
    assert names(snap)[0] == "agentmanager"  # pinned first whatever its status
    assert len({a.color for a in snap.agents}) == 5
    for name, label in (("api", "harbor-api"), ("docs", "orbit-docs")):
        assert trees(snap)[label].agent_ids == (agent(snap, name).id,)


def test_workers_register_as_background_jobs(run) -> None:
    entries = {e["name"]: e for e in run["registry"][3.75]}
    assert entries["agentmanager"]["kind"] == "interactive"
    assert "jobId" not in entries["agentmanager"]
    for name in WORKERS:
        assert entries[name]["kind"] == "bg"
        assert entries[name]["sessionId"].startswith(entries[name]["jobId"])
    assert all(e["pid"] == os.getpid() for e in entries.values())


def test_dirty_untracked_and_first_commit(run) -> None:
    snap = run["snap"][5.5]
    assert trees(snap)["harbor-api"].changed == 2
    assert trees(snap)["harbor-tests"].untracked == 1
    assert (trees(snap)["orbit-docs"].changed, trees(snap)["orbit-docs"].untracked) == (1, 1)
    later = run["snap"][12.5]
    assert graph(later, "harbor-tests") == (1, 0)
    assert trees(later)["harbor-tests"].untracked == 0


def test_screenshot_moment(run) -> None:
    snap = run["snap"][6.5]
    assert len(snap.agents) == 5 and len(trees(snap)) == 6
    docs = agent(snap, "docs")
    assert docs.status_text == "needs you" and docs.waiting_for == "input needed"
    api = agent(snap, "api")
    assert api.status_text == "waiting on a subagent"
    assert [s.name for s in api.subagents] == ["audit health endpoint"]
    assert not any(wt.shared for wt in trees(snap).values())


def test_question_answered_inside_docs(run) -> None:
    snap = run["snap"][11]
    docs = agent(snap, "docs")
    assert docs.status == "busy" and docs.waiting_for is None
    assert docs.latest_prompt == script.TASKS["docs"]  # answered in a popup, not a prompt
    assert agent(snap, "agentmanager").latest_prompt.startswith("Spin up four agents")


def test_finished_subagent_leaves_but_its_calls_stay(run) -> None:
    snap = run["snap"][12.25]
    assert agent(snap, "api").subagents == ()
    assert any(a.agent_name.startswith("api/") for a in snap.activity)


def test_all_workers_finish_clean_and_committed(run) -> None:
    snap = run["snap"][14.25]
    for name, label in (("api", "harbor-api"), ("ui", "harbor-ui"), ("tests", "harbor-tests"), ("docs", "orbit-docs")):  # fmt: skip
        assert agent(snap, name).status == "idle"
        assert graph(snap, label) == (1, 0)
        assert (trees(snap)[label].changed, trees(snap)[label].untracked) == (0, 0)


def test_outcomes_follow_the_story(run) -> None:
    asking = agent(run["snap"][6.5], "docs")
    assert (asking.job_state, asking.outcome) == ("blocked", "needs_you")
    done = [agent(run["snap"][14.25], name) for name in WORKERS]
    assert {a.outcome for a in done} == {"ready_to_review"}
    assert all(a.task == script.TASKS[a.name] and a.result for a in done)
    merged = run["snap"][18]
    assert [agent(merged, n).outcome for n in WORKERS] == ["merged"] * 3 + ["ready_to_review"]


def test_merges_move_trunk_and_the_graph(run) -> None:
    snap = run["snap"]
    # Three --no-ff merges: each branch is now behind main by the other two branches' commits
    # and all three merge commits.
    for label in ("harbor-api", "harbor-ui", "harbor-tests"):
        assert graph(snap[18], label) == (0, 5)
    assert trees(snap[18])["harbor"].head_sha != trees(snap[14.25])["harbor"].head_sha
    assert graph(snap[18], "orbit-docs") == (1, 0)  # orbit is merged a moment later
    assert graph(snap[18.5], "orbit-docs") == (0, 1)


def test_each_close_removes_one_agent_and_its_worktree(run) -> None:
    snap = run["snap"]
    assert "api" not in names(snap[19.75]) and "harbor-api" not in trees(snap[19.75])
    assert "ui" not in names(snap[20.25]) and "harbor-ui" not in trees(snap[20.25])
    assert "tests" not in names(snap[20.75]) and "harbor-tests" not in trees(snap[20.75])
    assert "docs" not in names(snap[21.25]) and "orbit-docs" not in trees(snap[21.25])
    assert [len(snap[t].agents) for t in (19.75, 20.25, 20.75, 21.25)] == [4, 3, 2, 1]


def test_ends_with_agentmanager_alone_and_the_work_on_main(run) -> None:
    snap = run["snap"][24]
    assert names(snap) == ["agentmanager"] and agent(snap, "agentmanager").status == "idle"
    assert set(trees(snap)) == {"harbor", "orbit"}
    assert all((wt.changed, wt.untracked) == (0, 0) for wt in trees(snap).values())
    assert run["branches"] == ["main"]
    assert snap.today.agents == 5  # TODAY counts the day: closed agents included
    assert snap.today.tool_calls >= 40


def test_final_toy_work_is_real(run) -> None:
    tests = run["harbor_tests"]
    assert tests.returncode == 0, tests.stderr
    assert "Ran 6 tests" in tests.stderr
    assert run["orbit_short"].stdout.strip() == "ready"
    assert "python src/orbit.py --short" in run["quickstart"]


def test_manager_gets_exactly_two_prompts(run) -> None:
    prompts = [
        r["message"]["content"]
        for r in run["manager"]
        if r["type"] == "user" and r.get("origin", {}).get("kind") == "human"
    ]
    assert prompts == [script.PROMPT_1, script.PROMPT_2]


def test_shown_commands_parse_with_the_real_cli(run) -> None:
    commands = [
        block["input"]["command"]
        for r in run["manager"]
        if r["type"] == "assistant"
        for block in r["message"]["content"]
        if block.get("type") == "tool_use" and block["name"] == "Bash"
    ]
    spawns = [shlex.split(c) for c in commands if c.startswith("agentview spawn")]
    closes = [shlex.split(c) for c in commands if c.startswith("agentview close")]
    assert len(spawns) == len(closes) == 4
    for argv in spawns:
        args = build_parser("spawn").parse_args(argv[2:])
        assert args.task == script.TASKS[args.name] and args.base == "main" and args.json
    for argv in closes:
        args = build_parser("close").parse_args(argv[2:])
        assert args.merged_into == "main" and args.name in WORKERS


def test_world_is_cleaned_up(run) -> None:
    root = run["root"]
    assert isinstance(root, Path) and not root.exists()


def test_restart_restores_the_start(git_available: None) -> None:
    with DemoWorld() as world:
        world.advance_to(30)
        world.restart()
        builder = world.snapshot_builder()

        snap = builder.build(world.now, demo=True, refresh_all=True)
        assert names(snap) == ["agentmanager"] and set(trees(snap)) == {"harbor", "orbit"}
        assert snap.today.tool_calls == 0


def test_time_cannot_go_backwards(git_available: None) -> None:
    with DemoWorld() as world:
        world.advance_to(4)
        world.advance_to(4)  # idempotent
        with pytest.raises(ValueError):
            world.advance_to(2)
        world.restart()
        assert world.now == world.base_time


def test_failed_demo_build_cleans_up(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def explode(self: DemoWorld) -> None:
        raise RuntimeError("git broke")

    monkeypatch.setattr(DemoWorld, "_build_repos", explode)
    with pytest.raises(RuntimeError), DemoWorld(parent_dir=tmp_path):
        pass
    assert list(tmp_path.iterdir()) == []


def test_live_demo_close_stops_the_timeline() -> None:
    class FakeWorld:
        now = NOW

        def __init__(self) -> None:
            self.steps = 0
            self.stepped = threading.Event()

        def advance_to(self, seconds: float) -> None:
            self.steps += 1
            self.stepped.set()

        def restart(self) -> None:
            self.steps += 1

    world = FakeWorld()
    demo = _LiveDemo(world, lambda: None)  # type: ignore[arg-type]
    assert world.stepped.wait(5)
    demo.close()
    assert not demo.thread.is_alive()
    steps = world.steps
    with pytest.raises(RuntimeError):
        demo.snapshot()
    assert world.steps == steps
