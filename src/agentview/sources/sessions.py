"""Claude Code's session registry: ``<claude home>/sessions/*.json``.

Claude Code writes one small JSON file per running session and rewrites it on every status
change. Files of sessions that crashed can linger, so every entry gets a PID liveness check.
"""

from __future__ import annotations

import json
import os
import re
import sys
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from stat import S_ISDIR
from typing import Any

from agentview.model import Liveness, SessionRecord
from agentview.sources.transcripts import open_regular

MAX_REGISTRY_BYTES = 64 * 1024
MAX_PID = 2**31 - 1  # pid_t is a signed 32-bit integer on POSIX
# Session ids name transcript files, so only plain file-name characters are accepted. Those that
# Claude Code and Codex really use are UUIDs.
SESSION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
JOB_ID = re.compile(r"[0-9a-f]{8}")  # the short id `claude --bg` prints and `claude stop` takes
_LIVENESS_RANK = {"alive": 0, "unknown": 1, "dead": 2}


def pid_liveness(pid: int) -> Liveness:
    """Is ``pid`` a running process on this machine?"""
    if pid <= 0 or pid > MAX_PID:
        return "dead"
    if sys.platform == "win32":
        return _pid_liveness_windows(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return "dead"
    except PermissionError:
        return "alive"  # exists, owned by someone else
    except (OSError, OverflowError):
        return "unknown"
    return "alive"


if sys.platform == "win32":  # the ctypes Windows API only exists there

    def _pid_liveness_windows(pid: int) -> Liveness:
        import ctypes
        from ctypes import wintypes

        process_query_limited_information = 0x1000
        still_active = 259
        error_access_denied = 5
        error_invalid_parameter = 87

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        handle = kernel32.OpenProcess(process_query_limited_information, False, pid)
        if not handle:
            error = ctypes.get_last_error()
            if error == error_access_denied:
                return "alive"
            if error == error_invalid_parameter:
                return "dead"
            return "unknown"
        try:
            code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return "unknown"
            return "alive" if code.value == still_active else "dead"
        finally:
            kernel32.CloseHandle(handle)


def process_start(pid: int) -> tuple[str, bool] | None:
    """When a process started, as Linux words it, and whether it has ended and only waits to be
    collected by its parent. ``None``: no such process, or another system."""
    if sys.platform != "linux":
        return None
    try:
        text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    fields = text.rpartition(")")[2].split()  # the name before ")" may hold spaces
    return (fields[19], fields[0] in ("Z", "X")) if len(fields) > 19 else None


def pid_reused(pid: int, recorded_start: Any) -> bool:
    """True when ``pid`` now belongs to a different process than the one that was recorded.

    After a power cut, session files are left behind and low pids are soon handed out again.
    Claude Code records its start time as Linux reports it, so there the two can be compared.
    """
    process = process_start(pid)
    if process is None or not isinstance(recorded_start, str):
        return False
    return recorded_start.isdigit() and process[0].isdigit() and recorded_start != process[0]


def ms_to_datetime(value: Any) -> datetime | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return datetime.fromtimestamp(value / 1000, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def optional_str(value: Any) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


def parse_registry_entry(data: Any, liveness: Callable[[int], Liveness]) -> SessionRecord | None:
    """Validate one registry payload; return ``None`` if it is not a usable session."""
    if not isinstance(data, dict):
        return None
    session_id = data.get("sessionId")
    pid = data.get("pid")
    cwd = data.get("cwd")
    if not isinstance(session_id, str) or not SESSION_ID.fullmatch(session_id):
        return None
    if isinstance(pid, bool) or not isinstance(pid, int) or not 0 < pid <= MAX_PID:
        return None
    if not isinstance(cwd, str) or not cwd.strip():
        return None
    cwd_path = Path(cwd)
    if not cwd_path.is_absolute():
        return None
    return SessionRecord(
        session_id=session_id,
        pid=pid,
        cwd=cwd_path,
        cwd_raw=cwd,
        name=optional_str(data.get("name")),
        kind=optional_str(data.get("kind")) or "interactive",
        raw_status=optional_str(data.get("status")),
        waiting_for=optional_str(data.get("waitingFor")),
        started_at=ms_to_datetime(data.get("startedAt")),
        updated_at=ms_to_datetime(data.get("updatedAt")),
        status_updated_at=ms_to_datetime(data.get("statusUpdatedAt")),
        liveness="dead" if pid_reused(pid, data.get("procStart")) else liveness(pid),
        # A background job's id is the start of its session id; any other value is not trusted
        # (opening a session by it could open the wrong one).
        job_id=job_id
        if isinstance(job_id := data.get("jobId"), str)
        and JOB_ID.fullmatch(job_id)
        and session_id.startswith(job_id)
        else None,
    )


class SessionReader:
    """Reads every registry entry, checks liveness, and removes duplicate session ids."""

    def __init__(
        self, claude_home: Path, *, liveness: Callable[[int], Liveness] = pid_liveness
    ) -> None:
        self.directory = claude_home / "sessions"
        self._liveness = liveness

    def read(self) -> tuple[tuple[SessionRecord, ...], tuple[str, ...]]:
        """Return ``(records, notices)``. A missing registry is not an error."""
        records, notices = self.read_all()
        by_id: dict[str, SessionRecord] = {}
        for record in records:
            current = by_id.get(record.session_id)
            if current is None or _preference(record) < _preference(current):
                by_id[record.session_id] = record
        return without_shared_jobs(tuple(by_id.values())), notices

    def read_all(self) -> tuple[list[SessionRecord], tuple[str, ...]]:
        """Like :meth:`read`, but every usable entry, even several with one session id."""
        try:
            names = os.listdir(self.directory)  # unlike glob, reports a folder it cannot read
        except FileNotFoundError:
            return [], ()
        except OSError:
            return [], ("skipped the session registry: its folder could not be read",)
        records: list[SessionRecord] = []
        skipped = 0
        for name in sorted(n for n in names if n.endswith(".json")):
            path = self.directory / name
            try:
                if S_ISDIR(path.lstat().st_mode):
                    continue
                with open_regular(path) as fh:
                    raw = fh.read(MAX_REGISTRY_BYTES + 1)
                if len(raw) > MAX_REGISTRY_BYTES:
                    skipped += 1
                    continue
                data = json.loads(raw.decode("utf-8"))
            except FileNotFoundError:
                continue  # the session ended while we looked
            except (OSError, ValueError, RecursionError):
                skipped += 1  # half-written or unreadable; it will be read on a later refresh
                continue
            record = parse_registry_entry(data, self._liveness)
            if record is None:
                skipped += 1
                continue
            records.append(record)
        notices = (f"skipped {skipped} unreadable session file(s)",) if skipped else ()
        return records, notices


def without_shared_jobs(records: tuple[SessionRecord, ...]) -> tuple[SessionRecord, ...]:
    """Drop a job id that fits more than one session: ``claude attach`` with it could open the
    other one."""
    return tuple(
        replace(record, job_id=None)
        if record.job_id is not None
        and any(
            other is not record and other.session_id.startswith(record.job_id) for other in records
        )
        else record
        for record in records
    )


def _preference(record: SessionRecord) -> tuple[int, float, int]:
    updated = record.updated_at.timestamp() if record.updated_at else 0.0
    return (_LIVENESS_RANK[record.liveness], -updated, record.pid)
