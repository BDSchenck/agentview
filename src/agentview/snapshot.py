"""Join the readers' output into one :class:`~agentview.model.Snapshot`.

This is where sessions become agents: each is matched to the worktree it is working in, its
tool calls are placed relative to their worktree, and worktrees learn which agents occupy them.
"""

from __future__ import annotations

import ntpath
import os
import posixpath
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, timezone, tzinfo
from pathlib import Path

from agentview.colors import MANAGER_COLOR, agent_color, repo_color
from agentview.model import (
    ATTENTION_ORDER,
    QUIET_AFTER,
    SCHEMA_VERSION,
    Activity,
    Agent,
    AgentColor,
    AgentStatus,
    JobState,
    Outcome,
    Repo,
    SessionRecord,
    Snapshot,
    Subagent,
    Today,
    ToolCall,
    TranscriptSummary,
    Worktree,
    attention,
)
from agentview.paths import is_dir, is_within, normalize_path, sanitize_display
from agentview.sources.codex import CodexReader, CodexSession, subagent_running
from agentview.sources.git import GitReader, RepoState, in_linked_worktree
from agentview.sources.jobs import BackgroundJob, JobReader
from agentview.sources.sessions import SessionReader, pid_liveness, without_shared_jobs
from agentview.sources.transcripts import TranscriptReader
from agentview.sources.usage import UsageLedger

MAX_ACTIVITY = 100
_STATUS_ORDER = {"waiting": 0, "busy": 1, "idle": 2, "unknown": 3, "dead": 4}
OUTCOME_TEXT: dict[Outcome, str] = {
    "working": "working",
    "needs_you": "needs you",
    "failed": "failed",
    "stopped": "stopped",
    "ready_to_review": "ready to review",
    "uncommitted_work": "finished with uncommitted work",
    "no_changes": "finished with no changes",
    "merged": "merged, can be closed",
    "nothing_to_merge": "finished, nothing to merge",
    "finished": "finished",
}
_OUTCOME_ORDER = {outcome: index for index, outcome in enumerate(OUTCOME_TEXT)}
# Interactive sessions and Claude Code background agents (``claude --bg``) are agents; other
# kinds (SDK jobs and the like) are only shown with --all.
VISIBLE_KINDS = ("interactive", "bg")
TODAY_SCAN_SECONDS = 10.0  # how often TODAY looks for transcripts of sessions that have ended
MANAGER_NAME = "agentmanager"  # pinned first; presentation only, never authority


@dataclass(frozen=True)
class _Place:
    repo_id: str
    worktree_id: str
    path: Path
    label: str


def session_status(record: SessionRecord) -> AgentStatus:
    if record.liveness == "dead":
        return "dead"
    raw = (record.raw_status or "").lower()
    if raw in ("busy", "shell"):
        return "busy"
    if raw in ("idle", "waiting"):
        return raw  # type: ignore[return-value]
    return "unknown"


def _status_text(status: AgentStatus, doing: str | None) -> str:
    return {
        "waiting": "needs you",
        "idle": "idle",
        "busy": doing or "working",
        "unknown": "status unknown",
        "dead": "not running",
    }[status]


def _rest_order(agent: Agent) -> int:
    """Among ended agents: by what they left. Those without an outcome come last."""
    if attention(agent) not in ("to_check", "to_close", "rest"):
        return 0
    return _OUTCOME_ORDER[agent.outcome] if agent.outcome else len(_OUTCOME_ORDER)


def job_outcome(
    status: AgentStatus, state: JobState | None, worktree: Worktree | None
) -> Outcome | None:
    """Where a background agent stands, or ``None`` when Claude Code's job list does not say.

    ``status`` is the registry's and is fresher than the polled ``state``, so a session that is
    busy or waiting is never called finished. ``done`` only means its last turn ended: what that
    left behind is read from Git, and stays plain "finished" where Git cannot tell.
    """
    if state is None:
        return None
    if status == "waiting" or (state == "blocked" and status != "busy"):
        return "needs_you"
    if status == "busy" or state == "working":
        return "working"
    if state == "failed" or state == "stopped":
        return state
    if worktree is None or worktree.is_main:  # changes there need not be this agent's
        return "finished"
    if worktree.changed or worktree.untracked:
        return "uncommitted_work"
    if worktree.changed is None or worktree.untracked is None or worktree.unmerged is None:
        return "finished"
    if worktree.unmerged > 0:
        return "ready_to_review"
    if worktree.merged is None:
        return "nothing_to_merge"
    return "merged" if worktree.merged else "no_changes"


