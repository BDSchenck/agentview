"""OpenAI Codex CLI sessions: ``<codex home>/sessions/YYYY/MM/DD/rollout-<time>-<id>.jsonl``.

Codex appends everything a session does to its rollout file. The first line says what the session
is; a bounded tail says what it is doing now. The format is not a promised interface (this was
written against Codex 0.180), so unknown records are skipped, and a session whose file does not
say where its last turn stands is "unknown".

A rollout simply stops when Codex is killed, so whether a session is running comes from
``thread-writer-locks/<id>.lock``, which a live Codex process keeps locked. The file can be left
behind, so what counts is whether the lock is held. That is read from ``/proc/locks``: taking the
lock to find out could make Codex itself fail. Other systems have no such list, and there it is
unknown.

Codex does not record that it is waiting for an approval, so such a session reads as working.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import sys
import time
from collections.abc import Callable, Collection, Iterator, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal

from agentview.model import JobState, Liveness, SessionRecord, Subagent, ToolCall, TranscriptSummary
from agentview.paths import sanitize_display
from agentview.sources.git import in_linked_worktree
from agentview.sources.transcripts import (
    MAX_LINE_BYTES,
    MAX_PROMPT_CHARS,
    MAX_SUBAGENT_FILES,
    MAX_TOOL_NAME_CHARS,
    MAX_TOOLS,
    SUBAGENT_ACTIVITY_WINDOW,
    SUBAGENT_RECENT,
    TAIL_WINDOWS,
    activity_target,
    closing_line,
    doing_phrase,
    iter_tail_records,
    open_regular,
    parse_timestamp,
)

CodexState = Literal["working", "finished", "failed", "stopped", "died", "unknown"]
CodexKind = Literal["exec", "interactive", "subagent", "internal"]
_Turn = Literal["open", "finished", "failed", "stopped"]

RECENT = timedelta(days=7)  # how far back ended sessions are looked for
UNPROVEN_RECENT = timedelta(hours=1)  # interactive ones, where "running" cannot be told
MAX_RECENT = 200
SCAN_TTL = 5.0
LOCATE_TTL = 30.0  # a named session that was not found is looked for again after this
PROC_LOCKS = Path("/proc/locks")
MAX_REASON_CHARS = 200
DIED = "its process ended in the middle of a turn"
NOT_SIGNED_IN = "not signed in to Codex"
USAGE_LIMIT = "Codex usage limit reached"

THREAD_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
# A reverted session's file has a second id after its own.
_ROLLOUT = re.compile(
    rf"rollout-[0-9T-]{{19}}-({THREAD_ID.pattern})(?:_{THREAD_ID.pattern})?\.jsonl"
)
_PATCHED = re.compile(r"^\*\*\* (?:Update|Add|Delete) File: (.+)$", re.MULTILINE)
_SHELL_CALLS = {"exec_command", "shell", "shell_command", "local_shell", "container.exec"}
_WAIT_CALLS = {"wait", "wait_agent"}
_SIGNED_OUT = re.compile(
    r"status(?:_code\":)? 401|unauthori[sz]ed|not (?:logged|signed) in|codex login", re.I
)
_LIMITED = re.compile(r"(?:usage|spend|credit)s?[ _]limit|\bquota\b", re.I)
_SECRET = re.compile(r"\b(?:sk|sess|eyJ)[-_A-Za-z0-9.]{8,}|\bBearer\s+\S+|https?://\S+", re.I)


# --------------------------------------------------------------------------- writer locks


class WriterLocks:
    """Which sessions a live process is writing, as of the last :meth:`refresh`."""

    def __init__(self, codex_home: Path, *, proc_locks: Path = PROC_LOCKS) -> None:
        self.directory = codex_home / "thread-writer-locks"
        self._source = proc_locks
        self._held: dict[tuple[int, int, int], int] | None = None  # device and inode -> pid
        self.refresh()

    @property
    def available(self) -> bool:
        """Whether this system says which locks are held at all."""
        return self._held is not None and sys.platform != "win32"

    def refresh(self) -> None:
        try:
            text = self._source.read_text(encoding="ascii", errors="replace")
        except OSError:
            self._held = None
            return
        self._held = {}
        for line in text.splitlines():
            # 35: FLOCK  ADVISORY  WRITE 140600 08:06:813123 0 EOF   ("35: -> FLOCK" only waits)
            fields = line.split()
            if len(fields) < 6 or fields[1] != "FLOCK":
                continue
            try:
                major, minor, inode = fields[5].split(":")
                self._held[(int(major, 16), int(minor, 16), int(inode))] = int(fields[4])
            except ValueError:
                continue

    def state(self, thread_id: str) -> tuple[Liveness, int | None]:
        """Whether a process holds this session, and its pid when known."""
        if self._held is None or sys.platform == "win32":
            return "unknown", None
        try:
            info = (self.directory / f"{thread_id}.lock").lstat()
        except FileNotFoundError:
            return "dead", None  # a clean exit deletes it
        except OSError:
            return "unknown", None
        pid = self._held.get((os.major(info.st_dev), os.minor(info.st_dev), info.st_ino))
        if pid is not None:
            return "alive", pid if pid > 0 else None
        # Some file systems (btrfs) give stat another device number than /proc/locks shows.
        if any(inode == info.st_ino for _, _, inode in self._held):
            return "unknown", None
        return "dead", None

    def seen(self) -> set[str]:
        """The sessions that have a lock file, held or not."""
        try:
            names = os.listdir(self.directory)
        except OSError:
            return set()
        ids = {n[: -len(".lock")] for n in names if n.endswith(".lock")}
        return {i for i in ids if THREAD_ID.fullmatch(i)}

    def held(self) -> set[str]:
        return {i for i in self.seen() if self.state(i)[0] == "alive"}


# --------------------------------------------------------------------------- interpretation


@dataclass(frozen=True, slots=True)
class CodexMeta:
    """The first record of a rollout: what the session is."""

    thread_id: str
    parent_id: str | None  # subagents: the session that started this one
    root_id: str  # the session at the top; its own id unless it is a subagent
    kind: CodexKind
    nickname: str | None
    role: str | None
    depth: int
    cwd: Path
    version: str | None
    started_at: datetime | None
    own_from: int  # earlier ordinals are history inherited from the parent


@dataclass(frozen=True, slots=True)
class CodexSession:
    """One Codex session as its rollout and its lock describe it."""

    meta: CodexMeta
    path: Path
    state: CodexState
    liveness: Liveness
    pid: int | None
    state_since: datetime | None  # when its last turn started or ended
    updated_at: datetime | None
    model: str | None
    task: str | None  # its first prompt; ``codex exec`` runs and subagents only
    error: str | None  # why it failed or died, safe to show
    summary: TranscriptSummary

    @property
    def job_state(self) -> JobState | None:
        """The same words as for a Claude Code background agent; ``codex exec`` runs only."""
        if self.meta.kind != "exec":
            return None
        states: dict[CodexState, JobState | None] = {
            "working": "working",
            "finished": "done",
            "failed": "failed",
            "stopped": "stopped",
            "died": "failed",
            "unknown": None,
        }
        return states[self.state]

    def record(self, name: str | None = None) -> SessionRecord:
        """This session in the form the snapshot builder joins."""
        status = None
        if self.state != "unknown" and self.liveness == "alive":
            status = "busy" if self.state == "working" else "idle"
        return SessionRecord(
            session_id=self.meta.thread_id,
            pid=self.pid or 0,
            cwd=self.meta.cwd,
            cwd_raw=str(self.meta.cwd),
            name=name or f"codex-{self.meta.thread_id[-6:]}",  # ids start with the time
            kind="bg" if self.meta.kind == "exec" else "interactive",
            raw_status=status,
            waiting_for=None,
            started_at=self.meta.started_at,
            updated_at=self.updated_at,
            status_updated_at=self.state_since,
            version=self.meta.version,
            # An ended process whose outcome cannot be read is "unknown", not merely ended.
            liveness="unknown" if self.state == "unknown" else self.liveness,
            provider="codex",
        )

    def subagent(self, root_id: str) -> Subagent:
        meta = self.meta
        name = meta.nickname or meta.role or f"codex-{meta.thread_id[-6:]}"
        return Subagent(
            id=f"{root_id}/{meta.thread_id}",
            parent_session_id=root_id,
            name=name,
            description=sanitize_display(self.task, limit=200) if self.task else None,
            agent_type=meta.role,
            spawn_depth=meta.depth,
            cwd=self.summary.latest_cwd or meta.cwd,
            worktree_id=None,
            status_text=self.summary.doing or "working",
            last_activity_at=self.summary.latest_at or self.updated_at,
        )


@dataclass(frozen=True, slots=True)
class Occupant:
    """A Codex session that is, or may be, running."""

    thread_id: str
    places: tuple[Path, ...]  # where it was started and where it last worked; () if unknown


def failure_reason(message: str, info: Any = None) -> str:
    """Why a turn failed, in words that are safe to show: no addresses, keys or control codes."""
    kind = json.dumps(info) if info is not None else ""
    for text in (kind, message):  # Codex's own classification first
        if _LIMITED.search(text):
            return USAGE_LIMIT
        if _SIGNED_OUT.search(text):
            return NOT_SIGNED_IN
    return sanitize_display(_SECRET.sub("…", message), limit=MAX_REASON_CHARS) or "no reason given"


def parse_meta(record: Any, thread_id: str) -> CodexMeta | None:
    """A rollout's first record, or ``None`` when it is not one this version understands."""
    payload = record.get("payload") if isinstance(record, dict) else None
    if not isinstance(payload, dict) or record.get("type") != "session_meta":
        return None
    cwd = payload.get("cwd")
    if payload.get("id") != thread_id or not isinstance(cwd, str) or "\0" in cwd:
        return None
    if not Path(cwd).is_absolute():
        return None
    source = payload.get("source")
    spawn: dict[str, Any] = {}
    kind: CodexKind = "interactive"
    if source == "exec":
        kind = "exec"
    elif isinstance(source, dict) and "subagent" in source:
        kind = "subagent"
        detail = source["subagent"]
        if isinstance(detail, dict) and isinstance(detail.get("thread_spawn"), dict):
            spawn = detail["thread_spawn"]
    elif isinstance(source, dict) and "internal" in source:
        kind = "internal"
    parent = _thread_id(payload.get("parent_thread_id")) or _thread_id(
        spawn.get("parent_thread_id")
    )
    if parent is not None:
        kind = "subagent"
    depth, own_from = spawn.get("depth"), payload.get("subagent_history_start_ordinal")
    version = payload.get("cli_version")
    return CodexMeta(
        thread_id=thread_id,
        parent_id=parent,
        root_id=(_thread_id(payload.get("session_id")) if parent else None) or parent or thread_id,
        kind=kind,
        nickname=_label(payload.get("agent_nickname") or spawn.get("agent_nickname")),
        role=_label(payload.get("agent_role") or spawn.get("agent_role")),
        depth=depth if type(depth) is int and depth >= 0 else 1,
        cwd=Path(cwd),
        version=version if isinstance(version, str) else None,
        started_at=parse_timestamp(payload.get("timestamp")),
        own_from=own_from if type(own_from) is int else 0,
    )


