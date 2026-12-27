from __future__ import annotations

import json
import os
from datetime import timedelta, timezone
from pathlib import Path

import pytest

from agentview.colors import agent_color
from agentview.model import snapshot_to_dict
from agentview.snapshot import SnapshotBuilder
from conftest import (
    NOW,
    git,
    init_repo,
    ms,
    tool_use,
    transcript_path,
    user_prompt,
    write_jsonl,
    write_session,
)

SID = "00000000-0000-4000-8000-0000000000{:02d}"


@pytest.fixture
def world(tmp_path: Path, claude_home: Path, git_env: None):
    repo = init_repo(tmp_path / "harbor")
    feature = tmp_path / "harbor-api"
    git(repo, "worktree", "add", "-q", "-b", "feat/api", str(feature))
    return claude_home, repo, feature


def add_agent(home: Path, n: int, cwd: Path, *, records=(), **fields) -> str:
    sid = SID.format(n)
    write_session(home, f"{n}.json", sessionId=sid, cwd=str(cwd), **fields)
    write_jsonl(transcript_path(home, str(cwd), sid), list(records))
    return sid


def build(home: Path, **kwargs):
    builder = SnapshotBuilder(claude_home=home, local_tz=timezone.utc, **kwargs)
    return builder.build(NOW, refresh_all=True)


def test_agents_join_worktrees_and_activity(world) -> None:
    home, repo, feature = world
    add_agent(
        home,
        1,
        feature,
        name="api",
        records=[
            user_prompt("Add a health endpoint"),
            tool_use("Edit", {"file_path": str(feature / "src" / "api.py")}, cwd=str(feature)),
        ],
    )
    snap = build(home)
    (agent,) = snap.agents
    assert agent.name == "api"
    assert agent.status == "busy" and agent.status_text == "editing"
    assert agent.latest_prompt == "Add a health endpoint"
    (repo_model,) = snap.repos
    labels = {wt.label: wt for wt in repo_model.worktrees}
    assert set(labels) == {"harbor", "harbor-api"}
    assert agent.worktree_id == labels["harbor-api"].id
    assert labels["harbor-api"].agent_ids == (agent.id,)
    (act,) = snap.activity
    assert act.relative_target == "src/api.py"
    assert act.worktree_id == labels["harbor-api"].id
    assert snap.today.tool_calls == 1 and snap.today.agents == 1


def test_transcript_cwd_overrides_registry(world) -> None:
    home, repo, feature = world
    add_agent(home, 1, repo, records=[user_prompt("x", cwd=str(feature))])
    (agent,) = build(home).agents
    assert agent.cwd == feature


def test_shared_worktree_needs_two_active_agents(world) -> None:
    home, repo, feature = world
    add_agent(home, 1, feature, name="a", status="busy")
    add_agent(home, 2, feature, name="b", status="idle")
    wt = next(w for w in build(home).repos[0].worktrees if w.label == "harbor-api")
    assert len(wt.agent_ids) == 2 and not wt.shared
    add_agent(home, 2, feature, name="b", status="waiting")
    wt = next(w for w in build(home).repos[0].worktrees if w.label == "harbor-api")
    assert wt.shared


def test_status_mapping_and_ordering(world) -> None:
    home, repo, _ = world
    add_agent(home, 1, repo, name="zed", status="busy")
    add_agent(home, 2, repo, name="amy", status="idle")
    add_agent(home, 3, repo, name="bob", status="waiting", waitingFor="Approve?")
    agents = build(home).agents
    assert [(a.name, a.status_text) for a in agents] == [
        ("bob", "needs you"),
        ("zed", "working"),
        ("amy", "idle"),
    ]
    assert agents[0].waiting_for == "Approve?"


def test_background_agents_shown_other_kinds_and_dead_only_with_all(world) -> None:
    home, repo, _ = world
    add_agent(home, 1, repo, name="live")
    add_agent(home, 2, repo, name="worker", kind="bg", jobId="00000000")
    add_agent(home, 3, repo, name="sdk", kind="sdk-job")
    add_agent(home, 4, repo, name="gone", pid=999_999_999)
    names = {a.name for a in build(home).agents}
    assert names == {"live", "worker"}
    everyone = {a.name: a for a in build(home, include_all=True).agents}
    assert set(everyone) == {"live", "worker", "sdk", "gone"}
    assert everyone["gone"].status_text == "not running"


