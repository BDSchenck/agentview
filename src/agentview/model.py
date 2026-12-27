"""Immutable data model shared by the readers, the snapshot builder and the renderer.

Everything a frame shows lives in one :class:`Snapshot`. The renderer and ``--json`` both read
the same object, so the screen and the JSON output can never disagree.
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal, get_args

SCHEMA_VERSION = 1
MANAGER_NAME = "agentmanager"  # whose name puts it first on screen, and grants nothing

AgentColor = Literal["red", "blue", "green", "yellow", "purple", "orange", "pink", "cyan"]
Liveness = Literal["alive", "dead", "unknown"]
AgentStatus = Literal["busy", "idle", "waiting", "unknown", "dead"]
Provider = Literal["claude", "codex"]  # whose agent it is: Claude Code or the OpenAI Codex CLI
# Claude Code's own state for a background job. "done" only says that its last turn ended.
JobState = Literal["working", "blocked", "done", "failed", "stopped"]
# Where a background agent stands: its job state read together with its worktree's Git facts.
Outcome = Literal[
    "working",
    "needs_you",
    "failed",
    "stopped",
    "ready_to_review",
    "uncommitted_work",
    "no_changes",
    "merged",
    "nothing_to_merge",
    "finished",
]
Weight = Literal["tiny", "normal", "risky"]  # what a mistake in a change that is landed would cost
# Where the pull request of such a change stands.
PullState = Literal[
    "in_review",  # none of the others, or it cannot be told
    "checks_running",
    "checks_failed",
    "changes_requested",  # the commit status "review" failed
    "ready_to_merge",
    "needs_your_ok",  # ready, but risky: only the user may say so
]
Attention = Literal[
    "needs_you", "failed", "ready_to_review", "to_check", "working", "to_close", "rest"
]  # most urgent first
ATTENTION_ORDER: dict[str, int] = {name: i for i, name in enumerate(get_args(Attention))}
QUIET_AFTER = timedelta(minutes=10)  # a busy agent silent for longer is shown as quiet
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
    liveness: Liveness
    job_id: str | None = None  # Claude Code background jobs (kind "bg") carry a short job id
    provider: Provider = "claude"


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
    latest_cwd: Path | None = None
    latest_at: datetime | None = None
    title: str | None = None
    latest_prompt: str | None = None
    latest_prompt_at: datetime | None = None
    doing: str | None = None
    tools: tuple[ToolCall, ...] = ()
    tail_limited: bool = False  # the latest prompt or activity may lie before the part read
    context_tokens: int | None = None  # input + cache tokens of the latest API call
    closing_text: str | None = None  # first useful line of a reply nothing has followed yet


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


# "waiting": reviewed, and nothing blocks it, but it needs the user's yes.
Verdict = Literal["failed", "passed", "waiting"]


@dataclass(frozen=True, slots=True)
class PullRequest:
    """What GitHub said at ``read_at`` about an agent's change while ``agentview land`` has it."""

    number: int
    url: str
    state: PullState
    checks: Literal["running", "failed", "passed"] | None  # None: GitHub has none for ``commit``
    review: Verdict | None  # the status "review" of ``commit``; None: not yet
    commit: str  # the pull request's head
    read_at: datetime


@dataclass(frozen=True, slots=True)
class Agent:
    """A Claude Code or Codex session, joined with its transcript and its worktree."""

    id: str
    pid: int | None  # None for a background agent whose process has ended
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
    provider: Provider = "claude"
    job_id: str | None = None  # a background job's id, as Claude Code gives it
    # Background agents only; None means unknown.
    job_state: JobState | None = None
    outcome: Outcome | None = None
    outcome_text: str | None = None
    task: str | None = None  # its first human prompt
    result: str | None = None  # first useful line of its closing message, in its own words
    # A busy agent's last sign of activity, its subagents' included. None: not busy, or unknown.
    quiet_since: datetime | None = None
    pull_request: PullRequest | None = None  # only while its change is being landed
    pull_request_error: str | None = None  # why the last question about it has no answer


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
    # Linked worktrees only. Trunk here is any of: the compared trunk, its local branch, and the
    # main checkout's branch (where work is merged, possibly ahead of the remote).
    unmerged: int | None = None  # commits that no trunk has
    # True: commits made in this worktree are all in a trunk. False: some are not, or none were
    # made here. None: it cannot be told.
    merged: bool | None = None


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


def asks_user(agent: Agent) -> bool:
    """Whether the agent itself waits for an answer or an approval."""
    return agent.status == "waiting" or agent.outcome == "needs_you"


def attention(agent: Agent) -> Attention:
    """How urgently an agent wants the user, for the order of AGENTS and the header's counts."""
    pull = agent.pull_request
    if asks_user(agent) or (pull is not None and pull.state == "needs_your_ok"):
        return "needs_you"
    if agent.outcome == "failed":
        return "failed"
    if agent.outcome == "ready_to_review":
        return "ready_to_review" if pull is None else "rest"  # its land agent has it now
    if agent.status == "busy" or agent.outcome == "working":
        return "working"
    if agent.outcome in ("stopped", "uncommitted_work", "no_changes", "nothing_to_merge"):
        return "to_check"  # it ended, but not with work that is ready
    if agent.outcome == "merged":
        return "to_close"
    return "rest"


# --------------------------------------------------------------------------- serialisation


def utc_stamp(when: datetime) -> str:
    """RFC 3339 in UTC, with milliseconds."""
    utc = when.astimezone(timezone.utc)
    return utc.strftime("%Y-%m-%dT%H:%M:%S.") + f"{utc.microsecond // 1000:03d}Z"


def _to_json(value: Any) -> Any:
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {f.name: _to_json(getattr(value, f.name)) for f in dataclasses.fields(value)}
    if isinstance(value, datetime):
        return utc_stamp(value)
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
