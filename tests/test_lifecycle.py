"""spawn and close against real temporary Git repositories and a fake ``claude``."""

from __future__ import annotations

import io
import json
import os
import subprocess
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest

from agentview import close, commands, history, lifecycle, occupancy, spawn
from agentview.claude import ClaudeClient
from agentview.demo.world import _remove_tree
from agentview.errors import EXIT_FAILED, EXIT_INVALID, EXIT_REFUSED, EXIT_UNAVAILABLE
from agentview.git_control import GitControl
from agentview.managed import ManagedStore
from conftest import commit_file, git, init_repo, write_session
from fakeclaude import FakeClaude

TASK = "Add health responses & tests. Commit the finished work."
FORCE_FLAGS = ("--force", "-f", "-D", "--discard-unpushed", "--force-remove-worktree")


class Rig:
    """A repository, a Claude home, a fake claude and the lifecycle objects wired together."""

    def __init__(self, tmp_path: Path) -> None:
        self.repo = init_repo(tmp_path / "harbor")
        self.home = tmp_path / "claude"
        (self.home / "sessions").mkdir(parents=True)
        (self.home / "projects").mkdir()
        self.store = ManagedStore(tmp_path / "managed")
        self.fake = FakeClaude(self.home)
        self.claude = ClaudeClient(
            "claude", runner=self.fake, sleep=lambda s: None, monotonic=self._tick
        )
        self.git_calls: list[list[str]] = []
        self.git = GitControl(runner=self._git)
        self._clock = 0.0

    def _tick(self) -> float:
        self._clock += 1.0
        return self._clock

    def _git(self, command: list[str], **kwargs):
        self.git_calls.append(command)
        return subprocess.run(command, **kwargs)

    def spawn(self, name: str = "api", task: str = TASK, **kw) -> lifecycle.Outcome:
        return spawn.spawn(
            name,
            repo=self.repo,
            base=kw.pop("base", "main"),
            task=task,
            store=self.store,
            claude=self.claude,
            git=self.git,
            home=self.home,
            **kw,
        )

    def close(self, selector: str = "api", merged_into: str = "main") -> lifecycle.Outcome:
        return close.close(
            selector,
            repo=self.repo,
            merged_into=merged_into,
            store=self.store,
            claude=self.claude,
            git=self.git,
            home=self.home,
        )

    @property
    def worker(self) -> Path:
        return self.repo.parent / "harbor-api"

    def finish_work(self) -> None:
        """The agent commits; agentmanager merges it into main."""
        commit_file(self.worker, "health.py", "OK = 200\n", "Add health")
        git(self.repo, "merge", "-q", "--no-ff", "--no-edit", "agentview/api")

    def branches(self) -> list[str]:
        return git(self.repo, "branch", "--format=%(refname:short)").split()


@pytest.fixture
def rig(git_env: None) -> Iterator[Rig]:
    # A short root: transcript paths under pytest's deep tmp_path exceed Windows MAX_PATH.
    root = Path(tempfile.mkdtemp(prefix="av-")).resolve()
    try:
        yield Rig(root)
    finally:
        _remove_tree(root)


# --------------------------------------------------------------------------- spawn


def test_spawn_creates_worktree_branch_and_agent(rig: Rig) -> None:
    out = rig.spawn()
    assert out.error is None, out.error and out.error.message
    assert out.completed == ["worktree_created", "session_started"] and out.remaining == []
    assert rig.worker.is_dir()
    assert git(rig.worker, "rev-parse", "HEAD") == git(rig.repo, "rev-parse", "main")
    assert git(rig.worker, "symbolic-ref", "--short", "HEAD") == "agentview/api"
    launch = next(c for c in rig.fake.calls if c[1] == "--bg")
    assert launch == ["claude", "--bg", "-n", "api", "--dangerously-skip-permissions", TASK]
    record = rig.store.resolve(
        "api",
        common_dir=Path(git(rig.repo, "rev-parse", "--path-format=absolute", "--git-common-dir")),
    )
    assert record is not None and record.job_id == "00000001"
    assert record.session_id is not None and record.session_id.startswith("00000001")
    assert out.attach_command == "claude attach 00000001"
    stored = next(rig.store.directory.glob("*.json")).read_text()
    assert "health" not in stored  # the task is never stored


def test_spawn_can_keep_permission_prompts(rig: Rig) -> None:
    rig.spawn(ask_permissions=True)
    launch = next(c for c in rig.fake.calls if c[1] == "--bg")
    assert "--dangerously-skip-permissions" not in launch


