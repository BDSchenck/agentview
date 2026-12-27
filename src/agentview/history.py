"""``agentview log``, and the history it shows: what spawn, land, send and close did.

One JSON line per command, under ``~/.agentview/history/<claude-home digest>.jsonl``: names,
the repository, branches, ids, times, commit ids and result codes. Never the task, a message or
anything else in free text, since those can quote the task.

The file is a convenience, never evidence: ``close`` does not read it. Writing it is best effort,
and reading it skips whatever is not a valid entry. When it reaches its size limit it becomes
``.jsonl.1``, replacing the one before, so at most two files of that size are kept.
"""

from __future__ import annotations

import argparse
import dataclasses
import io
import json
import os
import re
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from agentview.managed import managed_directory
from agentview.model import utc_stamp
from agentview.paths import claude_home, sanitize_display

SCHEMA_VERSION = 1
MAX_FILE_BYTES = 512 * 1024  # over a thousand entries
LOCK_WAIT = 1.0
_TIME = "%Y-%m-%dT%H:%M:%S.%fZ"
_SINCE = re.compile(r"([1-9][0-9]{0,3})([mhdw])")
_UNITS = {"m": "minutes", "h": "hours", "d": "days", "w": "weeks"}
COMMANDS = {  # what each did, and how it says which commit that was about
    "spawn": ("started", "from"),
    "land": ("started", "to land"),
    "send": ("sent a message to", "at"),
    "close": ("closed", "merged at"),
}
_TEXTS = ("code", "name", "repo", "branch", "base", "session_id", "job_id", "commit")


@dataclass(frozen=True, slots=True)
class Event:
    """One finished ``spawn``, ``land``, ``send`` or ``close``. ``None`` means not known when it
    ended."""

    time: datetime
    command: str  # as in ``COMMANDS``
    result: str  # "done", "refused" or "failed"
    code: str | None  # the error code, unless done
    name: str | None
    repo: str | None
    branch: str | None
    base: str | None
    session_id: str | None
    job_id: str | None
    # spawn: what the branch started from; land: what is to land; close: the merged branch's tip
    commit: str | None
    completed: tuple[str, ...]  # as in the command's own result

    def to_json(self) -> dict[str, Any]:
        fields = {f.name: getattr(self, f.name) for f in dataclasses.fields(self)}
        return {**fields, "time": utc_stamp(self.time), "completed": list(self.completed)}


def history_file(claude_home: Path) -> Path:
    """The history for agents of this Claude home, named like the directory of their records."""
    records = managed_directory(claude_home)
    return records.parent.parent / "history" / f"{records.name}.jsonl"


# --------------------------------------------------------------------------- writing


def append(path: Path, event: Event, *, max_bytes: int = MAX_FILE_BYTES) -> None:
    """Add one entry. Raises ``OSError`` when it cannot; the caller decides that it may not."""
    line = json.dumps({"schema_version": SCHEMA_VERSION, **event.to_json()}).encode("ascii") + b"\n"
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with _lock(path.with_name(path.name + ".lock")) as locked:
        # Only the holder of the lock may rotate: two at once would discard the older file.
        if locked and _size(path) + len(line) > max_bytes:
            try:
                os.replace(path, _older(path))
            except OSError:
                pass  # on Windows, while someone reads it: next time
        flags = os.O_RDWR | os.O_CREAT | os.O_APPEND | getattr(os, "O_BINARY", 0)
        handle = os.open(path, flags, 0o600)
        try:
            if os.lseek(handle, 0, os.SEEK_END) > 0:
                os.lseek(handle, -1, os.SEEK_END)
                if os.read(handle, 1) != b"\n":  # a write that was cut short spoils only itself
                    line = b"\n" + line
            os.write(handle, line)  # one write, so that entries stay whole even without the lock
        finally:
            os.close(handle)


def _older(path: Path) -> Path:
    return path.with_name(path.name + ".1")


def _size(path: Path) -> int:
    try:
        return path.stat().st_size
    except FileNotFoundError:
        return 0


@contextmanager
def _lock(path: Path) -> Iterator[bool]:
    """Hold an operating-system lock, which a crash cannot leave behind. Yields False when it is
    still taken after ``LOCK_WAIT`` seconds."""
    handle = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        deadline = time.monotonic() + LOCK_WAIT
        while not (locked := _try_lock(handle)) and time.monotonic() < deadline:
            time.sleep(0.02)
        yield locked
    finally:
        os.close(handle)  # releases it


