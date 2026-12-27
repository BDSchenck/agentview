"""``agentview close``: close an agent once its work is merged.

Refuses unless the agent is idle (or already stopped), has no running subagents, shares its worktree
with no one, and its worktree is clean and merged into ``--merged-into``. Then ``claude stop``,
``claude rm``, plain ``git worktree remove`` and plain ``git branch -d``, rechecking between steps.
Nothing is forced. A Codex agent is never stopped: its run must have ended.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from agentview import codex as codex_cli
from agentview.claude import ClaudeClient, ClaudeError, NativeAgent
from agentview.codex import remove_run, runs_directory
from agentview.git_control import GitControl, GitError, Repository
from agentview.lifecycle import (
    EXIT_FAILED,
    EXIT_INVALID,
    QUIT_CODEX,
    CodexSessions,
    LifecycleError,
    Outcome,
    check_main,
    interrupted,
    read_codex,
    refuse,
    wrap,
)
from agentview.managed import ManagedAgent, ManagedStore, RecordError, valid_name
from agentview.model import MANAGER_NAME
from agentview.occupancy import codex_occupants, native_job, registry_occupancy
from agentview.paths import exists, normalize_path
from agentview.sources.codex import CodexReader
from agentview.sources.sessions import UUID

# Regenerable caches that tests and builds leave behind. ``git worktree remove`` deletes ignored
# files; these may go with it, anything else ignored makes close refuse.
DISPOSABLE = frozenset(
    {
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".tox",
        ".nox",
        ".venv",
        "node_modules",
    }
)


def _disposable(path: str) -> bool:
    # Git reports paths with "/" on every platform; a backslash is part of a POSIX file name.
    # Only a folder can be a cache: a file that merely has a cache's name is someone's file.
    *folders, _name = path.split("/")
    return any(p in DISPOSABLE for p in folders) or path.endswith((".pyc", ".pyo"))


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
    try:
        _close(
            outcome,
            selector,
            repo,
            merged_into,
            store,
            claude,
            git,
            home,
            sessions,
            runs or runs_directory(),
        )
    except (ClaudeError, GitError, RecordError) as exc:
        outcome.error = wrap(exc)
    except LifecycleError as exc:
        outcome.error = exc
    except KeyboardInterrupt:
        outcome.error = interrupted()
    return outcome


def _close(
    outcome: Outcome,
    selector: str,
    repo_arg: Path,
    merged_into: str,
    store: ManagedStore,
    claude: ClaudeClient,
    git: GitControl,
    home: Path,
    sessions: CodexSessions,
    runs: Path,
) -> None:
    if selector == MANAGER_NAME:
        raise refuse("manager_target", "Refusing to close agentmanager: it cannot close itself.")
    if not (valid_name(selector) or UUID.fullmatch(selector)):
        raise LifecycleError(
            EXIT_INVALID, "invalid_selector", "Give an agent's exact name or full session id."
        )
    repository = git.repository(repo_arg.absolute())
    outcome.repo = repository.main
    with store.lock():
        record = store.resolve(selector, common_dir=repository.common_dir)
        if record is None:
            raise refuse(
                "not_managed",
                f"No agent started by agentview spawn matches {selector!r} in this repository.",
            )
        outcome.agent = record
        name = record.name
        if merged_into != record.base:
            raise refuse(
                "wrong_merge_target",
                f"Refusing to close {name}: it was started from {record.base}, not {merged_into}.",
            )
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
            reason = exc.message.removeprefix(f"Refusing to close {name}: ")
            return LifecycleError(
                EXIT_FAILED,
                "changed_during_close",
                f"{name}: its worktree was kept because it changed {when}: {reason}",
            )

        if native is not None and native.running:
            assert record.job_id is not None
            native = _check_agent(
                record, claude, home, sessions
            )  # it may have resumed during the checks
            if native is not None and native.running:
                _stop(record.job_id, claude)
                claude.wait_stopped(record.job_id)
                outcome.done("session_stopped", "session_stop")  # stopped, whatever follows
                # Claude Code removes the registry entry shortly after the job stops.
                if claude.poll(
                    lambda: registry_occupancy(home, record).registered, lambda live: not live
                ):
                    raise kept(
                        refuse("agent_state_unknown", "its session is still registered."),
                        "after it was stopped",
                    )
            else:
                outcome.done("session_stopped", "session_stop")
            try:
                native = _check_agent(record, claude, home, sessions, stopping=True)
                if _check_git(record, repository, git) != tip:
                    raise refuse("unsafe_worktree", "its branch moved.")
            except LifecycleError as exc:
                raise kept(exc, "during shutdown") from exc
        if native is not None:
            assert record.job_id is not None
            claude.remove(record.job_id)
            claude.wait_removed(record.job_id)
            outcome.done("session_removed", "session_remove")

        main = repository.main
        if git.find_worktree(main, record.worktree) is not None:
            try:  # the last look before Git deletes anything
                _check_agent(record, claude, home, sessions, stopping=True)
                if _check_git(record, repository, git) != tip:
                    raise refuse("unsafe_worktree", "its branch moved.")
            except LifecycleError as exc:
                raise kept(exc, "during close") from exc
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
        if run_directory is not None and remove_run(run_directory, runs):
            outcome.done("run_files_deleted", "run_files_delete")
        store.delete(record)
        outcome.done("record_deleted", "record_delete")


def _stop(job_id: str, claude: ClaudeClient) -> None:
    """``claude stop``, which fails on a job whose process has just ended by itself (Claude Code
    ends finished, unattached ones after a while). That job is stopped, which is what was asked;
    the caller still confirms it and repeats every check."""
    try:
        claude.stop(job_id)
    except ClaudeError as exc:
        if exc.code != "stop_failed":
            raise
        job = claude.find(job_id)
        if job is not None and job.running:
            raise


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
    name = record.name
    _check_codex_ended(record, sessions())
    native = native_job(record, claude)
    occupancy = registry_occupancy(home, record)
    codex_others, codex_uncertain = codex_occupants(record, sessions())
    others = (*occupancy.others, *codex_others)
    uncertain = occupancy.uncertain or codex_uncertain
    if uncertain:
        raise refuse(
            "registry_unreadable",
            f"Refusing to close {name}: it is not certain who is working in the worktree "
            f"({uncertain}).",
            "Retry in a moment; a session may have been writing its file.",
        )
    running = native is not None and native.running
    if running and native is not None:
        _check_native_idle(record, native)
    if (stopping or not running) and occupancy.registered:
        raise refuse(
            "agent_state_unknown",
            f"Refusing to close {name}: Claude Code does not list it as running, but its session "
            "is still registered.",
        )
    if running:
        if stopping:
            raise refuse("agent_state_unknown", f"Refusing to close {name}: it is running again.")
        status = occupancy.status
        if status == "busy":
            raise refuse(
                "agent_busy",
                f"Refusing to close {name}: the agent is busy.",
                "Wait for it to finish; check agentview --json.",
            )
        if status == "waiting":
            raise refuse(
                "agent_waiting",
                f"Refusing to close {name}: the agent needs user input.",
                f"Answer it with `claude attach {record.job_id}`.",
            )
        if status != "idle":
            raise refuse("agent_state_unknown", f"Refusing to close {name}: its status is unknown.")
    if occupancy.children:
        raise refuse("active_subagents", f"Refusing to close {name}: it has running subagents.")
    if others:
        raise refuse(
            "foreign_occupant",
            f"Refusing to close {name}: {', '.join(others)} is working in its worktree.",
            f"agentmanager's own last command ran in that worktree. Run a separate command from "
            f"the main checkout first (`cd {record.repo}`), then try again."
            if occupancy.manager_passing and len(others) == 1
            else None,
        )
    return native


# What `claude agents` reports (live probes of 2.1.332): a finished job waiting for its next
# prompt has status "idle" and state "done"; one blocked on a question has status "waiting" and
# state "blocked". Anything not known to be idle is refused.
_IDLE = {"status": frozenset({"idle"}), "state": frozenset({"done"})}
_WAITING = frozenset({"waiting", "blocked"})
_BUSY = frozenset({"busy", "shell", "working", "running"})


def _check_native_idle(record: ManagedAgent, native: NativeAgent) -> None:
    values = {"status": native.status, "state": native.state}
    reported = {key: (value or "").lower() for key, value in values.items()}
    prefix = f"Refusing to close {record.name}: "
    hint = f"Wait for it, or answer it with `claude attach {record.job_id}`."
    for code, known in (("agent_waiting", _WAITING), ("agent_busy", _BUSY)):
        for value in reported.values():
            if value in known:
                raise refuse(code, f"{prefix}Claude Code reports it as {value}.", hint)
    for key, value in reported.items():
        if value not in _IDLE[key]:
            raise refuse(
                "agent_state_unknown",
                f"{prefix}Claude Code reports its {key} as {value or 'nothing'}, which agentview "
                "does not know to be idle.",
                hint,
            )


def _check_git(record: ManagedAgent, repository: Repository, git: GitControl) -> str | None:
    """Every Git condition for a safe close. Returns the worker branch tip (None if gone)."""
    name, main = record.name, repository.main
    if normalize_path(main) != normalize_path(record.repo):
        raise refuse("identity_mismatch", f"Refusing to close {name}: the repository moved.")
    check_main(git, main, record.base, f"Refusing to close {name}")
    if not git.is_clean(main):
        raise refuse("unsafe_main", f"Refusing to close {name}: {main} has uncommitted changes.")
    base_tip = git.head(main)
    tip = git.branch_tip(main, record.branch)

    entry = git.find_worktree(main, record.worktree)
    if entry is None:
        if exists(record.worktree) or record.worktree.is_symlink():
            raise refuse(
                "unsafe_worktree",
                f"Refusing to close {name}: {record.worktree} exists but is not its worktree.",
            )
    else:
        if record.worktree.is_symlink() or entry.locked or entry.prunable:
            raise refuse(
                "unsafe_worktree",
                f"Refusing to close {name}: its worktree is locked, missing or a link.",
            )
        if entry.branch != record.branch or tip is None or entry.head != tip:
            raise refuse(
                "unsafe_worktree",
                f"Refusing to close {name}: its worktree is no longer on {record.branch}.",
            )
        path = record.worktree
        if git.in_progress(path) is not None or not git.is_clean(path) or git.hidden_changes(path):
            raise refuse(
                "dirty_worktree",
                f"Refusing to close {name}: the worktree contains uncommitted or untracked "
                "changes.",
            )
        kept = [p for p in git.ignored_files(path, skip=sorted(DISPOSABLE)) if not _disposable(p)]
        if kept:
            shown = ", ".join(kept[:3]) + (f" and {len(kept) - 3} more" if len(kept) > 3 else "")
            raise refuse(
                "ignored_files",
                f"Refusing to close {name}: ignored files would be removed with the worktree "
                f"({shown}).",
                "Move or delete them if they are not needed; caches like __pycache__ are fine.",
            )
        if git.populated_submodules(path):
            raise refuse(
                "unsafe_worktree",
                f"Refusing to close {name}: its worktree has checked-out submodules, which Git "
                "will not remove.",
            )
    if tip is not None and not git.is_ancestor(main, tip, base_tip):
        raise refuse(
            "unmerged",
            f"Refusing to close {name}: its work is not merged into local branch {record.base}.",
            f"Merge {record.branch} into {record.base} first.",
        )
    return tip


def _check_codex_ended(record: ManagedAgent, reader: CodexReader) -> None:
    """A Codex agent can be closed once no process has its session and its last turn is over,
    which includes one cut short because its process was killed."""
    run, session_id = record.codex, record.session_id
    if run is None or session_id is None:  # never known to have started
        return
    prefix = f"Refusing to close {record.name}: "
    running = run.pid is not None and codex_cli.is_running(run.pid, run.process_start)
    session = reader.find(session_id, datetime.now(timezone.utc))
    liveness = session.liveness if session else reader.locks.state(session_id)[0]
    if running or (liveness == "alive" and (session is None or session.state == "working")):
        raise refuse(
            "agent_busy",
            f"{prefix}Codex is still running.",
            f"Wait for it: agentview wait {record.name} --repo {record.repo}",
        )
    if liveness == "alive":
        raise refuse(
            "agent_busy",
            f"{prefix}its session is open in another Codex process.",
            QUIT_CODEX,
        )
    if liveness != "dead" or session is None or session.state == "unknown":
        raise refuse(
            "agent_state_unknown",
            f"{prefix}it cannot be told whether Codex has finished with session {session_id}.",
            "Its files are looked for in $CODEX_HOME, or ~/.codex.",
        )
