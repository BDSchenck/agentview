"""spawn, send, wait and close for Codex agents: real Git, real processes, a fake ``codex``."""

from __future__ import annotations

import json
import os
import signal
import sys
import tempfile
import time
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from agentview import cli, close, commands, followup, history, lifecycle, managed
from agentview.claude import ClaudeError
from agentview.codex import CodexClient, is_running, remove_run
from agentview.demo.world import _remove_tree
from agentview.errors import EXIT_INVALID, EXIT_REFUSED, EXIT_UNAVAILABLE
from agentview.managed import ManagedStore, RecordError, codex_names
from agentview.sources.codex import CodexReader, Occupant
from conftest import commit_file, git, write_session
from fakecodex import SESSION, install
from rig import Rig

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Codex agents are Linux-only")
OTHER = "01a00000-0000-7000-8000-0000000000ff"


class CodexRig(Rig):
    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.codex_home = root / "codex-home"
        self.codex_home.mkdir()
        self.log = root / "codex.log"
        self.runs = root / "runs"
        env = {
            **os.environ,
            "CODEX_HOME": str(self.codex_home),
            "FAKE_CODEX_LOG": str(self.log),
        }
        self.codex = CodexClient(str(install(root / "codex")), env=env, runs=self.runs, settle=0.2)

    def sessions(self) -> CodexReader:
        return CodexReader(self.codex_home)

    def spawn(self, name: str = "api", task: str = "Add it.", **kw) -> lifecycle.Outcome:
        kw = {"codex": self.codex, "sessions": self.sessions, **kw}
        return super().spawn(name, task, **kw)

    def close(self, selector: str = "api", merged_into: str = "main") -> lifecycle.Outcome:
        return close.close(
            selector,
            repo=self.repo,
            merged_into=merged_into,
            store=self.store,
            claude=self.claude,
            git=self.git,
            home=self.home,
            sessions=self.sessions,
            runs=self.runs,
        )

    def send(self, message: str = "Now the docs.") -> lifecycle.Outcome:
        return followup.send(
            "api",
            repo=self.repo,
            message=message,
            store=self.store,
            git=self.git,
            codex=lambda: self.codex,
            sessions=self.sessions,
        )

    def wait(self, timeout: float = 20) -> tuple[int, str]:
        return followup.wait(
            "api",
            repo=self.repo,
            timeout=timedelta(seconds=timeout),
            store=self.store,
            git=self.git,
            home=self.home,
            claude=lambda: self.claude,
            sessions=self.sessions,
            sleep=lambda seconds: time.sleep(min(seconds, 0.05)),
        )

    @property
    def record(self) -> managed.ManagedAgent:
        (record,) = self.store.read_all()
        return record

    def argv(self) -> list[str]:
        return json.loads(self.log.read_text(encoding="utf-8"))["argv"]

    def hold(self, thread_id: str, cwd: Path | None) -> object:
        """Another running Codex session, whose lock this test holds."""
        import fcntl

        lock = self.codex_home / "thread-writer-locks" / f"{thread_id}.lock"
        lock.parent.mkdir(exist_ok=True)
        held = lock.open("w")
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if cwd is not None:
            now = datetime.now(timezone.utc)
            folder = self.codex_home / "sessions" / now.strftime("%Y/%m/%d")
            folder.mkdir(parents=True, exist_ok=True)
            meta = {"id": thread_id, "cwd": str(cwd), "source": "cli"}
            (folder / f"rollout-2026-01-01T00-00-00-{thread_id}.jsonl").write_text(
                json.dumps({"type": "session_meta", "payload": meta}) + "\n", encoding="utf-8"
            )
        return held


@pytest.fixture
def rig(git_env: None) -> Iterator[CodexRig]:
    root = Path(tempfile.mkdtemp(prefix="av-")).resolve()
    made = CodexRig(root)
    try:
        yield made
    finally:
        for record in made.store.read_all():  # what a test left running
            run = record.codex
            if run and run.pid and is_running(run.pid, run.process_start):
                os.kill(run.pid, signal.SIGKILL)
        _remove_tree(root)


def code(outcome: lifecycle.Outcome) -> str | None:
    return outcome.error.code if outcome.error else None


# --------------------------------------------------------------------------- the whole cycle


