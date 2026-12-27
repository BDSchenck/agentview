"""Claude Code's job list: parsing, polling, fallbacks, and what the readout makes of it."""

from __future__ import annotations

import json
import os
import sys
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from agentview.cli import attach_command
from agentview.model import Agent, attention, snapshot_to_dict
from agentview.snapshot import SnapshotBuilder, job_outcome
from agentview.sources import jobs as source
from agentview.sources.git import in_linked_worktree
from agentview.sources.jobs import JobReader, fetch_jobs, parse_jobs
from agentview.sources.programs import ProgramError
from conftest import (
    NOW,
    commit_file,
    git,
    init_repo,
    tool_use,
    transcript_path,
    user_prompt,
    write_jsonl,
    write_session,
)


def sid(n: int) -> str:
    return f"{n:08x}-0000-4000-8000-000000000000"


def row(n: int, cwd: Path, state: str | None = "done", **extra: Any) -> dict[str, Any]:
    return {
        "id": f"{n:08x}",
        "sessionId": sid(n),
        "kind": "background",
        "name": f"job{n}",
        "cwd": str(cwd),
        "startedAt": 1_768_478_400_000,
        "state": state,
        **extra,
    }


def reply(text: str) -> dict[str, Any]:
    record = tool_use("Read", {}, msg_id="reply")
    record["message"]["content"] = [{"type": "text", "text": text}]
    return record


# --------------------------------------------------------------------------- the list itself


def test_unusable_rows_are_skipped_and_unknown_states_stay_unknown(tmp_path: Path) -> None:
    good = row(1, tmp_path, "blocked", waitingFor="input needed", pid=os.getpid(), status="waiting")
    rows = [
        good,
        good,  # listed twice
        {"kind": "interactive", "sessionId": sid(9), "cwd": str(tmp_path)},
        row(2, tmp_path, "napping", pid=True),
        row(3, Path("relative")),
        {**row(4, tmp_path), "sessionId": sid(5)},  # not the session its id names
        {**row(6, tmp_path), "sessionId": "../../etc/passwd"},
        {**row(7, tmp_path), "id": 7},
        None,
    ]
    first, second = parse_jobs(json.dumps(rows).encode())
    assert (first.state, first.waiting_for, first.pid) == ("blocked", "input needed", os.getpid())
    assert (second.job_id, second.state, second.pid) == ("00000002", None, None)


@pytest.mark.parametrize("data", [b"", b"\xff", b"{}", b"Usage: claude", b"[" * 100_000])
def test_unexpected_output_is_an_error(data: bytes) -> None:
    with pytest.raises(ProgramError):
        parse_jobs(data)


class Source:
    def __init__(self, *rows: dict[str, Any]) -> None:
        self.rows = list(rows)
        self.calls = 0
        self.error: str | None = None

    def __call__(self) -> bytes | None:
        self.calls += 1
        if self.error:
            raise ProgramError(self.error)
        return json.dumps(self.rows).encode()


def test_the_list_is_polled_not_read_every_frame(tmp_path: Path) -> None:
    clock = [0.0]
    fetch = Source(row(1, tmp_path))
    reader = JobReader(fetch, monotonic=lambda: clock[0])
    assert len(reader.read("a")[0]) == 1
    for clock[0] in (0.5, 0.9):
        reader.read("b")  # something changed, but it was only just read
    assert fetch.calls == 1
    clock[0] = 1.5
    reader.read("b")  # changed since: asked again before the TTL
    assert fetch.calls == 2
    clock[0] = 3.0
    reader.read("b")
    assert fetch.calls == 2
    clock[0] = 6.0
    reader.read("b")
    assert fetch.calls == 3


def test_a_failure_backs_off_and_the_last_list_expires(tmp_path: Path) -> None:
    clock = [0.0]
    fetch = Source(row(1, tmp_path))
    reader = JobReader(fetch, monotonic=lambda: clock[0])
    reader.read()
    fetch.error = "it took too long"
    clock[0] = 10.0
    jobs, notices = reader.read()
    assert len(jobs) == 1 and "it took too long" in notices[0]
    clock[0] = 25.0
    reader.read("changed")
    assert fetch.calls == 2  # a slow command is not run again at once
    clock[0] = 40.0
    assert reader.read()[0] == () and fetch.calls == 3
    fetch.error = None
    clock[0] = 70.0
    assert len(reader.read()[0]) == 1 and reader.read()[1] == ()