def test_background_job_id_is_read(claude_home: Path) -> None:
    from agentview.sources.sessions import SessionReader

    write_session(claude_home, "a.json", sessionId="5e55a1d0-0000-4000-8000-000000000001", kind="bg", jobId="5e55a1d0")  # fmt: skip
    write_session(claude_home, "b.json", sessionId="x", kind="bg", jobId="../../etc")
    write_session(claude_home, "c.json", sessionId="0000000c-0000-4000-8000-000000000001", kind="bg", jobId="5e55a1d0")  # fmt: skip
    by_id = {r.session_id: r for r in SessionReader(claude_home).read()[0]}
    assert by_id["5e55a1d0-0000-4000-8000-000000000001"].job_id == "5e55a1d0"
    assert by_id["x"].job_id is None
    assert by_id["0000000c-0000-4000-8000-000000000001"].job_id is None  # not its own prefix


def test_agentmanager_is_pinned_first(world) -> None:
    home, repo, feature = world
    add_agent(home, 1, repo, name="agentmanager", status="idle")
    add_agent(home, 2, feature, name="asker", status="waiting")
    add_agent(home, 3, feature, name="agentmanager-ish", status="busy")
    agents = build(home).agents
    assert [a.name for a in agents] == ["agentmanager", "asker", "agentmanager-ish"]
    assert agents[0].color == "red"
    assert agents[2].color == agent_color(agents[2].id)
    add_agent(home, 4, repo, name="agentmanager")  # a second one: both names get a suffix
    assert [a.color for a in build(home).agents[:2]] == ["red", "red"]


def test_new_worktrees_appear_when_agents_arrive(world, tmp_path: Path) -> None:
    home, repo, _ = world
    add_agent(home, 1, repo, name="agentmanager")
    clock = [0.0]
    from agentview.sources.git import GitReader

    builder = SnapshotBuilder(
        claude_home=home, local_tz=timezone.utc, git=GitReader(monotonic=lambda: clock[0])
    )
    first = builder.build(NOW, refresh_all=False)
    assert {wt.label for r in first.repos for wt in r.worktrees} == {"harbor", "harbor-api"}
    newcomer = tmp_path / "harbor-ui"
    git(repo, "worktree", "add", "-q", "-b", "feat/ui", str(newcomer))
    add_agent(home, 2, newcomer, name="ui", kind="bg")
    clock[0] = 1.0  # well inside the discovery cache's lifetime
    second = builder.build(NOW, refresh_all=False)
    assert "harbor-ui" in {wt.label for r in second.repos for wt in r.worktrees}


def test_removed_worktree_leaves_on_the_next_frame(world) -> None:
    home, repo, feature = world
    add_agent(home, 1, repo, name="agentmanager")
    add_agent(home, 2, feature, name="api", kind="bg")
    clock = [0.0]
    from agentview.sources.git import GitReader

    builder = SnapshotBuilder(
        claude_home=home, local_tz=timezone.utc, git=GitReader(monotonic=lambda: clock[0])
    )
    builder.build(NOW, refresh_all=False)
    (home / "sessions" / "2.json").unlink()  # `claude stop`: the agent leaves first...
    clock[0] = 1.0
    labels = {wt.label for r in builder.build(NOW, refresh_all=False).repos for wt in r.worktrees}
    assert "harbor-api" in labels  # (its worktree still exists at this point)
    git(repo, "worktree", "remove", str(feature))  # ...then close removes the worktree
    clock[0] = 2.0  # same agents, well inside the discovery cache's lifetime
    labels = {wt.label for r in builder.build(NOW, refresh_all=False).repos for wt in r.worktrees}
    assert labels == {"harbor"}


