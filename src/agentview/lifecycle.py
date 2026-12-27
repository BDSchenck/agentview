"""``agentview spawn`` and ``agentview close``: start an agent in its own worktree, and close
it once its work is merged.

spawn
    Creates the branch ``agentview/NAME`` and the sibling worktree ``<repo>-NAME`` from
    ``--base``, then starts a Claude Code background agent there with the task, or with
    ``--agent codex`` a run of the OpenAI Codex CLI. Claude Code's permissions
    are bypassed unless ``--ask-permissions`` is given: the worktree is what keeps the agent's
    changes apart from everyone else's. Codex is confined to the worktree by its own sandbox
    unless ``--no-sandbox`` is given, and cannot ask. If the launch definitely failed, the worktree and branch
    are taken back while they are still untouched. ``--model`` and ``--effort`` are passed on.

close
    Refuses unless the agent is idle (or already stopped), has no running subagents, shares
    its worktree with no one, and its worktree is clean and merged into ``--merged-into``.
    Then ``claude stop``, ``claude rm``, plain ``git worktree remove`` and plain
    ``git branch -d``, rechecking between steps. Nothing is forced. A Codex agent is never
    stopped: its run must have ended.

Both take ``--json`` and print exactly one JSON object, and both leave an entry in the history
that ``agentview log`` shows.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from agentview import codex as codex_cli
from agentview import history
from agentview.claude import (
    EFFORT_LEVELS,
    MAX_TASK_BYTES,
    NOT_STARTED,
    ClaudeClient,
    ClaudeError,
    NativeAgent,
    effort_problem,
    model_problem,
    task_problem,
)
from agentview.codex import CodexClient, remove_run, runs_directory
from agentview.git_control import GitControl, GitError, Repository
from agentview.history import Event
from agentview.managed import (
    SESSION_ID,
    CodexProcess,
    ManagedAgent,
    ManagedStore,
    RecordError,
    managed_directory,
    valid_name,
    worker_branch,
    worker_path,
)
from agentview.paths import (
    claude_home,
    codex_home,
    exists,
    is_within,
    normalize_path,
    sanitize_display,
)
from agentview.sources.codex import CodexReader

Command = Literal["spawn", "send", "close"]
CodexSessions = Callable[[], CodexReader]  # a fresh reader for every check
SCHEMA_VERSION = 1
EXIT_OK, EXIT_FAILED, EXIT_INVALID, EXIT_UNAVAILABLE, EXIT_REFUSED = 0, 1, 2, 3, 4
EXIT_INTERRUPTED = 130
QUIT_CODEX = "Quit that Codex session first; Codex can take a minute to let go of it."


class LifecycleError(Exception):
    def __init__(self, exit_code: int, code: str, message: str, hint: str | None = None) -> None:
        super().__init__(message)
        self.exit_code = exit_code
        self.code = code
        self.message = message
        self.hint = hint


@dataclass
class Outcome:
    """What one spawn, send or close did. ``completed`` lists only steps verified to have happened."""

    command: Command
    agent: ManagedAgent | None = None
    completed: list[str] = field(default_factory=list)
    remaining: list[str] = field(default_factory=list)
    attach_command: str | None = None
    model: str | None = None  # spawn: as requested; None leaves the choice to its CLI
    effort: str | None = None
    # For the history only: the main checkout, and the commit started from or merged.
    repo: Path | None = None
    commit: str | None = None
    error: LifecycleError | None = None

    @property
    def exit_code(self) -> int:
        return self.error.exit_code if self.error else EXIT_OK

    def done(self, step: str, remaining: str | None = None) -> None:
        self.completed.append(step)
        if remaining in self.remaining:
            self.remaining.remove(remaining)

    def to_json(self) -> dict[str, object]:
        agent = self.agent
        requested = {"model": self.model, "effort": self.effort}
        return {
            "schema_version": SCHEMA_VERSION,
            "command": self.command,
            "ok": self.error is None,
            "agent": None
            if agent is None
            else {
                "provider": agent.provider,
                "session_id": agent.session_id,
                "job_id": agent.job_id,
                "name": agent.name,
                "repo": agent.repo.as_posix(),
                "worktree": agent.worktree.as_posix(),
                "branch": agent.branch,
                "base": agent.base,
                **(_codex_json(agent.codex) if agent.codex else {}),
            },
            "completed": list(self.completed),
            "remaining": list(self.remaining),
            "attach_command": self.attach_command,
            **{key: value for key, value in requested.items() if value is not None},
            "error": None
            if self.error is None
            else {
                "code": self.error.code,
                "message": sanitize_display(self.error.message),
                "hint": sanitize_display(self.error.hint) if self.error.hint else None,
            },
        }


def _codex_json(run: CodexProcess) -> dict[str, object]:
    directory = run.run_directory.as_posix() if run.run_directory else None
    return {"sandbox": run.sandbox, "pid": run.pid, "run_directory": directory}


def read_codex() -> CodexReader:
    return CodexReader(codex_home())


def _refuse(code: str, message: str, hint: str | None = None) -> LifecycleError:
    return LifecycleError(EXIT_REFUSED, code, message, hint)


def interrupted() -> LifecycleError:
    return LifecycleError(
        EXIT_INTERRUPTED,
        "interrupted",
        "Interrupted. Check the reported resources before retrying.",
    )


def wrap(exc: ClaudeError | GitError | RecordError) -> LifecycleError:
    if isinstance(exc, RecordError):
        code = "lifecycle_locked" if "lock" in str(exc) else "record_failed"
        return LifecycleError(EXIT_REFUSED if code == "lifecycle_locked" else 1, code, str(exc))
    return LifecycleError(exc.exit_code, exc.code, exc.message, exc.hint)


# --------------------------------------------------------------------------- spawn


def spawn(
    name: str,
    *,
    repo: Path,
    base: str,
    task: str,
    store: ManagedStore,
    claude: ClaudeClient,
    git: GitControl,
    home: Path,
    ask_permissions: bool = False,
    model: str | None = None,
    effort: str | None = None,
    codex: CodexClient | None = None,
    sandbox: bool = True,
    sessions: CodexSessions = read_codex,
) -> Outcome:
    """``codex`` makes it a Codex agent, confined to its worktree unless ``sandbox`` is False.
    ``claude`` is needed all the same: it says who else is in a worktree."""
    outcome = Outcome("spawn", remaining=["worktree_create", "session_start"])
    try:
        if codex is not None:
            _check_codex_possible(ask_permissions, sessions())
        _check_choices(model, effort, for_codex=codex is not None)
        outcome.model, outcome.effort = model, effort
        _spawn(
            outcome,
            name,
            repo,
            base,
            task,
            store,
            claude,
            git,
            home,
            ask_permissions,
            codex,
            sandbox,
            sessions,
        )
    except (ClaudeError, GitError, RecordError) as exc:
        outcome.error = wrap(exc)
    except LifecycleError as exc:
        outcome.error = exc
    except KeyboardInterrupt:
        outcome.error = interrupted()
    return outcome


def _check_codex_possible(ask_permissions: bool, reader: CodexReader) -> None:
    if ask_permissions:
        raise _refuse(
            "codex_cannot_ask",
            "Codex agents cannot ask for permission: `codex exec` runs with nobody to answer, so "
            "it never asks. This agent would have to ask, because of --ask-permissions or because "
            "agentmanager was started with it.",
            "Use a Claude Code agent for this task (--agent claude).",
        )
    if not reader.locks.available:
        raise LifecycleError(
            EXIT_UNAVAILABLE,
            "codex_unsupported",
            "agentview can only run Codex agents on Linux: elsewhere it cannot tell whether one is "
            "still running, and close would always refuse.",
        )


def _check_choices(model: str | None, effort: str | None, *, for_codex: bool = False) -> None:
    if model is not None and (problem := model_problem(model)):
        raise LifecycleError(EXIT_INVALID, "invalid_model", f"Invalid model {model!r}: {problem}.")
    check_effort = codex_cli.effort_problem if for_codex else effort_problem
    if effort is not None and (problem := check_effort(effort)):
        raise LifecycleError(
            EXIT_INVALID, "invalid_effort", f"Invalid effort {effort!r}: {problem}."
        )


def _spawn(
    outcome: Outcome,
    name: str,
    repo_arg: Path,
    base: str,
    task: str,
    store: ManagedStore,
    claude: ClaudeClient,
    git: GitControl,
    home: Path,
    ask_permissions: bool,
    codex: CodexClient | None,
    sandbox: bool,
    sessions: CodexSessions,
) -> None:
    if not valid_name(name):
        raise LifecycleError(
            EXIT_INVALID,
            "invalid_name",
            f"{name!r} is not a valid agent name: use 1-32 lowercase letters, digits and "
            "hyphens, starting with a letter (not 'agentmanager').",
        )
    if problem := task_problem(task):
        raise LifecycleError(EXIT_INVALID, "invalid_task", f"Invalid task: {problem}.")
    model, effort = outcome.model, outcome.effort
    if codex is None:
        claude.check_command(
            claude.background_command(
                name, task, ask_permissions=ask_permissions, model=model, effort=effort
            )
        )
    repository = git.repository(repo_arg.absolute())
    main = outcome.repo = repository.main
    if not git.valid_branch_name(main, base):
        raise LifecycleError(EXIT_INVALID, "invalid_branch", f"{base!r} is not a branch name.")
    if codex is None:
        claude.check_supported()

    with store.lock():
        base_oid = outcome.commit = git.branch_tip(main, base)
        if base_oid is None:
            raise _refuse("unsafe_main", f"there is no local branch {base!r} in {main}.")
        # close merges back into this checkout, so it must be on the base already.
        _check_main(git, main, base, f"Refusing to spawn {name}")
        if store.resolve(name, common_dir=repository.common_dir) is not None:
            raise _refuse(
                "name_conflict",
                f"an agent named {name} already exists in this repository.",
                f"Close it first: agentview close {name} --repo {main} --merged-into {base}",
            )
        listed = claude.list_agents()
        if any(a.name == name and a.running for a in listed):
            raise _refuse("name_conflict", f"a running background agent is already named {name}.")
        branch, path = worker_branch(name), worker_path(main, name)
        if git.branch_tip(main, branch) is not None:
            raise _refuse("worktree_conflict", f"the branch {branch} already exists.")
        if exists(path) or path.is_symlink() or git.find_worktree(main, path) is not None:
            raise _refuse("worktree_conflict", f"{path} already exists.")

        record = ManagedAgent(
            session_id=None,
            job_id=None,
            name=name,
            repo=main,
            common_dir=repository.common_dir,
            worktree=path,
            branch=branch,
            base=base,
            codex=CodexProcess(sandbox=sandbox) if codex is not None else None,
        )
        store.save(record)
        outcome.agent = record
        git.create_worktree(main, path=path, branch=branch, base_oid=base_oid)
        outcome.done("worktree_created", "worktree_create")
        try:
            if codex is not None:
                run = codex.launch(
                    path,
                    task,
                    model=model,
                    effort=effort,
                    permissions="worktree" if sandbox else "bypass",
                )
            else:
                job_id = claude.start_background(
                    cwd=path,
                    name=name,
                    task=task,
                    ask_permissions=ask_permissions,
                    trust_dir=main,
                    model=model,
                    effort=effort,
                )
        except ClaudeError as exc:
            if exc.code in (NOT_STARTED if codex is None else codex_cli.NOT_STARTED):
                # Nothing was started, so the new worktree and branch should be unused: take
                # them back so the same spawn can simply be run again.
                before = frozenset(a.job_id for a in listed)
                kept = _undo_spawn(
                    outcome, record, store, claude, git, base_oid, home, before, sessions
                )
                if kept is not None:
                    exc.hint = f"{exc.hint} {kept}" if exc.hint else kept
                elif exc.hint is None or codex is not None:
                    exc.hint = (f"{exc.hint} " if exc.hint else "") + (
                        "The new worktree and branch were removed again, so the same spawn can be "
                        "retried once the cause is fixed."
                    )
            elif codex is not None and exc.hint is None:
                exc.hint = (
                    f"The worktree {path} and its record were kept. Check that process before "
                    "retrying; do not start a second copy."
                )
            raise
        if codex is not None:
            record = codex_record(record, run)
            store.save(record)
            outcome.agent = record
            outcome.done("session_started", "session_start")
            outcome.attach_command = " ".join(codex_cli.open_command(run.thread_id))
            return
        agent = claude.confirm_launch(job_id, name=name, cwd=path)
        record = replace(record, session_id=agent.session_id, job_id=job_id)
        store.save(record)
        outcome.agent = record
        outcome.done("session_started", "session_start")
        outcome.attach_command = f"claude attach {job_id}"


def codex_record(record: ManagedAgent, run: codex_cli.CodexRun) -> ManagedAgent:
    """The record of a Codex agent whose latest run is ``run``."""
    assert record.codex is not None
    process = CodexProcess(record.codex.sandbox, run.pid, run.process_start, run.directory)
    return replace(record, session_id=run.thread_id, codex=process)


def _undo_spawn(
    outcome: Outcome,
    record: ManagedAgent,
    store: ManagedStore,
    claude: ClaudeClient,
    git: GitControl,
    base_oid: str,
    home: Path,
    jobs_before: frozenset[str],
    sessions: CodexSessions,
) -> str | None:
    """Take back a worktree in which no agent started, if Claude Code lists no new job for it and
    it is still exactly as made: the same registered worktree, on its branch, at the base commit,
    with nothing written, nothing in progress and nobody in it. Returns what to tell the user
    when anything was kept."""
    path = record.worktree
    cleanup = f"agentview close {record.name} --repo {record.repo} --merged-into {record.base}"
    try:
        for job in claude.list_agents():  # one that has already ended counts too
            if job.job_id not in jobs_before and (
                job.name == record.name or job.cwd is None or is_within(job.cwd, path)
            ):
                return (
                    f"The new worktree {path} and branch {record.branch} were kept because Claude "
                    f"Code lists a new job, {job.job_id}, that may be this agent. Check `claude "
                    "agents` before retrying; do not start a second copy. If it is not running, "
                    f"remove them with: {cleanup}"
                )
        # The checkout last: looking for occupants takes a while, and removal deletes files.
        unchanged = not _occupied(record, claude, home, sessions) and _untouched(
            record, git, base_oid
        )
    except (ClaudeError, GitError, LifecycleError):
        unchanged = False
    if not unchanged:  # something (a checkout hook, another session) uses it: keep it, say so
        return (
            f"The new worktree {path} and branch {record.branch} were kept because it is not "
            f"certain that they are unused. Remove them with: {cleanup}"
        )
    try:
        git.remove_worktree(record.repo, path)
        outcome.completed.append("worktree_removed")
        git.delete_branch(record.repo, record.branch)
        outcome.completed.append("branch_deleted")
        store.delete(record)
    except (GitError, RecordError) as exc:
        outcome.remaining = [
            step
            for step in ("worktree_remove", "branch_delete", "record_delete")
            if {"worktree_remove": "worktree_removed", "branch_delete": "branch_deleted"}.get(step)
            not in outcome.completed
        ]
        return f"Taking the new worktree back stopped half way ({exc}). Finish with: {cleanup}"
    outcome.completed.clear()
    outcome.remaining = ["worktree_create", "session_start"]
    outcome.agent = None
    return None


def _untouched(record: ManagedAgent, git: GitControl, base_oid: str) -> bool:
    path = record.worktree
    entry = git.find_worktree(record.repo, path)
    return (
        entry is not None
        and not path.is_symlink()
        and not entry.locked
        and not entry.prunable
        and entry.branch == record.branch
        and entry.head == base_oid
        and git.current_branch(path) == record.branch
        and git.head(path) == base_oid
        and git.branch_tip(record.repo, record.branch) == base_oid
        and git.in_progress(path) is None
        and git.is_clean(path)
        and not git.ignored_files(path)  # any at all: it was made moments ago
        and not git.hidden_changes(path)
        and not git.populated_submodules(path)
    )


def _occupied(
    record: ManagedAgent, claude: ClaudeClient, home: Path, sessions: CodexSessions
) -> bool:
    _native(record, claude)  # refuses if a background job is running there
    occupancy = _occupancy(home, record)
    others, uncertain = _codex_occupants(record, sessions())
    return bool(occupancy.others or occupancy.uncertain or others or uncertain)


# --------------------------------------------------------------------------- close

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


@dataclass(frozen=True)
class _Occupancy:
    registered: bool  # the target still has a live registry entry
    status: str | None  # its status in agentview's snapshot, when registered
    children: int  # its unfinished subagents, however long they have been quiet
    others: tuple[str, ...]  # other live agents or subagents inside the worktree
    manager_passing: bool  # agentmanager is one of them, only by the folder it last worked in
    uncertain: str | None  # why this is not the whole truth, or None when everything was read


def _occupancy(home: Path, record: ManagedAgent) -> _Occupancy:
    """Who is in the worktree, from the registry and transcripts (no Git, no daily totals).

    Whatever cannot be read is reported as ``uncertain``: silence is never taken for absence.
    """
    from agentview.snapshot import MANAGER_NAME, session_status
    from agentview.sources.sessions import SessionReader
    from agentview.sources.transcripts import TranscriptReader, latest_cwd, session_evidence

    folders, complete = TranscriptReader(home).project_folders()
    records, notices = SessionReader(home).read_all()
    doubts = [n for n in notices if n.startswith("skipped")]
    if not complete:
        doubts.append("the project folders could not be listed")
    registered, status, manager_passing = False, None, False
    others: list[str] = []
    live = [r for r in records if r.liveness != "dead"]
    processes: dict[str, set[int]] = {}
    for session in live:
        processes.setdefault(session.session_id, set()).add(session.pid)
    for session in live:
        if len(processes[session.session_id]) > 1:
            # They write one transcript, so it cannot say where each of them is.
            name = session.name or session.session_id[:8]
            doubts.append(f"{name} runs in more than one process")
        if session.session_id == record.session_id:
            registered = True
            if status in (None, "idle"):  # two processes with one id: the busier one counts
                status = session_status(session)
            continue
        name = session.name or session.session_id[:8]
        parents, children, complete = session_evidence(folders, session.session_id)
        if not complete:
            doubts.append(f"{name}'s files could not all be examined")
        # Where it was started and where any copy of its transcript says it last worked: if one
        # of them is inside, it is an occupant.
        places = [session.cwd]
        for parent in parents:
            cwd, certain = latest_cwd(parent)
            if cwd is not None:
                places.append(cwd)
            elif not certain:
                doubts.append(f"it is unknown where {name} is working")
        if any(is_within(place, record.worktree) for place in places):
            others.append(name)
            if session.name == MANAGER_NAME and not is_within(session.cwd, record.worktree):
                manager_passing = True
        for child in _unfinished(children):
            cwd, _ = latest_cwd(child)
            if cwd is None:
                doubts.append(f"it is unknown where {name}/{child.stem} is working")
            elif is_within(cwd, record.worktree):
                others.append(f"{name}/{child.stem}")
    mine: list[Path] = []
    if record.session_id is not None:  # its subagents count even once its own entry is gone
        _, mine, complete = session_evidence(folders, record.session_id)
        if not complete:
            doubts.append("its files could not all be examined")
    uncertain = doubts[0] if doubts else None
    return _Occupancy(
        registered, status, len(_unfinished(mine)), tuple(others), manager_passing, uncertain
    )


def _codex_occupants(record: ManagedAgent, reader: CodexReader) -> tuple[list[str], str | None]:
    """The other Codex sessions running in the worktree, and why there may be more, if so."""
    others, uncertain = [], None
    for session in reader.occupants(datetime.now(timezone.utc)):
        if session.thread_id == record.session_id:
            continue
        if any(is_within(place, record.worktree) for place in session.places):
            others.append(f"Codex session {session.thread_id}")
        elif not session.places:
            uncertain = f"it is unknown where Codex session {session.thread_id} is working"
    return others, uncertain


def _check_codex_ended(record: ManagedAgent, reader: CodexReader) -> None:
    """A Codex agent can be closed once no process has its session and its last turn is over,
    which includes one cut short because its process was killed."""
    run, session_id = record.codex, record.session_id
    if run is None or session_id is None:  # never known to have started
        return
    refuse = f"Refusing to close {record.name}: "
    running = run.pid is not None and codex_cli.is_running(run.pid, run.process_start)
    session = reader.find(session_id, datetime.now(timezone.utc))
    liveness = session.liveness if session else reader.locks.state(session_id)[0]
    if running or (liveness == "alive" and (session is None or session.state == "working")):
        raise _refuse(
            "agent_busy",
            f"{refuse}Codex is still running.",
            f"Wait for it: agentview wait {record.name} --repo {record.repo}",
        )
    if liveness == "alive":
        raise _refuse(
            "agent_busy",
            f"{refuse}its session is open in another Codex process.",
            QUIT_CODEX,
        )
    if liveness != "dead" or session is None or session.state == "unknown":
        raise _refuse(
            "agent_state_unknown",
            f"{refuse}it cannot be told whether Codex has finished with session {session_id}.",
            "Its files are looked for in $CODEX_HOME, or ~/.codex.",
        )


def _unfinished(children: list[Path]) -> list[Path]:
    """The subagents not marked finished. The readout hides quiet ones; close must not."""
    from agentview.sources.transcripts import read_meta

    cutoff = datetime.now(timezone.utc).timestamp() - CHILD_WINDOW
    unfinished = []
    for child in children:
        try:
            if child.stat().st_mtime < cutoff:
                continue
        except OSError:
            pass  # cannot tell how old it is: assume it may still be working
        meta = read_meta(child.with_name(child.name[: -len(".jsonl")] + ".meta.json"))
        if meta.get("finished") is not True:
            unfinished.append(child)
    return unfinished


CHILD_WINDOW = 24 * 3600.0  # older unfinished subagents are leftovers from a crash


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
    if selector == "agentmanager":
        raise _refuse("manager_target", "Refusing to close agentmanager: it cannot close itself.")
    if not (valid_name(selector) or SESSION_ID.fullmatch(selector)):
        raise LifecycleError(
            EXIT_INVALID, "invalid_selector", "Give an agent's exact name or full session id."
        )
    repository = git.repository(repo_arg.absolute())
    outcome.repo = repository.main
    with store.lock():
        record = store.resolve(selector, common_dir=repository.common_dir)
        if record is None:
            raise _refuse(
                "not_managed",
                f"No agent started by agentview spawn matches {selector!r} in this repository.",
            )
        outcome.agent = record
        name = record.name
        if merged_into != record.base:
            raise _refuse(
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
                if claude.poll(lambda: _occupancy(home, record).registered, lambda live: not live):
                    raise kept(
                        _refuse("agent_state_unknown", "its session is still registered."),
                        "after it was stopped",
                    )
            else:
                outcome.done("session_stopped", "session_stop")
            try:
                native = _check_agent(record, claude, home, sessions, stopping=True)
                if _check_git(record, repository, git) != tip:
                    raise _refuse("unsafe_worktree", "its branch moved.")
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
                    raise _refuse("unsafe_worktree", "its branch moved.")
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
                raise _refuse("unmerged", f"{record.branch} moved during close and was kept.")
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


def _native(record: ManagedAgent, claude: ClaudeClient) -> NativeAgent | None:
    """The agent's job in Claude Code's list, checked against the record; None once removed.

    Any other running background job inside the worktree is a reason to refuse.
    """
    agents = claude.list_agents()
    for agent in agents:
        if (
            agent.job_id != record.job_id
            and agent.running
            and (agent.cwd is None or is_within(agent.cwd, record.worktree))
        ):
            where = "in its worktree" if agent.cwd is not None else "in an unknown folder"
            raise _refuse(
                "foreign_occupant",
                f"Refusing to close {record.name}: background job {agent.job_id} is running "
                f"{where}.",
                f"Inspect it with `claude attach {agent.job_id}`.",
            )
    if record.job_id is None:
        return None  # launch was never confirmed, and nothing Claude knows of runs there
    native = next((a for a in agents if a.job_id == record.job_id), None)
    if native is not None and (
        native.session_id != record.session_id
        or native.name != record.name
        or native.cwd is None
        or normalize_path(native.cwd) != normalize_path(record.worktree)
    ):
        raise _refuse(
            "identity_mismatch",
            f"Refusing to close {record.name}: background job {record.job_id} no longer "
            "matches the agent agentview started.",
        )
    return native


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
    native = _native(record, claude)
    occupancy = _occupancy(home, record)
    codex_others, codex_uncertain = _codex_occupants(record, sessions())
    others = (*occupancy.others, *codex_others)
    uncertain = occupancy.uncertain or codex_uncertain
    if uncertain:
        raise _refuse(
            "registry_unreadable",
            f"Refusing to close {name}: it is not certain who is working in the worktree "
            f"({uncertain}).",
            "Retry in a moment; a session may have been writing its file.",
        )
    running = native is not None and native.running
    if running and native is not None:
        _check_native_idle(record, native)
    if (stopping or not running) and occupancy.registered:
        raise _refuse(
            "agent_state_unknown",
            f"Refusing to close {name}: Claude Code does not list it as running, but its session "
            "is still registered.",
        )
    if running:
        if stopping:
            raise _refuse("agent_state_unknown", f"Refusing to close {name}: it is running again.")
        status = occupancy.status
        if status == "busy":
            raise _refuse(
                "agent_busy",
                f"Refusing to close {name}: the agent is busy.",
                "Wait for it to finish; check agentview --json.",
            )
        if status == "waiting":
            raise _refuse(
                "agent_waiting",
                f"Refusing to close {name}: the agent needs user input.",
                f"Answer it with `claude attach {record.job_id}`.",
            )
        if status != "idle":
            raise _refuse(
                "agent_state_unknown", f"Refusing to close {name}: its status is unknown."
            )
    if occupancy.children:
        raise _refuse("active_subagents", f"Refusing to close {name}: it has running subagents.")
    if others:
        raise _refuse(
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
    refuse = f"Refusing to close {record.name}: "
    hint = f"Wait for it, or answer it with `claude attach {record.job_id}`."
    for code, known in (("agent_waiting", _WAITING), ("agent_busy", _BUSY)):
        for value in reported.values():
            if value in known:
                raise _refuse(code, f"{refuse}Claude Code reports it as {value}.", hint)
    for key, value in reported.items():
        if value not in _IDLE[key]:
            raise _refuse(
                "agent_state_unknown",
                f"{refuse}Claude Code reports its {key} as {value or 'nothing'}, which agentview "
                "does not know to be idle.",
                hint,
            )


def _check_git(record: ManagedAgent, repository: Repository, git: GitControl) -> str | None:
    """Every Git condition for a safe close. Returns the worker branch tip (None if gone)."""
    name, main = record.name, repository.main
    if normalize_path(main) != normalize_path(record.repo):
        raise _refuse("identity_mismatch", f"Refusing to close {name}: the repository moved.")
    _check_main(git, main, record.base, f"Refusing to close {name}")
    if not git.is_clean(main):
        raise _refuse("unsafe_main", f"Refusing to close {name}: {main} has uncommitted changes.")
    base_tip = git.head(main)
    tip = git.branch_tip(main, record.branch)

    entry = git.find_worktree(main, record.worktree)
    if entry is None:
        if exists(record.worktree) or record.worktree.is_symlink():
            raise _refuse(
                "unsafe_worktree",
                f"Refusing to close {name}: {record.worktree} exists but is not its worktree.",
            )
    else:
        if record.worktree.is_symlink() or entry.locked or entry.prunable:
            raise _refuse(
                "unsafe_worktree",
                f"Refusing to close {name}: its worktree is locked, missing or a link.",
            )
        if entry.branch != record.branch or tip is None or entry.head != tip:
            raise _refuse(
                "unsafe_worktree",
                f"Refusing to close {name}: its worktree is no longer on {record.branch}.",
            )
        path = record.worktree
        if git.in_progress(path) is not None or not git.is_clean(path) or git.hidden_changes(path):
            raise _refuse(
                "dirty_worktree",
                f"Refusing to close {name}: the worktree contains uncommitted or untracked "
                "changes.",
            )
        kept = [p for p in git.ignored_files(path, skip=sorted(DISPOSABLE)) if not _disposable(p)]
        if kept:
            shown = ", ".join(kept[:3]) + (f" and {len(kept) - 3} more" if len(kept) > 3 else "")
            raise _refuse(
                "ignored_files",
                f"Refusing to close {name}: ignored files would be removed with the worktree "
                f"({shown}).",
                "Move or delete them if they are not needed; caches like __pycache__ are fine.",
            )
        if git.populated_submodules(path):
            raise _refuse(
                "unsafe_worktree",
                f"Refusing to close {name}: its worktree has checked-out submodules, which Git "
                "will not remove.",
            )
    if tip is not None and not git.is_ancestor(main, tip, base_tip):
        raise _refuse(
            "unmerged",
            f"Refusing to close {name}: its work is not merged into local branch {record.base}.",
            f"Merge {record.branch} into {record.base} first.",
        )
    return tip


def _check_main(git: GitControl, main: Path, base: str, prefix: str) -> None:
    if git.current_branch(main) != base:
        raise _refuse(
            "unsafe_main",
            f"{prefix}: {main} is not on {base}.",
            f"Check out {base} in the main checkout first.",
        )
    if (marker := git.in_progress(main)) is not None:
        raise _refuse("unsafe_main", f"{prefix}: {main} has a {marker} pending.")


# --------------------------------------------------------------------------- CLI


class Parser(argparse.ArgumentParser):
    """Raise instead of printing and exiting, so --json can report errors as JSON."""

    def error(self, message: str) -> None:  # type: ignore[override]
        raise LifecycleError(EXIT_INVALID, "invalid_arguments", message)


def build_parser(command: Command) -> argparse.ArgumentParser:
    if command == "spawn":
        parser = Parser(
            prog="agentview spawn",
            allow_abbrev=False,
            description="Start a background agent in a new worktree of its own.",
        )
        parser.add_argument(
            "--agent",
            choices=("claude", "codex"),
            default="claude",
            help="whose agent: Claude Code (default) or the OpenAI Codex CLI",
        )
        parser.add_argument("name", help="agent name: lowercase letters, digits and hyphens")
        parser.add_argument("--repo", required=True, type=Path, help="the repository")
        parser.add_argument("--base", required=True, help="the local branch to start from")
        task = parser.add_mutually_exclusive_group(required=True)
        task.add_argument("--task", help="what the agent should do")
        task.add_argument(
            "--task-file",
            metavar="PATH",
            help="read the task from a UTF-8 file instead, exactly as written (-: standard input)",
        )
        parser.add_argument(
            "--model", metavar="NAME", help="the agent's model (default: its CLI's own choice)"
        )
        parser.add_argument(
            "--effort",
            metavar="LEVEL",
            help=f"{', '.join(EFFORT_LEVELS)}; Codex also takes none, minimal and ultra "
            "(default: its CLI's own choice)",
        )
        parser.add_argument(
            "--ask-permissions",
            action="store_true",
            help="keep Claude Code's permission prompts (default: bypassed; not with Codex)",
        )
        parser.add_argument(
            "--no-sandbox",
            action="store_true",
            help="let a Codex agent write outside its worktree (default: Codex's own sandbox)",
        )
    else:
        parser = Parser(
            prog="agentview close",
            allow_abbrev=False,
            description="Stop an agent started by agentview spawn and remove its merged worktree.",
        )
        parser.add_argument("name", help="the agent's exact name or full session id")
        parser.add_argument("--repo", required=True, type=Path, help="the repository")
        parser.add_argument(
            "--merged-into", required=True, help="the branch its work was merged into"
        )
    parser.add_argument("--json", action="store_true", help="print one JSON object")
    return parser


def read_text(source: str, what: str = "task") -> str:
    """The task (or message) in the file ``source`` (``-``: standard input), byte for byte."""
    where = "standard input" if source == "-" else source
    limit = MAX_TASK_BYTES + 1  # enough to see that it is too long, however long it is
    try:
        if source != "-":
            with open(source, "rb") as fh:
                data = fh.read(limit)
        elif sys.stdin is None:
            raise OSError("it is closed")
        else:
            data = sys.stdin.buffer.read(limit)
    except (OSError, ValueError) as exc:
        reason = getattr(exc, "strerror", None) or exc
        raise LifecycleError(
            EXIT_INVALID, f"invalid_{what}", f"Could not read the {what} from {where}: {reason}."
        ) from exc
    if len(data) == limit:
        problem = f"the {what} is longer than {MAX_TASK_BYTES} bytes"
        raise LifecycleError(EXIT_INVALID, f"invalid_{what}", f"Invalid {what}: {problem}.")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise LifecycleError(
            EXIT_INVALID, f"invalid_{what}", f"The {what} in {where} is not valid UTF-8."
        ) from exc


def remember(outcome: Outcome, selector: str, repo: Path) -> None:
    """Add what happened to the history. Never fails: the work itself is already done.

    Arguments are kept only once checked: a misquoted command can put its task anywhere."""
    try:
        agent = outcome.agent
        name = agent.name if agent else selector if valid_name(selector) else None
        session_id = agent.session_id if agent else None
        if session_id is None and SESSION_ID.fullmatch(selector):
            session_id = selector
        where = outcome.repo or (repo.absolute() if exists(repo) else None)
        event = Event(
            time=datetime.now(timezone.utc),
            command=outcome.command,
            result="done"
            if outcome.error is None
            else "refused"
            if outcome.exit_code == EXIT_REFUSED
            else "failed",
            code=outcome.error.code if outcome.error else None,
            name=name,
            repo=where.as_posix() if where else None,
            branch=worker_branch(name) if name else None,
            base=agent.base if agent else None,
            session_id=session_id,
            job_id=agent.job_id if agent else None,
            commit=outcome.commit,
            completed=tuple(outcome.completed),
        )
        history.append(history.history_file(claude_home()), event)
    except (Exception, KeyboardInterrupt):  # noqa: BLE001 - see above
        pass


def report(outcome: Outcome, as_json: bool) -> None:
    if as_json:
        sys.stdout.write(json.dumps(outcome.to_json()) + "\n")
        sys.stdout.flush()
        return
    agent = outcome.agent
    if outcome.error is None and agent is not None:
        if outcome.command == "spawn":
            where = sanitize_display(str(agent.worktree))
            print(f"Started {agent.name} in {where} on {agent.branch}.")
            if agent.codex is not None:
                print(f"Wait for it with: agentview wait {agent.name} --repo {agent.repo}")
                print(f"Open it once it has finished with: {outcome.attach_command}")
            else:
                print(f"Attach with: {outcome.attach_command}")
        elif outcome.command == "send":
            print(f"Sent the message to {agent.name}, which is working again.")
        else:
            print(f"Closed {agent.name}. Its worktree and branch were removed.")
        return
    error = outcome.error
    assert error is not None
    print(f"agentview {outcome.command}: {sanitize_display(error.message)}", file=sys.stderr)
    if error.hint:
        print(f"  {sanitize_display(error.hint)}", file=sys.stderr)
    if outcome.completed:
        print(f"  Done before stopping: {', '.join(outcome.completed)}.", file=sys.stderr)


def find_codex() -> CodexClient:
    found = shutil.which("codex")
    if found is None:
        raise LifecycleError(
            EXIT_UNAVAILABLE, "codex_unavailable", "The 'codex' command was not found on PATH."
        )
    return CodexClient(os.path.abspath(found))


def main(command: Command, argv: list[str]) -> int:
    as_json = "--json" in argv[: argv.index("--")] if "--" in argv else "--json" in argv
    try:
        args = build_parser(command).parse_args(argv)
    except LifecycleError as exc:
        outcome = Outcome(command, error=exc)
        report(outcome, as_json)
        return outcome.exit_code
    outcome = Outcome(command)
    try:
        task = ""
        if command == "spawn":
            task = args.task if args.task_file is None else read_text(args.task_file)
        found = shutil.which("claude")
        # Absolute, so the program checked here is the one run from the worktree later.
        claude_exe = os.path.abspath(found) if found else None
        if claude_exe is None:
            raise LifecycleError(
                EXIT_UNAVAILABLE,
                "claude_unavailable",
                "The 'claude' command was not found on PATH."
                + (" agentview needs it for Codex agents too, to see who is in a worktree.")
                * (getattr(args, "agent", "claude") == "codex"),
                "Install Claude Code: https://docs.claude.com/en/docs/claude-code",
            )
        home = claude_home()
        store = ManagedStore(managed_directory(home))
        client = ClaudeClient(claude_exe)
        git = GitControl()
        if command == "spawn":
            if args.no_sandbox and args.agent != "codex":
                raise LifecycleError(
                    EXIT_INVALID,
                    "invalid_arguments",
                    "--no-sandbox is only for --agent codex: Claude Code agents have no sandbox.",
                )
            outcome = spawn(
                args.name,
                repo=args.repo,
                base=args.base,
                task=task,
                store=store,
                claude=client,
                git=git,
                home=home,
                # A manager started with --ask-permissions makes its workers ask as well.
                ask_permissions=args.ask_permissions
                or os.environ.get("AGENTVIEW_ASK_PERMISSIONS") == "1",
                model=args.model,
                effort=args.effort,
                codex=find_codex() if args.agent == "codex" else None,
                sandbox=not args.no_sandbox,
            )
        else:
            outcome = close(
                args.name,
                repo=args.repo,
                merged_into=args.merged_into,
                store=store,
                claude=client,
                git=git,
                home=home,
            )
    except LifecycleError as exc:
        outcome.error = exc
    except KeyboardInterrupt:
        outcome.error = interrupted()
    remember(outcome, args.name, args.repo)
    report(outcome, as_json)
    return outcome.exit_code