def test_no_claude_is_not_a_problem_worth_a_notice() -> None:
    assert fetch_jobs() is None  # conftest: tests never find the real one
    assert JobReader().read() == ((), ())


@pytest.mark.skipif(sys.platform == "win32", reason="uses a shell script as claude")
def test_the_command_is_bounded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = tmp_path / "claude"
    monkeypatch.setattr(source, "find_claude", lambda: str(fake))

    def script(body: str) -> None:
        fake.write_text(f"#!/bin/sh\n{body}\n")
        fake.chmod(0o755)

    script('echo "[\\"$*\\"]"')
    assert fetch_jobs() == b'["agents --json --all"]\n'
    script("exit 3")
    with pytest.raises(ProgramError, match="exit code 3"):
        fetch_jobs()
    monkeypatch.setattr(source, "MAX_LIST_BYTES", 3)
    script("echo too much")
    with pytest.raises(ProgramError, match="too large"):
        fetch_jobs()
    monkeypatch.setattr(source, "JOBS_TIMEOUT", 0.2)
    script("sleep 5 & sleep 5")  # a grandchild holding the output open does not matter
    with pytest.raises(ProgramError, match="too long"):
        fetch_jobs()
    fake.unlink()
    with pytest.raises(ProgramError, match="could not be run"):
        fetch_jobs()


# --------------------------------------------------------------------------- outcomes


