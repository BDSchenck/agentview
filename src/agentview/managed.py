"""Records of the agents agentview started, so ``close``, ``send``, ``wait`` and ``land`` know them.

One small JSON file per agent, under ``~/.agentview/managed/<claude-home digest>/``. A record
holds identities and locations only: never the task, a transcript or anything from Claude
Code's own files. It is evidence of ownership, not authority: close re-derives the expected
branch and worktree and checks them against Git before touching anything.

A Codex agent's record has one more key, ``codex``; one without it is a Claude Code agent's. The
record of an agent that ``agentview land`` started has the key ``landing`` instead, and beside it is
the brief it was given, which is deleted with the record.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import tempfile
import time
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, get_args

from agentview.model import MANAGER_NAME, Provider, Weight
from agentview.paths import is_file, normalize_path
from agentview.sources.github import Change
from agentview.sources.sessions import JOB_ID, UUID

SCHEMA_VERSION = 1
MAX_RECORD_BYTES = 16 * 1024
LOCK_WAIT = 120.0  # how long a command waits for another one to finish
LOCK_POLL = 0.25
LAND_PREFIX = "land-"
# At most 32 characters, or as many after ``land-``, so that every agent's work can be landed.
NAME = re.compile(rf"(?:{LAND_PREFIX})?[a-z][a-z0-9-]{{0,31}}")
RESERVED_NAMES = frozenset(
    {MANAGER_NAME, "con", "prn", "aux", "nul"}
    | {f"com{i}" for i in range(1, 10)}
    | {f"lpt{i}" for i in range(1, 10)}
)
BRANCH_PREFIX = "agentview/"
_FIELDS = ("session_id", "job_id", "name", "repo", "common_dir", "worktree", "branch", "base")
_CODEX_FIELDS = ("sandbox", "pid", "process_start", "run_directory")
_LANDING_FIELDS = ("builder", "weight")
_WEIGHTS: dict[str, Weight] = {weight: weight for weight in get_args(Weight)}


class RecordError(Exception):
    """A record could not be read, written or locked; the message is safe to show."""


class LockError(RecordError):
    """The lifecycle lock could not be taken."""


@dataclass(frozen=True, slots=True)
class CodexProcess:
    """A Codex agent's latest ``codex exec`` run. All but ``sandbox`` are ``None`` until it started."""

    sandbox: bool  # False: started with --no-sandbox, and so are its follow-ups
    pid: int | None = None
    process_start: str | None = None
    run_directory: Path | None = None


@dataclass(frozen=True, slots=True)
class Landing:
    """Whose work a land agent takes to the base branch, and how much a mistake in it costs."""

    builder: str
    weight: Weight


@dataclass(frozen=True, slots=True)
class ManagedAgent:
    """An agent started by ``agentview spawn`` or ``land``. The ids are ``None`` until launch is
    confirmed. A Codex agent has no job id; its session id is Codex's thread id."""

    session_id: str | None
    job_id: str | None
    name: str
    repo: Path  # the main checkout
    common_dir: Path
    worktree: Path
    branch: str
    base: str
    codex: CodexProcess | None = None
    landing: Landing | None = None

    @property
    def provider(self) -> Provider:
        return "claude" if self.codex is None else "codex"


def valid_name(name: str) -> bool:
    return bool(NAME.fullmatch(name)) and name not in RESERVED_NAMES


def land_name(builder: str) -> str:
    return LAND_PREFIX + builder


def worker_branch(name: str) -> str:
    return BRANCH_PREFIX + name


def worker_path(repo: Path, name: str) -> Path:
    """The worker's worktree: a sibling of the main checkout, ``<repo>-<name>``."""
    return repo.parent / f"{repo.name}-{name}"


def _digest(path: Path, length: int) -> str:
    text = normalize_path(path).encode("utf-8", errors="surrogatepass")
    return hashlib.sha256(text).hexdigest()[:length]


def managed_directory(claude_home: Path, *, user_home: Path | None = None) -> Path:
    """Where records for agents of this Claude home live (one namespace per Claude home)."""
    base = (user_home or Path.home()) / ".agentview" / "managed"
    return base / _digest(claude_home, 16)