def test_spawn_wait_send_wait_close(rig: CodexRig) -> None:
    out = rig.spawn(model="m-1", effort="minimal")
    assert out.error is None, out.error and out.error.message
    assert out.completed == ["worktree_created", "session_started"] and out.remaining == []
    assert out.attach_command == (
        "codex resume --sandbox workspace-write --ask-for-approval on-request --no-daemon "
        + SESSION
    )
    assert git(rig.worker, "symbolic-ref", "--short", "HEAD") == "agentview/api"
    argv = rig.argv()
    assert (
        argv[argv.index("--model") + 1] == "m-1" and argv[argv.index("--effort") + 1] == "minimal"
    )
    assert 'default_permissions="agentview-worktree"' in argv
    first = rig.record
    assert first.provider == "codex" and first.session_id == SESSION and first.job_id is None
    assert first.codex and first.codex.sandbox and first.codex.pid and first.codex.process_start
    assert first.codex.run_directory and first.codex.run_directory.parent == rig.runs
    assert not any(c[1] == "--bg" for c in rig.fake.calls)
    agent = out.to_json()["agent"]
    assert agent["provider"] == "codex" and agent["pid"] == first.codex.pid

    assert rig.wait() == (0, "api finished")
    out = rig.send()
    assert out.error is None, out.error and out.error.message
    assert out.completed == ["message_sent"]
    argv = rig.argv()
    assert argv[-4:] == ["resume", SESSION, "--", "Now the docs."]
    assert 'default_permissions="agentview-worktree"' in argv
    second = rig.record
    assert second.codex and second.codex.pid != first.codex.pid
    assert not first.codex.run_directory.exists()  # superseded
    assert rig.wait() == (0, "api finished")

    commit_file(rig.worker, "health.py", "OK = 200\n", "Add health")
    assert code(rig.close()) == "unmerged"
    git(rig.repo, "merge", "-q", "--no-ff", "--no-edit", "agentview/api")
    out = rig.close()
    assert out.error is None, out.error and out.error.message
    assert out.remaining == [] and "run_files_deleted" in out.completed
    assert not rig.worker.exists() and rig.branches() == ["main"]
    assert rig.store.read_all() == () and list(rig.runs.iterdir()) == []
    assert not any(c[1] in ("stop", "rm") for c in rig.fake.calls)
    assert list(rig.codex_home.glob("sessions/*/*/*/*.jsonl"))  # Codex keeps the session


def test_no_sandbox_is_kept_for_follow_ups(rig: CodexRig) -> None:
    bypass = "--dangerously-bypass-approvals-and-sandbox"
    assert rig.spawn(sandbox=False).error is None
    assert bypass in rig.argv()
    rig.wait()
    assert rig.send().error is None and bypass in rig.argv()


# --------------------------------------------------------------------------- spawn


def test_codex_cannot_ask_for_permission(rig: CodexRig) -> None:
    out = rig.spawn(ask_permissions=True)
    assert code(out) == "codex_cannot_ask" and out.exit_code == EXIT_REFUSED
    assert out.error and "agentmanager" in out.error.message
    assert not rig.worker.exists() and not rig.log.exists()


@pytest.mark.parametrize(
    ("task", "error"), [("signed out", "codex_signed_out"), ("limit", "codex_usage_limit")]
)
def test_a_failed_launch_is_undone_and_names_codex(rig: CodexRig, task: str, error: str) -> None:
    out = rig.spawn(task=task)
    assert code(out) == error and out.exit_code == EXIT_UNAVAILABLE
    assert out.error and "Codex" in out.error.message
    assert "Claude" not in out.error.message + str(out.error.hint)
    assert "were removed again" in str(out.error.hint)
    assert not rig.worker.exists() and rig.branches() == ["main"] and rig.store.read_all() == ()
    assert out.completed == []


def test_an_unconfirmed_launch_is_kept(rig: CodexRig, monkeypatch: pytest.MonkeyPatch) -> None:
    def launch(*args: object, **kwargs: object) -> None:
        raise ClaudeError(1, "launch_unconfirmed", "process 12 is still running")

    monkeypatch.setattr(rig.codex, "launch", launch)
    out = rig.spawn()
    assert code(out) == "launch_unconfirmed" and rig.worker.is_dir()
    assert rig.record.session_id is None and rig.record.provider == "codex"
    assert code(rig.send()) == "never_started"
    assert rig.close().error is None  # nothing runs there and nothing was made


def test_effort_levels_are_each_clis_own(rig: CodexRig) -> None:
    assert code(rig.spawn(codex=None, effort="minimal")) == "invalid_effort"
    assert code(rig.spawn(effort="extreme")) == "invalid_effort"


