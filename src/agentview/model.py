"""Immutable data model shared by the readers, the snapshot builder and the renderer.

Everything a frame shows lives in one :class:`Snapshot`. The renderer and ``--json`` both read
the same object, so the screen and the JSON output can never disagree.
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Literal

SCHEMA_VERSION = 1

AgentColor = Literal["red", "blue", "green", "yellow", "purple", "orange", "pink", "cyan"]
Liveness = Literal["alive", "dead", "unknown"]
AgentStatus = Literal["busy", "idle", "waiting", "unknown", "dead"]
ActivityKind = Literal["file", "command", "pattern", "url", "query", "text"]


# --------------------------------------------------------------------------- source models
# These are produced by the readers in ``agentview.sources`` and consumed by the snapshot
# builder. They are not part of the JSON output.


@dataclass(frozen=True, slots=True)
class SessionRecord:
    """One entry from Claude Code's session registry (``~/.claude/sessions/*.json``)."""

    session_id: str
    pid: int
    cwd: Path
    cwd_raw: str  # exactly as written by Claude Code; used to derive the transcript folder
    name: str | None
    kind: str
    raw_status: str | None
    waiting_for: str | None
    started_at: datetime | None
    updated_at: datetime | None
    status_updated_at: datetime | None
    version: str | None
    liveness: Liveness
    job_id: str | None = None  # Claude Code background jobs (kind "bg") carry a short job id


@dataclass(frozen=True, slots=True)
class ToolCall:
    """A single ``tool_use`` block found in a transcript."""

    id: str
    timestamp: datetime | None
    tool: str
    target: str
    target_kind: ActivityKind
    cwd: Path | None


@dataclass(frozen=True, slots=True)
class TranscriptSummary:
    """What the bounded tail of one transcript says about its session right now."""

    path: Path | None
    latest_cwd: Path | None
    latest_at: datetime | None
    title: str | None
    latest_prompt: str | None
    latest_prompt_at: datetime | None
    doing: str | None
    tools: tuple[ToolCall, ...]
    tail_limited: bool
    context_tokens: int | None = None  # input + cache tokens of the latest API call


# --------------------------------------------------------------------------- snapshot models


@dataclass(frozen=True, slots=True)
class Subagent:
    """A running child agent spawned by a session (``<session>/subagents/agent-*.jsonl``)."""

    id: str
    parent_session_id: str
    name: str
    description: str | None
    agent_type: str | None
    spawn_depth: int
    cwd: Path | None
    worktree_id: str | None
    status_text: str
    last_activity_at: datetime | None


@dataclass(frozen=True, slots=True)
class Agent:
    """A Claude Code session, joined with its transcript and its worktree."""

    id: str
    pid: int
    name: str
    color: AgentColor
    kind: str
    liveness: Liveness
    status: AgentStatus
    status_text: str
    status_since: datetime | None
    waiting_for: str | None
    cwd: Path
    repo_id: str | None
    worktree_id: str | None
    latest_prompt: str | None
    latest_prompt_at: datetime | None
    last_activity_at: datetime | None
    started_at: datetime | None
    subagents: tuple[Subagent, ...]
    context_tokens: int | None = None  # how full its context window is, from the latest call
    job_id: str | None = None  # a background job's id, as its registry entry gives it


@dataclass(frozen=True, slots=True)
class Activity:
    """One recent tool call, attributed to an agent (or one of its subagents)."""

    id: str
    session_id: str
    subagent_id: str | None
    timestamp: datetime | None
    agent_name: str
    agent_color: AgentColor
    tool: str
    target: str
    target_kind: ActivityKind
    repo_id: str | None
    worktree_id: str | None
    relative_target: str | None


@dataclass(frozen=True, slots=True)
class Worktree:
    """One Git worktree with its comparison to trunk and its uncommitted changes.

    Numeric facts are ``None`` when they could not be measured; ``None`` never means zero.
    """

    id: str
    repo_id: str
    path: Path
    label: str
    branch: str | None
    head_sha: str | None
    is_main: bool
    is_bare: bool
    is_detached: bool
    is_prunable: bool
    ahead: int | None
    behind: int | None
    added: int | None
    deleted: int | None
    changed: int | None
    untracked: int | None
    last_commit_at: datetime | None
    agent_ids: tuple[str, ...]
    shared: bool
    stale: bool


@dataclass(frozen=True, slots=True)
class Repo:
    """A Git repository and all of its worktrees."""

    id: str
    path: Path
    label: str
    color: str
    trunk: str | None
    worktrees: tuple[Worktree, ...]


@dataclass(frozen=True, slots=True)
class Today:
    """Totals for the local calendar day across every session active today, closed ones too."""

    local_date: date
    agents: int
    tool_calls: int
    tokens_in: int
    tokens_out: int


@dataclass(frozen=True, slots=True)
class Snapshot:
    """Everything one frame shows."""

    schema_version: int
    generated_at: datetime
    demo: bool
    agents: tuple[Agent, ...]
    activity: tuple[Activity, ...]
    repos: tuple[Repo, ...]
    today: Today
    notices: tuple[str, ...]


# --------------------------------------------------------------------------- serialisation


def _to_json(value: Any) -> Any:
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {f.name: _to_json(getattr(value, f.name)) for f in dataclasses.fields(value)}
    if isinstance(value, datetime):
        utc = value.astimezone(timezone.utc)
        return utc.strftime("%Y-%m-%dT%H:%M:%S.") + f"{utc.microsecond // 1000:03d}Z"
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Path):
        return value.as_posix()
    if isinstance(value, (tuple, list)):
        return [_to_json(v) for v in value]
    return value


def snapshot_to_dict(snapshot: Snapshot) -> dict[str, Any]:
    """Convert a snapshot into plain JSON-compatible data (schema v1)."""
    result = _to_json(snapshot)
    assert isinstance(result, dict)
    return result