class SnapshotBuilder:
    """Owns the readers (and their caches) and builds a snapshot on demand."""

    def __init__(
        self,
        *,
        claude_home: Path,
        roots: Sequence[Path] = (),
        include_all: bool = False,
        local_tz: tzinfo | None = None,
        git: GitReader | None = None,
        jobs: JobReader | None = None,
        codex: CodexReader | None = None,
        codex_names: Callable[[], Mapping[str, str]] = dict,
    ) -> None:
        """``jobs`` reads Claude Code's own list of background agents. Without it, only sessions
        in the registry are shown, and without outcomes. ``codex`` reads Codex sessions; those
        in ``codex_names`` (session id -> name) are always listed, under that name."""
        self.roots = tuple(roots)
        self.include_all = include_all
        self.local_tz = local_tz
        self.sessions = SessionReader(claude_home)
        self.transcripts = TranscriptReader(claude_home)
        self.git = git or GitReader()
        self.jobs = jobs
        self.codex = codex
        self.codex_names = codex_names
        self.usage = UsageLedger(local_tz=local_tz)
        self._topology: frozenset[tuple[str, str]] | None = None
        self._today_scan: tuple[float, date, dict[Path, str]] | None = None
        # Sessions seen live today: id -> transcript (None until one is found).
        self._seen_today: tuple[date | None, dict[str, Path | None]] = (None, {})

    def build(
        self,
        now: datetime,
        *,
        demo: bool = False,
        refresh_all: bool = False,
    ) -> Snapshot:
        """A snapshot at ``now``."""
        records, notices = self.sessions.read()
        notes: list[str] = list(notices)
        visible = [
            r
            for r in records
            if self.include_all or (r.kind in VISIBLE_KINDS and r.liveness != "dead")
        ]
        jobs, job_notes = self._jobs(records)
        notes.extend(job_notes)
        ended = self._without_session(jobs, {r.session_id for r in visible})
        if ended:
            # A job id that fits several sessions must open none of them, listed ones included.
            others = [r for r in records if r.session_id not in {e.session_id for e in ended}]
            checked = {r.session_id: r for r in without_shared_jobs((*others, *ended))}
            visible = [checked[r.session_id] for r in (*visible, *ended)]
        unknown = sum(1 for r in visible if r.liveness == "unknown")
        if unknown:
            notes.append(f"could not check whether {unknown} session(s) are still running")
        codex_names = self.codex_names()
        codex, codex_children, codex_notes = self._codex(now, codex_names)
        notes.extend(codex_notes)
        visible += [s.record(codex_names.get(sid)) for sid, s in codex.items()]

        summaries: dict[str, TranscriptSummary] = {}
        # Every subagent written to recently, as (subagent, summary, running). Running ones are
        # listed under their agent; finished ones still contribute their tool calls to ACTIVITY.
        recent: dict[str, list[tuple[Subagent, TranscriptSummary, bool]]] = {}
        for record in visible:
            if record.provider == "codex":
                sid = record.session_id
                summaries[sid] = codex[sid].summary
                recent[sid] = [
                    (s.subagent(sid), s.summary, subagent_running(s, now))
                    for s in codex_children
                    if s.meta.root_id == sid
                ]
                continue
            path = self.transcripts.locate(record)
            summaries[record.session_id] = self.transcripts.summarize(path)
            alive = record.liveness != "dead"
            recent[record.session_id] = (
                self.transcripts.recent_subagents(record, path, now) if alive else []
            )
        subagents = {
            sid: [(sub, summary) for sub, summary, running in subs if running]
            for sid, subs in recent.items()
        }

        def effective_cwd(record: SessionRecord) -> Path:
            latest = summaries[record.session_id].latest_cwd
            if latest is None or (record.liveness == "dead" and not is_dir(latest)):
                return record.cwd
            return latest

        cwds = [effective_cwd(r) for r in visible]
        cwds += [s.cwd for subs in subagents.values() for s, _ in subs if s.cwd]
        # When agents arrive, leave or move, worktrees have usually been added or removed with
        # them: rediscover now instead of waiting out the discovery cache.
        topology = frozenset((r.session_id, normalize_path(effective_cwd(r))) for r in visible)
        if self._topology is not None and topology != self._topology:
            self.git.forget_discovery()
        self._topology = topology
        repo_states, git_notes = self.git.collect(cwds, self.roots, refresh_all=refresh_all)
        notes.extend(git_notes)

        repos, places = _label_repos(repo_states)

        def place_of(path: Path | None) -> _Place | None:
            if path is None:
                return None
            best: _Place | None = None
            for place in places:
                if is_within(path, place.path) and (
                    best is None or len(normalize_path(place.path)) > len(normalize_path(best.path))
                ):
                    best = place
            return best

        worktrees = {wt.id: wt for repo in repos for wt in repo.worktrees}
        names = _agent_names(visible, summaries)
        agents: list[Agent] = []
        activity: list[Activity] = []
        for record in visible:
            summary = summaries[record.session_id]
            status = session_status(record)
            cwd = effective_cwd(record)
            place = place_of(cwd)
            name = names[record.session_id]
            is_manager = record.name == MANAGER_NAME
            color = MANAGER_COLOR if is_manager else agent_color(record.session_id)
            subs = tuple(
                replace(sub, worktree_id=(p.worktree_id if (p := place_of(sub.cwd)) else None))
                for sub, _ in subagents[record.session_id]
            )
            background = record.kind == "bg"
            job = jobs.get(record.session_id) if background else None
            state = job.state if job else None
            if record.provider == "codex":
                state, task = codex[record.session_id].job_state, codex[record.session_id].task
            else:
                task = self.transcripts.first_prompt(summary.path) if background else None
            outcome = job_outcome(
                status, state, worktrees.get(place.worktree_id) if place else None
            )
            waiting_for = record.waiting_for
            if waiting_for is None and job and outcome == "needs_you":
                waiting_for = job.waiting_for
            # "needs you 6h" must be the time it began to wait, so no stand-in is used for it.
            since = record.status_updated_at
            if since is None and status != "waiting" and outcome != "needs_you":
                since = record.updated_at
            if since is None and record.liveness == "dead":
                since = summary.latest_at
            agents.append(
                Agent(
                    id=record.session_id,
                    job_id=record.job_id,
                    pid=record.pid or None,
                    name=name,
                    color=color,
                    kind=record.kind,
                    provider=record.provider,
                    liveness=record.liveness,
                    status=status,
                    status_text=_status_text(status, summary.doing),
                    status_since=since,
                    waiting_for=(
                        sanitize_display(waiting_for, limit=200) or None if waiting_for else None
                    ),
                    cwd=cwd,
                    repo_id=place.repo_id if place else None,
                    worktree_id=place.worktree_id if place else None,
                    latest_prompt=summary.latest_prompt,
                    latest_prompt_at=summary.latest_prompt_at,
                    last_activity_at=summary.latest_at,
                    started_at=record.started_at,
                    subagents=subs,
                    context_tokens=summary.context_tokens,
                    job_state=state,
                    outcome=outcome,
                    outcome_text=OUTCOME_TEXT[outcome] if outcome else None,
                    task=task,
                    result=summary.closing_text if outcome not in (None, "working") else None,
                    quiet_since=(
                        self._last_sign(record, summary, now, codex_children)
                        if status == "busy"
                        else None
                    ),
                )
            )
            producers = [(None, name, summary)] + [
                (sub.id, f"{name}/{sub.name}", sub_summary)
                for sub, sub_summary, _running in recent[record.session_id]
            ]
            for sub_id, label, source in producers:
                for call in source.tools:
                    activity.append(
                        _activity(record.session_id, sub_id, label, color, call, place_of)
                    )

        managers = {r.session_id for r in visible if r.name == MANAGER_NAME}
        agents.sort(
            key=lambda a: (
                a.id not in managers,
                ATTENTION_ORDER[attention(a)],
                _rest_order(a),
                _STATUS_ORDER[a.status],
                a.name.casefold(),
                a.id,
            )
        )
        activity.sort(key=lambda a: a.id)
        activity.sort(
            key=lambda a: a.timestamp or datetime.min.replace(tzinfo=timezone.utc), reverse=True
        )

        repos = _attach_agents(repos, agents)
        today = self._today(records, summaries, now)
        return Snapshot(
            schema_version=SCHEMA_VERSION,
            generated_at=now,
            demo=demo,
            agents=tuple(agents),
            activity=tuple(activity[:MAX_ACTIVITY]),
            repos=repos,
            today=today,
            notices=tuple(dict.fromkeys(notes)),
        )

    def _last_sign(
        self,
        record: SessionRecord,
        summary: TranscriptSummary,
        now: datetime,
        codex_children: Sequence[CodexSession],
    ) -> datetime | None:
        """When a session or any of its subagents last did something that was recorded. Unknown
        without a dated transcript record: silence cannot be told from a file we cannot read."""
        if summary.path is None or summary.latest_at is None:
            return None
        signs = [summary.latest_at, record.status_updated_at, record.updated_at]
        if record.provider == "codex":
            signs += [s.updated_at for s in codex_children if s.meta.root_id == record.session_id]
        # Only asked when it matters: a subagent can be at work while its parent waits for it.
        elif now - summary.latest_at > QUIET_AFTER:
            signs.append(self.transcripts.subagents_written_at(summary.path, record.session_id))
        return max(sign for sign in signs if sign is not None)

    def _jobs(
        self, records: Sequence[SessionRecord]
    ) -> tuple[dict[str, BackgroundJob], tuple[str, ...]]:
        """Claude Code's background jobs by session id, asked for again sooner when the registry
        shows that one came, went or changed status."""
        if self.jobs is None:
            return {}, ()
        changes = frozenset(
            (r.session_id, r.raw_status, r.liveness) for r in records if r.kind == "bg"
        )
        jobs, notices = self.jobs.read(changes)
        return {job.session_id: job for job in jobs}, notices

    def _codex(
        self, now: datetime, names: Mapping[str, str]
    ) -> tuple[dict[str, CodexSession], list[CodexSession], tuple[str, ...]]:
        """Codex sessions by id, their recent subagents, and notices."""
        if self.codex is None:
            return {}, [], ()
        sessions, notices = self.codex.read(
            now, requested=names.keys(), include_all=self.include_all
        )
        children = [s for s in sessions if s.meta.kind == "subagent"]
        others = {s.meta.thread_id: s for s in sessions if s.meta.kind != "subagent"}
        return others, children, notices

    def _without_session(
        self, jobs: dict[str, BackgroundJob], shown: set[str]
    ) -> list[SessionRecord]:
        """Listed jobs the registry no longer shows, because Claude Code ended their process.

        One that is not finished (working or blocked) is always kept. A finished one is kept
        while it is in a linked worktree that still exists: there may be work to review there,
        and jobs without one would otherwise pile up on screen for ever."""
        kept = []
        for job in jobs.values():
            if job.session_id in shown:
                continue
            record = SessionRecord(
                session_id=job.session_id,
                pid=job.pid or 0,
                cwd=Path(job.cwd),
                cwd_raw=job.cwd,
                name=job.name,
                kind="bg",
                raw_status=job.status,
                waiting_for=job.waiting_for,
                started_at=job.started_at,
                updated_at=None,
                status_updated_at=None,
                version=None,
                liveness=pid_liveness(job.pid) if job.pid else "dead",
                job_id=job.job_id,
            )
            if not self.include_all and job.state not in ("working", "blocked"):
                if not in_linked_worktree(record.cwd):  # it may have moved into one since
                    path = self.transcripts.locate(record)
                    latest = self.transcripts.summarize(path).latest_cwd
                    if latest is None or not in_linked_worktree(latest):
                        continue
            kept.append(record)
        return kept

    def _today(
        self,
        records: Sequence[SessionRecord],
        summaries: dict[str, TranscriptSummary],
        now: datetime,
    ) -> Today:
        """Totals for the local day. A session counts when it is live, was seen live earlier
        in this run, or has activity dated today (an assistant record) in its transcript or a
        subagent's, of any kind; ended sessions keep counting."""
        live = [r for r in records if r.liveness != "dead"]
        local_date = now.astimezone(self.local_tz).date()
        day, seen = self._seen_today
        if day != local_date:
            seen = {}
            self._seen_today = (local_date, seen)
        files = dict(self._transcripts_today(local_date))  # transcript -> its session
        for record in live:  # remembered by id: counted even without a transcript
            summary = summaries.get(record.session_id)
            path = summary.path if summary else None
            seen[record.session_id] = path or seen.get(record.session_id)
        for session_id, parent in seen.items():  # fresher than the scan, which is cached
            if parent is None:
                continue
            files[parent] = session_id
            for child in self.transcripts.subagent_files(parent, session_id):
                if self._modified_on(child, local_date):
                    files[child] = session_id
        totals = self.usage.update(files, now)
        active = {files[path] for path in self.usage.active_paths()}
        agents = len(set(seen) | active)
        return Today(local_date, agents, totals.tool_calls, totals.tokens_in, totals.tokens_out)

    def _modified_on(self, path: Path, day: date) -> bool:
        try:
            modified = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
            return modified.astimezone(self.local_tz).date() == day
        except (OSError, OverflowError, ValueError):
            return False

    def _transcripts_today(self, day: date) -> dict[Path, str]:
        """Every transcript and subagent transcript written to today, with its session's id.
        Links are not followed. Rescanned at most every ``TODAY_SCAN_SECONDS``."""
        clock = time.monotonic()
        if self._today_scan is not None:
            scanned_at, scanned_day, found = self._today_scan
            if scanned_day == day and clock - scanned_at < TODAY_SCAN_SECONDS:
                return found
        found = {}
        for folder in _entries(self.transcripts.projects):
            for entry in _entries(Path(folder.path)):
                try:
                    path = Path(entry.path)
                    if entry.is_file(follow_symlinks=False):
                        if path.suffix == ".jsonl" and self._modified_on(path, day):
                            found[path] = path.stem
                    elif entry.is_dir(follow_symlinks=False):  # <session>/subagents/*.jsonl
                        for child in self.transcripts.subagent_files(path, entry.name):
                            if self._modified_on(child, day):
                                found[child] = entry.name
                except OSError:
                    continue  # one unreadable entry never hides the rest
        self._today_scan = (clock, day, found)
        return found