def test_other_systems_are_refused(rig: CodexRig, tmp_path: Path) -> None:
    out = rig.spawn(sessions=lambda: CodexReader(rig.codex_home, proc_locks=tmp_path / "none"))
    assert code(out) == "codex_unsupported" and not rig.worker.exists()


# --------------------------------------------------------------------------- send and wait


def test_send_refuses_while_running(rig: CodexRig) -> None:
    rig.spawn(task="slow")
    before = rig.record
    assert code(rig.send()) == "agent_busy" and rig.record == before
    assert rig.wait(timeout=0.2) == (followup.EXIT_STILL_WORKING, "api is still working")


def test_send_refuses_a_claude_agent(rig: CodexRig) -> None:
    rig.spawn(codex=None)
    out = rig.send()
    assert code(out) == "not_a_codex_agent" and "SendMessage" in str(out.error and out.error.hint)


def test_a_failed_send_keeps_the_record(rig: CodexRig) -> None:
    rig.spawn()
    rig.wait()
    before = rig.record
    assert code(rig.send("limit")) == "codex_usage_limit"
    assert rig.record == before
    status, said = rig.wait()
    assert status == 1 and "usage limit" in said


def test_a_killed_agent_is_reported_can_continue_and_can_be_closed(rig: CodexRig) -> None:
    rig.spawn(task="crash")
    status, said = rig.wait()
    assert status == 1 and "middle of a turn" in said
    lock = rig.codex_home / "thread-writer-locks" / f"{SESSION}.lock"
    assert lock.exists()  # left behind, held by nobody
    assert rig.send().error is None
    assert rig.wait()[0] == 0
    assert rig.send("crash").error is None
    assert rig.wait()[0] == 1
    commit_file(rig.worker, "a.txt", "a\n", "Half of it")
    assert code(rig.close()) == "unmerged"  # what it left is still protected
    git(rig.repo, "merge", "-q", "--no-edit", "agentview/api")
    assert rig.close().error is None


@pytest.mark.parametrize(
    ("status", "native", "state", "expected"),
    [
        ("idle", "idle", "done", 0),
        ("waiting", None, "blocked", followup.EXIT_NEEDS_USER),
        ("busy", None, "working", followup.EXIT_STILL_WORKING),
        ("idle", "idle", "blocked", followup.EXIT_NEEDS_USER),
        ("idle", "idle", "failed", 1),
    ],
)
def test_wait_for_a_claude_agent(
    rig: CodexRig, status: str, native: str | None, state: str, expected: int
) -> None:
    rig.spawn(codex=None)
    (job,) = rig.fake.jobs.values()
    rig.fake.set_status(job.job_id, status)
    job.native_state, job.native_status = state, native
    result, said = rig.wait(timeout=0.2)
    assert result == expected and said.startswith("api ")


def test_wait_for_an_unknown_agent(rig: CodexRig) -> None:
    with pytest.raises(lifecycle.LifecycleError, match="No agent"):
        rig.wait()


# --------------------------------------------------------------------------- close


def test_close_refuses_while_the_agent_runs(rig: CodexRig) -> None:
    rig.spawn(task="slow")
    out = rig.close()
    assert code(out) == "agent_busy" and out.exit_code == EXIT_REFUSED
    assert out.error and "Codex is still running" in out.error.message
    assert rig.worker.is_dir() and out.completed == []


def test_close_refuses_while_the_lock_is_held(rig: CodexRig) -> None:
    rig.spawn()
    rig.wait()
    held = rig.hold(SESSION, None)  # say, the user has it open in Codex
    out = rig.close()
    assert code(out) == "agent_busy" and "another Codex process" in str(out.error)
    assert code(rig.send()) == "agent_busy"
    held.close()  # type: ignore[attr-defined]
    assert rig.close().error is None


def test_close_refuses_when_it_cannot_be_told(rig: CodexRig) -> None:
    rig.spawn()
    rig.wait()
    (rollout,) = rig.codex_home.glob("sessions/*/*/*/*.jsonl")
    text = rollout.read_text(encoding="utf-8")
    rollout.unlink()
    assert code(rig.close()) == "agent_state_unknown"
    rollout.write_text(text.splitlines()[0] + "\n", encoding="utf-8")  # no turn at all
    assert code(rig.close()) == "agent_state_unknown"
    assert rig.worker.is_dir()


