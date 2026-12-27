"""``agentview close``: close an agent once its work is merged.

Refuses unless the agent is idle (or already stopped), has no running subagents, shares its worktree
with no one, and its worktree is clean and merged into ``--merged-into``. Then ``claude stop``,
``claude rm``, plain ``git worktree remove`` and plain ``git branch -d``, rechecking between steps.
Nothing is forced. A Codex agent is never stopped: its run must have ended.
"""

from __future__ import annotations

from pathlib import Path

from agentview.claude import ClaudeClient, NativeAgent
from agentview.codex import QUIT_FIRST, latest_run, remove_run, runs_directory
from agentview.errors import EXIT_FAILED
from agentview.git_control import GitControl, Repository
from agentview.lifecycle import (
    CodexSessions,
    LifecycleError,
    Outcome,
    check_main,
    check_selector,
    find_record,
    read_codex,
    refuse,
)
from agentview.managed import ManagedAgent, ManagedStore
from agentview.model import MANAGER_NAME
from agentview.occupancy import claude_occupancy, native_job, occupancy
from agentview.paths import exists, normalize_path
from agentview.sources.codex import CodexReader

# Regenerable caches that tests and builds leave behind. ``git worktree remove`` deletes ignored
# files; these may go with it, anything else ignored makes close refuse.
DISPOSABLE = frozenset(
    {
        "__pycache__",
        ".pytest_cache",
        ".hypothesis",
        ".mypy_cache",
        ".ruff_cache",
        ".tox",
        ".nox",
        ".venv",
        "node_modules",
    }
)


def close(
    selector: str,
    *,
    repo: Path,
    merged_into: str,
    store: ManagedStore,
    claude: ClaudeClient,
    git: GitControl,
    home: Path,
    sessions: CodexSessions = read_codex,
    runs: Path | None = None,
) -> Outcome:
    """``runs`` is the folder that holds the output of Codex runs, when it is not the usual one."""
    outcome = Outcome("close")
    with outcome.catching():
        if selector == MANAGER_NAME:
            raise refuse(
                "manager_target", "Refusing to close agentmanager: it cannot close itself."
            )
        check_selector(selector)
        repository = git.repository(repo.absolute())
        outcome.repo = repository.main
        with store.lock():
            record = outcome.agent = find_record(store, selector, repository.common_dir)
            if merged_into != record.base:
                raise _refuse(
                    record,
                    "wrong_merge_target",
                    f"it was started from {record.base}, not {merged_into}.",
                )
            _close(outcome, record, repository, store, claude, git, home, sessions, runs)
    return outcome


def _refuse(record: ManagedAgent, code: str, why: str, hint: str | None = None) -> LifecycleError:
    return refuse(code, f"Refusing to close {record.name}: {why}", hint)


def _close(
    outcome: Outcome,
    record: ManagedAgent,
    repository: Repository,
    store: ManagedStore,
    claude: ClaudeClient,
    git: GitControl,
    home: Path,
    sessions: CodexSessions,
    runs: Path | None,
) -> None:
    main = repository.main
    native = _check_agent(record, claude, home, sessions)
    run_directory = record.codex.run_directory if record.codex else None
    outcome.remaining = [
        *(["session_stop"] if native is not None and native.running else []),
        *(["session_remove"] if native is not None else []),
        "worktree_remove",
        "branch_delete",
        *(["run_files_delete"] if run_directory is not None else []),
        "record_delete",
    ]
    tip = outcome.commit = _check_git(record, repository, git)

    def kept(exc: LifecycleError, when: str) -> LifecycleError:
        reason = exc.message.removeprefix(f"Refusing to close {record.name}: ")
        return LifecycleError(
            EXIT_FAILED,
            "changed_during_close",
            f"{record.name}: its worktree was kept because it changed {when}: {reason}",
        )

    def check_again(when: str) -> NativeAgent | None:
        try:
            native = _check_agent(record, claude, home, sessions, stopping=True)
            if _check_git(record, repository, git) != tip:
                raise refuse("unsafe_worktree", "its branch moved.")
        except LifecycleError as exc:
            raise kept(exc, when) from exc
        return native

    if native is not None and native.running:
        # Once more: it may have been given new work during the checks.
        native = _check_agent(record, claude, home, sessions)
        if native is not None and native.running:
            claude.stop(native.job_id)
            claude.wait_stopped(native.job_id)
            outcome.done("session_stopped", "session_stop")  # stopped, whatever follows
            # Claude Code removes the registry entry shortly after the job stops.
            if claude.poll(
                lambda: claude_occupancy(home, record).registered, lambda live: not live
            ):
                raise kept(
                    refuse("agent_state_unknown", "its session is still registered."),
                    "after it was stopped",
                )
        else:
            outcome.done("session_stopped", "session_stop")
        native = check_again("during shutdown")
    if native is not None:
        claude.remove(native.job_id)
        claude.wait_removed(native.job_id)
        outcome.done("session_removed", "session_remove")

    if git.find_worktree(main, record.worktree) is not None:
        check_again("during close")  # the last look before Git deletes anything
        git.remove_worktree(main, record.worktree)
        if exists(record.worktree) or git.find_worktree(main, record.worktree) is not None:
            raise LifecycleError(
                EXIT_FAILED, "worktree_remove_failed", f"{record.worktree} is still there."
            )
    outcome.done("worktree_removed", "worktree_remove")
    current = git.branch_tip(main, record.branch)
    if current is not None:
        base_tip = git.branch_tip(main, record.base)
        if current != tip or base_tip is None or not git.is_ancestor(main, current, base_tip):
            raise refuse("unmerged", f"{record.branch} moved during close and was kept.")
        git.delete_branch(main, record.branch)
        if git.branch_tip(main, record.branch) is not None:
            raise LifecycleError(
                EXIT_FAILED, "branch_delete_failed", f"{record.branch} is still there."
            )
    outcome.done("branch_deleted", "branch_delete")
    # Only output: if it cannot be deleted, "remaining" says so and the close still counts.
    if run_directory is not None and remove_run(run_directory, runs or runs_directory()):
        outcome.done("run_files_deleted", "run_files_delete")
    store.delete(record)
    outcome.done("record_deleted", "record_delete")


