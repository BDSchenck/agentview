"""The exit codes of agentview's commands, and the error that carries one."""

from __future__ import annotations

EXIT_OK, EXIT_FAILED, EXIT_INVALID, EXIT_UNAVAILABLE, EXIT_REFUSED = 0, 1, 2, 3, 4
EXIT_NEEDS_USER, EXIT_STILL_WORKING = 5, 6  # ``agentview wait`` only
EXIT_INTERRUPTED = 130


class CommandError(Exception):
    """Why a command stopped. The message and the hint are safe to show."""

    def __init__(self, exit_code: int, code: str, message: str, hint: str | None = None) -> None:
        super().__init__(message)
        self.exit_code = exit_code
        self.code = code
        self.message = message
        self.hint = hint
