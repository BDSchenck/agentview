"""``agentview spawn``: start an agent in a worktree of its own.

Creates the branch ``agentview/NAME`` and the sibling worktree ``<repo>-NAME`` from ``--base``,
then starts a Claude Code background agent there with the task, or with ``--agent codex`` a run of
the OpenAI Codex CLI. Claude Code's permissions are bypassed unless ``--ask-permissions`` is given:
the worktree is what keeps the agent's changes apart from everyone else's. Codex is confined to the
worktree by its own sandbox unless ``--no-sandbox`` is given, and cannot ask. If the launch
definitely failed, the worktree and branch are taken back while they are still untouched.
``agentview land`` starts its agent through here too.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

from agentview import claude as claude_cli
from agentview import codex as codex_cli
from agentview.claude import ClaudeClient, ClaudeError, model_problem, task_problem
from agentview.codex import CodexClient
from agentview.errors import EXIT_UNAVAILABLE
from agentview.git_control import GitControl, GitError, Repository
from agentview.lifecycle import (
    CodexSessions,
    LifecycleError,
    Outcome,
    check_main,
    invalid,
    read_codex,
    refuse,
)
from agentview.managed import (
    CodexProcess,
    Landing,
    ManagedAgent,
    ManagedStore,
    RecordError,
    valid_name,
    worker_branch,
    worker_path,
)
from agentview.occupancy import native_job, occupancy
from agentview.paths import exists, is_within
from agentview.sources.codex import CodexReader

_STEPS = ("worktree_create", "session_start")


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
    landing: Landing | None = None,
    brief: str = "",
    sessions: CodexSessions = read_codex,
) -> Outcome:
    """``codex`` makes it a Codex agent, confined to its worktree unless ``sandbox`` is False.
    ``claude`` is needed all the same: it says who else is in a worktree. ``landing`` makes it a
    land agent, with ``brief`` saved beside its record."""
    outcome = Outcome("spawn", remaining=list(_STEPS))
    with outcome.catching():
        if codex is not None:
            _check_codex_possible(ask_permissions, sessions())
        effort_problem = claude_cli.effort_problem if codex is None else codex_cli.effort_problem
        _check_choices(model, effort, effort_problem)
        outcome.model, outcome.effort = model, effort
        _check_request(name, task)
        if codex is None:
            claude.check_command(
                claude.background_command(
                    name, task, ask_permissions=ask_permissions, model=model, effort=effort
                )
            )
        repository = git.repository(repo.absolute())
        main = outcome.repo = repository.main
        if not git.valid_branch_name(main, base):
            raise invalid("invalid_branch", f"{base!r} is not a branch name.")
        if codex is None:
            claude.check_supported()

        with store.lock():
            base_oid = outcome.commit = git.branch_tip(main, base)
            if base_oid is None:
                raise refuse("unsafe_main", f"there is no local branch {base!r} in {main}.")
            # close merges back into this checkout, so it must be on the base already.
            check_main(git, main, base, f"Refusing to spawn {name}")
            process = CodexProcess(sandbox=sandbox) if codex is not None else None
            record = _new_record(name, repository, base, process, landing)
            jobs = _check_free(record, store, claude, git)
            if landing is not None:
                store.save_brief(record, brief)
            store.save(record)
            outcome.agent = record
            git.create_worktree(main, path=record.worktree, branch=record.branch, base_oid=base_oid)
            outcome.done("worktree_created", "worktree_create")
            try:
                if codex is None:
                    job_id = claude.start_background(
                        cwd=record.worktree,
                        name=name,
                        task=task,
                        ask_permissions=ask_permissions,
                        trust_dir=main,
                        model=model,
                        effort=effort,
                    )
                else:
                    run = codex.launch(
                        record.worktree,
                        task,
                        model=model,
                        effort=effort,
                        permissions="worktree" if sandbox else "bypass",
                    )
            except ClaudeError as exc:
                more = _after_failed_launch(
                    exc, outcome, record, base_oid, jobs, store, claude, git, home, sessions
                )
                if more:
                    exc.hint = f"{exc.hint} {more}" if exc.hint else more
                raise
            # From here on something was started, so nothing is taken back any more.
            if codex is None:
                agent = claude.confirm_launch(job_id, name=name, cwd=record.worktree)
                record = replace(record, session_id=agent.session_id, job_id=job_id)
                attach = f"claude attach {job_id}"
            else:
                record = codex_cli.with_run(record, run)
                attach = " ".join(codex_cli.open_command(run.thread_id))
            store.save(record)
            outcome.agent = record
            outcome.done("session_started", "session_start")
            outcome.attach_command = attach
    return outcome


# --------------------------------------------------------------------------- before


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


def _check_request(name: str, task: str) -> None:
    if not valid_name(name):
        raise invalid(
            "invalid_name",
            f"{name!r} is not a valid agent name: use 1-32 lowercase letters, digits and "
            "hyphens, starting with a letter (not 'agentmanager').",
        )
    if problem := task_problem(task):
        raise invalid("invalid_task", f"Invalid task: {problem}.")


def _check_choices(
    model: str | None, effort: str | None, effort_problem: Callable[[str], str | None]
) -> None:
    if model is not None and (problem := model_problem(model)):
        raise invalid("invalid_model", f"Invalid model {model!r}: {problem}.")
    if effort is not None and (problem := effort_problem(effort)):
        raise invalid("invalid_effort", f"Invalid effort {effort!r}: {problem}.")


def _new_record(
    name: str,
    repository: Repository,
    base: str,
    codex: CodexProcess | None,
    landing: Landing | None,
) -> ManagedAgent:
    main = repository.main
    return ManagedAgent(
        session_id=None,
        job_id=None,
        name=name,
        repo=main,
        common_dir=repository.common_dir,
        worktree=worker_path(main, name),
        branch=worker_branch(name),
        base=base,
        codex=codex,
        landing=landing,
    )


def _check_free(
    record: ManagedAgent, store: ManagedStore, claude: ClaudeClient, git: GitControl
) -> frozenset[str]:
    """Nothing has the new agent's name, branch or path yet. Returns the jobs Claude Code lists."""
    name, main, path = record.name, record.repo, record.worktree
    if store.resolve(name, common_dir=record.common_dir) is not None:
        raise refuse(
            "name_conflict",
            f"an agent named {name} already exists in this repository.",
            f"Close it first: agentview close {name} --repo {main} --merged-into {record.base}",
        )
    listed = claude.list_agents()
    if any(job.name == name and job.running for job in listed):
        raise refuse("name_conflict", f"a running background agent is already named {name}.")
    if git.branch_tip(main, record.branch) is not None:
        raise refuse("worktree_conflict", f"the branch {record.branch} already exists.")
    if exists(path) or path.is_symlink() or git.find_worktree(main, path) is not None:
        raise refuse("worktree_conflict", f"{path} already exists.")
    return frozenset(job.job_id for job in listed)


