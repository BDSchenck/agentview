"""The command lines of ``agentview spawn``, ``land``, ``send``, ``wait`` and ``close``.

All but ``wait`` take ``--json`` and then print exactly one JSON object, and leave an entry in the
history that ``agentview log`` shows.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal, NoReturn, get_args

from agentview import history
from agentview.claude import EFFORT_LEVELS, MAX_TASK_BYTES
from agentview.close import close
from agentview.errors import (
    EXIT_FAILED,
    EXIT_INTERRUPTED,
    EXIT_NEEDS_USER,
    EXIT_OK,
    EXIT_REFUSED,
    EXIT_STILL_WORKING,
    EXIT_UNAVAILABLE,
    CommandError,
)
from agentview.followup import send, wait
from agentview.git_control import GitControl
from agentview.history import Event, parse_since
from agentview.land import BRIEF_HINT, land
from agentview.lifecycle import Command, Outcome, find_claude, find_codex, invalid, record_error
from agentview.managed import (
    ManagedStore,
    RecordError,
    managed_directory,
    valid_name,
    worker_branch,
)
from agentview.manager import ASK_PERMISSIONS_ENV
from agentview.model import Weight
from agentview.paths import claude_home, exists, sanitize_display
from agentview.sources.sessions import UUID
from agentview.spawn import spawn

INSTALL = "Install Claude Code: https://docs.claude.com/en/docs/claude-code"


def main(command: Command, argv: list[str]) -> int:
    as_json = "--json" in (argv[: argv.index("--")] if "--" in argv else argv)
    outcome = Outcome(command)
    args: argparse.Namespace | None = None
    with outcome.catching():
        args = build_parser(command).parse_args(argv)
        outcome = _RUN[command](args)
    if args is not None:
        remember(outcome, args.name, args.repo)
    report(outcome, as_json)
    return outcome.exit_code


def _spawn(args: argparse.Namespace) -> Outcome:
    task = args.task if args.task_file is None else read_text(args.task_file, "task")
    for_codex = args.agent == "codex"
    claude = find_claude(
        needed_for=" agentview needs it for Codex agents too, to see who is in a worktree."
        if for_codex
        else "",
        hint=INSTALL,
    )
    if args.no_sandbox and not for_codex:
        raise invalid(
            "invalid_arguments",
            "--no-sandbox is only for --agent codex: Claude Code agents have no sandbox.",
        )
    return spawn(
        args.name,
        repo=args.repo,
        base=args.base,
        task=task,
        store=_store(),
        claude=claude,
        git=GitControl(),
        home=claude_home(),
        ask_permissions=args.ask_permissions or _manager_asks(),
        model=args.model,
        effort=args.effort,
        codex=find_codex() if for_codex else None,
        sandbox=not args.no_sandbox,
    )


def _manager_asks() -> bool:
    """A manager started with --ask-permissions makes its workers ask as well."""
    return os.environ.get(ASK_PERMISSIONS_ENV) == "1"


def _land(args: argparse.Namespace) -> Outcome:
    try:
        brief = read_text(args.brief_file, "brief")
    except CommandError as exc:
        exc.hint = BRIEF_HINT
        raise
    return land(
        args.name,
        repo=args.repo,
        brief=brief,
        weight=args.weight,
        store=_store(),
        claude=find_claude(hint=INSTALL),
        git=GitControl(),
        home=claude_home(),
        ask_permissions=_manager_asks(),
        model=args.model,
        effort=args.effort,
    )


def _send(args: argparse.Namespace) -> Outcome:
    message = args.message
    if args.message_file is not None:
        message = read_text(args.message_file, "message")
    return send(args.name, repo=args.repo, message=message, store=_store(), git=GitControl())


def _close(args: argparse.Namespace) -> Outcome:
    return close(
        args.name,
        repo=args.repo,
        merged_into=args.merged_into,
        claude=find_claude(hint=INSTALL),
        store=_store(),
        git=GitControl(),
        home=claude_home(),
    )


_RUN = {"spawn": _spawn, "land": _land, "send": _send, "close": _close}


def _store() -> ManagedStore:
    return ManagedStore(managed_directory(claude_home()))


def wait_main(argv: list[str]) -> int:
    try:
        args = build_parser("wait").parse_args(argv)
        if not exists(args.repo):
            raise invalid("invalid_repo", f"{args.repo} does not exist.")
        code, said = wait(
            args.name,
            repo=args.repo,
            timeout=args.timeout,
            store=_store(),
            git=GitControl(),
            home=claude_home(),
        )
    except (CommandError, RecordError) as exc:
        error = record_error(exc) if isinstance(exc, RecordError) else exc
        _print_error("wait", error)
        # 1 means that the agent failed, which is not what happened here.
        return EXIT_UNAVAILABLE if error.exit_code == EXIT_FAILED else error.exit_code
    except KeyboardInterrupt:
        return EXIT_INTERRUPTED
    print(sanitize_display(said), flush=True)
    return code


# --------------------------------------------------------------------------- arguments


class Parser(argparse.ArgumentParser):
    """Raise instead of printing and exiting, so --json can report errors as JSON."""

    def error(self, message: str) -> NoReturn:
        raise invalid("invalid_arguments", message)


_DESCRIPTIONS = {
    "spawn": "Start a background agent in a new worktree of its own.",
    "land": "Start a Claude Code agent, land-NAME, that reviews an agent's finished work and takes it "
    "through a pull request on GitHub. This uses the network, through git and gh.",
    "send": "Give a Codex agent started by agentview spawn its next message.",
    "wait": "Wait until an agent started by agentview spawn stops working or needs you. "
    f"Exit codes: {EXIT_OK} finished, {EXIT_FAILED} failed or stopped, {EXIT_NEEDS_USER} "
    f"needs you, {EXIT_STILL_WORKING} still working after the timeout.",
    "close": "Stop an agent started by agentview spawn and remove its merged worktree.",
}


def build_parser(command: Command | Literal["wait"]) -> Parser:
    parser = Parser(
        prog=f"agentview {command}", allow_abbrev=False, description=_DESCRIPTIONS[command]
    )
    if command == "spawn":
        parser.add_argument(
            "--agent",
            choices=("claude", "codex"),
            default="claude",
            help="whose agent: Claude Code (default) or the OpenAI Codex CLI",
        )
        parser.add_argument("name", help="agent name: lowercase letters, digits and hyphens")
    else:
        parser.add_argument("name", help="the agent's exact name or full session id")
    parser.add_argument("--repo", required=True, type=Path, help="the repository")
    if command == "spawn":
        _add_spawn_options(parser)
    elif command == "land":
        parser.add_argument(
            "--brief-file",
            required=True,
            metavar="PATH",
            help="what was asked for and what shows that it is done (-: standard input)",
        )
        parser.add_argument(
            "--weight",
            required=True,
            choices=get_args(Weight),
            help="what a mistake would cost; a risky change is merged only by you or with your OK",
        )
        _add_model_options(parser)
    elif command == "send":
        text = parser.add_mutually_exclusive_group(required=True)
        text.add_argument("--message", help="what to tell it")
        text.add_argument(
            "--message-file",
            metavar="PATH",
            help="read the message from a UTF-8 file, exactly as written (-: standard input)",
        )
    elif command == "wait":
        parser.add_argument(
            "--timeout",
            type=parse_since,
            default=timedelta(minutes=30),
            metavar="TIME",
            help="how long to wait at most, such as 10m or 2h (default: 30m)",
        )
    else:
        parser.add_argument(
            "--merged-into", required=True, help="the branch its work was merged into"
        )
    if command != "wait":
        parser.add_argument("--json", action="store_true", help="print one JSON object")
    return parser


def _add_spawn_options(parser: Parser) -> None:
    parser.add_argument("--base", required=True, help="the local branch to start from")
    task = parser.add_mutually_exclusive_group(required=True)
    task.add_argument("--task", help="what the agent should do")
    task.add_argument(
        "--task-file",
        metavar="PATH",
        help="read the task from a UTF-8 file instead, exactly as written (-: standard input)",
    )
    _add_model_options(parser, "; Codex also takes none, minimal and ultra")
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


def _add_model_options(parser: Parser, more: str = "") -> None:
    default = "(default: its CLI's own choice)"
    parser.add_argument("--model", metavar="NAME", help=f"the agent's model {default}")
    parser.add_argument(
        "--effort", metavar="LEVEL", help=f"{', '.join(EFFORT_LEVELS)}{more} {default}"
    )


def read_text(source: str, what: str) -> str:
    """The task, message or brief in the file ``source`` (``-``: standard input), byte for byte."""
    code = f"invalid_{what}"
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
        raise invalid(code, f"Could not read the {what} from {where}: {reason}.") from exc
    if len(data) == limit:
        raise invalid(code, f"Invalid {what}: the {what} is longer than {MAX_TASK_BYTES} bytes.")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise invalid(code, f"The {what} in {where} is not valid UTF-8.") from exc


# --------------------------------------------------------------------------- results


def remember(outcome: Outcome, selector: str, repo: Path) -> None:
    """Add what happened to the history. Never fails: the work itself is already done.

    Arguments are kept only once checked: a misquoted command can put its task anywhere."""
    try:
        agent, error = outcome.agent, outcome.error
        name = agent.name if agent else selector if valid_name(selector) else None
        session_id = agent.session_id if agent else None
        if session_id is None and UUID.fullmatch(selector):
            session_id = selector
        where = outcome.repo or (repo.absolute() if exists(repo) else None)
        result = "done"
        if error is not None:
            result = "refused" if error.exit_code == EXIT_REFUSED else "failed"
        event = Event(
            time=datetime.now(timezone.utc),
            command=outcome.command,
            result=result,
            code=error.code if error else None,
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
    agent, error = outcome.agent, outcome.error
    if as_json:
        print(json.dumps(outcome.to_json()), flush=True)
    elif error is not None:
        _print_error(outcome.command, error)
        if outcome.completed:
            print(f"  Done before stopping: {', '.join(outcome.completed)}.", file=sys.stderr)
    elif agent is not None and outcome.command in ("spawn", "land"):
        where = sanitize_display(str(agent.worktree))
        print(f"Started {agent.name} in {where} on {agent.branch}.")
        if agent.codex is not None:
            print(f"Wait for it with: agentview wait {agent.name} --repo {agent.repo}")
            print(f"Open it once it has finished with: {outcome.attach_command}")
        else:
            print(f"Attach with: {outcome.attach_command}")
    elif agent is not None and outcome.command == "send":
        print(f"Sent the message to {agent.name}, which is working again.")
    elif agent is not None:
        print(f"Closed {agent.name}. Its worktree and branch were removed.")


def _print_error(command: str, error: CommandError) -> None:
    print(f"agentview {command}: {sanitize_display(error.message)}", file=sys.stderr)
    if error.hint:
        print(f"  {sanitize_display(error.hint)}", file=sys.stderr)