def test_today_keeps_counting_an_agent_after_it_closes(world) -> None:
    home, repo, feature = world
    add_agent(home, 1, repo, name="stay", records=[tool_use("Read", {"file_path": "a"})])
    add_agent(home, 2, feature, name="go", records=[tool_use("Read", {"file_path": "b"}, tool_id="t2", msg_id="m2")])  # fmt: skip
    builder = SnapshotBuilder(claude_home=home, local_tz=timezone.utc)
    assert builder.build(NOW).today.tool_calls == 2
    (home / "sessions" / "2.json").unlink()  # what `claude stop` leaves behind
    after = builder.build(NOW)
    assert [a.name for a in after.agents] == ["stay"]  # gone from AGENTS...
    assert (after.today.agents, after.today.tool_calls) == (2, 2)  # ...but today still counts it
    # A fresh run (a new process) finds the closed session from its transcript written today.
    for transcript in (home / "projects").glob("*/*.jsonl"):
        os.utime(transcript, (NOW.timestamp(), NOW.timestamp()))
    fresh = SnapshotBuilder(claude_home=home, local_tz=timezone.utc).build(NOW).today
    assert (fresh.agents, fresh.tool_calls) == (2, 2)
    yesterday = NOW.timestamp() - 86400
    for transcript in (home / "projects").glob("*/*.jsonl"):
        os.utime(transcript, (yesterday, yesterday))
    old = SnapshotBuilder(claude_home=home, local_tz=timezone.utc).build(NOW).today
    assert old.agents == 1  # only the live one: the closed one was not active today


def _closed_session(home: Path, cwd: Path, sid: str, records: list) -> Path:
    """A session that has ended: a transcript written today, no registry entry."""
    path = transcript_path(home, str(cwd), sid)
    write_jsonl(path, records)
    os.utime(path, (NOW.timestamp(), NOW.timestamp()))
    return path


def test_today_counts_only_sessions_with_activity_today(world) -> None:
    home, repo, _ = world
    _closed_session(home, repo, SID.format(7), [tool_use("Read", {}, tool_id="t7", msg_id="m7")])
    _closed_session(home, repo, SID.format(8), [])  # touched today, but nothing happened in it
    today = SnapshotBuilder(claude_home=home, local_tz=timezone.utc).build(NOW).today
    assert (today.agents, today.tool_calls) == (1, 1)


def test_today_counts_a_closed_session_whose_only_work_today_was_a_subagents() -> None:
    import shutil
    import tempfile

    # A short root: subagent paths nest deep enough to pass Windows' MAX_PATH under pytest's.
    top = Path(tempfile.mkdtemp(prefix="av-"))
    try:
        _child_only_work(top / "claude", top / "r", parent_kept=True)
        _child_only_work(top / "other", top / "r", parent_kept=False)
    finally:
        shutil.rmtree(top, ignore_errors=True)


def _child_only_work(home: Path, repo: Path, *, parent_kept: bool) -> None:
    sid = SID.format(9)
    parent = _closed_session(home, repo, sid, [])
    yesterday = NOW.timestamp() - 86400
    os.utime(parent, (yesterday, yesterday))  # the parent last wrote before midnight
    child = parent.parent / sid / "subagents" / "agent-a.jsonl"
    child.parent.mkdir(parents=True)
    write_jsonl(child, [tool_use("Read", {}, tool_id="c1", msg_id="cm1")])
    os.utime(child, (NOW.timestamp(), NOW.timestamp()))
    if not parent_kept:
        parent.unlink()
    today = SnapshotBuilder(claude_home=home, local_tz=timezone.utc).build(NOW).today
    assert (today.agents, today.tool_calls) == (1, 1)


def test_today_remembers_a_live_session_that_had_no_transcript(world) -> None:
    home, repo, _ = world
    write_session(home, "1.json", sessionId=SID.format(1), cwd=str(repo), name="new")
    builder = SnapshotBuilder(claude_home=home, local_tz=timezone.utc)
    assert builder.build(NOW).today.agents == 1
    (home / "sessions" / "1.json").unlink()
    assert builder.build(NOW).today.agents == 1  # seen live today: still counted


def test_today_counts_copied_history_once(world, tmp_path: Path) -> None:
    home, repo, _ = world
    sid = SID.format(5)
    usage = {"input_tokens": 10, "output_tokens": 1}
    first = tool_use("Read", {}, tool_id="o1", msg_id="om1", usage=usage)
    second = tool_use("Read", {}, tool_id="n1", msg_id="nm1", usage=usage)
    _closed_session(home, repo, sid, [first])
    _closed_session(home, tmp_path, sid, [first, second])  # moved to another folder
    _closed_session(home, tmp_path, SID.format(6), [first])  # and forked
    today = SnapshotBuilder(claude_home=home, local_tz=timezone.utc).build(NOW).today
    assert (today.agents, today.tool_calls, today.tokens_in) == (2, 2, 20)


