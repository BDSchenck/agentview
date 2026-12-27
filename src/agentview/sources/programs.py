"""Asking another program for a list: a short time limit, bounded output, and never the terminal.

``sources/jobs.py`` asks ``claude`` and ``sources/github.py`` asks ``gh`` this way.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from agentview.paths import batch_file_unsafe


class ProgramError(Exception):
    """The list could not be read. The message is safe to show."""


def output_of(
    command: Sequence[str],
    *,
    env: Mapping[str, str],
    timeout: float,
    limit: int,
    cwd: Path | None = None,
) -> bytes:
    """What ``command`` prints: at most ``limit`` bytes, within ``timeout`` seconds."""
    if batch_file_unsafe(command):
        raise ProgramError("it is a batch file with an unsafe path or argument")
    try:
        # A file, not a pipe: on Windows a timed-out batch file's child could keep a pipe open,
        # and waiting for it to close would have no limit.
        with tempfile.TemporaryFile() as output:
            result = subprocess.run(
                command,
                cwd=cwd,
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.DEVNULL,
                env=env,
                timeout=timeout,
                check=False,
                start_new_session=os.name != "nt",  # it never touches the readout's terminal
            )
            output.seek(0)
            data = output.read(limit + 1)
    except subprocess.TimeoutExpired as exc:
        raise ProgramError("it took too long") from exc
    except (OSError, ValueError) as exc:
        raise ProgramError("it could not be run") from exc
    if result.returncode != 0:
        raise ProgramError(f"it ended with exit code {result.returncode}")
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