@pytest.mark.parametrize("kind", ["codex", "claude"])
def test_another_codex_session_in_the_worktree_blocks_close(rig: CodexRig, kind: str) -> None:
    rig.spawn(**({} if kind == "codex" else {"codex": None}))
    if kind == "codex":
        rig.wait()
    held = rig.hold(OTHER, rig.worker)
    out = rig.close()
    assert code(out) == "foreign_occupant" and OTHER in str(out.error)
    held.close()  # type: ignore[attr-defined]
    held = rig.hold(OTHER, rig.repo)  # elsewhere it is nobody's business
    assert rig.close().error is None
    held.close()  # type: ignore[attr-defined]


def test_a_codex_session_in_an_unknown_place_blocks_close(
    rig: CodexRig, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig.spawn()
    rig.wait()
    monkeypatch.setattr(CodexReader, "occupants", lambda self, now: [Occupant(OTHER, ())])
    out = rig.close()
    assert code(out) == "registry_unreadable" and OTHER in str(out.error)
    assert rig.worker.is_dir()


@pytest.mark.parametrize("known", [True, False])
def test_a_failed_launch_keeps_a_worktree_with_another_codex_session(
    rig: CodexRig, monkeypatch: pytest.MonkeyPatch, known: bool
) -> None:
    places = (rig.worker,) if known else ()
    monkeypatch.setattr(CodexReader, "occupants", lambda self, now: [Occupant(OTHER, places)])
    assert code(rig.spawn(task="limit")) == "codex_usage_limit"
    assert rig.worker.is_dir() and "agentview/api" in rig.branches()


def test_waiting_that_fails_is_not_the_agent_failing(
    rig: CodexRig, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def unreadable(*args: object, **kwargs: object) -> None:
        raise ClaudeError(1, "list_failed", "`claude agents` failed")

    monkeypatch.setattr(commands, "wait", unreadable)
    assert cli.main(["wait", "api", "--repo", str(rig.repo)]) == EXIT_UNAVAILABLE
    assert "claude agents" in capsys.readouterr().err


@pytest.mark.parametrize("known", [True, False])
def test_a_builders_running_codex_subagent_blocks_landing(
    rig: CodexRig, monkeypatch: pytest.MonkeyPatch, known: bool
) -> None:
    rig.spawn()
    rig.wait()
    commit_file(rig.worker, "health.py", "OK = 200\n", "Add health")
    places = (rig.worker,) if known else ()
    monkeypatch.setattr(CodexReader, "occupants", lambda self, now: [Occupant(OTHER, places)])
    out = rig.land(sessions=rig.sessions)
    assert code(out) == "active_subagents" and OTHER in str(out.error)
    monkeypatch.undo()
    assert rig.land(sessions=rig.sessions).error is None


def test_a_claude_session_in_the_worktree_blocks_close(rig: CodexRig) -> None:
    rig.spawn()
    rig.wait()
    write_session(rig.home, "1.json", cwd=str(rig.worker), pid=os.getpid())
    assert code(rig.close()) == "foreign_occupant"


def test_a_session_that_recorded_nothing_is_placed_by_its_process(rig: CodexRig) -> None:
    rig.spawn()
    rig.wait()
    held = rig.hold(OTHER, None)  # by this process, which is not in the worktree
    (occupant,) = rig.sessions().occupants(datetime.now(timezone.utc))
    assert occupant.places == (Path.cwd(),)
    assert rig.close().error is None
    held.close()  # type: ignore[attr-defined]


def test_only_a_runs_own_files_are_deleted(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    outside, linked, extra, run = tmp_path / "o", runs / "link", runs / "extra", runs / "run"
    for folder in (outside, extra, run):
        folder.mkdir(parents=True)
        (folder / "events.jsonl").touch()
    linked.symlink_to(outside)
    (extra / "notes.txt").touch()
    for kept in (outside, linked, extra, runs / ".." / "o", runs):
        assert not remove_run(kept, runs)
    assert (outside / "events.jsonl").exists() and (extra / "events.jsonl").exists()
    assert remove_run(run, runs) and not run.exists()
    assert remove_run(run, runs)  # already gone


# --------------------------------------------------------------------------- records, history


def test_records_of_both_kinds(rig: CodexRig) -> None:
    rig.spawn("api")
    rig.spawn("docs", codex=None)
    codex, claude = rig.store.read_all()
    assert (codex.provider, claude.provider) == ("codex", "claude")
    path = rig.store.path_for(claude.common_dir, "docs")
    assert "codex" not in json.loads(path.read_text(encoding="utf-8"))  # the old format, exactly
    assert codex_names(rig.store) == {SESSION: "api"}
    (rig.store.directory / "bad--000000000000.json").write_text("{", encoding="utf-8")
    assert codex_names(rig.store) == {SESSION: "api"}  # the readout goes on
    (rig.store.directory / "bad--000000000000.json").unlink()
    assert codex_names(ManagedStore(rig.repo / "none")) == {}


@pytest.mark.parametrize(
    "change",
    [
        {"pid": None},
        {"pid": "12"},
        {"sandbox": 1},
        {"run_directory": "relative"},
        {"more": 1},
    ],
)
def test_a_damaged_codex_record_is_refused(rig: CodexRig, change: dict[str, object]) -> None:
    rig.spawn()
    path = rig.store.path_for(rig.record.common_dir, "api")
    good = path.read_text(encoding="utf-8")
    data = json.loads(good)
    data["codex"].update(change)
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(RecordError):
        rig.store.read_all()
    path.write_text(good, encoding="utf-8")


# --------------------------------------------------------------------------- command line


def test_the_command_line(
    rig: CodexRig,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    history_path: Path,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("CODEX_HOME", str(rig.codex_home))
    monkeypatch.setattr(commands, "find_codex", lambda: rig.codex)
    monkeypatch.setattr(lifecycle, "ClaudeClient", lambda executable: rig.claude)
    monkeypatch.setattr(lifecycle.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(close, "runs_directory", lambda: rig.runs)
    monkeypatch.setattr(followup, "WAIT_POLL", 0.05)
    monkeypatch.setattr(commands, "managed_directory", lambda home: rig.store.directory)
    monkeypatch.setattr(commands, "claude_home", lambda: rig.home)
    monkeypatch.setattr(
        followup.send, "__kwdefaults__", {"codex": lambda: rig.codex, "sessions": rig.sessions}
    )
    where = ["api", "--repo", str(rig.repo)]
    start = ["spawn", *where, "--base", "main", "--task", "SECRET"]
    assert cli.main([*start, "--no-sandbox"]) == EXIT_INVALID
    monkeypatch.setenv("AGENTVIEW_ASK_PERMISSIONS", "1")
    assert cli.main([*start, "--agent", "codex"]) == EXIT_REFUSED
    monkeypatch.delenv("AGENTVIEW_ASK_PERMISSIONS")
    assert "cannot ask" in capsys.readouterr().err
    assert cli.main([*start, "--agent", "codex"]) == 0
    assert "agentview wait api" in capsys.readouterr().out
    assert cli.main(["wait", *where, "--timeout", "1m"]) == 0
    assert capsys.readouterr().out == "api finished\n"
    text = tmp_path / "message"
    text.write_text("SECRET `x` $y\n", encoding="utf-8")
    assert cli.main(["send", *where, "--message-file", str(text), "--json"]) == 0
    sent = json.loads(capsys.readouterr().out)
    assert sent["ok"] and sent["command"] == "send" and sent["agent"]["name"] == "api"
    assert rig.argv()[-1] == "SECRET `x` $y\n"
    assert cli.main(["wait", *where]) == 0
    assert cli.main(["close", *where, "--merged-into", "main"]) == 0
    capsys.readouterr()

    log = history_path.read_text(encoding="utf-8")
    assert "SECRET" not in log
    events, skipped = history.read(history_path)
    assert skipped == 0
    assert [(e.command, e.result) for e in events] == [
        ("spawn", "failed"),
        ("spawn", "refused"),
        ("spawn", "done"),
        ("send", "done"),
        ("close", "done"),
    ]
    assert cli.main(["log"]) == 0
    shown = capsys.readouterr().out
    assert "sent a message to: api in harbor" in shown and f"Codex session {SESSION}" in shown


@pytest.mark.parametrize("argv", [["api"], ["api", "--repo", ".", "--timeout", "soon"]])
def test_wait_rejects_bad_arguments(argv: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["wait", *argv]) == EXIT_INVALID
    assert capsys.readouterr().err.startswith("agentview wait: ")


def test_send_reports_bad_arguments_as_json(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["send", "api", "--repo", ".", "--json"]) == EXIT_INVALID
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "invalid_arguments"