@pytest.mark.parametrize(
    ("name", "task"),
    [("API", TASK), ("agentmanager", TASK), ("con", TASK), ("a" * 33, TASK), ("api", "  "),
     ("api", "-p do it"), ("api", "x" * 9000)],
)  # fmt: skip
def test_spawn_rejects_bad_input_before_anything(rig: Rig, name: str, task: str) -> None:
    out = rig.spawn(name, task)
    assert out.exit_code == EXIT_INVALID
    assert rig.fake.calls == [] and rig.branches() == ["main"]


def test_spawn_passes_model_and_effort_and_reports_them(rig: Rig) -> None:
    out = rig.spawn(model="opus[1m]", effort="xhigh")
    assert out.error is None, out.error and out.error.message
    launch = next(c for c in rig.fake.calls if c[1] == "--bg")
    assert launch == [
        "claude", "--bg", "-n", "api", "--model", "opus[1m]", "--effort", "xhigh",
        "--dangerously-skip-permissions", TASK,
    ]  # fmt: skip
    payload = out.to_json()
    assert payload["model"] == "opus[1m]" and payload["effort"] == "xhigh"
    rig.finish_work()
    assert rig.close().error is None  # the record's format is unchanged


@pytest.mark.parametrize(
    ("choice", "code"),
    [
        ({"model": "--resume"}, "invalid_model"),
        ({"model": ""}, "invalid_model"),
        ({"model": "a&calc"}, "invalid_model"),
        ({"model": "opus", "effort": "extreme"}, "invalid_effort"),
        ({"effort": ""}, "invalid_effort"),
    ],
)
def test_spawn_rejects_a_bad_model_or_effort_before_anything(
    rig: Rig, choice: dict[str, str], code: str
) -> None:
    out = rig.spawn(**choice)
    assert out.exit_code == EXIT_INVALID and out.error.code == code
    assert rig.fake.calls == [] and rig.branches() == ["main"]
    assert not {"model", "effort"} & set(out.to_json())


@pytest.mark.parametrize("conflict", ["branch", "path", "record"])
def test_spawn_refuses_existing_branch_path_or_agent(rig: Rig, conflict: str) -> None:
    if conflict == "branch":
        git(rig.repo, "branch", "agentview/api")
    elif conflict == "path":
        rig.worker.mkdir()
    else:
        assert rig.spawn().error is None
    launches = sum(1 for c in rig.fake.calls if c[1] == "--bg")
    out = rig.spawn()
    assert out.exit_code == EXIT_REFUSED
    assert sum(1 for c in rig.fake.calls if c[1] == "--bg") == launches


def test_spawn_refuses_a_missing_base(rig: Rig) -> None:
    out = rig.spawn(base="develop")
    assert out.exit_code == EXIT_REFUSED and not rig.worker.exists()


def test_untrusted_workspace_is_undone_so_it_can_be_retried(rig: Rig) -> None:
    rig.fake.launch_error = (
        f"Workspace not trusted. Run `claude` in {rig.worker} once and accept the trust prompt, "
        "then retry."
    )
    out = rig.spawn()
    assert out.exit_code == EXIT_UNAVAILABLE and out.error.code == "workspace_untrusted"
    assert str(rig.repo) in out.error.hint
    assert not rig.worker.exists() and rig.branches() == ["main"]
    assert list(rig.store.directory.glob("*.json")) == []
    rig.fake.launch_error = None
    assert rig.spawn().error is None


def test_a_failed_launch_says_why_and_is_undone(rig: Rig) -> None:
    rig.fake.launch_error = "\x1b[31mUsage limit reached\x1b[0m\n resets 3am " + "x" * 5000
    out = rig.spawn()
    assert out.exit_code == EXIT_FAILED and out.error.code == "launch_failed"
    assert "Claude Code said: Usage limit reached resets 3am" in out.error.message
    assert "\x1b" not in out.error.message and len(out.error.message) < 400
    assert "retried" in out.error.hint
    assert out.completed == [] and out.remaining == ["worktree_create", "session_start"]
    assert not rig.worker.exists() and rig.branches() == ["main"]
    assert list(rig.store.directory.glob("*.json")) == []
    rig.fake.launch_error = None
    assert rig.spawn().error is None


