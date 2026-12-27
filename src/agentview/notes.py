"""agentmanager's notes, ``~/.agentview/now.md``, and the two hooks that keep them in view.

``agentview manager`` gives its own Claude Code session these hooks by ``--settings``. Claude Code runs
this file by its path, in Python's isolated mode, so that nothing in the folder agentmanager works in
can take the place of a module. It therefore uses only the standard library.

- ``start`` (SessionStart) prints one line and the notes; what it prints becomes context.
- ``compact`` (PreCompact) prints what the summary has to keep.

agentmanager writes the notes. agentview only reads them, and makes the file private.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from stat import S_IMODE, S_ISREG

MAX_BYTES = 6 * 1024  # Claude Code would cut more than 10,000 characters short
RECONCILE = "Reconcile before acting; these notes may be stale."
ELSEWHERE = (
    "Look in ~/.agentview/briefs/, `agentview --json --brief`, `agentview log` and the pull "
    "requests instead."
)
COMPACT = (
    "Keep, for each repository: the user's own words, corrections, decisions and permissions that "
    "are not in a file yet, open promises, and interrupted actions. Say what is uncertain."
)


def notes_file() -> Path:
    return Path.home() / ".agentview" / "now.md"


def read() -> str:
    """The notes, or nothing if there are none. Raises an error with a reason that quotes none of
    them when they cannot be used."""
    # As with other files: never through a link, and never waiting for a pipe in its place.
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        handle = os.open(notes_file(), flags | getattr(os, "O_BINARY", 0))
    except FileNotFoundError:
        return ""
    try:
        mode = os.fstat(handle).st_mode
        if not S_ISREG(mode):
            raise ValueError("it is not a regular file")
        if os.name == "posix" and S_IMODE(mode) != 0o600:
            os.fchmod(handle, 0o600)
        data = os.read(handle, MAX_BYTES + 1)
    finally:
        os.close(handle)
    if len(data) > MAX_BYTES:
        raise ValueError(f"it is over {MAX_BYTES // 1024} KiB")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError("it is not UTF-8 text") from None
    return text if text.strip() else ""


def has_open_work() -> bool:
    """Whether there are notes to go on with. Those that cannot be used count too: the hook tells
    agentmanager where else to look."""
    try:
        return read() != ""
    except (OSError, ValueError, RuntimeError):  # the last one: there is no home directory
        return True


def at_start() -> str:
    """What the session gets when it starts, resumes, or has been cleared or compacted."""
    try:
        text = read()
    except Exception as exc:  # a hook must not fail, so it says what is wrong
        reason = getattr(exc, "strerror", None) or exc
        return f"~/.agentview/now.md is left out: {reason}. {ELSEWHERE}\n"
    return f"{RECONCILE}\n{text}" if text else ""


if __name__ == "__main__":
    printed = at_start() if sys.argv[1:] == ["start"] else COMPACT
    sys.stdout.buffer.write(printed.encode("utf-8"))
