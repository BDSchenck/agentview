"""``agentview send`` and ``agentview wait``: working with an agent after it was started.

send
    Gives a Codex agent its next message, once it is idle: ``codex exec resume`` in the same
    worktree and with the same sandbox choice. Claude Code agents have ``SendMessage`` for this.

wait
    Returns when an agent of either kind stops working or needs the user, with one line that says
    which and an exit code. It only reads. Made to be run in the background, so that its end
    tells whoever started it.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path

from agentview.claude import ClaudeClient, ClaudeError, task_problem
from agentview.codex import QUIT_FIRST, CodexClient, latest_run, open_command, remove_run, with_run
from agentview.errors import EXIT_FAILED, EXIT_NEEDS_USER, EXIT_OK, EXIT_STILL_WORKING
from agentview.git_control import GitControl
from agentview.lifecycle import (
    CodexSessions,
    LifecycleError,
    Outcome,
    check_selector,
    find_claude,
    find_codex,
    find_record,
    invalid,
    read_codex,
    refuse,
)
from agentview.managed import ManagedAgent, ManagedStore
from agentview.model import AgentStatus
from agentview.snapshot import job_outcome, session_status
from agentview.sources.codex import CodexReader
from agentview.sources.jobs import job_state
from agentview.sources.sessions import SessionReader

WAIT_POLL = 3.0
MAX_FAILURES = 5  # in a row, of `claude agents`, before wait gives up


# --------------------------------------------------------------------------- send


def send(
    selector: str,
    *,
    repo: Path,
    message: str,
    store: ManagedStore,
    git: GitControl,
    codex: Callable[[], CodexClient] = find_codex,
    sessions: CodexSessions = read_codex,
) -> Outcome:
    outcome = Outcome("send", remaining=["message_send"])
    with outcome.catching():
        check_selector(selector)
        if problem := task_problem(message):
            problem = problem.replace("the task", "the message")
            raise invalid("invalid_message", f"Invalid message: {problem}.")
        repository = git.repository(repo.absolute())
        outcome.repo = repository.main
        with store.lock():
            record = outcome.agent = find_record(store, selector, repository.common_dir)
            _check_can_continue(record, repository.main, git, sessions)
            assert record.codex is not None and record.session_id is not None
            client = codex()
            run = client.resume(
                record.session_id,
                record.worktree,
                message,
                permissions="worktree" if record.codex.sandbox else "bypass",
            )
            outcome.agent = with_run(record, run)
            store.save(outcome.agent)
            outcome.done("message_sent", "message_send")
            outcome.attach_command = " ".join(open_command(run.thread_id))
            if record.codex.run_directory is not None:  # the output of the run before
                remove_run(record.codex.run_directory, client.runs)
    return outcome


def _check_can_continue(
    record: ManagedAgent, main: Path, git: GitControl, sessions: CodexSessions
) -> None:
    """It is a Codex agent, still has its worktree, and nothing has its session."""

    def refusing(code: str, why: str, hint: str | None = None) -> LifecycleError:
        return refuse(code, f"Refusing to message {record.name}: {why}.", hint)

    if record.codex is None:
        raise refusing(
            "not_a_codex_agent",
            "it is a Claude Code agent",
            "Use Claude Code's own SendMessage tool, or open the agent: "
            f"claude attach {record.job_id or record.name}",
        )
    if record.session_id is None:
        raise refusing("never_started", "its Codex session was never confirmed to have started")
    if git.find_worktree(main, record.worktree) is None:
        raise refusing("unsafe_worktree", f"its worktree {record.worktree} is gone")
    running, session = latest_run(record, sessions())
    alive = session is not None and session.liveness == "alive"
    if alive and not running and session is not None and session.state != "working":
        raise refusing("agent_busy", "its session is open in another Codex process", QUIT_FIRST)
    if running or alive:
        raise refusing(
            "agent_busy",
            "Codex is still running and takes no messages until it has finished",
            f"Wait for it: agentview wait {record.name} --repo {record.repo}",
        )
    if session is None or session.liveness != "dead":
        raise refusing("agent_state_unknown", "it cannot be told whether Codex has finished")


# --------------------------------------------------------------------------- wait

Standing = tuple[int, str]  # the exit code, and what to say after the agent's name


def wait(
    selector: str,
    *,
    repo: Path,
    timeout: timedelta,
    store: ManagedStore,
    git: GitControl,
    home: Path,
    claude: Callable[[], ClaudeClient] = find_claude,
    sessions: CodexSessions = read_codex,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[int, str]:
    """The exit code and what to say. Raises when the agent cannot be found or watched."""
    check_selector(selector)
    common_dir = git.repository(repo.absolute()).common_dir
    deadline = monotonic() + timeout.total_seconds()
    reader = sessions()
    failures = 0
    while True:
        record = find_record(store, selector, common_dir)  # again: send and close change it
        if record.session_id is None:
            raise refuse("never_started", f"{record.name} was never confirmed to have started.")
        try:
            at = standing(record, home=home, claude=claude, reader=reader)
            failures = 0
        except ClaudeError:
            failures += 1
            if failures >= MAX_FAILURES:
                raise
            at = None
        if at is not None:
            return at[0], f"{record.name} {at[1]}{_not_landed(record, store)}"
        left = deadline - monotonic()
        if left <= 0:
            return EXIT_STILL_WORKING, f"{record.name} is still working"
        sleep(min(WAIT_POLL, left))


def _not_landed(record: ManagedAgent, store: ManagedStore) -> str:
    """A land agent also stops when it waits for the user, or gives up: its work is done only when
    it has closed the builder."""
    if record.landing is None:
        return ""
    builder = store.resolve(record.landing.builder, common_dir=record.common_dir)
    return f", but {builder.name} is not closed: read what it reported" if builder else ""


def standing(
    record: ManagedAgent,
    *,
    home: Path,
    claude: Callable[[], ClaudeClient],
    reader: CodexReader,
) -> Standing | None:
    """Where an agent that was started stands, or ``None`` while it is working."""
    if record.codex is not None:
        return _codex_standing(record, reader)
    return _claude_standing(record, home, claude)


def _codex_standing(record: ManagedAgent, reader: CodexReader) -> Standing | None:
    """How a Codex agent's work ended, or ``None`` while it is running."""
    running, session = latest_run(record, reader)
    if running or (session is not None and session.state == "working"):
        return None
    if session is None or session.state == "unknown":
        return EXIT_FAILED, "ended, but its Codex session does not say how"
    if session.state == "finished":
        return EXIT_OK, "finished"
    if session.state == "stopped":
        return EXIT_FAILED, "was stopped in the middle of its work"
    return EXIT_FAILED, f"failed: {session.error or 'no reason given'}"