class World:
    """harbor with a local ``main`` ahead of ``origin/main``, and one worktree, harbor-api."""

    def __init__(self, tmp_path: Path, home: Path) -> None:
        self.home = home
        self.repo = init_repo(tmp_path / "harbor")
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        git(self.repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        commit_file(self.repo, "local.txt", "x\n", "not pushed yet")
        self.tree = tmp_path / "harbor-api"
        git(self.repo, "worktree", "add", "-q", "-b", "agentview/api", str(self.tree))
        self.source = Source()

    def job(self, n: int, cwd: Path, state: str | None = "done", *, live: str | None = None, records: Any = (), **extra: Any) -> None:  # fmt: skip
        if live:
            extra |= {"pid": os.getpid(), "status": live}
            write_session(self.home, f"{n}.json", sessionId=sid(n), jobId=f"{n:08x}", kind="bg", cwd=str(cwd), name=f"job{n}", status=live)  # fmt: skip
        self.source.rows = [r for r in self.source.rows if r["sessionId"] != sid(n)]
        self.source.rows.append(row(n, cwd, state, **extra))
        write_jsonl(transcript_path(self.home, str(cwd), sid(n)), list(records))

    def agents(self, **kwargs: Any) -> dict[str, Agent]:
        reader = JobReader(self.source, ttl=0.0)
        builder = SnapshotBuilder(claude_home=self.home, jobs=reader, **kwargs)
        self.snapshot = builder.build(NOW, refresh_all=True)
        return {a.name: a for a in self.snapshot.agents}

    def outcome(self) -> str | None:
        return self.agents()["job1"].outcome


@pytest.fixture
def world(tmp_path: Path, claude_home: Path, git_env: None) -> World:
    return World(tmp_path, claude_home)


def test_outcomes_follow_the_worktree(world: World) -> None:
    world.job(1, world.tree, live="idle")
    # Its branch is ahead of origin/main, but only by local main's own commit.
    assert world.outcome() == "no_changes"
    (world.tree / "new.txt").write_text("x")
    assert world.outcome() == "uncommitted_work"
    commit_file(world.tree, "new.txt", "x\n", "work")
    assert world.outcome() == "ready_to_review"
    git(world.repo, "merge", "-q", "--ff-only", "agentview/api")  # locally, nothing pushed
    assert world.outcome() == "merged"
    commit_file(world.repo, "later.txt", "x\n", "main moves on")
    assert world.outcome() == "merged"
    tree = next(w for w in world.snapshot.repos[0].worktrees if w.label == "harbor-api")
    assert (tree.unmerged, tree.merged) == (0, True)
    assert (tree.ahead, tree.behind) == (0, 1)  # compared with local main, not origin/main
    (world.tree / "more.txt").write_text("x")
    assert world.outcome() == "uncommitted_work"  # merged, but not everything


def test_a_merge_is_never_claimed_without_evidence(world: World) -> None:
    world.job(1, world.tree)
    commit_file(world.tree, "new.txt", "x\n", "work")
    git(world.tree, "reset", "-q", "--hard", "main")  # thrown away, not merged
    assert world.outcome() == "nothing_to_merge"
    git(world.tree, "reflog", "expire", "--expire=now", "--all")
    assert world.outcome() == "nothing_to_merge"  # no log left to tell


def test_a_merge_into_the_main_checkouts_branch_counts(world: World) -> None:
    git(world.repo, "switch", "-q", "-c", "release")
    commit_file(world.tree, "new.txt", "x\n", "work")
    world.job(1, world.tree)
    assert world.outcome() == "ready_to_review"
    git(world.repo, "merge", "-q", "--no-edit", "agentview/api")
    assert world.outcome() == "merged"


@pytest.mark.parametrize(
    ("status", "state", "expected"),
    [
        ("idle", None, None),
        ("busy", "done", "working"),  # the registry is fresher than the polled list
        ("busy", "blocked", "working"),
        ("waiting", "working", "needs_you"),
        ("idle", "blocked", "needs_you"),
        ("dead", "blocked", "needs_you"),
        ("idle", "working", "working"),
        ("idle", "failed", "failed"),
        ("dead", "stopped", "stopped"),
        ("idle", "done", "finished"),  # nothing known about a worktree
    ],
)
def test_state_and_status_combine(status: Any, state: Any, expected: str | None) -> None:
    assert job_outcome(status, state, None) == expected


def test_the_main_checkouts_state_is_not_the_agents(world: World) -> None:
    (world.repo / "mine.txt").write_text("the user's own")
    world.job(1, world.repo, live="idle")
    assert world.outcome() == "finished"


def test_without_the_list_it_works_as_before(world: World) -> None:
    world.job(1, world.tree, live="idle", records=[user_prompt("Do it"), reply("Did it.")])
    world.job(2, world.tree)
    world.source.error = "it took too long"
    agents = world.agents()
    assert list(agents) == ["job1"]
    agent = agents["job1"]
    assert (agent.status_text, agent.job_state, agent.outcome, agent.result) == (
        "idle", None, None, None,
    )  # fmt: skip
    assert "it took too long" in world.snapshot.notices[0]


# --------------------------------------------------------------------------- finished agents


def test_a_finished_agent_stays_while_its_worktree_does(world: World) -> None:
    commit_file(world.tree, "new.txt", "x\n", "work")
    records = [user_prompt("Add health"), reply("## Summary\n\nAdded `/health`.")]
    world.job(1, world.tree, records=records)
    world.job(2, world.repo)  # finished in the main checkout: nothing of its own to review
    world.job(3, world.repo.parent / "gone")
    world.job(4, world.repo, "blocked")
    agents = world.agents()
    assert list(agents) == ["job4", "job1"]  # and an unfinished one is always shown
    done = agents["job1"]
    assert (done.liveness, done.status, done.status_text) == ("dead", "dead", "not running")
    assert (done.pid, done.outcome, done.job_state) == (None, "ready_to_review", "done")
    assert (done.task, done.result) == ("Add health", "Added `/health`.")
    assert attach_command(done, claude="claude") == ["claude", "attach", "00000001"]
    tree = next(w for w in world.snapshot.repos[0].worktrees if w.label == "harbor-api")
    assert tree.agent_ids == ()  # nobody is at work in it
    assert set(world.agents(include_all=True)) == {"job1", "job2", "job3", "job4"}
    git(world.repo, "worktree", "remove", str(world.tree))
    assert list(world.agents()) == ["job4"]


def test_a_finished_agent_that_moved_into_a_worktree_is_kept(world: World) -> None:
    world.job(1, world.repo, records=[user_prompt("Go", cwd=str(world.tree))])
    agent = world.agents()["job1"]
    assert agent.cwd == world.tree and agent.outcome == "no_changes"


def test_a_listed_job_is_not_shown_twice(world: World) -> None:
    world.job(1, world.tree, live="idle")
    assert len(world.agents()) == 1
    write_session(world.home, "1.json", sessionId=sid(1), jobId="00000001", kind="bg", cwd=str(world.tree), name="job1", pid=999_999_999)  # fmt: skip
    assert len(world.agents()) == 1  # its registry entry outlived its process
    assert len(world.agents(include_all=True)) == 1


def test_linked_worktrees_are_told_from_main_checkouts(world: World, tmp_path: Path) -> None:
    inside = world.tree / "src"
    inside.mkdir()
    assert in_linked_worktree(world.tree) and in_linked_worktree(inside)
    assert not in_linked_worktree(world.repo) and not in_linked_worktree(tmp_path)
    assert not in_linked_worktree(world.tree / "missing")
    (inside / ".git").write_text("gitdir: ../../harbor/.git/modules/src\n")  # a submodule
    assert in_linked_worktree(inside)


def test_the_urgent_come_first(world: World, tmp_path: Path) -> None:
    write_session(world.home, "m.json", sessionId=sid(99), cwd=str(world.repo), name="agentmanager", status="idle")  # fmt: skip
    world.job(1, world.repo, live="idle")
    world.job(2, world.repo, "working", live="busy")
    ready = tmp_path / "harbor-ready"
    git(world.repo, "worktree", "add", "-q", "-b", "agentview/ready", str(ready))
    commit_file(ready, "a.txt", "x\n", "work")
    world.job(3, ready)
    world.job(4, world.tree, "failed")
    world.job(5, world.repo, "blocked", live="idle")
    agents = world.agents()
    assert list(agents) == ["agentmanager", "job5", "job4", "job3", "job2", "job1"]
    assert [attention(a) for a in agents.values()][1:] == [
        "needs_you", "failed", "ready_to_review", "working", "rest",
    ]  # fmt: skip


def test_loose_ends_come_before_working_agents_and_merged_ones_after(
    world: World, tmp_path: Path
) -> None:
    world.job(1, world.repo, live="idle")
    world.job(2, world.repo, "working", live="busy")
    world.job(3, world.tree)
    world.job(4, world.repo, "stopped", live="idle")
    merged = tmp_path / "harbor-merged"
    git(world.repo, "worktree", "add", "-q", "-b", "agentview/merged", str(merged))
    commit_file(merged, "a.txt", "x\n", "work")
    git(world.repo, "merge", "-q", "--ff-only", "agentview/merged")
    world.job(5, merged)
    assert [(a.name, attention(a)) for a in world.agents().values()] == [
        ("job4", "to_check"),
        ("job3", "to_check"),
        ("job2", "working"),
        ("job5", "to_close"),
        ("job1", "rest"),
    ]


def test_how_long_a_blocked_agent_has_waited_is_never_guessed(world: World) -> None:
    asked = NOW - timedelta(hours=6)
    world.job(1, world.tree, "blocked", records=[user_prompt("Go", asked)])
    agent = world.agents()["job1"]  # its process has ended: its last record is the question
    assert (agent.outcome, agent.status_since) == ("needs_you", asked)
    write_session(world.home, "1.json", sessionId=sid(1), kind="bg", cwd=str(world.tree), name="job1", status="waiting", statusUpdatedAt=None)  # fmt: skip
    assert world.agents()["job1"].status_since is None  # updatedAt may be for something else


def test_json_has_the_new_facts(world: World) -> None:
    world.job(1, world.tree)
    world.agents()
    data = snapshot_to_dict(world.snapshot)
    json.dumps(data)
    assert data["schema_version"] == 1
    agent = data["agents"][0]
    assert {k: agent[k] for k in ("pid", "job_state", "outcome", "outcome_text", "task", "result")} == {
        "pid": None,
        "job_state": "done",
        "outcome": "no_changes",
        "outcome_text": "finished with no changes",
        "task": None,
        "result": None,
    }  # fmt: skip
    trees = {w["label"]: w for w in data["repos"][0]["worktrees"]}
    assert (trees["harbor-api"]["unmerged"], trees["harbor-api"]["merged"]) == (0, False)
    assert (trees["harbor"]["unmerged"], trees["harbor"]["merged"]) == (None, None)
