"""Read-only Git queries: which repositories and worktrees exist, and what state each is in.

Every command runs with ``--no-optional-locks`` (so agentview never takes ``index.lock`` away
from an agent), a short timeout, no shell, lazy fetching turned off, and none of the caller's
``GIT_*`` environment variables. Results are cached briefly so watch mode only measures a few
worktrees per refresh.
"""

from __future__ import annotations

import os
import re
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path

from agentview.paths import exists, is_dir, is_file, normalize_path

DISCOVERY_TTL = 10.0
FACTS_TTL = 3.0
STALE_AFTER = 15.0
MAX_REFLOG = 200
_ZERO_SHA = re.compile(r"^0+$")
# Reflog subjects of steps that made a commit in this worktree.
_COMMITTED = re.compile(
    r"(?:commit|cherry-pick|revert|am)\b|rebase.*\((?:pick|reword|edit|squash|fixup|continue)\)"
)
_CREATED = re.compile(r"$|reset: moving to HEAD$")  # the entries `git worktree add` leaves


def git_environment(base: dict[str, str] | None = None) -> dict[str, str]:
    """The environment for read-only Git queries.

    Every inherited ``GIT_*`` variable is dropped: ``GIT_DIR`` would point queries at the wrong
    repository, ``GIT_TRACE`` would make them write to a file, and ``GIT_CONFIG_*`` could inject
    configuration. Lazy fetching is disabled so a partial clone never reaches the network.
    """
    source = dict(os.environ if base is None else base)
    env = {k: v for k, v in source.items() if not k.upper().startswith("GIT_")}
    env.update({"LC_ALL": "C", "LANG": "C", "GIT_TERMINAL_PROMPT": "0", "GIT_NO_LAZY_FETCH": "1"})
    return env


@dataclass(frozen=True)
class WorktreeEntry:
    """One record from ``git worktree list --porcelain``."""

    path: Path
    head: str | None
    branch: str | None
    is_bare: bool = False
    is_detached: bool = False
    is_prunable: bool = False


@dataclass(frozen=True)
class WorktreeFacts:
    """Measured state of one worktree. ``None`` means "could not measure"."""

    ahead: int | None = None
    behind: int | None = None
    added: int | None = None
    deleted: int | None = None
    changed: int | None = None
    untracked: int | None = None
    last_commit_at: datetime | None = None
    # HEAD as measured, fresher than the cached worktree listing. ``identity`` is False when
    # status could not be read; then ``head``, ``branch`` and ``detached`` mean nothing.
    identity: bool = False
    head: str | None = None  # None with identity=True: an unborn branch
    branch: str | None = None
    detached: bool = False
    unmerged: int | None = None  # see model.Worktree
    merged: bool | None = None


@dataclass(frozen=True)
class StatusInfo:
    """What one ``git status --porcelain=v2 --branch -z`` says."""

    changed: int
    untracked: int
    head: str | None  # None on an unborn branch
    branch: str | None  # None when detached
    detached: bool


@dataclass(frozen=True)
class WorktreeState:
    entry: WorktreeEntry
    facts: WorktreeFacts
    is_main: bool
    stale: bool


@dataclass(frozen=True)
class RepoState:
    id: str  # normalised common Git directory
    path: Path  # main worktree (or the bare repository itself)
    # Short display name, e.g. "main" or "origin/main". The main checkout is compared with this,
    # linked worktrees with the main checkout's branch (or with this when it has none).
    trunk: str | None
    worktrees: tuple[WorktreeState, ...]


@dataclass
class _RepoCache:
    checked_at: float
    path: Path
    trunk_ref: str | None
    linked_ref: str | None  # what linked worktrees are compared with
    merge_refs: tuple[str, ...]  # everywhere finished work may have been merged into
    entries: tuple[WorktreeEntry, ...]


# (worktree id, entry, ref it is compared with, refs its work may be merged into)
_Measurable = tuple[str, WorktreeEntry, "str | None", tuple[str, ...]]