def _thread_id(value: Any) -> str | None:
    return value if isinstance(value, str) and THREAD_ID.fullmatch(value) else None


def _label(value: Any) -> str | None:
    return (sanitize_display(value, limit=80) or None) if isinstance(value, str) else None


def _text(content: Any) -> str:
    if not isinstance(content, list):
        return ""
    return "\n".join(
        part["text"]
        for part in content
        if isinstance(part, dict) and isinstance(part.get("text"), str)
    )


def _prompt(payload: Mapping[str, Any]) -> str | None:
    """The human prompt in an event, in the current form or the one older sessions use."""
    text: Any = None
    if payload.get("type") == "user_message":
        text = payload.get("message")
    elif payload.get("type") == "item_completed":
        item = payload.get("item")
        if isinstance(item, dict) and item.get("type") == "UserMessage":
            text = _text(item.get("content"))
    return (
        (sanitize_display(text, limit=MAX_PROMPT_CHARS) or None) if isinstance(text, str) else None
    )


def _shell_text(command: Any) -> str | None:
    """A command as typed: the script itself for ``["bash", "-lc", SCRIPT]``."""
    if isinstance(command, str):
        return command
    if not isinstance(command, list) or not all(isinstance(part, str) for part in command):
        return None
    if len(command) == 3 and command[1] in ("-c", "-lc"):
        return str(command[2])
    return shlex.join(command) or None


