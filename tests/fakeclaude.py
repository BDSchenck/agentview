"""A stand-in for the ``claude`` CLI, shaped like what Phase 0 observed on Claude Code 2.1.332.

It answers ``--help``, ``--bg``, ``agents --json --all``, ``stop`` and ``rm``, and keeps the
session registry in a temporary Claude home up to date, the way Claude Code does.
"""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass
class Job:
    job_id: str
    session_id: str
    name: str
    cwd: Path
    status: str = "idle"
    running: bool = True
    native_status: str | None = None  # what `claude agents` says, when it differs
    native_state: str = "done"


@dataclass
class FakeClaude:
    home: Path
    calls: list[list[str]] = field(default_factory=list)
    jobs: dict[str, Job] = field(default_factory=dict)
    launch_error: str | None = None  # stderr to fail --bg with
    launch_output: str | None = None  # override stdout of --bg
    help_text: str = "Usage: claude [options] [prompt]\n  --bg, --background  Start ...\n"
    on_stop: Callable[[Job], None] | None = None
    stop_works: bool = True
    stop_fails: bool = False
    counter: int = 0

    def __call__(self, command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        self.calls.append(list(command))
        args = command[1:]
        if args == ["--help"]:
            return self._ok(self.help_text)
        if args[:1] == ["--bg"]:
            return self._launch(args, Path(kwargs["cwd"]))
        if args[:3] == ["agents", "--json", "--all"]:
            return self._ok(json.dumps(self._inventory()))
        if args[:1] == ["stop"]:
            job = self.jobs.get(args[1])
            if job is None:
                return self._fail(f"No session matching '{args[1]}'.")
            if not job.running:  # unlike rm, stop does not take an exited session
                return self._fail(f"Session {args[1]} has already exited.")
            if self.stop_fails:
                return self._fail("no")
            if self.stop_works:
                if self.on_stop:
                    self.on_stop(job)
                job.running = False
                self.registry(job).unlink(missing_ok=True)
            return self._ok(f"stopped {job.job_id}\n")
        if args[:1] == ["rm"]:
            job = self.jobs.pop(args[1], None)
            if job is None:
                return self._fail(f"No session matching '{args[1]}'.")
            return self._ok(f"removed {args[1]}\n")
        raise AssertionError(f"unexpected claude call: {command}")

    def end_process(self, job_id: str) -> None:
        """Claude Code ends a finished, unattached job's process after a while: the job stays
        listed with its state, without a pid or status, and its registry entry goes."""
        job = self.jobs[job_id]
        job.running = False
        self.registry(job).unlink(missing_ok=True)

    def _launch(self, args: list[str], cwd: Path) -> subprocess.CompletedProcess[bytes]:
        if self.launch_error is not None:
            return subprocess.CompletedProcess(args, 1, b"", self.launch_error.encode())
        name = args[args.index("-n") + 1]
        self.counter += 1
        job_id = f"{self.counter:08x}"
        job = Job(job_id, f"{job_id}-0000-4000-8000-000000000000", name, cwd)
        self.jobs[job_id] = job
        self.write_registry(job)
        out = self.launch_output or (
            "Starting background service…\n"
            f"backgrounded · {job_id} · {name}\n"
            f"  claude attach {job_id}    open in this terminal\n"
        )
        return self._ok(out)

    def registry(self, job: Job) -> Path:
        return self.home / "sessions" / f"bg-{job.job_id}.json"

    def write_registry(self, job: Job, **extra: Any) -> None:
        payload = {
            "pid": os.getpid(),
            "sessionId": job.session_id,
            "cwd": str(job.cwd),
            "kind": "bg",
            "jobId": job.job_id,
            "name": job.name,
            "status": job.status,
            **extra,
        }
        self.registry(job).write_text(json.dumps(payload), encoding="utf-8")

    def set_status(self, job_id: str, status: str, **extra: Any) -> None:
        job = self.jobs[job_id]
        job.status = status
        self.write_registry(job, **extra)

    def _inventory(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for job in self.jobs.values():
            row: dict[str, Any] = {
                "id": job.job_id,
                "cwd": str(job.cwd),
                "kind": "background",
                "sessionId": job.session_id,
                "name": job.name,
                "state": job.native_state,
            }
            if job.running:
                row.update(pid=os.getpid(), status=job.native_status or job.status)
            rows.append(row)
        return rows

    @staticmethod
    def _ok(text: str) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess([], 0, text.encode("utf-8"), b"")

    @staticmethod
    def _fail(text: str) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess([], 1, b"", text.encode("utf-8"))

    def subcommands(self) -> list[str]:
        return [c[1] for c in self.calls]