def _entries(directory: Path) -> list[os.DirEntry[str]]:
    """A folder's entries; [] if it cannot be read."""
    try:
        with os.scandir(directory) as scan:
            return list(scan)
    except OSError:
        return []


def _agent_names(
    records: list[SessionRecord], summaries: dict[str, TranscriptSummary]
) -> dict[str, str]:
    base: dict[str, str] = {}
    for record in records:
        raw = record.name or summaries[record.session_id].title or f"agent-{record.session_id[:8]}"
        base[record.session_id] = (
            sanitize_display(raw, limit=120) or f"agent-{record.session_id[:8]}"
        )
    counts = Counter(base.values())
    return {sid: (f"{name}-{sid[-6:]}" if counts[name] > 1 else name) for sid, name in base.items()}


def _label_repos(states: tuple[RepoState, ...]) -> tuple[tuple[Repo, ...], list[_Place]]:
    """Give every repository a unique label and colour, and every worktree a label."""
    ordered = sorted(states, key=lambda s: (s.path.name.casefold(), s.id))
    counts = Counter(s.path.name.casefold() for s in ordered)
    repos: list[Repo] = []
    places: list[_Place] = []
    for index, state in enumerate(ordered):
        label = state.path.name or str(state.path)
        if label.endswith(".git") and len(label) > 4:
            label = label[:-4]
        if counts[state.path.name.casefold()] > 1:
            label = f"{state.path.parent.name}/{label}"
        worktrees: list[Worktree] = []
        seen: Counter[str] = Counter()
        for wt in sorted(
            state.worktrees, key=lambda w: (not w.is_main, normalize_path(w.entry.path))
        ):
            entry, facts = wt.entry, wt.facts
            wt_label = label if wt.is_main else (entry.path.name or str(entry.path))
            seen[wt_label] += 1
            if seen[wt_label] > 1:
                wt_label = f"{wt_label}-{seen[wt_label]}"
            wt_id = normalize_path(entry.path)
            # A measurement's HEAD and branch are fresher than the cached worktree listing.
            measured = facts.identity
            worktrees.append(
                Worktree(
                    id=wt_id,
                    repo_id=state.id,
                    path=entry.path,
                    label=wt_label,
                    branch=facts.branch if measured else entry.branch,
                    head_sha=facts.head if measured else entry.head,
                    is_main=wt.is_main,
                    is_bare=entry.is_bare,
                    is_detached=facts.detached if measured else entry.is_detached,
                    is_prunable=entry.is_prunable,
                    ahead=facts.ahead,
                    behind=facts.behind,
                    added=facts.added,
                    deleted=facts.deleted,
                    changed=facts.changed,
                    untracked=facts.untracked,
                    last_commit_at=facts.last_commit_at,
                    agent_ids=(),
                    shared=False,
                    stale=wt.stale,
                    unmerged=facts.unmerged,
                    merged=facts.merged,
                )
            )
            if not entry.is_bare:
                places.append(_Place(state.id, wt_id, entry.path, wt_label))
        repos.append(
            Repo(state.id, state.path, label, repo_color(index), state.trunk, tuple(worktrees))
        )
    return tuple(repos), places


