"""Who is in an agent's worktree, by every account there is: Claude Code's session registry and
transcripts, its own list of background jobs, and Codex's sessions and their locks. ``close`` asks
before it removes anything, and ``spawn`` before it takes back a worktree nothing started in."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

from agentview.claude import ClaudeClient, NativeAgent
from agentview.lifecycle import refuse
from agentview.managed import ManagedAgent
from agentview.model import MANAGER_NAME
from agentview.paths import is_within, normalize_path
from agentview.snapshot import session_status
from agentview.sources.codex import CodexReader
from agentview.sources.sessions import SessionReader
from agentview.sources.transcripts import (
    TranscriptReader,
    latest_cwd,
    read_meta,
    session_evidence,
)

CHILD_WINDOW = 24 * 3600.0  # older unfinished subagents are leftovers from a crash


@dataclass(frozen=True)
class Occupancy:
    registered: bool  # the target still has a live registry entry
    status: str | None  # its status in agentview's snapshot, when registered
    children: int  # its unfinished subagents, however long they have been quiet
    others: tuple[str, ...]  # other live agents or subagents inside the worktree
    manager_passing: bool  # agentmanager is one of them, only by the folder it last worked in
    uncertain: str | None  # why this is not the whole truth, or None when everything was read


def occupancy(home: Path, record: ManagedAgent, reader: CodexReader) -> Occupancy:
    """Who is in the worktree: sessions of Claude Code and of Codex. Whatever cannot be read is
    reported as ``uncertain``: silence is never taken for absence."""
    found = claude_occupancy(home, record)
    others, uncertain = _codex_occupants(record, reader)
    return replace(found, others=(*found.others, *others), uncertain=found.uncertain or uncertain)


def claude_occupancy(home: Path, record: ManagedAgent) -> Occupancy:
    """Claude Code's part of :func:`occupancy`, from its registry and transcripts."""
    folders, complete = TranscriptReader(home).project_folders()
    records, notices = SessionReader(home).read_all()
    doubts = [n for n in notices if n.startswith("skipped")]
    if not complete:
        doubts.append("the project folders could not be listed")
    registered, status, manager_passing = False, None, False
    others: list[str] = []
    live = [r for r in records if r.liveness != "dead"]
    processes: dict[str, set[int]] = {}
    for session in live:
        processes.setdefault(session.session_id, set()).add(session.pid)
    for session in live:
        name = session.name or session.session_id[:8]
        if len(processes[session.session_id]) > 1:
            # They write one transcript, so it cannot say where each of them is.
            doubts.append(f"{name} runs in more than one process")
        if session.session_id == record.session_id:
            registered = True
            if status in (None, "idle"):  # two processes with one id: the busier one counts
                status = session_status(session)
            continue
        parents, children, complete = session_evidence(folders, session.session_id)
        if not complete:
            doubts.append(f"{name}'s files could not all be examined")
        # Where it was started and where any copy of its transcript says it last worked: if one
        # of them is inside, it is an occupant.
        places = [session.cwd]
        for parent in parents:
            cwd, certain = latest_cwd(parent)
            if cwd is not None:
                places.append(cwd)
            elif not certain:
                doubts.append(f"it is unknown where {name} is working")
        if any(is_within(place, record.worktree) for place in places):
            others.append(name)
            if session.name == MANAGER_NAME and not is_within(session.cwd, record.worktree):
                manager_passing = True
        for child in _unfinished(children):
            cwd, _ = latest_cwd(child)
            if cwd is None:
                doubts.append(f"it is unknown where {name}/{child.stem} is working")
            elif is_within(cwd, record.worktree):
                others.append(f"{name}/{child.stem}")
    mine: list[Path] = []
    if record.session_id is not None:  # its subagents count even once its own entry is gone
        _, mine, complete = session_evidence(folders, record.session_id)
        if not complete:
            doubts.append("its files could not all be examined")
    uncertain = doubts[0] if doubts else None
    return Occupancy(
        registered, status, len(_unfinished(mine)), tuple(others), manager_passing, uncertain
    )


def _codex_occupants(record: ManagedAgent, reader: CodexReader) -> tuple[list[str], str | None]:
    """The other Codex sessions running in the worktree, and why there may be more, if so."""
    others, uncertain = [], None
    for session in reader.occupants(datetime.now(timezone.utc)):
        if session.thread_id == record.session_id:
            continue
        if any(is_within(place, record.worktree) for place in session.places):
            others.append(f"Codex session {session.thread_id}")
        elif not session.places:
            uncertain = f"it is unknown where Codex session {session.thread_id} is working"
    return others, uncertain


def _unfinished(children: list[Path]) -> list[Path]:
    """The subagents not marked finished. The readout hides quiet ones; close must not."""
    cutoff = datetime.now(timezone.utc).timestamp() - CHILD_WINDOW
    unfinished = []
    for child in children:
        try:
            if child.stat().st_mtime < cutoff:
                continue
        except OSError:
            pass  # cannot tell how old it is: assume it may still be working
        meta = read_meta(child.with_name(child.name[: -len(".jsonl")] + ".meta.json"))
        if meta.get("finished") is not True:
            unfinished.append(child)
    return unfinished


def native_job(record: ManagedAgent, claude: ClaudeClient) -> NativeAgent | None:
    """The agent's job in Claude Code's list, checked against the record; None once removed.

    Any other running background job inside the worktree is a reason to refuse.
    """
    agents = claude.list_agents()
    for agent in agents:
        if (
            agent.job_id != record.job_id
            and agent.running
            and (agent.cwd is None or is_within(agent.cwd, record.worktree))
        ):
            where = "in its worktree" if agent.cwd is not None else "in an unknown folder"
            raise refuse(
                "foreign_occupant",
                f"Refusing to close {record.name}: background job {agent.job_id} is running "
                f"{where}.",
                f"Inspect it with `claude attach {agent.job_id}`.",
            )
    if record.job_id is None:
        return None  # launch was never confirmed, and nothing Claude knows of runs there
    native = next((a for a in agents if a.job_id == record.job_id), None)
    if native is not None and (
        native.session_id != record.session_id
        or native.name != record.name
        or native.cwd is None
        or normalize_path(native.cwd) != normalize_path(record.worktree)
    ):
        raise refuse(
            "identity_mismatch",
            f"Refusing to close {record.name}: background job {record.job_id} no longer "
            "matches the agent agentview started.",
        )
    return native