# --------------------------------------------------------------------------- the agent


def _check_agent(
    record: ManagedAgent,
    claude: ClaudeClient,
    home: Path,
    sessions: CodexSessions,
    *,
    stopping: bool = False,
) -> NativeAgent | None:
    """Claude Code's view and agentview's must agree that closing now loses nothing.

    Before the stop the agent must be idle with no unfinished subagents; once stopped (or when
    Claude Code no longer lists it) it must have no live registry entry either. Nobody else may
    be in the worktree, and every session file must be readable. A Codex agent must have ended.
    """
    _check_codex_ended(record, sessions())
    native = native_job(record, claude)
    found = occupancy(home, record, sessions())
    if found.uncertain:
        raise _refuse(
            record,
            "registry_unreadable",
            f"it is not certain who is working in the worktree ({found.uncertain}).",
            "Retry in a moment; a session may have been writing its file.",
        )
    running = native is not None and native.running
    if native is not None and native.running:
        _check_native_idle(record, native)
    if (stopping or not running) and found.registered:
        raise _refuse(
            record,
            "agent_state_unknown",
            "Claude Code does not list it as running, but its session is still registered.",
        )
    if running:
        if stopping:
            raise _refuse(record, "agent_state_unknown", "it is running again.")
        _check_idle(record, found.status)
    if found.children:
        raise _refuse(record, "active_subagents", "it has running subagents.")
    if found.others:
        raise _refuse(
            record,
            "foreign_occupant",
            f"{', '.join(found.others)} is working in its worktree.",
            f"agentmanager's own last command ran in that worktree. Run a separate command from "
            f"the main checkout first (`cd {record.repo}`), then try again."
            if found.manager_passing and len(found.others) == 1
            else None,
        )
    return native


def _check_idle(record: ManagedAgent, status: str | None) -> None:
    """By the registry, as the readout shows it."""
    if status == "busy":
        raise _refuse(
            record,
            "agent_busy",
            "the agent is busy.",
            "Wait for it to finish; check agentview --json.",
        )
    if status == "waiting":
        raise _refuse(
            record,
            "agent_waiting",
            "the agent needs user input.",
            f"Answer it with `claude attach {record.job_id}`.",
        )
    if status != "idle":
        raise _refuse(record, "agent_state_unknown", "its status is unknown.")


# What `claude agents` reports (live probes of 2.1.332): a finished job waiting for its next
# prompt has status "idle" and state "done"; one blocked on a question has status "waiting" and
# state "blocked". Anything not known to be idle is refused.
_IDLE = {"status": "idle", "state": "done"}
_WAITING = frozenset({"waiting", "blocked"})
_BUSY = frozenset({"busy", "shell", "working", "running"})