def _named_as_claude(name: str, arguments: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
    """A Codex tool call in Claude Code's words, so that both read alike in ACTIVITY."""
    if name in _SHELL_CALLS:
        command = _shell_text(arguments.get("cmd") or arguments.get("command"))
        return "Bash", {"command": command} if command else {}
    if name == "apply_patch":
        patch = arguments.get("input")
        found = _PATCHED.search(patch) if isinstance(patch, str) else None
        return "Edit", {"file_path": found[1].strip()} if found else {}
    if name == "spawn_agent":
        return "Agent", {"description": arguments.get("message") or arguments.get("task_name")}
    if name == "update_plan":
        return "TodoWrite", {}
    if name == "view_image":
        return "Read", {"file_path": arguments.get("path")}
    if name == "web_search":
        return "WebSearch", dict(arguments)
    return sanitize_display(name, limit=MAX_TOOL_NAME_CHARS) or "?", dict(arguments)


@dataclass
class _Fold:
    """What a rollout's records add up to. Records are added in file order, as they arrive."""

    own_from: int = 0
    turn: _Turn | None = None
    turn_id: str | None = None
    since: datetime | None = None
    error: str | None = None
    model: str | None = None
    cwd: Path | None = None
    prompt: str | None = None
    prompt_at: datetime | None = None
    latest_at: datetime | None = None
    context: int | None = None
    closing: str | None = None
    phrase: str | None = None
    worked: bool = False  # a turn's own records were seen
    pending: dict[str, str] = field(default_factory=dict)  # call without a result -> phrase
    tools: dict[str, ToolCall] = field(default_factory=dict)

    def add(self, offset: int, record: Mapping[str, Any]) -> None:
        payload, ordinal = record.get("payload"), record.get("ordinal")
        if not isinstance(payload, dict) or (type(ordinal) is int and ordinal < self.own_from):
            return
        at = parse_timestamp(record.get("timestamp"))
        if at is not None and (self.latest_at is None or at > self.latest_at):
            self.latest_at = at
        kind = record.get("type")
        if kind == "event_msg":
            self._event(payload, at)
        elif kind == "response_item":
            self._item(payload, at, offset)
        elif kind == "turn_context":
            if isinstance(payload.get("model"), str):
                self.model = sanitize_display(payload["model"], limit=80) or self.model
            cwd = payload.get("cwd")
            if isinstance(cwd, str) and "\0" not in cwd and Path(cwd).is_absolute():
                self.cwd = Path(cwd)

    def _event(self, payload: Mapping[str, Any], at: datetime | None) -> None:
        kind, turn_id = payload.get("type"), payload.get("turn_id")
        if kind in ("task_started", "turn_started"):
            self.turn, self.since = "open", at
            self.turn_id = turn_id if isinstance(turn_id, str) else None
            self.error = self.closing = None
            self.phrase = "thinking"
            self.pending.clear()
        elif kind in ("task_complete", "turn_complete", "turn_aborted"):
            if self.turn_id and isinstance(turn_id, str) and turn_id != self.turn_id:
                return  # the late end of a turn that another one replaced
            self.since = at
            self.pending.clear()
            error = payload.get("error")
            if error:
                detail = error if isinstance(error, dict) else {}
                message = detail.get("message")
                self.error = failure_reason(
                    message if isinstance(message, str) else "", detail.get("codex_error_info")
                )
            if kind == "turn_aborted":
                self.turn = "failed" if error else "stopped"
                return
            self.turn = "failed" if error else "finished"
            message = payload.get("last_agent_message")
            if isinstance(message, str):
                self.closing = closing_line(message)
        elif kind == "token_count":
            info = payload.get("info")
            usage = info.get("last_token_usage") if isinstance(info, dict) else None
            tokens = usage.get("input_tokens") if isinstance(usage, dict) else None
            if type(tokens) is int and tokens > 0:  # cached tokens are already part of it
                self.context = tokens
        elif (prompt := _prompt(payload)) is not None:
            self.prompt, self.prompt_at = prompt, at
        elif kind == "item_completed" and isinstance(payload.get("item"), dict):
            self._completed(payload["item"], at)

    def _completed(self, item: Mapping[str, Any], at: datetime | None) -> None:
        """Commands and edits that had no call of their own (made from inside another tool)."""
        call_id, kind = item.get("id"), item.get("type")
        if not isinstance(call_id, str) or call_id in self.tools:
            return
        if kind == "CommandExecution":
            self._call(call_id, "shell", {"command": item.get("command")}, at)
        elif kind == "FileChange" and isinstance(item.get("changes"), dict):
            for path in list(item["changes"])[:1]:
                self._tool(call_id, "Edit", {"file_path": path}, at, self.cwd)

    def _item(self, payload: Mapping[str, Any], at: datetime | None, offset: int) -> None:
        kind = payload.get("type")
        if not isinstance(kind, str):
            return
        raw_id = payload.get("call_id") or payload.get("id")
        call_id = raw_id if isinstance(raw_id, str) else f"offset:{offset}"
        if kind.endswith("_output"):
            self.worked = True
            self.pending.pop(call_id, None)
            self.phrase = "thinking"
        elif kind == "reasoning":
            self.worked = True
            self.phrase = "thinking"
        elif kind == "message" and payload.get("role") == "assistant":
            text = _text(payload.get("content"))
            if text.strip():
                self.worked = True
                self.phrase, self.closing = "writing a reply", closing_line(text)
        elif kind in ("function_call", "custom_tool_call", "local_shell_call", "web_search_call"):
            self.worked = True
            self.closing = None
            name, arguments = _call_of(kind, payload)
            self._call(call_id, name, arguments, at)
            if kind == "web_search_call":  # it has no output record
                self.pending.pop(call_id, None)

    def _call(
        self, call_id: str, name: str, arguments: Mapping[str, Any], at: datetime | None
    ) -> None:
        if name in _WAIT_CALLS:
            self.pending[call_id] = "waiting on a subagent"
            return
        if name == "write_stdin":  # mostly polls a command that is already listed
            self.pending[call_id] = "running a command"
            return
        workdir = arguments.get("workdir")
        cwd = self.cwd
        if isinstance(workdir, str) and workdir and "\0" not in workdir:
            cwd = cwd / workdir if cwd else Path(workdir) if Path(workdir).is_absolute() else None
        tool, tool_input = _named_as_claude(name, arguments)
        self._tool(call_id, tool, tool_input, at, cwd)
        self.phrase = self.pending[call_id] = doing_phrase(tool, tool_input)

    def _tool(
        self,
        call_id: str,
        tool: str,
        tool_input: Mapping[str, Any],
        at: datetime | None,
        cwd: Path | None,
    ) -> None:
        target, target_kind = activity_target(tool, tool_input)
        self.tools.pop(call_id, None)
        self.tools[call_id] = ToolCall(call_id, at, tool, target, target_kind, cwd)
        while len(self.tools) > MAX_TOOLS:
            del self.tools[next(iter(self.tools))]

    @property
    def doing(self) -> str | None:
        """The latest call still without a result, or else what the last record says."""
        return next(reversed(self.pending.values()), self.phrase)


def _call_of(kind: str, payload: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
    if kind in ("local_shell_call", "web_search_call"):
        action = payload.get("action")
        name = "local_shell" if kind == "local_shell_call" else "web_search"
        return name, action if isinstance(action, dict) else {}
    name = payload["name"] if isinstance(payload.get("name"), str) else "?"
    if kind == "custom_tool_call":
        return name, {"input": payload.get("input")}
    try:
        arguments = json.loads(payload.get("arguments") or "{}")
    except (TypeError, ValueError, RecursionError):
        arguments = {}
    return name, arguments if isinstance(arguments, dict) else {}


# --------------------------------------------------------------------------- file reading


@dataclass
class _Rollout:
    """A rollout file and what has been read of it so far."""

    path: Path
    identity: tuple[int, int] | None = None
    head_size: int = -1  # how much of the start was looked at
    meta: CodexMeta | None = None
    task: str | None = None
    odd: bool = False  # its first line is complete, and not understood
    seen: tuple[int, int] | None = None  # size and mtime at the last read
    end: int = 0  # everything before this offset is in ``fold``
    fold: _Fold = field(default_factory=_Fold)
    whole: bool = True  # whether reading began at the start of the file
    updated_at: datetime | None = None


class CodexReader:
    """Finds Codex sessions and says where each one stands. Made to be asked every second: a file
    is read again only when it changed, and then only what was added to it."""

    def __init__(
        self,
        codex_home: Path,
        *,
        proc_locks: Path = PROC_LOCKS,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.home = codex_home
        self.locks = WriterLocks(codex_home, proc_locks=proc_locks)
        self._monotonic = monotonic
        self._rollouts: dict[Path, _Rollout] = {}
        self._recent: tuple[float, dict[str, Path]] | None = None
        self._located: dict[str, tuple[float, Path | None]] = {}
        self._confirmed: set[tuple[str, int]] = set()  # deaths checked twice

    def read(
        self, now: datetime, *, requested: Collection[str] = (), include_all: bool = False
    ) -> tuple[list[CodexSession], tuple[str, ...]]:
        """The sessions to list and their recent subagents, and notices.

        Listed are the ``requested`` ids, every running session, and ``codex exec`` runs of the
        last days in a linked worktree that still exists. ``include_all`` adds all recent ones."""
        self.locks.refresh()
        paths = self._find(now, requested)
        rollouts: list[_Rollout] = []
        odd = 0
        for path in paths.values():
            rollout = self._rollouts.setdefault(path, _Rollout(path))
            self._read_head(rollout)
            odd += rollout.odd
            if rollout.meta is not None:
                rollouts.append(rollout)
        self._rollouts = {path: self._rollouts[path] for path in paths.values()}

        listed: list[CodexSession] = []
        for rollout in rollouts:
            meta = rollout.meta
            assert meta is not None
            wanted = meta.thread_id in requested
            if meta.kind in ("subagent", "internal") and not wanted:
                continue
            if wanted or include_all or self._worth_listing(rollout, meta, now):
                listed.append(self._session(rollout, meta))
        shown = {s.meta.thread_id for s in listed}
        parents = {r.meta.thread_id: r.meta.parent_id for r in rollouts if r.meta}
        children: list[CodexSession] = []
        for rollout in sorted(rollouts, key=_modified, reverse=True):
            meta = rollout.meta
            if meta is None or meta.parent_id is None or meta.thread_id in shown:
                continue
            root = _root(meta, parents, shown)
            if root is None or len(children) >= MAX_SUBAGENT_FILES * len(listed):
                continue
            if self.locks.state(meta.thread_id)[0] == "alive" or (
                now - _modified(rollout) <= SUBAGENT_ACTIVITY_WINDOW
            ):
                children.append(self._session(rollout, replace(meta, root_id=root)))
        notice = f"skipped {odd} Codex session(s) in a format agentview does not understand"
        return listed + children, (notice,) if odd else ()

    def occupants(self, now: datetime) -> list[Occupant]:
        """Every session of any kind that is, or may be, running, and where it works. For close,
        which must know: one whose place cannot be read is listed without any.

        Where the system does not list locks, only sessions in the middle of a turn are found."""
        self.locks.refresh()
        known = self.locks.available
        maybe: set[str] = set()
        if known:
            maybe = {i for i in self.locks.seen() if self.locks.state(i)[0] != "dead"}
        paths = self._find(now, maybe)
        found = [Occupant(i, _process_folder(self.locks.state(i)[1])) for i in maybe - paths.keys()]
        for thread_id, path in paths.items():
            if self.locks.state(thread_id)[0] == "dead":
                continue
            rollout = _Rollout(path)
            self._read_head(rollout)
            if rollout.meta is None:
                if known:
                    found.append(Occupant(thread_id, ()))
                continue
            session = self._judge(rollout, rollout.meta)
            if known or session.state == "unknown":
                last = session.summary.latest_cwd
                found.append(Occupant(thread_id, (rollout.meta.cwd, *([last] if last else []))))
        return found

    def find(self, thread_id: str, now: datetime) -> CodexSession | None:
        """One session as it stands now, or ``None`` when its file is missing or not understood."""
        sessions, _ = self.read(now, requested=(thread_id,))
        return next((s for s in sessions if s.meta.thread_id == thread_id), None)

    # ---------------------------------------------------------------- finding files

    def _find(self, now: datetime, requested: Collection[str]) -> dict[str, Path]:
        clock = self._monotonic()
        if self._recent is None or clock - self._recent[0] >= SCAN_TTL:
            self._recent = (clock, self._scan(now))
        found = self._recent[1]
        named = {i for i in requested if THREAD_ID.fullmatch(i)} | self.locks.held()
        missing = named - set(found)
        if any(i not in self._located for i in missing):  # probably just started
            found = self._scan(now)
            self._recent = (clock, found)
            missing = named - set(found)
        located = {i: path for i in missing if (path := self._locate(i, clock)) is not None}
        return {**found, **located}

    def _scan(self, now: datetime) -> dict[str, Path]:
        """Sessions written to in the last days, newest first."""
        # Folders are named for the local day a session began; a day's margin covers time zones.
        oldest = (now - RECENT - timedelta(days=1)).strftime("%Y%m%d")
        dated: list[tuple[int, str, Path]] = []
        for folder in self._days(oldest):
            for thread_id, entry in _rollouts_in(folder):
                try:
                    modified = entry.stat(follow_symlinks=False).st_mtime_ns
                except OSError:
                    continue
                if modified >= (now - RECENT).timestamp() * 1e9:
                    dated.append((modified, thread_id, Path(entry.path)))
        found: dict[str, Path] = {}
        for _, thread_id, path in sorted(dated, reverse=True)[:MAX_RECENT]:
            found.setdefault(thread_id, path)
        return found

    def _days(self, oldest: str = "") -> Iterator[Path]:
        """The day folders from ``oldest`` (YYYYMMDD) on."""
        sessions = self.home / "sessions"
        for year in _numbered(sessions, 4):
            if year < oldest[:4]:
                continue
            for month in _numbered(sessions / year, 2):
                if year + month < oldest[:6]:
                    continue
                for day in _numbered(sessions / year / month, 2):
                    if year + month + day >= oldest:
                        yield sessions / year / month / day

    def _locate(self, thread_id: str, clock: float) -> Path | None:
        """An older session by id, archived ones included. Once found it is remembered."""
        cached = self._located.get(thread_id)
        if cached is not None:
            if clock - cached[0] < LOCATE_TTL or (cached[1] is not None and cached[1].exists()):
                return cached[1]
        matches: list[tuple[int, Path]] = []
        for folder in (*self._days(), self.home / "archived_sessions"):
            for found, entry in _rollouts_in(folder):
                if found == thread_id:
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    matches.append((info.st_mtime_ns, Path(entry.path)))
        path = max(matches)[1] if matches else None
        self._located[thread_id] = (clock, path)
        return path

    def _worth_listing(self, rollout: _Rollout, meta: CodexMeta, now: datetime) -> bool:
        liveness = self.locks.state(meta.thread_id)[0]
        if liveness == "alive":
            return True
        if meta.kind == "exec":  # there may be work to review
            return in_linked_worktree(meta.cwd, by=_modified(rollout))
        return liveness == "unknown" and now - _modified(rollout) <= UNPROVEN_RECENT

    # ---------------------------------------------------------------- reading files

    def _read_head(self, rollout: _Rollout) -> None:
        """Read what the session is and its first prompt; once found they are kept."""
        try:
            info = rollout.path.stat()
            identity = (info.st_dev, info.st_ino)
            # Codex only ever adds to the file, so a shorter one is another file, even where the
            # system has given it the old one's inode.
            shorter = rollout.seen is not None and info.st_size < rollout.seen[0]
            if rollout.identity != identity or shorter:
                fresh = _Rollout(rollout.path, identity)
                rollout.__dict__.update(fresh.__dict__)
            rollout.updated_at = datetime.fromtimestamp(info.st_mtime, tz=timezone.utc)
            looked = min(info.st_size, MAX_LINE_BYTES)
            if rollout.task is not None or rollout.odd or looked == rollout.head_size:
                return
            with open_regular(rollout.path) as fh:
                data = fh.read(MAX_LINE_BYTES)
        except (OSError, OverflowError, ValueError):
            return
        rollout.head_size = len(data)
        lines = data.split(b"\n")[:-1]  # the last piece is still being written
        if not lines:
            rollout.odd = len(data) >= MAX_LINE_BYTES
            return
        if rollout.meta is None:
            match = _ROLLOUT.fullmatch(rollout.path.name)
            rollout.meta = parse_meta(_loads(lines[0]), match[1]) if match else None
            if rollout.meta is None:
                rollout.odd = True
                return
            rollout.fold = _Fold(own_from=rollout.meta.own_from)
        for line in lines[1:]:
            if b'"UserMessage"' not in line and b'"user_message"' not in line:
                continue
            record = _loads(line)
            payload = record.get("payload")
            ordinal = record.get("ordinal")
            if type(ordinal) is int and ordinal < rollout.meta.own_from:
                continue
            if record.get("type") == "event_msg" and isinstance(payload, dict):
                rollout.task = _prompt(payload)
                if rollout.task is not None:
                    return

    def _read_tail(self, rollout: _Rollout, own_from: int) -> None:
        try:
            info = rollout.path.stat()
            seen = (info.st_size, info.st_mtime_ns)
            if rollout.seen == seen:
                return
            grown = info.st_size - rollout.end
            if (
                rollout.seen is not None
                and info.st_size > rollout.seen[0]
                and grown <= TAIL_WINDOWS[-1]
            ):
                with open_regular(rollout.path) as fh:
                    fh.seek(rollout.end)
                    data = fh.read(TAIL_WINDOWS[-1])
                position = rollout.end
                for line in data.split(b"\n")[:-1]:
                    if len(line) <= MAX_LINE_BYTES:
                        rollout.fold.add(position, _loads(line))
                    position += len(line) + 1
                rollout.end = position
            else:
                self._read_afresh(rollout, own_from)
            rollout.seen = seen
        except OSError:
            return

    def _read_afresh(self, rollout: _Rollout, own_from: int) -> None:
        for window in TAIL_WINDOWS:
            records, whole = iter_tail_records(rollout.path, window)
            fold = _Fold(own_from=own_from)
            for offset, record in records:
                fold.add(offset, record)
            if whole or (fold.turn and fold.prompt):
                break
        rollout.fold, rollout.whole = fold, whole
        # Go on from the last record used: reading it twice would do no harm, missing one would.
        rollout.end = records[-1][0] if records else 0

    def _session(self, rollout: _Rollout, meta: CodexMeta) -> CodexSession:
        # The lock is read before the file: a turn that ends in between is then seen to end. A
        # process that starts in between looks dead at first, so a new death is checked again.
        session = self._judge(rollout, meta)
        if session.state == "died":
            key = (meta.thread_id, rollout.end)
            if key not in self._confirmed:
                self.locks.refresh()
                session = self._judge(rollout, meta)
                if session.state == "died":
                    self._confirmed.add(key)
        return session

    def _judge(self, rollout: _Rollout, meta: CodexMeta) -> CodexSession:
        liveness, pid = self.locks.state(meta.thread_id)
        self._read_tail(rollout, meta.own_from)
        fold = rollout.fold
        turn = fold.turn
        if turn is None and fold.worked and not rollout.whole:
            turn = "open"  # it began before the part that was read, and has not ended since
        unfinished: dict[Liveness, CodexState] = {"alive": "working", "dead": "died"}
        state: CodexState = "unknown"
        if turn == "open":
            state = unfinished.get(liveness, "unknown")
        elif turn is not None:
            state = turn
        error = DIED if state == "died" else fold.error if state == "failed" else None
        doing = fold.doing if turn == "open" else None
        return CodexSession(
            meta=meta,
            path=rollout.path,
            state=state,
            liveness=liveness,
            pid=pid,
            state_since=fold.since,
            updated_at=rollout.updated_at,
            model=fold.model,
            task=rollout.task if meta.kind != "interactive" else None,
            error=error,
            summary=TranscriptSummary(
                path=rollout.path,
                latest_cwd=fold.cwd,
                latest_at=fold.latest_at,
                title=None,
                latest_prompt=fold.prompt or rollout.task,
                latest_prompt_at=fold.prompt_at,
                doing=doing,
                tools=tuple(fold.tools.values()),
                tail_limited=not rollout.whole,
                context_tokens=fold.context,
                closing_text=error or fold.closing,
            ),
        )


def _process_folder(pid: int | None) -> tuple[Path, ...]:
    """Where a session that has recorded nothing yet was started: its process's folder."""
    try:
        return (Path(os.readlink(f"/proc/{pid}/cwd")),) if pid else ()
    except OSError:
        return ()


def subagent_running(session: CodexSession, now: datetime) -> bool:
    """Whether to list a subagent as running. Where that cannot be told, one in the middle of a
    turn counts while its file is still being written, as for Claude Code's subagents."""
    if session.state == "working":
        return True
    return (
        session.liveness == "unknown"
        and session.summary.doing is not None
        and session.updated_at is not None
        and now - session.updated_at <= SUBAGENT_RECENT
    )


def _root(meta: CodexMeta, parents: Mapping[str, str | None], shown: set[str]) -> str | None:
    """The listed session a subagent belongs under, or ``None``."""
    if meta.root_id in shown:
        return meta.root_id
    seen: set[str] = set()
    parent = meta.parent_id
    while parent is not None and parent not in seen:
        if parent in shown:
            return parent
        seen.add(parent)
        parent = parents.get(parent)
    return None


def _modified(rollout: _Rollout) -> datetime:
    return rollout.updated_at or datetime.min.replace(tzinfo=timezone.utc)


def _loads(line: bytes) -> dict[str, Any]:
    try:
        record = json.loads(line)
    except (ValueError, RecursionError):
        return {}
    return record if isinstance(record, dict) else {}


def _numbered(folder: Path, digits: int) -> list[str]:
    try:
        return sorted(n for n in os.listdir(folder) if len(n) == digits and n.isdecimal())
    except OSError:
        return []


def _rollouts_in(folder: Path) -> list[tuple[str, os.DirEntry[str]]]:
    """``(session id, entry)`` for each rollout in a folder; regular files only."""
    found = []
    try:
        with os.scandir(folder) as entries:
            for entry in entries:
                match = _ROLLOUT.fullmatch(entry.name)
                if match and entry.is_file(follow_symlinks=False):
                    found.append((match[1], entry))
    except OSError:
        return found
    return found