@dataclass
class _FactsCache:
    measured_at: float
    facts: WorktreeFacts


@dataclass
class _Caches:
    common_dir: dict[str, tuple[float, str | None]] = field(default_factory=dict)
    repos: dict[str, _RepoCache] = field(default_factory=dict)
    facts: dict[str, _FactsCache] = field(default_factory=dict)


# --------------------------------------------------------------------------- parsers


def parse_worktree_porcelain(data: bytes) -> tuple[WorktreeEntry, ...]:
    """Parse ``git worktree list --porcelain -z``."""
    entries: list[WorktreeEntry] = []
    current: dict[str, object] = {}

    def flush() -> None:
        if "worktree" in current:
            head = current.get("HEAD")
            branch = current.get("branch")
            entries.append(
                WorktreeEntry(
                    path=Path(str(current["worktree"])),
                    head=None if not head or _ZERO_SHA.match(str(head)) else str(head),
                    branch=_short_ref(str(branch)) if branch else None,
                    is_bare="bare" in current,
                    is_detached="detached" in current,
                    is_prunable="prunable" in current,
                )
            )
        current.clear()

    for token in data.decode("utf-8", errors="replace").split("\0"):
        if not token:
            flush()
            continue
        key, _, value = token.partition(" ")
        current[key] = value
    flush()
    return tuple(entries)


def parse_status_porcelain(data: bytes) -> StatusInfo:
    """Parse ``git status --porcelain=v2 --branch -z``: HEAD, branch and change counts."""
    changed = untracked = 0
    head: str | None = None
    branch: str | None = None
    detached = False
    tokens = data.decode("utf-8", errors="replace").split("\0")
    index = 0
    while index < len(tokens):
        token = tokens[index]
        index += 1
        if token.startswith("# branch.oid "):
            oid = token[len("# branch.oid ") :]
            head = None if oid == "(initial)" else oid
        elif token.startswith("# branch.head "):
            name = token[len("# branch.head ") :]
            detached = name == "(detached)"
            branch = None if detached else name
        elif token.startswith(("1 ", "u ")):
            changed += 1
        elif token.startswith("2 "):
            changed += 1
            index += 1  # renames and copies are followed by their original path
        elif token.startswith("? "):
            untracked += 1
    return StatusInfo(changed, untracked, head, branch, detached)


def parse_shortstat(text: str) -> tuple[int, int]:
    """``(insertions, deletions)`` from ``git diff --shortstat``; empty output is zero."""
    added = re.search(r"(\d+) insertion", text)
    deleted = re.search(r"(\d+) deletion", text)
    return (int(added.group(1)) if added else 0, int(deleted.group(1)) if deleted else 0)


def in_linked_worktree(path: Path, *, by: datetime | None = None) -> bool:
    """Is this existing folder inside a linked worktree (``git worktree add``)? Answered from its
    ``.git`` file, without running Git. With ``by``, only one that was made by then: a worktree can be
    removed and another made in its place."""
    if not is_dir(path):
        return False
    for folder in (path, *path.parents):
        marker = folder / ".git"
        if is_dir(marker):
            return False  # a main checkout
        if not is_file(marker):
            continue
        try:
            with marker.open("rb") as fh:
                text = fh.read(4096).decode("utf-8", errors="replace")
                made = os.fstat(fh.fileno()).st_mtime
        except OSError:
            continue
        # <repository>/.git/worktrees/<name>; a submodule's points into .git/modules instead.
        if text.startswith("gitdir:") and Path(text[7:].strip()).parent.name == "worktrees":
            return by is None or made <= by.timestamp()
    return False


def _is_symlink(path: Path) -> bool:
    try:
        return path.is_symlink()
    except (OSError, ValueError):
        return False


