"""``agentview land``: hand a finished change to a new agent that reviews it and gets it merged.

Starts the Claude Code agent ``land-NAME`` through :func:`~agentview.spawn.spawn`, in a worktree of
its own, once the builder has stopped and committed everything. What it does then is up to its
instructions, the packaged ``GITMANAGER.md``: agentview itself reviews, pushes and merges nothing.

The task tells the agent to read the instructions and the brief, which are files.
``--append-system-prompt-file`` is not used, because ``claude --help`` does not say that ``--bg``
passes it on.
"""

from __future__ import annotations

from pathlib import Path

from agentview.claude import ClaudeClient
from agentview.errors import EXIT_NEEDS_USER
from agentview.followup import standing
from agentview.git_control import GitControl
from agentview.lifecycle import (
    CodexSessions,
    LifecycleError,
    Outcome,
    check_selector,
    find_record,
    invalid,
    read_codex,
    refuse,
)
from agentview.managed import Landing, ManagedAgent, ManagedStore, land_name
from agentview.model import Weight
from agentview.occupancy import claude_occupancy, codex_occupants
from agentview.spawn import spawn

INSTRUCTIONS = Path(__file__).with_name("GITMANAGER.md")
BRIEF_HINT = (
    "Write down what was asked for, what is not included and what shows that it is done, and give "
    "that file with --brief-file: the change is judged against it."
)


def land(
    selector: str,
    *,
    repo: Path,
    brief: str,
    weight: Weight,
    store: ManagedStore,
    claude: ClaudeClient,
    git: GitControl,
    home: Path,
    ask_permissions: bool = False,
    model: str | None = None,
    effort: str | None = None,
    sessions: CodexSessions = read_codex,
) -> Outcome:
    outcome = Outcome("land")
    with outcome.catching():
        check_selector(selector)
        if not brief.strip():
            raise invalid("invalid_brief", "The brief is empty.", BRIEF_HINT)
        repository = git.repository(repo.absolute())
        main = outcome.repo = repository.main
        builder = find_record(store, selector, repository.common_dir)
        name = land_name(builder.name)
        _check_not_landing(builder, name, store)
        _check_stopped(builder, claude, home, sessions)
        commit = _check_committed(builder, main, git)
        outcome = spawn(
            name,
            repo=main,
            base=builder.base,
            task=_task(builder, commit, weight, store.brief_for(repository.common_dir, name)),
            store=store,
            claude=claude,
            git=git,
            home=home,
            ask_permissions=ask_permissions,
            model=model,
            effort=effort,
            landing=Landing(builder.name, weight),
            brief=brief,
            sessions=sessions,
        )
        outcome.command, outcome.commit = "land", commit
    return outcome


def _task(builder: ManagedAgent, commit: str, weight: Weight, brief: Path) -> str:
    """One line without quotes: Claude Code can be a batch file on Windows (see ``paths.py``)."""
    kind = "Claude Code" if builder.codex is None else "Codex"
    return (
        f"Land the change of the agent {builder.name}. Your instructions are in {INSTRUCTIONS} - "
        f"read that whole file first, then follow it. Weight: {weight}; brief: {brief}; "
        f"builder: {builder.name}, a {kind} agent; branch: {builder.branch}; commit: {commit}; "
        f"base: {builder.base}; main checkout: {builder.repo}"
    )


# --------------------------------------------------------------------------- refusals


def _refuse(builder: ManagedAgent, code: str, why: str, hint: str) -> LifecycleError:
    return refuse(code, f"Refusing to land {builder.name}: {why}", hint)


def _wait_command(name: str, repo: Path) -> str:
    return f"agentview wait {name} --repo {repo}"


def _check_not_landing(builder: ManagedAgent, name: str, store: ManagedStore) -> None:
    if builder.landing is not None:
        raise _refuse(
            builder,
            "is_land_agent",
            f"it is itself landing the work of {builder.landing.builder}.",
            f"Wait for it with: {_wait_command(builder.name, builder.repo)}",
        )
    if store.resolve(name, common_dir=builder.common_dir) is not None:
        raise _refuse(
            builder,
            "already_landing",
            f"there is an agent {name} already.",
            f"Wait for it ({_wait_command(name, builder.repo)}), or close it to start again "
            f"(agentview close {name} --repo {builder.repo} --merged-into {builder.base}).",
        )


def _check_stopped(
    builder: ManagedAgent, claude: ClaudeClient, home: Path, sessions: CodexSessions
) -> None:
    """It is not working and not waiting for the user. That its work is right is for the review."""
    if builder.session_id is None:
        raise _refuse(
            builder,
            "never_started",
            "it was never confirmed to have started.",
            "Check `claude agents` and the readout.",
        )
    waiting = f"Wait for it with: {_wait_command(builder.name, builder.repo)}"
    at = standing(builder, home=home, claude=lambda: claude, reader=sessions())
    if at is None:
        raise _refuse(builder, "agent_busy", "it is still working.", waiting)
    if at[0] == EXIT_NEEDS_USER:
        hint = f"Answer it with: claude attach {builder.job_id}"
        raise _refuse(builder, "agent_waiting", "it needs the user.", hint)
    if claude_occupancy(home, builder).children:
        raise _refuse(builder, "active_subagents", "it has running subagents.", waiting)
    others, uncertain = codex_occupants(builder, sessions())  # its own subagents among them
    if others or uncertain:
        why = f"{others[0]} is running in its worktree." if others else f"{uncertain}."
        raise _refuse(builder, "active_subagents", why, "Try again once that session has ended.")


def _check_committed(builder: ManagedAgent, main: Path, git: GitControl) -> str:
    """Everything it did is on its branch, which has something to land. Returns the commit."""
    path, branch = builder.worktree, builder.branch
    entry, commit = git.find_worktree(main, path), git.branch_tip(main, branch)
    if entry is None or entry.prunable or entry.branch != branch or commit is None:
        raise _refuse(
            builder,
            "unsafe_worktree",
            f"its worktree {path} is gone or not on {branch}.",
            f"Its work must be committed on {branch}, checked out there.",
        )
    if git.in_progress(path) is not None or not git.is_clean(path) or git.hidden_changes(path):
        raise _refuse(
            builder,
            "dirty_worktree",
            f"there is uncommitted work in {path}.",
            "Have it commit what belongs to the change and remove the rest.",
        )
    base_tip = git.branch_tip(main, builder.base)
    if base_tip is not None and git.is_ancestor(main, commit, base_tip):
        raise _refuse(
            builder,
            "nothing_to_land",
            f"{branch} has no commits that {builder.base} does not have.",
            "There is nothing to review. If its work is merged already, close it.",
        )
    return commit
