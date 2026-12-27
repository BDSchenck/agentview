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

import os
import shutil
import sys
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path

from agentview import lifecycle
from agentview.claude import ClaudeClient, ClaudeError, task_problem
from agentview.codex import CodexClient, is_running, open_command, remove_run
from agentview.git_control import GitControl, GitError
from agentview.history import parse_since
from agentview.lifecycle import (
    EXIT_FAILED,
    EXIT_INTERRUPTED,
    EXIT_INVALID,
    EXIT_OK,
    EXIT_REFUSED,
    EXIT_UNAVAILABLE,
    CodexSessions,
    LifecycleError,
    Outcome,
    read_codex,
)
from agentview.managed import (
    SESSION_ID,
    ManagedAgent,
    ManagedStore,
    RecordError,
    managed_directory,
    valid_name,
)
from agentview.model import AgentStatus
from agentview.paths import claude_home, exists, sanitize_display
from agentview.sources.codex import CodexReader

EXIT_NEEDS_USER, EXIT_STILL_WORKING = 5, 6
WAIT_POLL = 3.0
MAX_FAILURES = 5  # in a row, of `claude agents`, before wait gives up


def _find(store: ManagedStore, selector: str, common_dir: Path) -> ManagedAgent:
    record = store.resolve(selector, common_dir=common_dir)
    if record is None:
        raise LifecycleError(
            EXIT_REFUSED,
            "not_managed",
            f"No agent started by agentview spawn matches {selector!r} in this repository.",
        )
    return record


def _check_selector(selector: str) -> None:
    if not (valid_name(selector) or SESSION_ID.fullmatch(selector)):
        raise LifecycleError(
            EXIT_INVALID, "invalid_selector", "Give an agent's exact name or full session id."
        )


# --------------------------------------------------------------------------- send


def send(
    selector: str,
    *,
    repo: Path,
    message: str,
    store: ManagedStore,
    git: GitControl,
    codex: Callable[[], CodexClient] = lifecycle.find_codex,
    sessions: CodexSessions = read_codex,
) -> Outcome:
    outcome = Outcome("send", remaining=["message_send"])
    try:
        _send(outcome, selector, repo, message, store, git, codex, sessions)
    except (ClaudeError, GitError, RecordError) as exc:
        outcome.error = lifecycle.wrap(exc)
    except LifecycleError as exc:
        outcome.error = exc
    except KeyboardInterrupt:
        outcome.error = lifecycle.interrupted()
    return outcome


def _send(
    outcome: Outcome,
    selector: str,
    repo_arg: Path,
    message: str,
    store: ManagedStore,
    git: GitControl,
    codex: Callable[[], CodexClient],
    sessions: CodexSessions,
) -> None:
    _check_selector(selector)
    if problem := task_problem(message):
        problem = problem.replace("the task", "the message")
        raise LifecycleError(EXIT_INVALID, "invalid_message", f"Invalid message: {problem}.")
    repository = git.repository(repo_arg.absolute())
    outcome.repo = repository.main

    def refuse(code: str, why: str, hint: str | None = None) -> LifecycleError:
        return LifecycleError(
            EXIT_REFUSED, code, f"Refusing to message {record.name}: {why}.", hint
        )

    with store.lock():
        record = _find(store, selector, repository.common_dir)
        outcome.agent = record
        run = record.codex
        if run is None:
            raise refuse(
                "not_a_codex_agent",
                "it is a Claude Code agent",
                "Use Claude Code's own SendMessage tool, or open the agent: "
                f"claude attach {record.job_id or record.name}",
            )
        if record.session_id is None:
            raise refuse("never_started", "its Codex session was never confirmed to have started")
        if git.find_worktree(repository.main, record.worktree) is None:
            raise refuse("unsafe_worktree", f"its worktree {record.worktree} is gone")
        running = run.pid is not None and is_running(run.pid, run.process_start)
        reader = sessions()
        session = reader.find(record.session_id, datetime.now(timezone.utc))
        alive = session is not None and session.liveness == "alive"
        if alive and not running and session is not None and session.state != "working":
            raise refuse(
                "agent_busy", "its session is open in another Codex process", lifecycle.QUIT_CODEX
            )
        if running or alive:
            raise refuse(
                "agent_busy",
                "Codex is still running and takes no messages until it has finished",
                f"Wait for it: agentview wait {record.name} --repo {record.repo}",
            )
        if session is None or session.liveness != "dead":
            raise refuse("agent_state_unknown", "it cannot be told whether Codex has finished")
        client = codex()
        started = client.resume(
            record.session_id,
            record.worktree,
            message,
            permissions="worktree" if run.sandbox else "bypass",
        )
        record = lifecycle.codex_record(record, started)
        store.save(record)
        assert record.session_id is not None
        outcome.agent = record
        outcome.done("message_sent", "message_send")
        outcome.attach_command = " ".join(open_command(record.session_id))
        if run.run_directory is not None:
            remove_run(run.run_directory, client.runs)  # the output of the run before