@pytest.mark.parametrize("doubt", ["job", "ended job", "no list", "file", "announced", "signal"])
def test_a_failed_launch_is_not_undone_when_in_doubt(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, doubt: str
) -> None:
    real = rig.fake._launch

    def launch(args, cwd):  # type: ignore[no-untyped-def]
        code, out = 1, b""
        if doubt in ("job", "ended job"):
            real(args, cwd)
            if doubt == "ended job":
                rig.fake.end_process("00000001")
        elif doubt == "no list":
            monkeypatch.setattr(rig.fake, "_inventory", lambda: {"not": "a list"})
        elif doubt == "file":
            (cwd / "notes.txt").write_text("x")
        elif doubt == "announced":
            out = b"backgrounded in some new format\n"
        else:
            code = -9
        return subprocess.CompletedProcess(args, code, out, b"broke")

    rig.fake._launch = launch  # type: ignore[method-assign]
    out = rig.spawn()
    unconfirmed = doubt in ("announced", "signal")
    assert out.error.code == ("launch_unconfirmed" if unconfirmed else "launch_failed")
    assert "broke" in out.error.message
    assert "kept" in (out.error.message if unconfirmed else out.error.hint)
    if "job" in doubt:
        assert "00000001" in out.error.hint and "second copy" in out.error.hint
    assert out.completed == ["worktree_created"] and "session_start" in out.remaining
    assert rig.worker.is_dir() and "agentview/api" in rig.branches()
    assert len(list(rig.store.directory.glob("*.json"))) == 1


def test_a_launch_that_times_out_is_never_undone(rig: Rig) -> None:
    def launch(args, cwd):  # type: ignore[no-untyped-def]
        raise subprocess.TimeoutExpired(args, 60)

    rig.fake._launch = launch  # type: ignore[method-assign]
    assert rig.spawn().error.code == "launch_unconfirmed" and rig.worker.is_dir()


def test_unparseable_launch_output_is_unconfirmed(rig: Rig) -> None:
    rig.fake.launch_output = "backgrounded somewhere\n"
    out = rig.spawn()
    assert out.error.code == "launch_unconfirmed" and rig.worker.is_dir()


def test_unsafe_batch_wrapper_is_refused_before_git(rig: Rig) -> None:
    rig.claude.executable = "C:/npm/claude.cmd"
    out = rig.spawn(task="Fix a & b")
    assert out.error.code == "unsafe_batch_command"
    assert rig.fake.calls == [] and not rig.worker.exists()


# --------------------------------------------------------------------------- close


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


def write_child(rig: Rig, session_id: str, cwd: Path | None, finished: bool = False) -> Path:
    """A subagent of ``session_id`` in harbor's project folder; the parent has no transcript."""
    from agentview.paths import project_slug

    folder = rig.home / "projects" / project_slug(str(rig.repo)) / session_id / "subagents"
    folder.mkdir(parents=True, exist_ok=True)
    child = folder / "agent-x.jsonl"
    record = {"type": "user", "message": {"role": "user", "content": "x"}}
    if cwd is not None:
        record["cwd"] = str(cwd)
    child.write_text(json.dumps(record) + "\n")
    (folder / "agent-x.meta.json").write_text(json.dumps({"finished": finished}))
    return child


OTHER = "0000000f-0000-4000-8000-000000000001"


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