# --------------------------------------------------------------------------- when it failed


def _after_failed_launch(
    exc: ClaudeError,
    outcome: Outcome,
    record: ManagedAgent,
    base_oid: str,
    jobs_before: frozenset[str],
    store: ManagedStore,
    claude: ClaudeClient,
    git: GitControl,
    home: Path,
    sessions: CodexSessions,
) -> str | None:
    """What to add to the hint. If nothing was started, the new worktree and branch should be
    unused: they are taken back, so that the same spawn can simply be run again."""
    not_started = claude_cli.NOT_STARTED if record.codex is None else codex_cli.NOT_STARTED
    if exc.code in not_started:
        kept = _undo(outcome, record, base_oid, jobs_before, store, claude, git, home, sessions)
        if kept is not None:
            return kept
        if record.codex is not None or not exc.hint:
            return (
                "The new worktree and branch were removed again, so the same spawn can be "
                "retried once the cause is fixed."
            )
    elif record.codex is not None and not exc.hint:
        return (
            f"The worktree {record.worktree} and its record were kept. Check that process before "
            "retrying; do not start a second copy."
        )
    return None


def _undo(
    outcome: Outcome,
    record: ManagedAgent,
    base_oid: str,
    jobs_before: frozenset[str],
    store: ManagedStore,
    claude: ClaudeClient,
    git: GitControl,
    home: Path,
    sessions: CodexSessions,
) -> str | None:
    """Take back a worktree in which no agent started, if Claude Code lists no new job for it and
    it is still exactly as made: the same registered worktree, on its branch, at the base commit,
    with nothing written, nothing in progress and nobody in it. Returns what to tell the user
    when anything was kept."""
    path = record.worktree
    new = f"The new worktree {path} and branch {record.branch}"
    cleanup = f"agentview close {record.name} --repo {record.repo} --merged-into {record.base}"
    try:
        for job in claude.list_agents():  # one that has already ended counts too
            if job.job_id not in jobs_before and (
                job.name == record.name or job.cwd is None or is_within(job.cwd, path)
            ):
                return (
                    f"{new} were kept because Claude Code lists a new job, {job.job_id}, that may "
                    "be this agent. Check `claude agents` before retrying; do not start a second "
                    f"copy. If it is not running, remove them with: {cleanup}"
                )
        native_job(record, claude)  # refuses if a background job is running there
        found = occupancy(home, record, sessions())
        # The checkout last: looking for occupants takes a while, and removal deletes files.
        unused = not (found.others or found.uncertain) and _untouched(record, git, base_oid)
    except (ClaudeError, GitError, LifecycleError):
        unused = False
    if not unused:  # something (a checkout hook, another session) uses it: keep it, say so
        return (
            f"{new} were kept because it is not certain that they are unused. Remove them with: "
            f"{cleanup}"
        )
    try:
        git.remove_worktree(record.repo, path)
        outcome.completed.append("worktree_removed")
        git.delete_branch(record.repo, record.branch)
        outcome.completed.append("branch_deleted")
        store.delete(record)
    except (GitError, RecordError) as exc:
        steps = {
            "worktree_remove": "worktree_removed",
            "branch_delete": "branch_deleted",
            "record_delete": "record_deleted",
        }
        outcome.remaining = [step for step, done in steps.items() if done not in outcome.completed]
        return f"Taking the new worktree back stopped half way ({exc}). Finish with: {cleanup}"
    outcome.completed.clear()
    outcome.remaining = list(_STEPS)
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