class ManagedStore:
    """Reads and writes the records in one directory. Reading never creates anything."""

    def __init__(self, directory: Path, *, lock_wait: float = LOCK_WAIT) -> None:
        self.directory = directory
        self.lock_wait = lock_wait

    def path_for(self, common_dir: Path, name: str) -> Path:
        return self.directory / f"{name}--{_digest(common_dir, 12)}.json"

    def brief_for(self, common_dir: Path, name: str) -> Path:
        """Where the brief of the land agent ``name`` is kept."""
        return self.path_for(common_dir, name).with_suffix(".md")

    def read_all(self) -> tuple[ManagedAgent, ...]:
        try:
            files = sorted(p for p in self.directory.glob("*.json") if is_file(p))
        except OSError as exc:
            raise RecordError(f"could not list agent records in {self.directory}") from exc
        return tuple(self.read(path) for path in files)

    def resolve(self, selector: str, *, common_dir: Path) -> ManagedAgent | None:
        """The record for an exact name or full session id in this repository, if any."""
        wanted = normalize_path(common_dir)
        matches = [
            r
            for r in self.read_all()
            if normalize_path(r.common_dir) == wanted
            and (r.name == selector or (r.session_id is not None and r.session_id == selector))
        ]
        if len(matches) > 1:
            raise RecordError(f"more than one agent record matches {selector!r}")
        return matches[0] if matches else None

    def save(self, record: ManagedAgent) -> None:
        _check(record)
        target = self.path_for(record.common_dir, record.name)
        payload: dict[str, Any] = {"schema_version": SCHEMA_VERSION, **_plain(record, _FIELDS)}
        if record.codex is not None:
            payload["codex"] = _plain(record.codex, _CODEX_FIELDS)
        if record.landing is not None:
            payload["landing"] = _plain(record.landing, _LANDING_FIELDS)
        self._write(target, (json.dumps(payload, indent=2) + "\n").encode("ascii"))

    def save_brief(self, record: ManagedAgent, brief: str) -> None:
        self._write(self.brief_for(record.common_dir, record.name), brief.encode("utf-8"))

    def _write(self, target: Path, data: bytes) -> None:
        """Atomically: a crash leaves the old file or the new one, never half of one. Only the
        user can read it."""
        try:
            self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            handle, temporary = tempfile.mkstemp(prefix=".record-", dir=self.directory)
            try:
                with os.fdopen(handle, "wb") as fh:
                    fh.write(data)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(temporary, target)
            except BaseException:
                Path(temporary).unlink(missing_ok=True)
                raise
        except OSError as exc:
            raise RecordError(f"could not write {target}") from exc

    def delete(self, record: ManagedAgent) -> None:
        target = self.path_for(record.common_dir, record.name)
        try:
            if record.landing is not None:
                self.brief_for(record.common_dir, record.name).unlink(missing_ok=True)
            target.unlink(missing_ok=True)
        except OSError as exc:
            raise RecordError(f"could not delete the agent record {target}") from exc

    @contextmanager
    def lock(self) -> Iterator[None]:
        """One lifecycle command at a time per Claude home. Commands started together (an
        agent's parallel tool calls) queue: each waits up to ``lock_wait`` seconds for its turn.
        The lock ends with the process that holds it, except on Windows. The file stays."""
        path = self.directory / "lifecycle.lock"
        deadline = time.monotonic() + self.lock_wait
        try:
            self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            while (handle := _take(path)) is None:
                if time.monotonic() >= deadline:
                    left_over = f" (lock: {path}). If none is, delete that file and retry."
                    raise LockError(
                        "another agentview spawn, land, send or close is running"
                        + (left_over if sys.platform == "win32" else ". Retry when it has ended.")
                    )
                time.sleep(LOCK_POLL)
        except OSError as exc:
            raise LockError(f"could not take the lifecycle lock {path}") from exc
        try:
            if sys.platform == "win32":
                os.write(handle, f"{os.getpid()}\n".encode("ascii"))
            yield
        finally:
            os.close(handle)  # releases it
            if sys.platform == "win32":
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass

    def read(self, path: Path) -> ManagedAgent:
        try:
            if path.stat().st_size > MAX_RECORD_BYTES:
                raise RecordError(f"the agent record {path} is too large")
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError) as exc:
            raise RecordError(f"could not read the agent record {path}") from exc
        if (
            not isinstance(data, dict)
            or data.get("schema_version") != SCHEMA_VERSION
            or set(data) - {"codex", "landing"} != {"schema_version", *_FIELDS}
        ):
            raise RecordError(f"the agent record {path} is not in a format agentview knows")
        try:
            record = ManagedAgent(
                session_id=_optional(data["session_id"]),
                job_id=_optional(data["job_id"]),
                name=_text(data["name"]),
                repo=Path(_text(data["repo"])),
                common_dir=Path(_text(data["common_dir"])),
                worktree=Path(_text(data["worktree"])),
                branch=_text(data["branch"]),
                base=_text(data["base"]),
                codex=_codex(data["codex"]) if "codex" in data else None,
                landing=_landing(data["landing"]) if "landing" in data else None,
            )
            _check(record)
        except (TypeError, ValueError) as exc:
            raise RecordError(f"the agent record {path} is invalid") from exc
        if path.name != self.path_for(record.common_dir, record.name).name:
            raise RecordError(f"the agent record {path} does not match its file name")
        return record