def test_rollback_looks_at_the_checkout_last(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    """A hook's background task writes an ignored file while occupants are being looked for."""
    (rig.repo / ".gitignore").write_text("*.log\n")
    git(rig.repo, "add", ".gitignore")
    git(rig.repo, "commit", "-q", "-m", "ignore logs")
    real = occupancy.claude_occupancy

    def slow(*args):  # type: ignore[no-untyped-def]
        seen = real(*args)
        (rig.worker / "build.log").write_text("late")
        return seen

    monkeypatch.setattr(occupancy, "claude_occupancy", slow)
    rig.fake.launch_error = UNTRUSTED
    assert "were kept" in rig.spawn().error.hint
    assert (rig.worker / "build.log").read_text() == "late"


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


@pytest.mark.parametrize("name", [".tox", ".venv", "node_modules", "sub/__pycache__"])
def test_close_keeps_an_ignored_file_named_like_a_cache(rig: Rig, name: str) -> None:
    rig.spawn()
    rig.finish_work()
    (rig.repo / ".gitignore").write_text(".tox\n.venv\nnode_modules\n__pycache__\n")
    git(rig.repo, "add", ".gitignore")
    git(rig.repo, "commit", "-q", "-m", "ignore caches")
    git(rig.worker, "merge", "-q", "--ff-only", "main")
    file = rig.worker / name
    file.parent.mkdir(exist_ok=True)
    file.write_text("someone's notes")
    out = rig.close()
    assert out.error.code == "ignored_files" and file.read_text() == "someone's notes"
    assert "stop" not in rig.fake.subcommands()


UNTRUSTED = "Workspace not trusted. Run `claude` once and accept the trust prompt, then retry."


@pytest.mark.parametrize(
    "change", ["ignored", "session", "job", "merge", "commit", "branch", "locked", "unreadable"]
)
def test_rollback_keeps_a_worktree_it_is_not_sure_about(rig: Rig, change: str) -> None:
    """Something happens in the new worktree between its creation and Claude Code's refusal."""
    (rig.repo / ".gitignore").write_text("__pycache__\n")
    git(rig.repo, "add", ".gitignore")
    git(rig.repo, "commit", "-q", "-m", "ignore caches")
    real = rig.fake._launch

    def launch(args, cwd):  # type: ignore[no-untyped-def]
        if change == "ignored":
            (cwd / "__pycache__").mkdir()
            (cwd / "__pycache__" / "x.py").write_text("x")
        elif change == "session":
            write_session(rig.home, "v.json", sessionId=OTHER, cwd=str(cwd), name="visitor")
        elif change == "unreadable":
            (rig.home / "sessions" / "half.json").write_text("{")
        elif change == "job":
            real(args, cwd)
        elif change == "merge":
            head = git(cwd, "rev-parse", "--path-format=absolute", "--git-path", "MERGE_HEAD")
            Path(head).write_text(git(cwd, "rev-parse", "HEAD") + "\n")
        elif change == "commit":
            commit_file(cwd, "x.py", "x\n", "x")
        elif change == "branch":
            git(cwd, "checkout", "-q", "-b", "mine")
        else:
            git(rig.repo, "worktree", "lock", str(cwd))
        return subprocess.CompletedProcess(args, 1, b"", UNTRUSTED.encode())

    rig.fake._launch = launch  # type: ignore[method-assign]
    out = rig.spawn()
    assert out.error.code == "workspace_untrusted" and "were kept" in out.error.hint
    assert "accept the trust prompt" in out.error.hint and "agentview close api" in out.error.hint
    assert rig.worker.is_dir() and "agentview/api" in rig.branches()
    assert out.completed == ["worktree_created"]
    assert len(list(rig.store.directory.glob("*.json"))) == 1


def test_a_partial_rollback_is_reported_and_close_finishes_it(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agentview.git_control import GitError

    def refuse(*args):  # type: ignore[no-untyped-def]
        raise GitError(1, "branch_delete_failed", "the branch was kept")

    rig.fake.launch_error = UNTRUSTED
    with monkeypatch.context() as patched:
        patched.setattr(rig.git, "delete_branch", refuse)
        out = rig.spawn()
    assert out.completed == ["worktree_created", "worktree_removed"]
    assert out.remaining == ["branch_delete", "record_delete"]
    assert "half way" in out.error.hint and not rig.worker.exists()
    assert "agentview/api" in rig.branches()
    assert rig.close().error is None and rig.branches() == ["main"]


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


def test_caches_left_by_tests_do_not_block_close(rig: Rig) -> None:
    rig.spawn()
    rig.finish_work()
    (rig.repo / ".gitignore").write_text("__pycache__/\n*.pyc\n")
    git(rig.repo, "add", ".gitignore")
    git(rig.repo, "commit", "-q", "-m", "ignore caches")
    git(rig.worker, "merge", "-q", "--ff-only", "main")
    cache = rig.worker / "src" / "__pycache__"
    cache.mkdir(parents=True)
    (cache / "api.cpython-313.pyc").write_bytes(b"\0")
    assert rig.close().error is None and not rig.worker.exists()


def test_a_virtual_environment_does_not_block_close(rig: Rig) -> None:
    rig.spawn()
    rig.finish_work()
    (rig.repo / ".gitignore").write_text(".venv/\n")
    git(rig.repo, "add", ".gitignore")
    git(rig.repo, "commit", "-q", "-m", "ignore the environment")
    git(rig.worker, "merge", "-q", "--ff-only", "main")
    (rig.worker / ".venv" / "bin").mkdir(parents=True)
    (rig.worker / ".venv" / "pyvenv.cfg").write_text("version = 3.12\n")
    (rig.worker / ".venv" / "bin" / "tool").write_text("installed\n")
    assert rig.close().error is None and not rig.worker.exists()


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


def test_spawn_refuses_when_main_is_not_on_base(rig: Rig) -> None:
    git(rig.repo, "checkout", "-q", "-b", "elsewhere")
    out = rig.spawn()
    assert out.error.code == "unsafe_main" and not rig.worker.exists()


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


def test_lock_refuses_once_its_wait_runs_out(rig: Rig) -> None:
    rig.store.lock_wait = 0.3
    with rig.store.lock():
        out = rig.spawn()
    assert out.exit_code == EXIT_REFUSED and out.error.code == "lifecycle_locked"


def test_a_damaged_record_is_not_a_held_lock(rig: Rig) -> None:
    assert rig.spawn("clock").error is None  # a name with "lock" in it
    next(rig.store.directory.glob("*.json")).write_text("{")
    out = rig.close("clock")
    assert out.exit_code == EXIT_FAILED and out.error.code == "record_failed"


def test_commands_started_together_queue_for_the_lock(rig: Rig) -> None:
    """Parallel tool calls (four spawns at once) take turns instead of failing."""
    import threading

    rig.store.lock_wait = 30
    held = threading.Event()
    release = threading.Event()

    def hold() -> None:
        with rig.store.lock():
            held.set()
            release.wait(10)

    holder = threading.Thread(target=hold)
    holder.start()
    held.wait(10)
    threading.Timer(0.5, release.set).start()
    out = rig.spawn()  # waits for the holder, then runs
    holder.join(10)
    assert out.error is None and "session_started" in out.completed


# --------------------------------------------------------------------------- CLI


def test_parser_errors_are_one_json_object(capsys: pytest.CaptureFixture[str]) -> None:
    code = commands.main("spawn", ["api", "--json"])
    assert code == EXIT_INVALID
    out = capsys.readouterr().out
    assert out.count("\n") == 1
    payload = json.loads(out)
    assert payload["ok"] is False and payload["error"]["code"] == "invalid_arguments"


def test_json_result_shape_and_safety(rig: Rig) -> None:
    out = rig.spawn()
    payload = out.to_json()
    assert set(payload) == {
        "schema_version", "command", "ok", "agent", "completed", "remaining",
        "attach_command", "error",
    }  # fmt: skip
    assert payload["agent"]["branch"] == "agentview/api"
    out.error = lifecycle.LifecycleError(1, "x", "bad \x1b[31mred\x1b[0m", "hint\x07")
    text = json.dumps(out.to_json())
    assert "\\u001b" not in text and "\\u0007" not in text


def test_the_command_line_passes_model_and_effort_on(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[str | None, str | None]] = []

    def spawn(name: str, *, model: str | None, effort: str | None, **kwargs: object):
        seen.append((model, effort))
        return lifecycle.Outcome("spawn", error=lifecycle.LifecycleError(1, "x", "x"))

    monkeypatch.setattr(commands, "spawn", spawn)
    monkeypatch.setattr(lifecycle.shutil, "which", lambda name: f"/usr/bin/{name}")
    argv = ["api", "--repo", ".", "--base", "main", "--task", "t"]
    commands.main("spawn", argv)
    commands.main("spawn", [*argv, "--model", "sonnet", "--effort", "low"])
    assert seen == [(None, None), ("sonnet", "low")]


def test_close_only_takes_ask_permissions_on_spawn() -> None:
    assert (
        commands.build_parser("spawn")
        .parse_args(["a", "--repo", ".", "--base", "main", "--task", "t", "--ask-permissions"])
        .ask_permissions
    )
    with pytest.raises(lifecycle.LifecycleError):
        commands.build_parser("close").parse_args(
            ["a", "--repo", ".", "--merged-into", "main", "--ask-permissions"]
        )


@pytest.fixture
def cli_rig(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> Rig:
    """The command line wired to the rig's fake claude."""
    monkeypatch.setattr(lifecycle.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(commands, "claude_home", lambda: rig.home)
    monkeypatch.setattr(commands, "ManagedStore", lambda directory: rig.store)
    monkeypatch.setattr(lifecycle, "ClaudeClient", lambda executable: rig.claude)
    monkeypatch.delenv("AGENTVIEW_ASK_PERMISSIONS", raising=False)
    return rig


def spawn_args(rig: Rig, *task: str, name: str = "api") -> list[str]:
    return [name, "--repo", str(rig.repo), "--base", "main", *task]


def stdin(monkeypatch: pytest.MonkeyPatch, data: bytes) -> None:
    monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(data), encoding="ascii"))


@pytest.mark.parametrize("source", ["file", "stdin"])
def test_a_task_file_arrives_byte_for_byte(
    cli_rig: Rig, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    data = 'Fix `run` and $HOME \\ "it\'s"\r\n\r\n\tcafé ☕\n  end \n\n'.encode()
    path = cli_rig.repo.parent / "task.md"
    path.write_bytes(data)
    stdin(monkeypatch, data)
    given = str(path) if source == "file" else "-"
    assert commands.main("spawn", spawn_args(cli_rig, "--task-file", given)) == 0
    launch = next(c for c in cli_rig.fake.calls if c[1] == "--bg")
    assert launch[-1].encode() == data


@pytest.mark.parametrize(
    ("data", "said"),
    [(None, "Could not read"), (b"\xff\xfe", "not valid UTF-8"), (b"", "is empty"),
     ("é".encode() * 5000, "longer than 8192"), (b"x\0y", "NUL"), (b"- a list", "start with")],
)  # fmt: skip
def test_a_bad_task_file_is_refused_before_anything(
    cli_rig: Rig, capsys: pytest.CaptureFixture[str], data: bytes | None, said: str
) -> None:
    path = cli_rig.repo.parent / "task.md"
    if data is not None:
        path.write_bytes(data)
    code = commands.main("spawn", spawn_args(cli_rig, "--task-file", str(path), "--json"))
    error = json.loads(capsys.readouterr().out)["error"]
    assert code == EXIT_INVALID and error["code"] == "invalid_task" and said in error["message"]
    assert cli_rig.fake.calls == [] and cli_rig.branches() == ["main"]


@pytest.mark.parametrize("task", [[], ["--task", "x", "--task-file", "y"]])
def test_spawn_takes_exactly_one_kind_of_task(cli_rig: Rig, task: list[str]) -> None:
    assert commands.main("spawn", spawn_args(cli_rig, *task)) == EXIT_INVALID
    assert cli_rig.fake.calls == []


# --------------------------------------------------------------------------- history


def test_spawn_and_close_are_remembered_without_the_task(cli_rig: Rig, history_path: Path) -> None:
    rig = cli_rig
    close = ["api", "--repo", str(rig.repo), "--merged-into", "main"]
    start = git(rig.repo, "rev-parse", "main")
    commands.main("spawn", spawn_args(rig, "--task", "SECRET plan"))
    commit_file(rig.worker, "health.py", "OK = 200\n", "Add health")
    tip = git(rig.worker, "rev-parse", "HEAD")
    assert commands.main("close", close) == EXIT_REFUSED
    git(rig.repo, "merge", "-q", "--no-ff", "--no-edit", "agentview/api")
    assert commands.main("close", close) == 0
    rig.fake.launch_error = "SECRET plan failed"
    commands.main("spawn", spawn_args(rig, "--task", "SECRET plan"))
    commands.main("spawn", spawn_args(rig, "--task", "x", name="SECRET plan"))
    commands.main("spawn", ["api", "--repo", "SECRET plan", "--base", "SECRET", "--task", "x"])

    assert "SECRET" not in history_path.read_text()
    events, skipped = history.read(history_path)
    assert skipped == 0
    assert [(e.command, e.result, e.code, e.name) for e in events] == [
        ("spawn", "done", None, "api"),
        ("close", "refused", "unmerged", "api"),
        ("close", "done", None, "api"),
        ("spawn", "failed", "launch_failed", "api"),
        ("spawn", "failed", "invalid_name", None),
        ("spawn", "failed", "invalid_repo", "api"),
    ]
    spawned, _, closed, failed, _, lost = events
    assert spawned.job_id == closed.job_id == "00000001" and spawned.session_id is not None
    assert (spawned.commit, closed.commit) == (start, tip)
    assert spawned.branch == "agentview/api" and spawned.base == "main"
    assert failed.repo is not None and Path(failed.repo) == rig.repo and failed.completed == ()
    assert lost.repo is None


@pytest.mark.parametrize("error", [OSError("full"), RuntimeError("bug"), KeyboardInterrupt()])
def test_a_history_that_cannot_be_written_changes_nothing(
    cli_rig: Rig, monkeypatch: pytest.MonkeyPatch, capsys, error: BaseException
) -> None:
    def fail(*args: object) -> None:
        raise error

    monkeypatch.setattr(history, "append", fail)
    assert commands.main("spawn", spawn_args(cli_rig, "--task", "x", "--json")) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True
    cli_rig.finish_work()
    argv = ["api", "--repo", str(cli_rig.repo), "--merged-into", "main"]
    assert commands.main("close", argv) == 0 and not cli_rig.worker.exists()