def send_main(argv: list[str]) -> int:
    parser = lifecycle.Parser(
        prog="agentview send",
        allow_abbrev=False,
        description="Give a Codex agent started by agentview spawn its next message.",
    )
    parser.add_argument("name", help="the agent's exact name or full session id")
    parser.add_argument("--repo", required=True, type=Path, help="the repository")
    text = parser.add_mutually_exclusive_group(required=True)
    text.add_argument("--message", help="what to tell it")
    text.add_argument(
        "--message-file",
        metavar="PATH",
        help="read the message from a UTF-8 file, exactly as written (-: standard input)",
    )
    parser.add_argument("--json", action="store_true", help="print one JSON object")
    as_json = "--json" in argv[: argv.index("--")] if "--" in argv else "--json" in argv
    outcome = Outcome("send")
    try:
        args = parser.parse_args(argv)
    except LifecycleError as exc:
        outcome.error = exc
        lifecycle.report(outcome, as_json)
        return outcome.exit_code
    try:
        message = args.message
        if args.message_file is not None:
            message = lifecycle.read_text(args.message_file, "message")
        store = ManagedStore(managed_directory(claude_home()))
        outcome = send(args.name, repo=args.repo, message=message, store=store, git=GitControl())
    except LifecycleError as exc:
        outcome.error = exc
    except KeyboardInterrupt:
        outcome.error = lifecycle.interrupted()
    lifecycle.remember(outcome, args.name, args.repo)
    lifecycle.report(outcome, as_json)
    return outcome.exit_code


# --------------------------------------------------------------------------- wait


def _codex_standing(record: ManagedAgent, reader: CodexReader) -> tuple[int, str] | None:
    """How a Codex agent's work ended, or ``None`` while it is running."""
    run = record.codex
    assert run is not None and record.session_id is not None
    # The process first: once it is gone, the session's file is complete.
    running = run.pid is not None and is_running(run.pid, run.process_start)
    session = reader.find(record.session_id, datetime.now(timezone.utc))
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
) -> tuple[int, str] | None:
    """The same for a Claude Code agent, which can also be waiting for the user. The registry is
    fresher; Claude Code's list, which takes longer to ask for, says how the work ended."""
    from agentview.snapshot import job_outcome, session_status
    from agentview.sources.jobs import job_state
    from agentview.sources.sessions import SessionReader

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


def find_claude() -> ClaudeClient:
    found = shutil.which("claude")
    if found is None:
        raise LifecycleError(
            EXIT_UNAVAILABLE, "claude_unavailable", "The 'claude' command was not found on PATH."
        )
    return ClaudeClient(os.path.abspath(found))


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
    _check_selector(selector)
    common_dir = git.repository(repo.absolute()).common_dir
    deadline = monotonic() + timeout.total_seconds()
    reader = sessions()
    failures = 0
    while True:
        record = _find(store, selector, common_dir)  # again: send and close change it
        if record.session_id is None:
            raise LifecycleError(
                EXIT_REFUSED, "never_started", f"{record.name} was never confirmed to have started."
            )
        try:
            standing = (
                _codex_standing(record, reader)
                if record.codex is not None
                else _claude_standing(record, home, claude)
            )
            failures = 0
        except ClaudeError:
            failures += 1
            if failures >= MAX_FAILURES:
                raise
            standing = None
        if standing is not None:
            return standing[0], f"{record.name} {standing[1]}"
        left = deadline - monotonic()
        if left <= 0:
            return EXIT_STILL_WORKING, f"{record.name} is still working"
        sleep(min(WAIT_POLL, left))


def wait_main(argv: list[str]) -> int:
    parser = lifecycle.Parser(
        prog="agentview wait",
        allow_abbrev=False,
        description="Wait until an agent started by agentview spawn stops working or needs you. "
        f"Exit codes: {EXIT_OK} finished, {EXIT_FAILED} failed or stopped, {EXIT_NEEDS_USER} "
        f"needs you, {EXIT_STILL_WORKING} still working after the timeout.",
    )
    parser.add_argument("name", help="the agent's exact name or full session id")
    parser.add_argument("--repo", required=True, type=Path, help="the repository")
    parser.add_argument(
        "--timeout",
        type=parse_since,
        default=timedelta(minutes=30),
        metavar="TIME",
        help="how long to wait at most, such as 10m or 2h (default: 30m)",
    )
    try:
        args = parser.parse_args(argv)
        if not exists(args.repo):
            raise LifecycleError(EXIT_INVALID, "invalid_repo", f"{args.repo} does not exist.")
        home = claude_home()
        store = ManagedStore(managed_directory(home))
        code, said = wait(
            args.name,
            repo=args.repo,
            timeout=args.timeout,
            store=store,
            git=GitControl(),
            home=home,
        )
    except (LifecycleError, ClaudeError, GitError, RecordError) as exc:
        error = exc if isinstance(exc, LifecycleError) else lifecycle.wrap(exc)
        print(f"agentview wait: {sanitize_display(error.message)}", file=sys.stderr)
        if error.hint:
            print(f"  {sanitize_display(error.hint)}", file=sys.stderr)
        # 1 means that the agent failed, which is not what happened here.
        return EXIT_UNAVAILABLE if error.exit_code == EXIT_FAILED else error.exit_code
    except KeyboardInterrupt:
        return EXIT_INTERRUPTED
    print(sanitize_display(said), flush=True)
    return code
