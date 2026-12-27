"""Codex sessions read from synthetic rollout files and a synthetic list of locks."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from agentview.model import snapshot_to_dict
from agentview.paths import codex_home
from agentview.snapshot import SnapshotBuilder
from agentview.sources import codex
from agentview.sources.codex import CodexReader, WriterLocks, failure_reason
from conftest import NOW, commit_file, git, init_repo, iso, write_jsonl

TID = "01a00000-0000-7000-8000-0000000000{:02d}"
posix_only = pytest.mark.skipif(os.name == "nt", reason="lock device numbers are POSIX")


def event(kind: str, at: datetime = NOW, **payload: Any) -> dict[str, Any]:
    return {"timestamp": iso(at), "type": "event_msg", "payload": {"type": kind, **payload}}


def item(kind: str, at: datetime = NOW, **payload: Any) -> dict[str, Any]:
    return {"timestamp": iso(at), "type": "response_item", "payload": {"type": kind, **payload}}


def started(turn: str = "t1", at: datetime = NOW) -> dict[str, Any]:
    return event("task_started", at, turn_id=turn)


def completed(turn: str = "t1", message: str | None = "Added it.", **extra: Any) -> dict[str, Any]:
    return event("task_complete", turn_id=turn, last_agent_message=message, **extra)


def prompt(text: str) -> dict[str, Any]:
    content = [{"type": "text", "text": text}]
    return event("item_completed", item={"type": "UserMessage", "id": "u", "content": content})


def call(name: str, arguments: dict[str, Any], call_id: str = "c1") -> dict[str, Any]:
    return item("function_call", name=name, arguments=json.dumps(arguments), call_id=call_id)


def output(call_id: str = "c1") -> dict[str, Any]:
    return item("function_call_output", call_id=call_id, output="ok")


class Codex:
    """A synthetic Codex home, with a synthetic /proc/locks beside it."""

    def __init__(self, tmp_path: Path) -> None:
        self.home = tmp_path / "codex"
        self.proc_locks = tmp_path / "locks"
        self.proc_locks.write_text("", encoding="ascii")
        self.clock = 0.0

    def rollout(
        self,
        n: int,
        cwd: Path,
        *records: dict[str, Any],
        source: Any = "exec",
        at: datetime = NOW,
        **meta: Any,
    ) -> Path:
        tid = TID.format(n)
        folder = self.home / "sessions" / at.strftime("%Y/%m/%d")
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"rollout-{at.strftime('%Y-%m-%dT%H-%M-%S')}-{tid}.jsonl"
        payload = {"id": tid, "cwd": str(cwd), "source": source, "timestamp": iso(at), **meta}
        first = {"timestamp": iso(at), "type": "session_meta", "payload": payload}
        write_jsonl(path, [first, *records])
        os.utime(path, (at.timestamp(), at.timestamp()))
        return path

    def lock(self, n: int, pid: int | None = 4321) -> None:
        """A lock file; held by ``pid``, or left behind by a killed process."""
        path = self.home / "thread-writer-locks" / f"{TID.format(n)}.lock"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
        if pid is not None:
            info = path.stat()
            device = f"{os.major(info.st_dev):02x}:{os.minor(info.st_dev):02x}"
            with self.proc_locks.open("a", encoding="ascii") as fh:
                fh.write(f"1: FLOCK  ADVISORY  WRITE {pid} {device}:{info.st_ino} 0 EOF\n")

    def reader(self) -> CodexReader:
        return CodexReader(self.home, proc_locks=self.proc_locks, monotonic=lambda: self.clock)

    def one(self, n: int = 1) -> codex.CodexSession:
        sessions, _ = self.reader().read(NOW, requested=[TID.format(n)])
        return next(s for s in sessions if s.meta.thread_id == TID.format(n))


@pytest.fixture
def cx(tmp_path: Path) -> Codex:
    return Codex(tmp_path)


def append(path: Path, text: str) -> None:
    with path.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(text)


# --------------------------------------------------------------------------- where it stands


def test_codex_home(tmp_path: Path) -> None:
    assert codex_home({}, tmp_path) == tmp_path / ".codex"
    assert codex_home({"CODEX_HOME": str(tmp_path / "x")}, tmp_path) == tmp_path / "x"


def test_no_codex_at_all(cx: Codex) -> None:
    assert cx.reader().read(NOW, requested=[TID.format(1)]) == ([], ())
    assert not cx.home.exists()  # and reading creates nothing


@posix_only
def test_working(cx: Codex, tmp_path: Path) -> None:
    context = {"type": "turn_context", "payload": {"cwd": str(tmp_path / "b"), "model": "m-1"}}
    usage = {"last_token_usage": {"input_tokens": 900, "cached_input_tokens": 800}}
    cx.rollout(
        1,
        tmp_path,
        started(),
        context,
        prompt("Fix the bug"),
        call("exec_command", {"cmd": "ls"}),
        output(),
        event("token_count", info=usage),
        call("exec_command", {"cmd": "uv run pytest -q", "workdir": "sub"}, "c2"),
    )
    cx.lock(1)
    session = cx.one()
    assert (session.state, session.liveness, session.pid) == ("working", "alive", 4321)
    assert (session.job_state, session.model, session.task) == ("working", "m-1", "Fix the bug")
    summary = session.summary
    assert summary.doing == "running tests"
    assert summary.context_tokens == 900  # the cached ones are among them
    assert [(t.tool, t.target) for t in summary.tools] == [
        ("Bash", "ls"),
        ("Bash", "uv run pytest -q"),
    ]
    assert summary.tools[1].cwd == tmp_path / "b" / "sub"
    assert summary.latest_cwd == tmp_path / "b"


@posix_only
def test_finished(cx: Codex, tmp_path: Path) -> None:
    cx.rollout(1, tmp_path, started(), prompt("Go"), completed(message="## Summary\nAdded it."))
    session = cx.one()
    assert (session.state, session.job_state, session.liveness) == ("finished", "done", "dead")
    assert session.summary.closing_text == "Added it."
    assert session.summary.doing is None


def test_failed(cx: Codex, tmp_path: Path) -> None:
    error = {"message": "You've hit your limit", "codex_error_info": "usage_limit_exceeded"}
    cx.rollout(1, tmp_path, started(), prompt("Go"), completed(message=None, error=error))
    session = cx.one()
    assert (session.state, session.job_state) == ("failed", "failed")
    assert session.error == session.summary.closing_text == "Codex usage limit reached"


def test_stopped(cx: Codex, tmp_path: Path) -> None:
    end = event("turn_aborted", turn_id="t1", reason="interrupted")
    cx.rollout(1, tmp_path, started(), prompt("Go"), end)
    assert cx.one().state == "stopped"


@posix_only
def test_died_without_a_lock(cx: Codex, tmp_path: Path) -> None:
    cx.rollout(1, tmp_path, started(), prompt("Go"), call("exec_command", {"cmd": "ls"}))
    session = cx.one()
    assert (session.state, session.job_state, session.error) == ("died", "failed", codex.DIED)


@posix_only
def test_a_stale_lock_is_not_a_running_session(cx: Codex, tmp_path: Path) -> None:
    cx.rollout(1, tmp_path, started(), prompt("Go"))
    cx.lock(1, pid=None)
    assert cx.one().state == "died"


def test_running_is_unknown_without_a_list_of_locks(cx: Codex, tmp_path: Path) -> None:
    cx.proc_locks.unlink()
    cx.rollout(1, tmp_path, started(), prompt("Go"))
    cx.rollout(2, tmp_path, started(), completed())
    assert (cx.one(1).state, cx.one(1).liveness) == ("unknown", "unknown")
    assert (cx.one(2).state, cx.one(2).liveness) == ("finished", "unknown")


def test_a_later_turn_decides(cx: Codex, tmp_path: Path) -> None:
    late = event("turn_aborted", turn_id="t1", reason="replaced")
    cx.rollout(1, tmp_path, started(), completed(), started("t2"), late, completed("t2", "Two."))
    assert (cx.one().state, cx.one().summary.closing_text) == ("finished", "Two.")


# --------------------------------------------------------------------------- odd files


def test_unknown_records_are_skipped(cx: Codex, tmp_path: Path) -> None:
    odd: list[Any] = [
        {"type": "hologram", "payload": {"type": "task_complete"}},
        {"type": "event_msg", "payload": 7},
        event("shiny_new_event", turn_id="t1"),
        item("shiny_new_item"),
        call("exec_command", ["not", "an", "object"]),  # type: ignore[arg-type]
        event("item_completed", item={"type": "UserMessage", "content": "?"}),
        event("token_count", info={"last_token_usage": {"input_tokens": True}}),
    ]
    path = cx.rollout(1, tmp_path, started(), prompt("Go"), *odd)
    append(path, "[1, 2]\nnot json\n")
    append(path, json.dumps(completed()) + "\n")
    session = cx.one()
    assert (session.state, session.summary.latest_prompt) == ("finished", "Go")
    assert session.summary.context_tokens is None


def test_turns_in_an_unknown_format_are_unknown(cx: Codex, tmp_path: Path) -> None:
    cx.rollout(1, tmp_path, event("turn_begun_v2", turn_id="t1"), event("turn_over_v2"))
    session = cx.one()
    assert (session.state, session.job_state) == ("unknown", None)


def test_a_session_that_does_not_say_what_it_is(cx: Codex, tmp_path: Path) -> None:
    path = cx.rollout(1, tmp_path, started())
    write_jsonl(path, [{"type": "session_meta_v9", "payload": {}}, started()])
    os.utime(path, (NOW.timestamp(), NOW.timestamp()))
    sessions, notices = cx.reader().read(NOW, requested=[TID.format(1)])
    assert sessions == []
    assert notices == ("skipped 1 Codex session(s) in a format agentview does not understand",)


@posix_only
def test_a_half_written_last_line_waits(cx: Codex, tmp_path: Path) -> None:
    path = cx.rollout(1, tmp_path, started(), prompt("Go"))
    reader, ids = cx.reader(), [TID.format(1)]
    line = json.dumps(completed()) + "\n"
    append(path, line[:40])
    assert reader.read(NOW, requested=ids)[0][0].state == "died"
    append(path, line[40:])
    assert reader.read(NOW, requested=ids)[0][0].state == "finished"


def test_a_half_written_first_line_is_not_a_strange_format(cx: Codex, tmp_path: Path) -> None:
    path = cx.rollout(1, tmp_path, started(), completed())
    text = path.read_text(encoding="utf-8")
    path.write_text(text[:30], encoding="utf-8")
    reader, ids = cx.reader(), [TID.format(1)]
    assert reader.read(NOW, requested=ids) == ([], ())
    append(path, text[30:])
    assert reader.read(NOW, requested=ids)[0][0].state == "finished"


@posix_only
def test_a_turn_that_began_before_the_tail(
    cx: Codex, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(codex, "TAIL_WINDOWS", (600,))
    calls = [call("exec_command", {"cmd": f"echo {n}"}, f"c{n}") for n in range(20)]
    cx.rollout(1, tmp_path, started(), prompt("Go"), *calls)
    assert cx.one().state == "died"  # unfinished: an end would be in the tail
    assert cx.one().summary.latest_prompt == "Go"  # from the start of the file


# --------------------------------------------------------------------------- caching


def test_only_what_was_added_is_read(
    cx: Codex, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = cx.rollout(1, tmp_path, started(), prompt("Go"), call("exec_command", {"cmd": "ls"}))
    reader, ids = cx.reader(), [TID.format(1)]
    reader.read(NOW, requested=ids)

    def fail(*args: Any) -> Any:
        raise AssertionError("read again from the start")

    monkeypatch.setattr(codex, "iter_tail_records", fail)
    append(path, json.dumps(output()) + "\n" + json.dumps(completed()) + "\n")
    (session,) = reader.read(NOW, requested=ids)[0]
    assert session.state == "finished" and len(session.summary.tools) == 1
    monkeypatch.setattr(codex, "open_regular", fail)
    assert reader.read(NOW, requested=ids)[0][0].state == "finished"  # unchanged: not opened


@posix_only
def test_a_replaced_file_is_read_afresh(cx: Codex, tmp_path: Path) -> None:
    path = cx.rollout(1, tmp_path, started(), prompt("One"), completed(message="x" * 500))
    reader, ids = cx.reader(), [TID.format(1)]
    assert reader.read(NOW, requested=ids)[0][0].task == "One"
    path.unlink()
    cx.rollout(1, tmp_path, started(), prompt("Two"))
    (session,) = reader.read(NOW, requested=ids)[0]
    assert (session.state, session.task) == ("died", "Two")


# --------------------------------------------------------------------------- which are listed


@posix_only
def test_which_sessions_are_listed(cx: Codex, tmp_path: Path) -> None:
    old = NOW - timedelta(days=60)
    cx.rollout(1, tmp_path, started(), completed())  # ended, not in a linked worktree
    cx.rollout(2, tmp_path, started(), at=old)  # an old session, resumed: running
    cx.lock(2)
    cx.rollout(3, tmp_path, started(), completed(), at=old)  # old, but asked for
    cx.rollout(4, tmp_path, started(), completed(), source="cli")  # an ended conversation

    def ids(**kwargs: Any) -> set[str]:
        return {s.meta.thread_id for s in cx.reader().read(NOW, **kwargs)[0]}

    assert ids() == {TID.format(2)}
    assert ids(requested=[TID.format(3)]) == {TID.format(2), TID.format(3)}
    assert ids(include_all=True) == {TID.format(1), TID.format(2), TID.format(4)}


@posix_only
def test_a_new_session_is_found_at_once(cx: Codex, tmp_path: Path) -> None:
    reader = cx.reader()
    assert reader.read(NOW)[0] == []
    cx.rollout(1, tmp_path, started())
    cx.lock(1)
    assert [s.state for s in reader.read(NOW)[0]] == ["working"]


# --------------------------------------------------------------------------- locks


@posix_only
def test_locks(cx: Codex, tmp_path: Path) -> None:
    cx.lock(1)
    cx.lock(2, pid=None)
    text = cx.proc_locks.read_text(encoding="ascii")
    cx.proc_locks.write_text("nonsense\n2: -> " + text[3:] + text, encoding="ascii")
    locks = WriterLocks(cx.home, proc_locks=cx.proc_locks)
    assert locks.state(TID.format(1)) == ("alive", 4321)
    assert locks.state(TID.format(2)) == ("dead", None)
    assert locks.state(TID.format(3)) == ("dead", None)
    assert locks.held() == {TID.format(1)}
    # The same inode on another device: a file system whose numbers do not match, or a chance.
    fields = text.split()
    fields[5] = "ff:fe:" + fields[5].split(":")[2]
    cx.proc_locks.write_text(" ".join(fields), encoding="ascii")
    locks.refresh()
    assert locks.state(TID.format(1)) == ("unknown", None)


@pytest.mark.skipif(sys.platform != "linux", reason="/proc/locks is Linux's")
def test_a_real_lock(tmp_path: Path) -> None:
    path = tmp_path / "thread-writer-locks" / f"{TID.format(1)}.lock"
    path.parent.mkdir()
    code = (
        "import fcntl,sys; f=open(sys.argv[1],'w'); fcntl.flock(f, fcntl.LOCK_EX); "
        "print('held', flush=True); sys.stdin.read()"
    )
    with subprocess.Popen(
        [sys.executable, "-c", code, str(path)], stdin=subprocess.PIPE, stdout=subprocess.PIPE
    ) as holder:
        assert holder.stdout is not None and holder.stdout.readline() == b"held\n"
        locks = WriterLocks(tmp_path)
        liveness, pid = locks.state(TID.format(1))
        if liveness == "unknown":
            pytest.skip("this file system's device numbers differ from /proc/locks")
        assert (liveness, pid) == ("alive", holder.pid)
    locks.refresh()
    assert locks.state(TID.format(1)) == ("dead", None)


# --------------------------------------------------------------------------- reasons


@pytest.mark.parametrize(
    ("message", "info", "expected"),
    [
        ("unexpected status 401 Unauthorized: Missing bearer", None, codex.NOT_SIGNED_IN),
        ("x", {"http_connection_failed": {"http_status_code": 401}}, codex.NOT_SIGNED_IN),
        (" Not logged in. Run `codex login`", None, codex.NOT_SIGNED_IN),
        ("You\u2019ve hit your usage limit. Try later", None, codex.USAGE_LIMIT),
        ("x", "project_spend_limit_exceeded", codex.USAGE_LIMIT),
        ("rate limited", "rate_limit_exceeded", "rate limited"),
        (
            "\x1b[31mbad\nkey sk-abcdefgh12345 at https://x.test/?t=1",
            None,
            "bad key \u2026 at \u2026",
        ),
        ("", None, "no reason given"),
    ],
)
def test_failure_reason(message: str, info: Any, expected: str) -> None:
    assert failure_reason(message, info) == expected


# --------------------------------------------------------------------------- in the snapshot


def build(cx: Codex, claude_home: Path, **kwargs: Any) -> Any:
    builder = SnapshotBuilder(
        claude_home=claude_home, local_tz=timezone.utc, codex=cx.reader(), **kwargs
    )
    return builder.build(NOW, refresh_all=True)


@pytest.fixture
def worktree(tmp_path: Path, git_env: None) -> Path:
    repo = init_repo(tmp_path / "harbor")
    path = tmp_path / "harbor-api"
    git(repo, "worktree", "add", "-q", "-b", "agentview/api", str(path))
    made = (NOW - timedelta(days=1)).timestamp()
    os.utime(path / ".git", (made, made))
    return path


@posix_only
def test_a_finished_run_shows_what_it_left(cx: Codex, claude_home: Path, worktree: Path) -> None:
    commit_file(worktree, "api.py", "x\n", "Add the API")
    patch = f"*** Begin Patch\n*** Update File: {worktree / 'api.py'}\n@@\n+x\n*** End Patch"
    edit = item("custom_tool_call", name="apply_patch", input=patch, call_id="c1")
    cx.rollout(1, worktree, started(), prompt("Add the API"), edit, completed())
    snap = build(cx, claude_home, codex_names=lambda: {TID.format(1): "api"})
    (agent,) = snap.agents
    assert (agent.provider, agent.name, agent.kind) == ("codex", "api", "bg")
    assert (agent.status, agent.job_state, agent.outcome) == ("dead", "done", "ready_to_review")
    assert (agent.task, agent.result, agent.pid) == ("Add the API", "Added it.", None)
    (activity,) = snap.activity
    assert (activity.tool, activity.relative_target) == ("Edit", "api.py")
    assert snapshot_to_dict(snap)["agents"][0]["provider"] == "codex"


@posix_only
def test_a_conversation_and_its_subagent(cx: Codex, claude_home: Path, worktree: Path) -> None:
    spawn = {"parent_thread_id": TID.format(1), "depth": 1, "agent_nickname": "Herschel"}
    nested = {"parent_thread_id": TID.format(2), "depth": 2, "agent_nickname": "Newton"}
    cx.rollout(1, worktree, started(), prompt("Look"), call("wait_agent", {}), source="cli")
    cx.rollout(
        2,
        worktree,
        started(),
        prompt("Read it all"),
        call("exec_command", {"cmd": "cat a"}),
        source={"subagent": {"thread_spawn": spawn}},
        session_id=TID.format(1),
    )
    cx.rollout(3, worktree, started(), completed(), source={"subagent": {"thread_spawn": nested}})
    cx.lock(1)
    cx.lock(2)
    (agent,) = build(cx, claude_home).agents
    assert (agent.kind, agent.status, agent.pid) == ("interactive", "busy", 4321)
    assert agent.status_text == "waiting on a subagent"
    assert (agent.job_state, agent.outcome, agent.task) == (None, None, None)
    (sub,) = agent.subagents  # the nested one has finished
    assert (sub.name, sub.description, sub.status_text) == (
        "Herschel",
        "Read it all",
        "running a command",
    )
    assert sub.parent_session_id == agent.id and sub.worktree_id == agent.worktree_id


@posix_only
def test_an_idle_conversation(cx: Codex, claude_home: Path, worktree: Path) -> None:
    cx.rollout(1, worktree, started(), prompt("Look"), completed(), source="cli")
    cx.lock(1)
    (agent,) = build(cx, claude_home).agents
    assert (agent.status, agent.outcome) == ("idle", None)


def test_an_unknown_state_is_shown_as_such(cx: Codex, claude_home: Path, worktree: Path) -> None:
    cx.rollout(1, worktree, event("turn_begun_v2"))
    (agent,) = build(cx, claude_home).agents
    assert (agent.status, agent.status_text, agent.outcome) == ("unknown", "status unknown", None)


@posix_only
def test_a_busy_subagent_keeps_its_agent_from_being_quiet(
    cx: Codex, claude_home: Path, worktree: Path
) -> None:
    old = NOW - timedelta(minutes=30)
    cx.rollout(
        1, worktree, started(at=old), call("wait_agent", {}) | {"timestamp": iso(old)}, at=old
    )
    cx.lock(1)
    (agent,) = build(cx, claude_home).agents
    assert agent.quiet_since == old
    parent = {"subagent": {"thread_spawn": {"parent_thread_id": TID.format(1), "depth": 1}}}
    cx.rollout(2, worktree, started(), completed(), source=parent)
    (agent,) = build(cx, claude_home).agents
    assert agent.quiet_since == NOW


def test_a_run_of_a_removed_worktree_is_not_shown_in_its_successor(
    cx: Codex, claude_home: Path, worktree: Path
) -> None:
    cx.rollout(1, worktree, started(), completed())
    assert len(build(cx, claude_home).agents) == 1
    later = (NOW + timedelta(minutes=1)).timestamp()
    os.utime(worktree / ".git", (later, later))
    assert build(cx, claude_home).agents == ()
