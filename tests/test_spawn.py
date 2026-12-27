"""spawn against real temporary Git repositories and a fake ``claude``."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from agentview import occupancy
from agentview.errors import EXIT_FAILED, EXIT_INVALID, EXIT_REFUSED, EXIT_UNAVAILABLE
from conftest import commit_file, git, write_session
from rig import OTHER, TASK, UNTRUSTED, Rig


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


def test_spawn_refuses_when_main_is_not_on_base(rig: Rig) -> None:
    git(rig.repo, "checkout", "-q", "-b", "elsewhere")
    out = rig.spawn()
    assert out.error.code == "unsafe_main" and not rig.worker.exists()


def test_lock_refuses_once_its_wait_runs_out(rig: Rig) -> None:
    rig.store.lock_wait = 0.1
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