def _from_epoch(stamp: str | None) -> datetime | None:
    """A ``%ct`` commit time, or ``None`` when it is missing or out of range."""
    if not stamp or not stamp.isdigit():
        return None
    try:
        return datetime.fromtimestamp(int(stamp), tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def _short_ref(ref: str) -> str:
    for prefix in ("refs/heads/", "refs/remotes/"):
        if ref.startswith(prefix):
            return ref[len(prefix) :]
    return ref


# --------------------------------------------------------------------------- reader


class GitReader:
    """Discovers repositories and measures worktrees, with small TTL caches."""

    def __init__(
        self,
        *,
        executable: str = "git",
        timeout: float = 2.0,
        monotonic: Callable[[], float] = time.monotonic,
        max_refresh: int = 3,
        extra_env: Mapping[str, str] | None = None,
    ) -> None:
        self.executable = executable
        self.timeout = timeout
        self._monotonic = monotonic
        self.max_refresh = max_refresh
        self.missing = False
        self._cache = _Caches()
        self._env = git_environment()
        self._env.update(extra_env or {})  # the demo isolates its reads like its writes

    def invalidate(self) -> None:
        """Forget everything (used when the demo world is rebuilt)."""
        self._cache = _Caches()

    def forget_discovery(self) -> None:
        """Rediscover repositories and worktrees on the next collect; keep measurements."""
        self._cache.common_dir.clear()
        self._cache.repos.clear()

    def run(self, cwd: Path, *args: str) -> bytes | None:
        """Run one read-only Git command; ``None`` on any failure."""
        if self.missing:
            return None
        command = [
            self.executable,
            "--no-optional-locks",
            "-c",
            "core.fsmonitor=false",
            "-C",
            str(cwd),
            *args,
        ]
        try:
            result = subprocess.run(
                command,
                capture_output=True,
                timeout=self.timeout,
                env=self._env,
                stdin=subprocess.DEVNULL,
                check=False,
            )
        except (FileNotFoundError, PermissionError):  # EACCES: an unreadable PATH folder (WSL)
            self.missing = True
            return None
        except (OSError, subprocess.SubprocessError):
            return None
        return result.stdout if result.returncode == 0 else None

    def _text(self, cwd: Path, *args: str) -> str | None:
        out = self.run(cwd, *args)
        return out.decode("utf-8", errors="replace").strip() if out is not None else None

    # ----------------------------------------------------------------- discovery

    def _candidates(self, agent_cwds: Sequence[Path], roots: Sequence[Path]) -> list[Path]:
        candidates: list[Path] = [p for p in agent_cwds if is_dir(p)]
        for root in roots:
            if not is_dir(root):
                continue
            candidates.append(root)
            try:
                children = sorted(root.iterdir())
            except OSError:
                continue
            for child in children:
                if is_dir(child) and not _is_symlink(child) and exists(child / ".git"):
                    candidates.append(child)
        return candidates

    def _common_dir(self, candidate: Path) -> str | None:
        key = normalize_path(candidate)
        now = self._monotonic()
        cached = self._cache.common_dir.get(key)
        if cached and now - cached[0] < DISCOVERY_TTL:
            return cached[1]
        text = self._text(candidate, "rev-parse", "--path-format=absolute", "--git-common-dir")
        if text is None:
            relative = self._text(candidate, "rev-parse", "--git-common-dir")
            text = str(candidate / relative) if relative else None
        common = normalize_path(text) if text else None
        self._cache.common_dir[key] = (now, common)
        return common

    def _repo(self, common: str, candidate: Path, *, force: bool) -> _RepoCache | None:
        now = self._monotonic()
        cached = self._cache.repos.get(common)
        if (
            cached
            and not force
            and now - cached.checked_at < DISCOVERY_TTL
            # A listed worktree that has gone away was removed: list again now.
            and all(e.is_bare or e.is_prunable or is_dir(e.path) for e in cached.entries)
        ):
            return cached
        listing = self.run(candidate, "worktree", "list", "--porcelain", "-z")
        if listing is None:
            return cached
        entries = parse_worktree_porcelain(listing)
        if not entries:
            return cached
        repo = _RepoCache(now, entries[0].path, None, None, (), entries)
        repo.trunk_ref = self._trunk(repo.path, entries[0])
        repo.merge_refs = self._merge_refs(repo.path, entries[0], repo.trunk_ref)
        # Linked worktrees start from and merge into the main checkout's branch. Compared with
        # origin, a brand-new one would seem to be ahead by whatever is not pushed yet.
        local = f"refs/heads/{entries[0].branch}"
        repo.linked_ref = local if local in repo.merge_refs else repo.trunk_ref
        self._cache.repos[common] = repo
        return repo

    def _trunk(self, repo_path: Path, main: WorktreeEntry) -> str | None:
        options: list[str] = []
        origin_head = self._text(repo_path, "symbolic-ref", "-q", "refs/remotes/origin/HEAD")
        if origin_head:
            options.append(origin_head)
        options += ["refs/heads/main", "refs/heads/master"]
        if main.branch:
            options.append(f"refs/heads/{main.branch}")
        for ref in options:
            if self.run(repo_path, "rev-parse", "--verify", "-q", f"{ref}^{{commit}}") is not None:
                return ref
        return None

    def _merge_refs(
        self, repo_path: Path, main: WorktreeEntry, trunk_ref: str | None
    ) -> tuple[str, ...]:
        """Trunk, its local branch and the main checkout's branch. Work is merged locally first,
        so the remote's trunk alone would call merged work unmerged until it is pushed."""
        refs = [trunk_ref] if trunk_ref else []
        local = []
        if trunk_ref and trunk_ref.startswith("refs/remotes/"):
            local.append("refs/heads/" + trunk_ref.split("/", 3)[-1])
        if main.branch and not main.is_bare:
            local.append(f"refs/heads/{main.branch}")
        for ref in local:
            verify = ("rev-parse", "--verify", "-q", f"{ref}^{{commit}}")
            if ref not in refs and self.run(repo_path, *verify) is not None:
                refs.append(ref)
        return tuple(refs)

    # ----------------------------------------------------------------- facts

    def _merge_state(
        self, path: Path, branch: str | None, refs: Sequence[str]
    ) -> tuple[int | None, bool | None]:
        """``(unmerged, merged)`` for a linked worktree, as :class:`~agentview.model.Worktree`
        defines them."""
        others = [ref for ref in refs if ref != f"refs/heads/{branch}"]
        if not others:
            return None, None
        count = self._text(path, "rev-list", "--count", "HEAD", "--not", *others, "--")
        if count is None or not count.isdigit():
            return None, None
        if int(count) > 0:
            return int(count), False
        # Nothing unmerged: either its commits were merged or it never made any, and the commit
        # graph looks the same. This worktree's own HEAD log tells them apart, if it is kept.
        log = self._text(
            path, "log", "-g", "-n", str(MAX_REFLOG), "--no-show-signature", "--format=%H%x09%gs", "HEAD", "--"
        )  # fmt: skip
        if not log:
            return 0, None
        entries = [line.partition("\t")[::2] for line in log.splitlines()]
        made = next((commit for commit, step in entries if _COMMITTED.match(step)), None)
        if made is None:
            whole = len(entries) < MAX_REFLOG and _CREATED.match(entries[-1][1].strip())
            return 0, False if whole else None
        # The commit may since have been thrown away by a reset: then it was not merged.
        kept = self.run(path, "merge-base", "--is-ancestor", made, "HEAD") is not None
        return 0, True if kept else None

    def _measure(
        self, entry: WorktreeEntry, compared: str | None, merge_refs: Sequence[str] = ()
    ) -> WorktreeFacts:
        path = entry.path
        output = self.run(
            path,
            "status",
            "--porcelain=v2",
            "--branch",
            "-z",
            "--untracked-files=all",
            "--ignore-submodules=dirty",
        )
        if output is None:  # status failed: fall back to the (older) worktree listing for HEAD
            facts = WorktreeFacts()
            head = entry.head
        else:
            status = parse_status_porcelain(output)
            facts = WorktreeFacts(
                changed=status.changed,
                untracked=status.untracked,
                identity=True,
                head=status.head,
                branch=status.branch,
                detached=status.detached,
            )
            head = status.head
        if head is None:  # unborn branch: nothing to compare yet
            return facts
        last_commit = _from_epoch(self._text(path, "log", "-1", "--format=%ct"))
        ahead = behind = None
        if compared:
            counts = self._text(path, "rev-list", "--left-right", "--count", f"{compared}...HEAD")
            if counts:
                parts = counts.split()
                if len(parts) == 2 and all(p.isdigit() for p in parts):
                    behind, ahead = int(parts[0]), int(parts[1])
        stat = self._text(
            path, "diff", "--no-ext-diff", "--no-textconv", "--shortstat", "HEAD", "--"
        )
        added, deleted = parse_shortstat(stat) if stat is not None else (None, None)
        branch = facts.branch if facts.identity else entry.branch
        unmerged, merged = self._merge_state(path, branch, merge_refs)
        return replace(
            facts,
            unmerged=unmerged,
            merged=merged,
            ahead=ahead,
            behind=behind,
            added=added,
            deleted=deleted,
            last_commit_at=last_commit,
        )

    # ----------------------------------------------------------------- collect

    def collect(
        self, agent_cwds: Sequence[Path], roots: Sequence[Path], *, refresh_all: bool
    ) -> tuple[tuple[RepoState, ...], tuple[str, ...]]:
        """Discover repositories around the agents and roots and measure their worktrees."""
        repos: dict[str, _RepoCache] = {}
        for candidate in self._candidates(agent_cwds, roots):
            common = self._common_dir(candidate)
            if common is None or common in repos:
                continue
            repo = self._repo(common, candidate, force=refresh_all)
            if repo is not None:
                repos[common] = repo
        if self.missing:
            return (), ("git was not found; worktrees are unavailable",)

        now = self._monotonic()
        measurable: list[_Measurable] = []
        for repo in repos.values():
            for index, entry in enumerate(repo.entries):
                if not entry.is_bare and not entry.is_prunable and is_dir(entry.path):
                    # The main checkout is where work is merged, not a branch of work itself.
                    refs = repo.merge_refs if index else ()
                    key = normalize_path(entry.path)
                    compared = repo.linked_ref if index else repo.trunk_ref
                    measurable.append((key, entry, compared, refs))

        if refresh_all:
            due = measurable
        else:
            # Watch mode: refresh only the few oldest expired worktrees per frame.
            def age_key(item: _Measurable) -> float:
                cached = self._cache.facts.get(item[0])
                return cached.measured_at if cached else -1.0

            due = [
                item
                for item in measurable
                if now - age_key(item) >= FACTS_TTL or item[0] not in self._cache.facts
            ]
            due = sorted(due, key=age_key)[: self.max_refresh]
        for key, entry, compared, refs in due:
            facts = self._measure(entry, compared, refs)
            self._cache.facts[key] = _FactsCache(self._monotonic(), facts)

        result: list[RepoState] = []
        for common, repo in repos.items():
            states: list[WorktreeState] = []
            for index, entry in enumerate(repo.entries):
                cached = self._cache.facts.get(normalize_path(entry.path))
                facts = cached.facts if cached else WorktreeFacts()
                stale = cached is not None and now - cached.measured_at > STALE_AFTER
                states.append(WorktreeState(entry, facts, is_main=index == 0, stale=stale))
            trunk = _short_ref(repo.trunk_ref) if repo.trunk_ref else None
            result.append(RepoState(common, repo.path, trunk, tuple(states)))
        return tuple(result), ()