def test_today_counts_a_reply_without_tools_and_sessions_of_any_kind(world) -> None:
    home, repo, _ = world
    reply = tool_use("Read", {}, tool_id="r1", msg_id="rm1")
    reply["message"] = {"role": "assistant", "content": [{"type": "text", "text": "Hi."}]}
    _closed_session(home, repo, SID.format(5), [reply])
    write_session(home, "s.json", sessionId=SID.format(6), cwd=str(repo), kind="sdk")
    today = SnapshotBuilder(claude_home=home, local_tz=timezone.utc).build(NOW).today
    assert (today.agents, today.tool_calls) == (2, 0)


def test_duplicate_names_get_suffix(world) -> None:
    home, repo, _ = world
    add_agent(home, 1, repo, name="same")
    add_agent(home, 2, repo, name="same")
    names = sorted(a.name for a in build(home).agents)
    assert names == ["same-000001", "same-000002"]


def test_outside_file_has_no_relative_path(world, tmp_path: Path) -> None:
    home, repo, _ = world
    add_agent(
        home, 1, repo, records=[tool_use("Read", {"file_path": str(tmp_path / "elsewhere.txt")})]
    )
    (act,) = build(home).activity
    assert act.relative_target is None


def test_no_sessions_is_a_valid_snapshot(claude_home: Path) -> None:
    snap = SnapshotBuilder(claude_home=claude_home).build(NOW)
    assert snap.agents == () and snap.repos == () and snap.activity == ()


def test_json_is_complete_and_serialisable(world) -> None:
    home, repo, feature = world
    add_agent(
        home,
        1,
        feature,
        name="api",
        startedAt=ms(NOW - timedelta(hours=1)),
        records=[user_prompt("hi"), tool_use("Bash", {"command": "pytest"})],
    )
    data = snapshot_to_dict(build(home))
    text = json.dumps(data)
    assert data["schema_version"] == 1
    assert data["generated_at"] == "2026-01-15T12:00:00.000Z"
    assert set(data) == {
        "schema_version",
        "generated_at",
        "demo",
        "agents",
        "activity",
        "repos",
        "today",
        "notices",
    }
    agent = data["agents"][0]
    assert agent["status_text"] == "running tests"
    assert "\\" not in agent["cwd"]
    assert "\x1b" not in text


def test_quiet_since_is_the_last_sign_of_the_agent_or_its_subagents(world) -> None:
    home, repo, _ = world
    began = NOW - timedelta(minutes=50)
    records = [tool_use("Bash", {"command": "make"}, NOW - timedelta(minutes=40))]
    fields = dict(name="a", updatedAt=ms(began), statusUpdatedAt=ms(began))
    sid = add_agent(home, 1, repo, records=records, **fields)

    def quiet():
        (agent,) = build(home).agents
        return agent.quiet_since

    assert quiet() == NOW - timedelta(minutes=40)
    # A subagent that wrote 20 minutes ago is no longer listed as running, but it counts.
    sub = transcript_path(home, str(repo), sid).parent / sid / "subagents" / "agent-1.jsonl"
    sub.parent.mkdir(parents=True)
    write_jsonl(sub, [user_prompt("look")])
    wrote = NOW - timedelta(minutes=20)
    os.utime(sub, (wrote.timestamp(), wrote.timestamp()))
    assert quiet() == wrote
    # Back to work after a long rest: the old transcript does not make it quiet.
    add_agent(home, 1, repo, records=records, **{**fields, "statusUpdatedAt": ms(NOW)})
    assert quiet() == NOW
    add_agent(home, 1, repo, records=records, **fields, status="idle")
    assert quiet() is None
    add_agent(home, 1, repo, **fields)  # nothing recorded: silence cannot be told
    assert quiet() is None


def test_relative_targets_keep_unusual_names(tmp_path: Path) -> None:
    from agentview.snapshot import _relative

    base = tmp_path / "wt"
    assert _relative(base / "..notes" / "a.md", base) == "..notes/a.md"
    assert _relative(tmp_path / "other" / "a.md", base) is None
    if os.name != "nt":
        assert _relative(base / r"a\b.py", base) == r"a\b.py"  # a backslash in a name
