"""Asking another program for a list: a short time limit, bounded output, and never the terminal.

``sources/jobs.py`` asks ``claude`` and ``sources/github.py`` asks ``gh`` this way.
"""

from __future__ import annotations

import atexit
import json
import os
import subprocess
import tempfile
import threading
from collections.abc import Mapping, Sequence
from typing import Any

from agentview.paths import batch_file_unsafe


class ProgramError(Exception):
    """The list could not be read. The message is safe to show."""


_running: set[subprocess.Popen[bytes]] = set()
_starting = threading.Lock()
_ending = False


@atexit.register
def _end_running() -> None:
    """These run in threads that nobody waits for: one that hangs must not outlive agentview."""
    global _ending
    with _starting:
        _ending = True
        for process in _running:
            process.kill()


def output_of(
    command: Sequence[str],
    *,
    env: Mapping[str, str],
    timeout: float,
    limit: int,
    own_session: bool = True,
) -> bytes:
    """What ``command`` prints: at most ``limit`` bytes, within ``timeout`` seconds. In a session of
    its own it cannot touch the readout's terminal, but does not end with that terminal either."""
    if batch_file_unsafe(command):
        raise ProgramError("it is a batch file with an unsafe path or argument")
    try:
        # A file, not a pipe: on Windows a timed-out batch file's child could keep a pipe open,
        # and waiting for it to close would have no limit.
        with tempfile.TemporaryFile() as output:
            with _starting:
                if _ending:
                    raise ProgramError("agentview is ending")
                process = subprocess.Popen(
                    command,
                    stdin=subprocess.DEVNULL,
                    stdout=output,
                    stderr=subprocess.DEVNULL,
                    env=env,
                    start_new_session=own_session and os.name != "nt",
                )
                _running.add(process)
            try:
                code = process.wait(timeout)
            finally:
                process.kill()  # nothing, unless it is still running
                process.wait()
                with _starting:
                    _running.discard(process)
            output.seek(0)
            data = output.read(limit + 1)
    except subprocess.TimeoutExpired as exc:
        raise ProgramError("it took too long") from exc
    except (OSError, ValueError) as exc:
        raise ProgramError("it could not be run") from exc
    if code != 0:
        raise ProgramError(f"it ended with exit code {code}")
    if len(data) > limit:
        raise ProgramError("its output is too large")
    return data


def json_list(data: bytes) -> list[Any]:
    try:
        rows = json.loads(data.decode("utf-8"))
    except (ValueError, RecursionError) as exc:
        raise ProgramError("its output is not JSON") from exc
    if not isinstance(rows, list):
        raise ProgramError("its output is not a list")
    return rows
