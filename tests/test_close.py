"""close against real temporary Git repositories and a fake ``claude``."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from agentview import close
from agentview.errors import EXIT_FAILED, EXIT_INVALID, EXIT_REFUSED
from conftest import commit_file, git, write_session
from rig import OTHER, UNTRUSTED, Rig, write_child

FORCE_FLAGS = ("--force", "-f", "-D", "--discard-unpushed", "--force-remove-worktree")


def test_close_after_merge_removes_everything(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    real_kill = os.kill

    def no_signals(pid: int, sig: int) -> None:
        if sig != 0:  # signal 0 only asks whether a process exists (the liveness probe)
            pytest.fail("agentview must never signal a process")
        real_kill(pid, sig)

    monkeypatch.setattr(os, "kill", no_signals)
    assert rig.spawn().error is None
    rig.finish_work()
    out = rig.close()
    assert out.error is None, out.error and out.error.message
    assert out.completed == [
        "session_stopped",
        "session_removed",
        "worktree_removed",
        "branch_deleted",
        "record_deleted",
    ]
    assert out.remaining == []
    assert not rig.worker.exists() and rig.branches() == ["main"]
    assert (rig.repo / "health.py").read_text() == "OK = 200\n"
    assert rig.fake.jobs == {}
    lifecycle_calls = [c for c in rig.fake.calls if c[1] in ("stop", "rm")]
    assert lifecycle_calls == [["claude", "stop", "00000001"], ["claude", "rm", "00000001"]]
    for command in rig.git_calls:
        assert not set(command) & set(FORCE_FLAGS)


def test_close_by_full_session_id(rig: Rig) -> None:
    rig.spawn()
    rig.finish_work()
    assert rig.close("00000001-0000-4000-8000-000000000000").error is None


@pytest.mark.parametrize(("status", "code"), [("busy", "agent_busy"), ("waiting", "agent_waiting")])
def test_close_refuses_a_working_agent_before_stopping(rig: Rig, status: str, code: str) -> None:
    rig.spawn()
    rig.finish_work()
    rig.fake.set_status("00000001", status)
    out = rig.close()
    assert out.exit_code == EXIT_REFUSED and out.error.code == code
    assert "stop" not in rig.fake.subcommands() and rig.worker.is_dir()


@pytest.mark.parametrize(
    ("status", "state", "code"),
    [("waiting", "blocked", "agent_waiting"), ("busy", "running", "agent_busy")],
)
def test_close_believes_claude_code_over_a_stale_registry(
    rig: Rig, status: str, state: str, code: str
) -> None:
    """The registry says idle, but Claude Code's own list says it is working or blocked."""
    rig.spawn()
    rig.finish_work()
    job = rig.fake.jobs["00000001"]
    job.native_status, job.native_state = status, state
    out = rig.close()
    assert out.exit_code == EXIT_REFUSED and out.error.code == code
    assert "stop" not in rig.fake.subcommands() and rig.worker.is_dir()


def test_close_sees_another_sessions_quiet_subagent_in_the_worktree(rig: Rig) -> None:
    """The readout hides subagents quiet for minutes; close must not."""
    import os

    from agentview.paths import project_slug
    from conftest import write_session

    rig.spawn()
    rig.finish_work()
    other = "0000000f-0000-4000-8000-000000000001"
    write_session(rig.home, "other.json", sessionId=other, cwd=str(rig.repo), name="other")
    project = rig.home / "projects" / project_slug(str(rig.repo))
    project.mkdir(parents=True, exist_ok=True)
    (project / f"{other}.jsonl").write_text("")
    folder = project / other / "subagents"
    folder.mkdir(parents=True)
    child = folder / "agent-helper.jsonl"
    record = {"type": "user", "cwd": str(rig.worker), "message": {"role": "user", "content": "x"}}
    child.write_text(json.dumps(record) + "\n")
    old = child.stat().st_mtime - 3600  # an hour quiet: far past the readout's window
    os.utime(child, (old, old))
    (folder / "agent-helper.meta.json").write_text(json.dumps({"finished": False}))
    out = rig.close()
    assert out.error.code == "foreign_occupant" and "other/agent-helper" in out.error.message
    assert "stop" not in rig.fake.subcommands()


