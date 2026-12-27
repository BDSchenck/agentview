"""``agentview spawn``: start an agent in a worktree of its own.

Creates the branch ``agentview/NAME`` and the sibling worktree ``<repo>-NAME`` from ``--base``,
then starts a Claude Code background agent there with the task, or with ``--agent codex`` a run of
the OpenAI Codex CLI. Claude Code's permissions are bypassed unless ``--ask-permissions`` is given:
the worktree is what keeps the agent's changes apart from everyone else's. Codex is confined to the
worktree by its own sandbox unless ``--no-sandbox`` is given, and cannot ask. If the launch
definitely failed, the worktree and branch are taken back while they are still untouched.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from agentview import codex as codex_cli
from agentview.claude import (
    NOT_STARTED,
    ClaudeClient,
    ClaudeError,
    effort_problem,
    model_problem,
    task_problem,
)
from agentview.codex import CodexClient
from agentview.git_control import GitControl, GitError
from agentview.lifecycle import (
    EXIT_INVALID,
    EXIT_UNAVAILABLE,
    CodexSessions,
    LifecycleError,
    Outcome,
    check_main,
    codex_record,
    interrupted,
    read_codex,
    refuse,
    wrap,
)
from agentview.managed import (
    CodexProcess,
    ManagedAgent,
    ManagedStore,
    RecordError,
    valid_name,
    worker_branch,
    worker_path,
)
from agentview.occupancy import codex_occupants, native_job, registry_occupancy
from agentview.paths import exists, is_within
from agentview.sources.codex import CodexReader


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
        raise refuse(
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
            raise refuse("unsafe_main", f"there is no local branch {base!r} in {main}.")
        # close merges back into this checkout, so it must be on the base already.
        check_main(git, main, base, f"Refusing to spawn {name}")
        if store.resolve(name, common_dir=repository.common_dir) is not None:
            raise refuse(
                "name_conflict",
                f"an agent named {name} already exists in this repository.",
                f"Close it first: agentview close {name} --repo {main} --merged-into {base}",
            )
        listed = claude.list_agents()
        if any(a.name == name and a.running for a in listed):
            raise refuse("name_conflict", f"a running background agent is already named {name}.")
        branch, path = worker_branch(name), worker_path(main, name)
        if git.branch_tip(main, branch) is not None:
            raise refuse("worktree_conflict", f"the branch {branch} already exists.")
        if exists(path) or path.is_symlink() or git.find_worktree(main, path) is not None:
            raise refuse("worktree_conflict", f"{path} already exists.")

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
    native_job(record, claude)  # refuses if a background job is running there
    occupancy = registry_occupancy(home, record)
    others, uncertain = codex_occupants(record, sessions())
    return bool(occupancy.others or occupancy.uncertain or others or uncertain)