def _try_lock(handle: int) -> bool:
    try:
        if sys.platform == "win32":
            import msvcrt

            msvcrt.locking(handle, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


# --------------------------------------------------------------------------- reading


def read(path: Path) -> tuple[list[Event], int]:
    """Every entry, oldest first, and how many lines were not one. Raises ``OSError`` when a file
    exists but cannot be read."""
    # The current file first: if it is rotated meanwhile it is seen twice, not missed.
    blocks: list[bytes] = []
    seen: set[tuple[int, int]] = set()
    for file in (path, _older(path)):
        try:
            with file.open("rb") as fh:
                info = os.fstat(fh.fileno())
                if (info.st_dev, info.st_ino) in seen:
                    continue
                seen.add((info.st_dev, info.st_ino))
                blocks.insert(0, fh.read(4 * MAX_FILE_BYTES))
        except FileNotFoundError:
            continue
    events: list[Event] = []
    skipped = 0
    for line in (line for block in blocks for line in block.split(b"\n") if line.strip()):
        event = _parse(line)
        if event is None:
            skipped += 1
        else:
            events.append(event)
    return sorted(events, key=lambda e: e.time), skipped


def _parse(line: bytes) -> Event | None:
    try:
        data = json.loads(line.decode("utf-8"))
        if not isinstance(data, dict) or data["schema_version"] != SCHEMA_VERSION:
            return None
        texts = {key: data[key] for key in _TEXTS}
        completed = data["completed"]
        if (
            data["command"] not in COMMANDS
            or data["result"] not in ("done", "refused", "failed")
            or not all(value is None or isinstance(value, str) for value in texts.values())
            or not isinstance(completed, list)
            or not all(isinstance(step, str) for step in completed)
        ):
            return None
        return Event(
            time=datetime.strptime(data["time"], _TIME).replace(tzinfo=timezone.utc),
            command=data["command"],
            result=data["result"],
            completed=tuple(completed),
            **texts,
        )
    except (ValueError, KeyError, TypeError, RecursionError):
        return None


# --------------------------------------------------------------------------- agentview log


def parse_since(value: str) -> timedelta:
    """``--since``: a number of minutes, hours, days or weeks, such as ``12h``."""
    match = _SINCE.fullmatch(value.strip())
    if match is None:
        raise argparse.ArgumentTypeError("use a number and m, h, d or w, such as 30m, 12h or 2d")
    return timedelta(**{_UNITS[match[2]]: int(match[1])})


def _describe(event: Event) -> str:
    """One line for a person, in local time."""
    did, said = COMMANDS[event.command]
    what = did if event.result == "done" else f"{event.command} {event.result}"
    parts = [event.name or event.session_id or "(no valid name)"]
    if event.repo:
        parts.append(f"in {event.repo.rstrip('/').rpartition('/')[2] or event.repo}")
    if event.code:
        parts.append(f"({event.code})")
    if event.result == "done" and event.commit:
        parts.append(f"{said} {event.commit[:9]}")
    if event.result == "done" and event.command in ("spawn", "land"):
        if event.job_id:
            parts.append(f"job {event.job_id}")
        elif event.session_id:  # only Claude Code has jobs
            parts.append(f"Codex session {event.session_id}")
    if event.result != "done" and event.completed:
        parts.append(f"after {', '.join(event.completed)}")
    when = event.time.astimezone().strftime("%Y-%m-%d %H:%M")
    return sanitize_display(f"{when} {what}: {' '.join(parts)}")


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="agentview log",
        description="Show what agentview spawn, land, send and close did on this machine, oldest "
        "first.",
    )
    parser.add_argument(
        "--since", type=parse_since, metavar="TIME", help="only the last 30m, 12h, 2d or 1w"
    )
    parser.add_argument("--json", action="store_true", help="print one JSON object")
    args = parser.parse_args(argv)
    since = datetime.now(timezone.utc) - args.since if args.since is not None else None
    path = history_file(claude_home())
    try:
        events, skipped = read(path)
    except OSError as exc:
        reason = sanitize_display(f"could not read {path}: {exc.strerror or exc}")
        print(f"agentview log: {reason}", file=sys.stderr)
        return 1
    if since is not None:
        events = [event for event in events if event.time >= since]
    if args.json:
        payload = {
            "schema_version": SCHEMA_VERSION,
            "since": utc_stamp(since) if since else None,
            "events": [event.to_json() for event in events],
            "skipped_lines": skipped,
        }
        print(json.dumps(payload), flush=True)
        return 0
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(errors="replace")
    for event in events:
        print(_describe(event))
    if not events:
        print("No agents were started or closed" + (" in that time." if since else " yet."))
    if skipped:
        print(f"({skipped} unreadable lines were skipped.)", file=sys.stderr)
    return 0