def _take(path: Path) -> int | None:
    """The open file that holds the lifecycle lock, or ``None`` while another command has it. The
    programs a command starts do not inherit it: Python closes it in them."""
    if sys.platform == "win32":  # the file itself is the lock
        try:
            return os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            return None
    import fcntl

    while True:
        handle = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        taken = False
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            # An older agentview deletes the file when it ends. If that was after it was opened
            # here, the next command locks a new file, and both would run: start again.
            taken = os.path.samefile(handle, path)
        except BlockingIOError:
            return None
        except FileNotFoundError:
            pass  # deleted, and not made again yet
        finally:
            if not taken:
                os.close(handle)
        if taken:
            return handle


def _plain(part: ManagedAgent | CodexProcess | Landing, fields: Sequence[str]) -> dict[str, Any]:
    values = {field: getattr(part, field) for field in fields}
    return {k: v.as_posix() if isinstance(v, Path) else v for k, v in values.items()}


def _text(value: Any) -> str:
    if not isinstance(value, str) or not value or "\0" in value:
        raise ValueError("expected a non-empty string")
    return value


def _optional(value: Any) -> str | None:
    return None if value is None else _text(value)


def _codex(data: Any) -> CodexProcess:
    if not isinstance(data, dict) or set(data) != set(_CODEX_FIELDS):
        raise ValueError("unknown Codex fields")
    directory = _optional(data["run_directory"])
    return CodexProcess(
        sandbox=data["sandbox"],
        pid=data["pid"],
        process_start=_optional(data["process_start"]),
        run_directory=Path(directory) if directory else None,
    )


def _landing(data: Any) -> Landing:
    if not isinstance(data, dict) or set(data) != set(_LANDING_FIELDS):
        raise ValueError("unknown landing fields")
    weight = _WEIGHTS.get(_text(data["weight"]))
    if weight is None:
        raise ValueError("unknown weight")
    return Landing(_text(data["builder"]), weight)


def _readable(store: ManagedStore) -> list[ManagedAgent]:
    """For the readout: unlike the commands that act on records, it passes over those it cannot
    read."""
    records = []
    try:
        files = sorted(store.directory.glob("*.json"))
    except OSError:
        return []
    for path in files:
        try:
            records.append(store.read(path))
        except RecordError:
            continue
    return records


def codex_names(store: ManagedStore) -> Mapping[str, str]:
    """The names given to Codex agents, by session id."""
    return {
        record.session_id: record.name
        for record in _readable(store)
        if record.codex is not None and record.session_id is not None
    }


def changes_landing(store: ManagedStore) -> list[Change]:
    """The changes that have a land agent, until it or their builder is closed."""
    records = _readable(store)
    changes = []
    for landing, common_dir in ((r.landing, r.common_dir) for r in records if r.landing):
        for builder in records:
            if (
                builder.name == landing.builder
                and normalize_path(builder.common_dir) == normalize_path(common_dir)
                and builder.session_id is not None
            ):
                where = builder.repo, builder.branch, builder.base
                changes.append(Change(builder.session_id, *where))
    return changes


def _check(record: ManagedAgent) -> None:
    """The invariants every record satisfies; a record that breaks one is never trusted."""
    if not valid_name(record.name):
        raise ValueError("invalid agent name")
    if record.branch != worker_branch(record.name):
        raise ValueError("branch does not match the name")
    if not (record.repo.is_absolute() and record.common_dir.is_absolute()):
        raise ValueError("paths must be absolute")
    if normalize_path(record.worktree) != normalize_path(worker_path(record.repo, record.name)):
        raise ValueError("worktree does not match the name")
    if record.landing is not None:
        if record.codex is not None or record.name != land_name(record.landing.builder):
            raise ValueError("not a land agent's record")
    if record.codex is not None:
        _check_codex(record, record.codex)
        return
    if (record.session_id is None) != (record.job_id is None):
        raise ValueError("session and job ids are set together")
    if record.session_id is not None and record.job_id is not None:
        if not UUID.fullmatch(record.session_id) or not JOB_ID.fullmatch(record.job_id):
            raise ValueError("malformed session or job id")
        if record.session_id[:8] != record.job_id:
            raise ValueError("job id must prefix the session id")


def _check_codex(record: ManagedAgent, run: CodexProcess) -> None:
    started = (record.session_id, run.pid, run.run_directory)
    if record.job_id is not None or type(run.sandbox) is not bool:
        raise ValueError("not a Codex agent's record")
    if any(value is None for value in started) and any(value is not None for value in started):
        raise ValueError("a run's session, pid and folder are set together")
    if record.session_id is not None and not UUID.fullmatch(record.session_id):
        raise ValueError("malformed session id")
    if run.pid is not None and (type(run.pid) is not int or run.pid <= 0):
        raise ValueError("malformed pid")
    if run.run_directory is not None and not run.run_directory.is_absolute():
        raise ValueError("paths must be absolute")
