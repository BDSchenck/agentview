"""What ``agentview spawn``, ``send``, ``wait`` and ``close`` share: their result, their refusals
and exit codes, and how they find an agent's CLI."""

from __future__ import annotations

import os
import shutil
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Literal

from agentview import codex as codex_cli
from agentview.claude import ClaudeClient, ClaudeError
from agentview.codex import CodexClient
from agentview.git_control import GitControl, GitError
from agentview.managed import CodexProcess, ManagedAgent, RecordError
from agentview.paths import codex_home, sanitize_display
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


def refuse(code: str, message: str, hint: str | None = None) -> LifecycleError:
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


def codex_record(record: ManagedAgent, run: codex_cli.CodexRun) -> ManagedAgent:
    """The record of a Codex agent whose latest run is ``run``."""
    assert record.codex is not None
    process = CodexProcess(record.codex.sandbox, run.pid, run.process_start, run.directory)
    return replace(record, session_id=run.thread_id, codex=process)


def check_main(git: GitControl, main: Path, base: str, prefix: str) -> None:
    if git.current_branch(main) != base:
        raise refuse(
            "unsafe_main",
            f"{prefix}: {main} is not on {base}.",
            f"Check out {base} in the main checkout first.",
        )
    if (marker := git.in_progress(main)) is not None:
        raise refuse("unsafe_main", f"{prefix}: {main} has a {marker} pending.")


def find_codex() -> CodexClient:
    found = shutil.which("codex")
    if found is None:
        raise LifecycleError(
            EXIT_UNAVAILABLE, "codex_unavailable", "The 'codex' command was not found on PATH."
        )
    return CodexClient(os.path.abspath(found))


def find_claude() -> ClaudeClient:
    found = shutil.which("claude")
    if found is None:
        raise LifecycleError(
            EXIT_UNAVAILABLE, "claude_unavailable", "The 'claude' command was not found on PATH."
        )
    return ClaudeClient(os.path.abspath(found))