def test_close_refuses_when_the_registry_folder_cannot_be_read(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    rig.spawn()
    rig.finish_work()
    real = os.listdir
    sessions = rig.home / "sessions"

    def listdir(path):  # type: ignore[no-untyped-def]
        if Path(path) == sessions:
            raise PermissionError(13, "denied")
        return real(path)

    monkeypatch.setattr(os, "listdir", listdir)
    out = rig.close()
    assert out.error.code == "registry_unreadable" and "stop" not in rig.fake.subcommands()


def test_close_refuses_running_subagents(rig: Rig) -> None:
    rig.spawn()
    rig.finish_work()
    job = rig.fake.jobs["00000001"]
    from agentview.paths import project_slug

    project = rig.home / "projects" / project_slug(str(job.cwd))
    folder = project / job.session_id / "subagents"
    folder.mkdir(parents=True)
    (project / f"{job.session_id}.jsonl").write_text("")  # real agents always have one
    (folder / "agent-x.jsonl").write_text("")
    (folder / "agent-x.meta.json").write_text(json.dumps({"finished": False}))
    out = rig.close()
    assert out.error.code == "active_subagents" and "stop" not in rig.fake.subcommands()


def test_a_child_counts_even_when_its_parent_transcript_is_missing(rig: Rig) -> None:
    rig.spawn()
    rig.finish_work()
    write_session(rig.home, "other.json", sessionId=OTHER, cwd=str(rig.repo), name="other")
    write_child(rig, OTHER, rig.worker)
    out = rig.close()
    assert out.error.code == "foreign_occupant" and "stop" not in rig.fake.subcommands()


def test_close_refuses_when_a_childs_folder_is_unknown(rig: Rig) -> None:
    rig.spawn()
    rig.finish_work()
    write_session(rig.home, "other.json", sessionId=OTHER, cwd=str(rig.repo), name="other")
    write_child(rig, OTHER, None)
    out = rig.close()
    assert out.error.code == "registry_unreadable" and "unknown where" in out.error.message
    assert "stop" not in rig.fake.subcommands()


@pytest.mark.parametrize("which", ["subagents", "projects", "link", "tail"])
def test_close_and_rollback_refuse_when_session_files_cannot_be_examined(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, which: str
) -> None:
    write_session(rig.home, "other.json", sessionId=OTHER, cwd=str(rig.repo), name="other")
    child = write_child(rig, OTHER, rig.repo)
    parent = child.parent.parent.parent / f"{OTHER}.jsonl"
    parent.write_text("{}\n")

    real_scan = os.scandir

    def break_it() -> None:
        if which == "subagents":
            real = os.listdir

            def listdir(path):  # type: ignore[no-untyped-def]
                if Path(path) == child.parent:
                    raise PermissionError(13, "denied")
                return real(path)

            monkeypatch.setattr(os, "listdir", listdir)
        elif which == "projects":

            def scandir(path):  # type: ignore[no-untyped-def]
                if path == rig.home / "projects":
                    raise PermissionError(13, "denied")
                return real_scan(path)

            monkeypatch.setattr(os, "scandir", scandir)
        elif which == "link":
            parent.unlink()
            parent.mkdir()  # not a file: it cannot say where the session is
        else:  # it moved into the worktree, then wrote a record too large to look past
            moved = json.dumps({"type": "user", "cwd": str(rig.worker)})
            parent.write_text(moved + "\n" + json.dumps({"x": "x" * 5_000_000}) + "\n")

    assert rig.spawn().error is None
    rig.finish_work()
    break_it()
    out = rig.close()
    assert out.error.code == "registry_unreadable" and "stop" not in rig.fake.subcommands()
    rig.fake.launch_error = UNTRUSTED
    out = rig.spawn("ui")
    monkeypatch.setattr(os, "scandir", real_scan)  # cleaning up needs it
    assert "were kept" in out.error.hint and (rig.repo.parent / "harbor-ui").is_dir()


def test_every_copy_of_a_transcript_counts(rig: Rig) -> None:
    """A session that moved: an old copy where it was registered, a new one saying it moved in."""
    from agentview.paths import project_slug

    rig.spawn()
    rig.finish_work()
    write_session(rig.home, "other.json", sessionId=OTHER, cwd=str(rig.repo), name="other")
    for cwd, at in ((rig.repo, rig.repo), (rig.worker, rig.worker)):
        folder = rig.home / "projects" / project_slug(str(at))
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{OTHER}.jsonl").write_text(json.dumps({"cwd": str(cwd)}) + "\n")
    out = rig.close()
    assert out.error.code == "foreign_occupant" and "other" in out.error.message


def test_every_process_of_one_session_counts(rig: Rig) -> None:
    rig.spawn()
    rig.finish_work()
    write_session(rig.home, "a.json", sessionId=OTHER, cwd=str(rig.repo), updatedAt=9e12)
    write_session(rig.home, "b.json", sessionId=OTHER, cwd=str(rig.worker), updatedAt=1)
    assert rig.close().error.code == "foreign_occupant"


def test_two_processes_writing_one_transcript_are_a_doubt(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One moved into the worktree, then the other wrote: the newest folder hides the first."""
    from agentview.sources import sessions

    monkeypatch.setattr(sessions, "pid_liveness", lambda pid: "alive")
    monkeypatch.setattr(
        sessions.SessionReader.__init__, "__kwdefaults__", {"liveness": lambda p: "alive"}
    )
    rig.spawn()
    rig.finish_work()
    for number in (1, 2):
        write_session(
            rig.home,
            f"{number}.json",
            sessionId=OTHER,
            cwd=str(rig.repo),
            name="other",
            pid=os.getpid() + number,
        )
    child = write_child(rig, OTHER, rig.repo, finished=True)
    lines = [json.dumps({"cwd": str(cwd)}) for cwd in (rig.worker, rig.repo)]
    (child.parent.parent.parent / f"{OTHER}.jsonl").write_text("\n".join(lines) + "\n")
    out = rig.close()
    assert out.error.code == "registry_unreadable" and "more than one process" in out.error.message
    assert "stop" not in rig.fake.subcommands()


def test_the_targets_children_count_after_its_registry_entry_is_gone(rig: Rig) -> None:
    rig.spawn()
    rig.finish_work()
    rig.fake.jobs.clear()
    next((rig.home / "sessions").glob("bg-*.json")).unlink()
    write_child(rig, "00000001-0000-4000-8000-000000000000", rig.worker)
    out = rig.close()
    assert out.error.code == "active_subagents" and rig.worker.is_dir()


@pytest.mark.parametrize(
    ("status", "state", "code", "said"),
    [
        ("idle", "blocked", "agent_waiting", "as blocked"),
        ("idle", "Blocked", "agent_waiting", "as blocked"),
        ("idle", "running", "agent_busy", "as running"),
        ("idle", "compacting", "agent_state_unknown", "state as compacting"),
        ("sleeping", "done", "agent_state_unknown", "status as sleeping"),
        ("idle", "", "agent_state_unknown", "state as nothing"),
    ],
)
def test_close_refuses_whatever_is_not_known_to_be_idle(
    rig: Rig, status: str, state: str, code: str, said: str
) -> None:
    rig.spawn()
    rig.finish_work()
    job = rig.fake.jobs["00000001"]
    job.native_status, job.native_state = status, state
    out = rig.close()
    assert out.error.code == code and said in out.error.message
    assert "stop" not in rig.fake.subcommands()


def test_close_removes_the_caches_that_tests_leave(rig: Rig) -> None:
    rig.spawn()
    commit_file(rig.worker, ".gitignore", ".hypothesis/\n.pytest_cache/\n", "ignore caches")
    git(rig.repo, "merge", "-q", "--no-ff", "--no-edit", "agentview/api")
    for name in (".hypothesis/examples/0a1b", ".pytest_cache/v/cache", "sub/.hypothesis/x"):
        (rig.worker / name).parent.mkdir(parents=True)
        (rig.worker / name).write_text("x")
    out = rig.close()
    assert out.error is None, out.error and out.error.message
    assert not rig.worker.exists()


@pytest.mark.parametrize(
    "name", [".tox", ".venv", "node_modules", ".hypothesis", "sub/__pycache__"]
)
def test_close_keeps_an_ignored_file_named_like_a_cache(rig: Rig, name: str) -> None:
    rig.spawn()
    rig.finish_work()
    (rig.repo / ".gitignore").write_text(".tox\n.venv\nnode_modules\n.hypothesis\n__pycache__\n")
    git(rig.repo, "add", ".gitignore")
    git(rig.repo, "commit", "-q", "-m", "ignore caches")
    git(rig.worker, "merge", "-q", "--ff-only", "main")
    file = rig.worker / name
    file.parent.mkdir(exist_ok=True)
    file.write_text("someone's notes")
    out = rig.close()
    assert out.error.code == "ignored_files" and file.read_text() == "someone's notes"
    assert "stop" not in rig.fake.subcommands()


@pytest.mark.parametrize("change", ["modified", "untracked", "ignored", "unmerged"])
def test_close_refuses_to_lose_work(rig: Rig, change: str) -> None:
    rig.spawn()
    if change == "unmerged":
        commit_file(rig.worker, "health.py", "OK = 200\n", "Add health")
    else:
        rig.finish_work()
        if change == "modified":
            (rig.worker / "README.md").write_text("changed\n")
        elif change == "untracked":
            (rig.worker / "notes.txt").write_text("x")
        else:
            (rig.worker / ".gitignore").write_text("*.log\n")
            git(rig.worker, "add", ".gitignore")
            git(rig.worker, "commit", "-q", "-m", "ignore logs")
            git(rig.repo, "merge", "-q", "--no-edit", "agentview/api")
            (rig.worker / "debug.log").write_text("x")
    out = rig.close()
    expected = {"modified": "dirty_worktree", "untracked": "dirty_worktree", "ignored": "ignored_files", "unmerged": "unmerged"}  # fmt: skip
    assert out.exit_code == EXIT_REFUSED and out.error.code == expected[change]
    assert "stop" not in rig.fake.subcommands() and rig.worker.is_dir()


def test_close_refuses_hidden_edits(rig: Rig) -> None:
    rig.spawn()
    rig.finish_work()
    git(rig.worker, "update-index", "--assume-unchanged", "README.md")
    (rig.worker / "README.md").write_text("an edit git status does not show\n")
    out = rig.close()
    assert out.error.code == "dirty_worktree" and "stop" not in rig.fake.subcommands()


def test_close_refuses_when_claude_and_the_registry_disagree(rig: Rig) -> None:
    rig.spawn()
    rig.finish_work()
    rig.fake.jobs.pop("00000001")  # Claude Code no longer lists it, but its session is live
    out = rig.close()
    assert out.error.code == "agent_state_unknown" and rig.worker.is_dir()


def test_close_rechecks_status_right_before_stopping(rig: Rig, monkeypatch) -> None:
    rig.spawn()
    rig.finish_work()
    real = close._check_git

    def user_resumes(*args, **kwargs):  # the user attaches and gives it more work meanwhile
        tip = real(*args, **kwargs)
        rig.fake.set_status("00000001", "busy")
        return tip

    monkeypatch.setattr(close, "_check_git", user_resumes)
    out = rig.close()
    assert out.error.code == "agent_busy" and "stop" not in rig.fake.subcommands()


def test_close_refuses_when_main_is_not_ready(rig: Rig) -> None:
    rig.spawn()
    rig.finish_work()
    (rig.repo / "README.md").write_text("half done\n")
    assert rig.close().error.code == "unsafe_main"
    assert rig.close(merged_into="develop").error.code == "wrong_merge_target"


def test_close_refuses_when_someone_else_is_in_the_worktree(rig: Rig) -> None:
    rig.spawn()
    rig.finish_work()
    write_session(
        rig.home,
        "visitor.json",
        sessionId="99999999-0000-4000-8000-000000000000",
        cwd=str(rig.worker / "src"),
        name="visitor",
    )
    out = rig.close()
    assert out.error.code == "foreign_occupant" and "visitor" in out.error.message


@pytest.mark.parametrize("case", ["passing", "launched there", "with a visitor", "not manager"])
def test_close_tells_agentmanager_how_to_leave_the_worktree(rig: Rig, case: str) -> None:
    from agentview.paths import project_slug

    rig.spawn()
    rig.finish_work()
    start = rig.worker if case == "launched there" else rig.repo
    name = "someone" if case == "not manager" else "agentmanager"
    write_session(rig.home, "m.json", sessionId=OTHER, cwd=str(start), name=name)
    folder = rig.home / "projects" / project_slug(str(start))
    folder.mkdir(parents=True, exist_ok=True)
    transcript = folder / f"{OTHER}.jsonl"
    transcript.write_text(json.dumps({"cwd": str(rig.worker)}) + "\n")
    if case == "with a visitor":
        visitor = "99999999-0000-4000-8000-000000000000"
        write_session(rig.home, "v.json", sessionId=visitor, cwd=str(rig.worker), name="visitor")
    out = rig.close()
    assert out.exit_code == EXIT_REFUSED and out.error.code == "foreign_occupant"
    assert "stop" not in rig.fake.subcommands() and rig.worker.is_dir()
    if case != "passing":
        assert out.error.hint is None  # running a command elsewhere would not be enough
        return
    assert "main checkout" in out.error.hint and str(rig.repo) in out.error.hint
    with transcript.open("a") as fh:  # what the hint says to do
        fh.write(json.dumps({"cwd": str(rig.repo)}) + "\n")
    assert rig.close().error is None


def test_close_refuses_unknown_and_manager_targets(rig: Rig) -> None:
    assert rig.close("nobody").error.code == "not_managed"
    assert rig.close("agentmanager").error.code == "manager_target"
    assert rig.close("../x").exit_code == EXIT_INVALID


def test_close_refuses_a_job_that_no_longer_matches(rig: Rig) -> None:
    rig.spawn()
    rig.finish_work()
    rig.fake.jobs["00000001"].cwd = rig.repo
    out = rig.close()
    assert out.error.code == "identity_mismatch" and "stop" not in rig.fake.subcommands()


def test_close_finishes_cleanup_when_the_job_is_already_gone(rig: Rig) -> None:
    rig.spawn()
    rig.finish_work()
    rig.fake.calls.clear()
    rig.fake.jobs.clear()
    next((rig.home / "sessions").glob("bg-*.json")).unlink()
    out = rig.close()
    assert out.error is None and out.completed[0] == "worktree_removed"
    assert [c for c in rig.fake.subcommands() if c in ("stop", "rm")] == []


@pytest.mark.parametrize("leftover", [False, True])
def test_close_after_claude_code_ended_the_finished_process(rig: Rig, leftover: bool) -> None:
    """Still listed as done, with no pid; at most a crashed process's registry entry is left."""
    rig.spawn()
    rig.finish_work()
    rig.fake.end_process("00000001")
    if leftover:
        gone = subprocess.Popen(["git", "--version"], stdout=subprocess.DEVNULL)
        gone.wait()
        rig.fake.write_registry(rig.fake.jobs["00000001"], pid=gone.pid)
    out = rig.close()
    assert out.error is None, out.error and out.error.message
    assert out.completed == [
        "session_removed",
        "worktree_removed",
        "branch_deleted",
        "record_deleted",
    ]
    assert out.remaining == [] and rig.fake.jobs == {}
    assert not rig.worker.exists() and rig.branches() == ["main"]
    assert "stop" not in rig.fake.subcommands()  # there is nothing to stop


@pytest.mark.parametrize(
    ("trouble", "code"),
    [
        ("modified", "dirty_worktree"),
        ("untracked", "dirty_worktree"),
        ("ignored", "ignored_files"),
        ("unmerged", "unmerged"),
        ("subagent", "active_subagents"),
        ("visitor", "foreign_occupant"),
        ("registered", "agent_state_unknown"),
    ],
)
def test_an_ended_process_relaxes_no_guard(rig: Rig, trouble: str, code: str) -> None:
    rig.spawn()
    rig.finish_work()
    rig.fake.end_process("00000001")
    job = rig.fake.jobs["00000001"]
    if trouble == "modified":
        (rig.worker / "health.py").write_text("OK = 500\n")
    elif trouble == "untracked":
        (rig.worker / "notes.txt").write_text("keep me\n")
    elif trouble == "ignored":
        commit_file(rig.worker, ".gitignore", "*.env\n", "Ignore env")
        git(rig.repo, "merge", "-q", "--no-ff", "--no-edit", "agentview/api")
        (rig.worker / "local.env").write_text("SECRET=1\n")
    elif trouble == "unmerged":
        commit_file(rig.worker, "late.py", "x\n", "late")
    elif trouble == "subagent":
        write_child(rig, job.session_id, rig.worker)
    elif trouble == "visitor":
        visitor = "99999999-0000-4000-8000-000000000000"
        write_session(rig.home, "v.json", sessionId=visitor, cwd=str(rig.worker), name="visitor")
    else:
        rig.fake.write_registry(job)  # a live process still claims the session
    out = rig.close()
    assert out.exit_code == EXIT_REFUSED and out.error.code == code
    assert rig.worker.is_dir() and "agentview/api" in rig.branches()
    assert not {"stop", "rm"} & set(rig.fake.subcommands())


@pytest.mark.parametrize("late_work", [False, True])
def test_close_when_the_process_ends_just_before_the_stop(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, late_work: bool
) -> None:
    """``claude stop`` fails on an exited job; that is no reason to refuse, but any change is."""
    rig.spawn()
    rig.finish_work()
    real = rig.claude.stop

    def stop(job_id: str) -> None:
        rig.fake.end_process(job_id)
        if late_work:
            commit_file(rig.worker, "late.py", "x\n", "late")
        real(job_id)

    monkeypatch.setattr(rig.claude, "stop", stop)
    out = rig.close()
    if late_work:
        assert out.error.code == "changed_during_close" and rig.worker.is_dir()
    else:
        assert out.error is None and out.completed[0] == "session_stopped"
        assert not rig.worker.exists()


def test_a_failed_stop_of_a_running_job_is_still_a_failure(rig: Rig) -> None:
    rig.spawn()
    rig.finish_work()
    rig.fake.stop_fails = True
    out = rig.close()
    assert out.error.code == "stop_failed" and rig.worker.is_dir()
    assert "rm" not in rig.fake.subcommands()


def test_close_keeps_the_worktree_if_it_changes_while_stopping(rig: Rig) -> None:
    rig.spawn()
    rig.finish_work()
    rig.fake.on_stop = lambda job: commit_file(job.cwd, "late.py", "x\n", "late")
    out = rig.close()
    assert out.exit_code == EXIT_FAILED and out.error.code == "changed_during_close"
    assert out.completed == ["session_stopped"] and "not merged" in out.error.message
    assert rig.worker.is_dir() and "agentview/api" in rig.branches()


@pytest.mark.parametrize("late", ["ignored file", "commit", "visitor"])
def test_close_looks_once_more_before_deleting_anything(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, late: str
) -> None:
    """What appears after Claude Code let go of the agent is still seen and kept."""
    commit_file(rig.repo, ".gitignore", "notes.txt\n", "Ignore notes")
    rig.spawn()
    rig.finish_work()
    remove = rig.claude.remove

    def then_something_happens(job_id: str) -> None:
        remove(job_id)
        if late == "ignored file":
            (rig.worker / "notes.txt").write_text("keep me\n")
        elif late == "commit":
            commit_file(rig.worker, "late.py", "x = 1\n", "One more thing")
        else:
            write_session(rig.home, "9.json", sessionId=OTHER, cwd=str(rig.worker), pid=os.getpid())

    monkeypatch.setattr(rig.claude, "remove", then_something_happens)
    out = rig.close()
    assert out.error is not None and "during close" in out.error.message
    assert rig.worker.is_dir() and "agentview/api" in rig.branches()
    assert (rig.worker / "health.py").is_file()
    assert not any("remove" in call for call in rig.git_calls)


def test_close_reports_an_unconfirmed_stop(rig: Rig) -> None:
    rig.spawn()
    rig.finish_work()
    rig.fake.stop_works = False
    out = rig.close()
    assert out.error.code == "stop_unconfirmed" and rig.worker.is_dir()


def test_second_close_is_not_managed(rig: Rig) -> None:
    rig.spawn()
    rig.finish_work()
    assert rig.close().error is None
    assert rig.close().error.code == "not_managed"
