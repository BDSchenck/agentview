"""What ``agentview spawn``, ``land``, ``send``, ``wait`` and ``close`` share: their result, their
refusals, and how they find an agent's record and its CLI."""

from __future__ import annotations

import os
import shutil
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Literal

from agentview.claude import ClaudeClient
from agentview.codex import CodexClient
from agentview.errors import (
    EXIT_FAILED,
    EXIT_INTERRUPTED,
    EXIT_INVALID,
    EXIT_OK,
    EXIT_REFUSED,
    EXIT_UNAVAILABLE,
    CommandError,
)
from agentview.git_control import GitControl
from agentview.managed import (
    CodexProcess,
    LockError,
    ManagedAgent,
    ManagedStore,
    RecordError,
    valid_name,
)
from agentview.paths import codex_home, sanitize_display
from agentview.sources.codex import CodexReader
from agentview.sources.sessions import UUID

Command = Literal["spawn", "land", "send", "close"]
CodexSessions = Callable[[], CodexReader]  # a fresh reader for every check
SCHEMA_VERSION = 1


class LifecycleError(CommandError):
    """One of agentview's own checks said no, as opposed to a ``git`` or ``claude`` that failed."""


def invalid(code: str, message: str, hint: str | None = None) -> LifecycleError:
    return LifecycleError(EXIT_INVALID, code, message, hint)


def refuse(code: str, message: str, hint: str | None = None) -> LifecycleError:
    return LifecycleError(EXIT_REFUSED, code, message, hint)


def record_error(exc: RecordError) -> LifecycleError:
    if isinstance(exc, LockError):
        return refuse("lifecycle_locked", str(exc))
    return LifecycleError(EXIT_FAILED, "record_failed", str(exc))


@dataclass
class Outcome:
    """What one spawn, land, send or close did. ``completed`` lists only steps verified to have
    happened."""

    command: Command
    agent: ManagedAgent | None = None
    completed: list[str] = field(default_factory=list)
    remaining: list[str] = field(default_factory=list)
    attach_command: str | None = None
    model: str | None = None  # spawn, land: as requested; None leaves the choice to its CLI
    effort: str | None = None
    # For the history only: the main checkout, and the commit started from, to land or merged.
    repo: Path | None = None
    commit: str | None = None
    error: CommandError | None = None

    @property
    def exit_code(self) -> int:
        return self.error.exit_code if self.error else EXIT_OK

    @contextmanager
    def catching(self) -> Iterator[None]:
        """Keep the reason why the work inside stopped, instead of raising it."""
        try:
            yield
        except CommandError as exc:
            self.error = exc
        except RecordError as exc:
            self.error = record_error(exc)
        except KeyboardInterrupt:
            self.error = LifecycleError(
                EXIT_INTERRUPTED,
                "interrupted",
                "Interrupted. Check the reported resources before retrying.",
            )

    def done(self, step: str, remaining: str) -> None:
        self.completed.append(step)
        if remaining in self.remaining:
            self.remaining.remove(remaining)

    def to_json(self) -> dict[str, object]:
        agent, error = self.agent, self.error
        requested = {"model": self.model, "effort": self.effort}
        return {
            "schema_version": SCHEMA_VERSION,
            "command": self.command,
            "ok": error is None,
            "agent": _agent_json(agent) if agent else None,
            "completed": list(self.completed),
            "remaining": list(self.remaining),
            "attach_command": self.attach_command,
            **{key: value for key, value in requested.items() if value is not None},
            "error": {
                "code": error.code,
                "message": sanitize_display(error.message),
                "hint": sanitize_display(error.hint) if error.hint else None,
            }
            if error
            else None,
        }


def _agent_json(agent: ManagedAgent) -> dict[str, object]:
    return {
        "provider": agent.provider,
        "session_id": agent.session_id,
        "job_id": agent.job_id,
        "name": agent.name,
        "repo": agent.repo.as_posix(),
        "worktree": agent.worktree.as_posix(),
        "branch": agent.branch,
        "base": agent.base,
        **(_codex_json(agent.codex) if agent.codex else {}),
        **({"landing": asdict(agent.landing)} if agent.landing else {}),
    }


def _codex_json(run: CodexProcess) -> dict[str, object]:
    directory = run.run_directory.as_posix() if run.run_directory else None
    return {"sandbox": run.sandbox, "pid": run.pid, "run_directory": directory}


# --------------------------------------------------------------------------- finding things


def check_selector(selector: str) -> None:
    if not (valid_name(selector) or UUID.fullmatch(selector)):
        raise invalid("invalid_selector", "Give an agent's exact name or full session id.")


def find_record(store: ManagedStore, selector: str, common_dir: Path) -> ManagedAgent:
    record = store.resolve(selector, common_dir=common_dir)
    if record is None:
        raise refuse(
            "not_managed",
            f"No agent started by agentview spawn matches {selector!r} in this repository.",
            "See the agents and their repositories with: agentview --json --brief",
        )
    return record


def check_main(git: GitControl, main: Path, base: str, prefix: str) -> None:
    """The main checkout is on ``base``, with nothing in progress."""
    if git.current_branch(main) != base:
        raise refuse(
            "unsafe_main",
            f"{prefix}: {main} is not on {base}.",
            f"Check out {base} in the main checkout first.",
        )
    if (marker := git.in_progress(main)) is not None:
        raise refuse("unsafe_main", f"{prefix}: {main} has a {marker} pending.")


def read_codex() -> CodexReader:
    return CodexReader(codex_home())


def find_claude(*, needed_for: str = "", hint: str | None = None) -> ClaudeClient:
    message = "The 'claude' command was not found on PATH." + needed_for
    return ClaudeClient(_program("claude", message, hint))


def find_codex() -> CodexClient:
    return CodexClient(_program("codex", "The 'codex' command was not found on PATH."))


def _program(name: str, missing: str, hint: str | None = None) -> str:
    """Its absolute path, so that the program checked now is the one run from a worktree later."""
    found = shutil.which(name)
    if found is None:
        raise LifecycleError(EXIT_UNAVAILABLE, f"{name}_unavailable", missing, hint)
    return os.path.abspath(found)
