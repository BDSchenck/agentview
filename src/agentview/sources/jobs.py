"""Claude Code's own list of background agents: ``claude agents --json --all``.

This is the documented way to read a background session's state from outside Claude Code
(https://code.claude.com/docs/en/agent-view.md), and it keeps listing sessions whose process has
ended. It starts a program, so it is polled at most every few seconds with a short timeout. When
it cannot be used, agentview carries on from the session registry alone.

Unlike :func:`agentview.claude.parse_inventory`, which refuses everything if one row is odd
because ``close`` acts on it, this reader only informs a display and skips rows it cannot use.
"""

from __future__ import annotations

import shutil
import time
from collections.abc import Callable, Hashable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, get_args

from agentview.claude import claude_environment
from agentview.model import JobState
from agentview.paths import absolute_path
from agentview.sources.programs import ProgramError, json_list, output_of
from agentview.sources.sessions import JOB_ID, MAX_PID, SESSION_ID, ms_to_datetime, optional_str

JOBS_TTL = 4.0
HURRY_TTL = 1.0  # when the registry says something changed
RETRY_AFTER = 20.0  # after a failure, so a slow command cannot slow every frame
KEEP_LAST = 30.0  # how long the last good list stands in for one that failed
JOBS_TIMEOUT = 3.0
MAX_LIST_BYTES = 4 * 1024 * 1024
_STATES: dict[str, JobState] = {state: state for state in get_args(JobState)}


@dataclass(frozen=True, slots=True)
class BackgroundJob:
    """One background session, as Claude Code lists it."""

    session_id: str
    job_id: str
    name: str | None
    cwd: str  # exactly as listed; used to derive the transcript folder
    pid: int | None  # None once its process has ended
    status: str | None
    state: JobState | None  # None for a value this version does not know
    waiting_for: str | None
    started_at: datetime | None


Fetch = Callable[[], "bytes | None"]  # None: there is no `claude` command to ask


def find_claude() -> str | None:
    return shutil.which("claude")


def fetch_jobs() -> bytes | None:
    """Run ``claude agents --json --all``; ``None`` when there is no ``claude`` on PATH."""
    found = find_claude()
    if found is None:
        return None
    command = [found, "agents", "--json", "--all"]
    return output_of(command, env=claude_environment(), timeout=JOBS_TIMEOUT, limit=MAX_LIST_BYTES)


def parse_jobs(data: bytes) -> tuple[BackgroundJob, ...]:
    """The usable background rows; interactive ones are read from the registry instead."""
    jobs: dict[str, BackgroundJob] = {}
    for row in json_list(data):
        job = _parse_row(row)
        if job is not None:
            jobs.setdefault(job.session_id, job)
    return tuple(jobs.values())


def _parse_row(row: Any) -> BackgroundJob | None:
    if not isinstance(row, dict) or row.get("kind") != "background":
        return None
    job_id, session_id, cwd = row.get("id"), row.get("sessionId"), row.get("cwd")
    if not isinstance(job_id, str) or not JOB_ID.fullmatch(job_id):
        return None
    # The session id names the transcript file and must match the id `claude attach` takes.
    if not isinstance(session_id, str) or not SESSION_ID.fullmatch(session_id):
        return None
    if not session_id.startswith(job_id):
        return None
    if not isinstance(cwd, str) or absolute_path(cwd) is None:
        return None
    pid = row.get("pid")
    if isinstance(pid, bool) or not isinstance(pid, int) or not 0 < pid <= MAX_PID:
        pid = None
    return BackgroundJob(
        session_id=session_id,
        job_id=job_id,
        name=optional_str(row.get("name")),
        cwd=cwd,
        pid=pid,
        status=optional_str(row.get("status")),
        state=job_state(row.get("state")),
        waiting_for=optional_str(row.get("waitingFor")),
        started_at=ms_to_datetime(row.get("startedAt")),
    )


def job_state(value: object) -> JobState | None:
    return _STATES.get(value) if isinstance(value, str) else None


class JobReader:
    """Polls the job list with a TTL. ``fetch`` is injectable: the demo and tests bring their own."""

    def __init__(
        self,
        fetch: Fetch = fetch_jobs,
        *,
        ttl: float = JOBS_TTL,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._fetch = fetch
        self._ttl = ttl
        self._monotonic = monotonic
        self._next = 0.0  # when to ask again
        self._asked: float | None = None
        self._failed = False
        self._changes: Hashable = None
        self._good: tuple[float, tuple[BackgroundJob, ...]] | None = None
        self._notices: tuple[str, ...] = ()

    def read(self, changes: Hashable = None) -> tuple[tuple[BackgroundJob, ...], tuple[str, ...]]:
        """``(jobs, notices)``. ``changes`` is anything that differs when the list is probably
        out of date (an agent came, went or changed status); then it is asked again sooner."""
        now = self._monotonic()
        due = self._next
        if self._asked is not None and changes != self._changes and not self._failed:
            due = min(due, self._asked + HURRY_TTL)
        if self._asked is None or now >= due:
            self._changes = changes
            self._refresh()
        if self._good is None:
            return (), self._notices
        return self._good[1], self._notices

    def _refresh(self) -> None:
        self._failed = False
        self._notices = ()
        try:
            data = self._fetch()
            jobs = parse_jobs(data) if data is not None else ()
        except ProgramError as error:
            self._failed = True
            self._notices = (
                f"`claude agents` could not be read ({error}); outcomes may be missing",
            )
        now = self._monotonic()
        self._asked = now
        if self._failed:
            self._next = now + RETRY_AFTER
            if self._good is not None and now - self._good[0] > KEEP_LAST:
                self._good = None
        else:
            self._next = now + (self._ttl if data is not None else RETRY_AFTER)
            self._good = (now, jobs)