def _check_native_idle(record: ManagedAgent, native: NativeAgent) -> None:
    """By Claude Code's own list."""
    values = {"status": native.status, "state": native.state}
    reported = {key: (value or "").lower() for key, value in values.items()}
    hint = f"Wait for it, or answer it with `claude attach {record.job_id}`."
    for code, known in (("agent_waiting", _WAITING), ("agent_busy", _BUSY)):
        for value in reported.values():
            if value in known:
                raise _refuse(record, code, f"Claude Code reports it as {value}.", hint)
    for key, value in reported.items():
        if value != _IDLE[key]:
            raise _refuse(
                record,
                "agent_state_unknown",
                f"Claude Code reports its {key} as {value or 'nothing'}, which agentview does not "
                "know to be idle.",
                hint,
            )


def _check_codex_ended(record: ManagedAgent, reader: CodexReader) -> None:
    """A Codex agent can be closed once no process has its session and its last turn is over,
    which includes one cut short because its process was killed."""
    if record.codex is None or record.session_id is None:  # never known to have started
        return
    running, session = latest_run(record, reader)
    liveness = session.liveness if session else reader.locks.state(record.session_id)[0]
    if running or (liveness == "alive" and (session is None or session.state == "working")):
        raise _refuse(
            record,
            "agent_busy",
            "Codex is still running.",
            f"Wait for it: agentview wait {record.name} --repo {record.repo}",
        )
    if liveness == "alive":
        raise _refuse(
            record, "agent_busy", "its session is open in another Codex process.", QUIT_FIRST
        )
    if liveness != "dead" or session is None or session.state == "unknown":
        raise _refuse(
            record,
            "agent_state_unknown",
            f"it cannot be told whether Codex has finished with session {record.session_id}.",
            "Its files are looked for in $CODEX_HOME, or ~/.codex.",
        )


# --------------------------------------------------------------------------- Git


def _check_git(record: ManagedAgent, repository: Repository, git: GitControl) -> str | None:
    """Every Git condition for a safe close. Returns the worker branch tip (None if gone)."""
    main = repository.main
    if normalize_path(main) != normalize_path(record.repo):
        raise _refuse(record, "identity_mismatch", "the repository moved.")
    check_main(git, main, record.base, f"Refusing to close {record.name}")
    if not git.is_clean(main):
        raise _refuse(record, "unsafe_main", f"{main} has uncommitted changes.")
    base_tip = git.head(main)
    tip = git.branch_tip(main, record.branch)
    _check_worktree(record, main, tip, git)
    if tip is not None and not git.is_ancestor(main, tip, base_tip):
        raise _refuse(
            record,
            "unmerged",
            f"its work is not merged into local branch {record.base}.",
            f"Merge {record.branch} into {record.base} first.",
        )
    return tip


def _check_worktree(record: ManagedAgent, main: Path, tip: str | None, git: GitControl) -> None:
    """It is the agent's own, and ``git worktree remove`` would lose nothing. One that is gone
    already is fine."""
    path = record.worktree
    entry = git.find_worktree(main, path)
    if entry is None:
        if exists(path) or path.is_symlink():
            raise _refuse(record, "unsafe_worktree", f"{path} exists but is not its worktree.")
        return
    if path.is_symlink() or entry.locked or entry.prunable:
        raise _refuse(record, "unsafe_worktree", "its worktree is locked, missing or a link.")
    if entry.branch != record.branch or tip is None or entry.head != tip:
        raise _refuse(record, "unsafe_worktree", f"its worktree is no longer on {record.branch}.")
    if git.in_progress(path) is not None or not git.is_clean(path) or git.hidden_changes(path):
        raise _refuse(
            record,
            "dirty_worktree",
            "the worktree contains uncommitted or untracked changes.",
        )
    kept = [p for p in git.ignored_files(path, skip=sorted(DISPOSABLE)) if not _disposable(p)]
    if kept:
        shown = ", ".join(kept[:3]) + (f" and {len(kept) - 3} more" if len(kept) > 3 else "")
        raise _refuse(
            record,
            "ignored_files",
            f"ignored files would be removed with the worktree ({shown}).",
            "Move or delete them if they are not needed; caches like __pycache__ are fine.",
        )
    if git.populated_submodules(path):
        raise _refuse(
            record,
            "unsafe_worktree",
            "its worktree has checked-out submodules, which Git will not remove.",
        )


def _disposable(path: str) -> bool:
    # Git reports paths with "/" on every platform; a backslash is part of a POSIX file name.
    # Only a folder can be a cache: a file that merely has a cache's name is someone's file.
    *folders, _name = path.split("/")
    return any(p in DISPOSABLE for p in folders) or path.endswith((".pyc", ".pyo"))