def _claude_standing(
    record: ManagedAgent, home: Path, claude: Callable[[], ClaudeClient]
) -> Standing | None:
    """The same for a Claude Code agent, which can also be waiting for the user. The registry is
    fresher; Claude Code's list, which takes longer to ask for, says how the work ended."""
    records, _ = SessionReader(home).read_all()
    live = {
        session_status(r)
        for r in records
        if r.session_id == record.session_id and r.liveness != "dead"
    }
    needs_user = EXIT_NEEDS_USER, f"needs the user: claude attach {record.job_id}"
    if "busy" in live:
        return None
    if "waiting" in live:
        return needs_user
    assert record.job_id is not None
    job = claude().find(record.job_id)
    if job is None:
        return EXIT_FAILED, "is no longer in Claude Code's list of agents"
    status: AgentStatus = "idle" if "idle" in live else "unknown" if live else "dead"
    outcome = job_outcome(status, job_state(job.state), None)
    if outcome == "needs_you":
        return needs_user
    if outcome == "finished":
        return EXIT_OK, "finished"
    if outcome == "failed":
        return EXIT_FAILED, "failed"
    if outcome == "stopped":
        return EXIT_FAILED, "was stopped"
    if outcome == "working" and not job.running and not live:
        return EXIT_FAILED, "is no longer running, though its work had not ended"
    return None
