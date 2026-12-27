"""The command lines of ``agentview spawn``, ``send``, ``wait`` and ``close``.

All but ``wait`` take ``--json`` and then print exactly one JSON object, and leave an entry in the
history that ``agentview log`` shows.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from agentview import history
from agentview.claude import EFFORT_LEVELS, MAX_TASK_BYTES, ClaudeClient, ClaudeError
from agentview.close import close
from agentview.followup import EXIT_NEEDS_USER, EXIT_STILL_WORKING, send, wait
from agentview.git_control import GitControl, GitError
from agentview.history import Event, parse_since
from agentview.lifecycle import (
    EXIT_FAILED,
    EXIT_INTERRUPTED,
    EXIT_INVALID,
    EXIT_OK,
    EXIT_REFUSED,
    EXIT_UNAVAILABLE,
    Command,
    LifecycleError,
    Outcome,
    find_codex,
    interrupted,
    wrap,
)
from agentview.managed import (
    ManagedStore,
    RecordError,
    managed_directory,
    valid_name,
    worker_branch,
)
from agentview.paths import claude_home, exists, sanitize_display
from agentview.sources.sessions import UUID
from agentview.spawn import spawn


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
        if session_id is None and UUID.fullmatch(selector):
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


def send_main(argv: list[str]) -> int:
    parser = Parser(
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
        report(outcome, as_json)
        return outcome.exit_code
    try:
        message = args.message
        if args.message_file is not None:
            message = read_text(args.message_file, "message")
        store = ManagedStore(managed_directory(claude_home()))
        outcome = send(args.name, repo=args.repo, message=message, store=store, git=GitControl())
    except LifecycleError as exc:
        outcome.error = exc
    except KeyboardInterrupt:
        outcome.error = interrupted()
    remember(outcome, args.name, args.repo)
    report(outcome, as_json)
    return outcome.exit_code


def wait_main(argv: list[str]) -> int:
    parser = Parser(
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
        error = exc if isinstance(exc, LifecycleError) else wrap(exc)
        print(f"agentview wait: {sanitize_display(error.message)}", file=sys.stderr)
        if error.hint:
            print(f"  {sanitize_display(error.hint)}", file=sys.stderr)
        # 1 means that the agent failed, which is not what happened here.
        return EXIT_UNAVAILABLE if error.exit_code == EXIT_FAILED else error.exit_code
    except KeyboardInterrupt:
        return EXIT_INTERRUPTED
    print(sanitize_display(said), flush=True)
    return code
