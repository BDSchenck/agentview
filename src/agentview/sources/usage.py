"""TODAY totals: tool calls and tokens for the local calendar day.

The transcript tail is enough to say what a session is doing, but not how much it did today,
so this reads transcripts forward instead. Each file is read once in full, then only the bytes
appended since the previous refresh.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, tzinfo
from pathlib import Path
from typing import Any

from agentview.sources.transcripts import (
    MAX_LINE_BYTES,
    is_subagent_transcript,
    open_regular,
    parse_timestamp,
)

_ASSISTANT_MARKER = b'"assistant"'


@dataclass
class _Stream:
    offset: int = 0
    identity: tuple[int, int] | None = None  # (st_dev, st_ino) of the file being read
    discarding: bool = False  # inside an oversized line that has no newline yet
    active: bool = False  # holds an assistant record dated today
    tool_ids: set[str] = field(default_factory=set)
    messages: dict[str, tuple[int, int]] = field(default_factory=dict)  # id -> (in, out)

    def reset(self) -> None:
        self.offset = 0
        self.discarding = False
        self.active = False
        self.tool_ids.clear()
        self.messages.clear()


@dataclass(frozen=True)
class UsageTotals:
    tool_calls: int
    tokens_in: int
    tokens_out: int


def _count(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


class UsageLedger:
    """Incremental, deduplicated per-day accounting over a set of transcript files."""

    def __init__(self, *, local_tz: tzinfo | None = None) -> None:
        self._tz = local_tz
        self._day: date | None = None
        self._streams: dict[Path, _Stream] = {}

    def _local_date(self, moment: datetime) -> date | None:
        try:
            return moment.astimezone(self._tz).date()
        except (OverflowError, OSError, ValueError):  # e.g. year 1 in a zone west of UTC
            return None

    def update(self, paths: Iterable[Path], now: datetime) -> UsageTotals:
        """Read whatever is new in ``paths`` and return today's totals across them."""
        today = self._local_date(now)
        if today != self._day:
            self._day = today
            self._streams.clear()
        wanted = set(paths)
        for stale in set(self._streams) - wanted:
            del self._streams[stale]
        for path in wanted:
            self._read_new(path, self._streams.setdefault(path, _Stream()))
        # Ids are unique, so history copied into a second file (a forked or moved session)
        # counts once, whichever file it is read from.
        tools: set[str] = set()
        messages: dict[str, tuple[int, int]] = {}
        for stream in self._streams.values():
            tools |= stream.tool_ids
            for message_id, (tokens_in, tokens_out) in stream.messages.items():
                seen = messages.get(message_id, (0, 0))
                messages[message_id] = (max(seen[0], tokens_in), max(seen[1], tokens_out))
        return UsageTotals(
            len(tools), sum(m[0] for m in messages.values()), sum(m[1] for m in messages.values())
        )

    def active_paths(self) -> set[Path]:
        """The files read so far that hold an assistant record dated today."""
        return {path for path, s in self._streams.items() if s.active}

    def _read_new(self, path: Path, stream: _Stream) -> None:
        try:
            info = path.stat()
        except OSError:
            return
        identity = (info.st_dev, info.st_ino) if info.st_ino else None
        if info.st_size < stream.offset or identity != stream.identity:
            stream.reset()  # truncated, or replaced by another file: start over
            stream.identity = identity
        if info.st_size == stream.offset:
            return
        try:
            with open_regular(path) as fh:
                fh.seek(stream.offset)
                while True:
                    line = fh.readline(MAX_LINE_BYTES + 1)
                    if not line:
                        break
                    complete = line.endswith(b"\n")
                    if stream.discarding or (not complete and len(line) > MAX_LINE_BYTES):
                        # Skip an oversized line without buffering it, across refreshes too.
                        stream.discarding = not complete
                        stream.offset = fh.tell()
                        continue
                    if not complete:
                        break  # an unterminated final line: count it once it is complete
                    stream.offset = fh.tell()
                    if _ASSISTANT_MARKER in line:
                        self._account(line, stream, sidechains=is_subagent_transcript(path))
        except OSError:
            return

    def _account(self, line: bytes, stream: _Stream, *, sidechains: bool) -> None:
        try:
            record = json.loads(line)
        except (ValueError, RecursionError):
            return
        if not isinstance(record, dict) or record.get("type") != "assistant":
            return
        if record.get("isSidechain") is True and not sidechains:
            return  # a subagent's record inside its parent's transcript
        at = parse_timestamp(record.get("timestamp"))
        if at is None or self._local_date(at) != self._day:
            return
        message = record.get("message")
        if not isinstance(message, dict):
            return
        stream.active = True
        content = message.get("content")
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    tool_id = block.get("id")
                    if isinstance(tool_id, str):
                        stream.tool_ids.add(tool_id)
        usage = message.get("usage")
        message_id = message.get("id") or record.get("uuid")
        if isinstance(usage, dict) and isinstance(message_id, str):
            tokens_in = (
                _count(usage.get("input_tokens"))
                + _count(usage.get("cache_creation_input_tokens"))
                + _count(usage.get("cache_read_input_tokens"))
            )
            tokens_out = _count(usage.get("output_tokens"))
            previous = stream.messages.get(message_id, (0, 0))
            # One API message can be split over several records that repeat its usage.
            stream.messages[message_id] = (
                max(previous[0], tokens_in),
                max(previous[1], tokens_out),
            )