def _attach_agents(repos: tuple[Repo, ...], agents: list[Agent]) -> tuple[Repo, ...]:
    """Record which agents sit in each worktree, and flag worktrees shared by active agents."""
    result: list[Repo] = []
    for repo in repos:
        worktrees = []
        for wt in repo.worktrees:
            occupants = [a for a in agents if a.worktree_id == wt.id and a.status != "dead"]
            active = sum(1 for a in occupants if a.status in ("busy", "waiting"))
            worktrees.append(
                replace(wt, agent_ids=tuple(a.id for a in occupants), shared=active >= 2)
            )
        result.append(replace(repo, worktrees=tuple(worktrees)))
    return tuple(result)


def _activity(
    session_id: str,
    sub_id: str | None,
    label: str,
    color: AgentColor,
    call: ToolCall,
    place_of: Callable[[Path | None], _Place | None],
) -> Activity:
    place = None
    relative = None
    if call.target_kind == "file":
        target_path = Path(call.target)
        if not target_path.is_absolute() and call.cwd is not None:
            target_path = call.cwd / target_path
        place = place_of(target_path)
        if place is not None:
            relative = _relative(target_path, place.path)
    if place is None:
        place = place_of(call.cwd)
    return Activity(
        id=f"{session_id}/{sub_id.split('/')[-1] if sub_id else 'main'}/{call.id}",
        session_id=session_id,
        subagent_id=sub_id,
        timestamp=call.timestamp,
        agent_name=label,
        agent_color=color,
        tool=call.tool,
        target=call.target,
        target_kind=call.target_kind,
        repo_id=place.repo_id if place else None,
        worktree_id=place.worktree_id if place else None,
        relative_target=relative,
    )


def _relative(path: Path, base: Path) -> str | None:
    windows = os.name == "nt"
    relpath = ntpath.relpath if windows else posixpath.relpath
    target, root = normalize_path(path), normalize_path(base)
    try:
        rel = relpath(target, root)
    except ValueError:
        return None
    if windows:
        rel = rel.replace("\\", "/")  # on POSIX a backslash is part of a file name
    if rel == ".." or rel.startswith("../"):
        return None
    if windows:
        # normalize_path case-folds on Windows; recover the original spelling of the tail.
        original = str(path).replace("\\", "/")
        if len(original) >= len(rel) and original[-len(rel) :].casefold() == rel:
            rel = original[-len(rel) :]
    return rel
