"""Fresh Git checks and the few Git changes ``agentview spawn`` and ``close`` make.

The readers in ``sources/git.py`` are cached and forgiving; nothing here is. Every query runs
fresh, and a query that fails is reported as a failure, never mistaken for "clean" or "merged".
The only changes are ``git worktree add -b``, plain ``git worktree remove`` and plain
``git branch -d``: no ``--force``, ``-D``, ``reset`` or ``clean``, so Git itself refuses to
lose uncommitted or unmerged work.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agentview.errors import EXIT_FAILED, EXIT_INVALID, EXIT_REFUSED, EXIT_UNAVAILABLE, CommandError
from agentview.paths import exists, normalize_path
from agentview.sources.git import git_environment

QUERY_TIMEOUT = 20.0
CHANGE_TIMEOUT = 60.0
_IN_PROGRESS = ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply")

Runner = Callable[..., "subprocess.CompletedProcess[bytes]"]


class GitError(CommandError):
    """A Git check refused (exit 4), was invalid (2) or could not run (1, 3)."""


@dataclass(frozen=True, slots=True)
class Repository:
    main: Path  # the main checkout
    common_dir: Path


@dataclass(frozen=True, slots=True)
class LinkedWorktree:
    path: Path
    branch: str | None  # short name, e.g. agentview/api
    head: str | None
    locked: bool
    prunable: bool


class GitControl:
    def __init__(self, executable: str = "git", *, runner: Runner = subprocess.run) -> None:
        self.executable = executable
        self._runner = runner
        self._env = git_environment()

    # ---------------------------------------------------------------- plumbing

    def _run(self, cwd: Path, *args: str, timeout: float = QUERY_TIMEOUT) -> Any:
        command = [
            self.executable,
            "--no-optional-locks",
            "--no-replace-objects",  # judge ancestry by the real history, not replacement refs
            "-c",
            "core.fsmonitor=false",
            "-C",
            str(cwd),
            *args,
        ]
        try:
            return self._runner(
                command,
                capture_output=True,
                env=self._env,
                stdin=subprocess.DEVNULL,
                timeout=timeout,
                check=False,
            )
        except (FileNotFoundError, PermissionError) as exc:  # EACCES: unreadable PATH folder
            raise GitError(
                EXIT_UNAVAILABLE, "git_unavailable", "the 'git' command was not found"
            ) from exc
        except subprocess.TimeoutExpired as exc:
            raise GitError(EXIT_FAILED, "git_query_failed", f"`git {args[0]}` timed out") from exc
        except OSError as exc:
            raise GitError(
                EXIT_FAILED, "git_query_failed", f"could not run `git {args[0]}`"
            ) from exc

    def _out(self, cwd: Path, *args: str) -> str:
        result = self._run(cwd, *args)
        if result.returncode != 0:
            raise GitError(
                EXIT_FAILED, "git_query_failed", f"`git {' '.join(args[:2])}` failed in {cwd}"
            )
        return str(result.stdout.decode("utf-8", errors="replace")).strip()

    # ---------------------------------------------------------------- queries

    def repository(self, path: Path) -> Repository:
        """The repository containing ``path``, by its main checkout and common directory."""
        if not exists(path):
            raise GitError(EXIT_INVALID, "invalid_repo", f"{path} does not exist")
        result = self._run(path, "rev-parse", "--path-format=absolute", "--git-common-dir")
        if result.returncode != 0:
            raise GitError(EXIT_INVALID, "invalid_repo", f"{path} is not inside a Git repository")
        common = Path(os.fsdecode(result.stdout).strip())
        if self._out(path, "rev-parse", "--is-bare-repository") == "true":
            raise GitError(EXIT_REFUSED, "unsafe_main", f"{path} is a bare repository")
        listing = self.worktrees(path)
        if not listing:
            raise GitError(EXIT_FAILED, "git_query_failed", "`git worktree list` returned nothing")
        return Repository(main=listing[0].path, common_dir=common)

    def worktrees(self, cwd: Path) -> tuple[LinkedWorktree, ...]:
        """``git worktree list --porcelain -z``, main checkout first."""
        result = self._run(cwd, "worktree", "list", "--porcelain", "-z")
        if result.returncode != 0:
            raise GitError(EXIT_FAILED, "git_query_failed", "`git worktree list` failed")
        entries: list[LinkedWorktree] = []
        record: dict[str, str] = {}
        for token in [*os.fsdecode(result.stdout).split("\0"), ""]:
            if token:
                key, _, value = token.partition(" ")
                record[key] = value
                continue
            if "worktree" in record:
                branch = record.get("branch")
                entries.append(
                    LinkedWorktree(
                        path=Path(record["worktree"]),
                        branch=branch.removeprefix("refs/heads/") if branch else None,
                        head=record.get("HEAD"),
                        locked="locked" in record,
                        prunable="prunable" in record,
                    )
                )
            record = {}
        return tuple(entries)

    def valid_branch_name(self, cwd: Path, name: str) -> bool:
        if not name or name.startswith(("-", "refs/")):
            return False
        return bool(self._run(cwd, "check-ref-format", f"refs/heads/{name}").returncode == 0)

    def branch_tip(self, cwd: Path, branch: str) -> str | None:
        """The commit a local branch points at, or ``None`` when it does not exist."""
        result = self._run(cwd, "rev-parse", "--verify", "-q", f"refs/heads/{branch}^{{commit}}")
        if result.returncode == 0:
            return str(result.stdout.decode("ascii", errors="replace").strip())
        if result.returncode == 1:
            return None
        raise GitError(EXIT_FAILED, "git_query_failed", f"could not read branch {branch}")

    def current_branch(self, cwd: Path) -> str | None:
        result = self._run(cwd, "symbolic-ref", "-q", "HEAD")
        if result.returncode == 0:
            ref = result.stdout.decode("utf-8", errors="replace").strip()
            return str(ref.removeprefix("refs/heads/"))
        if result.returncode == 1:
            return None  # detached
        raise GitError(EXIT_FAILED, "git_query_failed", f"could not read HEAD in {cwd}")

    def head(self, cwd: Path) -> str:
        return self._out(cwd, "rev-parse", "--verify", "HEAD^{commit}")

    def in_progress(self, cwd: Path) -> str | None:
        """The name of a merge, rebase, cherry-pick or revert in progress, if any."""
        for marker in _IN_PROGRESS:
            path = Path(self._out(cwd, "rev-parse", "--path-format=absolute", "--git-path", marker))
            if exists(path):
                return marker
        return None

    def is_clean(self, cwd: Path) -> bool:
        """No staged, unstaged or untracked changes (submodules included)."""
        out = self._run(
            cwd,
            "status",
            "--porcelain=v2",
            "-z",
            "--untracked-files=all",
            "--ignore-submodules=none",
        )
        if out.returncode != 0:
            raise GitError(EXIT_FAILED, "git_query_failed", f"`git status` failed in {cwd}")
        return not out.stdout.strip(b"\0")

    def ignored_files(self, cwd: Path, *, skip: Sequence[str] = ()) -> list[str]:
        """Ignored files, which ``git worktree remove`` deletes along with the worktree.

        Directories named in ``skip`` (regenerable caches) are not listed, or even walked.
        """
        excludes = [f":(exclude,glob)**/{name}/**" for name in skip]
        out = self._run(
            cwd,
            "ls-files",
            "--others",
            "--ignored",
            "--exclude-standard",
            "-z",
            "--",
            ".",
            *excludes,
        )
        if out.returncode != 0:
            raise GitError(EXIT_FAILED, "git_query_failed", f"`git ls-files` failed in {cwd}")
        return [p for p in os.fsdecode(out.stdout).split("\0") if p]

    def hidden_changes(self, cwd: Path) -> bool:
        """Files marked assume-unchanged or skip-worktree, whose edits ``git status`` hides."""
        out = self._run(cwd, "ls-files", "-v", "-z")
        if out.returncode != 0:
            raise GitError(EXIT_FAILED, "git_query_failed", f"`git ls-files -v` failed in {cwd}")
        tags = [entry[:1] for entry in os.fsdecode(out.stdout).split("\0") if entry]
        return any(tag.islower() or tag == "S" for tag in tags)

    def populated_submodules(self, cwd: Path) -> bool:
        """Checked-out submodules, which ``git worktree remove`` refuses to remove."""
        out = self._run(cwd, "ls-files", "--stage", "-z")
        if out.returncode != 0:
            raise GitError(
                EXIT_FAILED, "git_query_failed", f"`git ls-files --stage` failed in {cwd}"
            )
        for entry in os.fsdecode(out.stdout).split("\0"):
            meta, _, path = entry.partition("\t")
            if meta.startswith("160000 ") and any((cwd / path).glob("*")):
                return True
        return False

    def is_ancestor(self, cwd: Path, commit: str, of: str) -> bool:
        result = self._run(cwd, "merge-base", "--is-ancestor", commit, of)
        if result.returncode in (0, 1):
            return bool(result.returncode == 0)
        raise GitError(EXIT_FAILED, "git_query_failed", "`git merge-base --is-ancestor` failed")

    def find_worktree(self, cwd: Path, path: Path) -> LinkedWorktree | None:
        wanted = normalize_path(path)
        return next((w for w in self.worktrees(cwd) if normalize_path(w.path) == wanted), None)

    # ---------------------------------------------------------------- changes

    def _change(self, cwd: Path, args: Sequence[str], code: str, message: str) -> None:
        result = self._run(cwd, *args, timeout=CHANGE_TIMEOUT)
        if result.returncode != 0:
            raise GitError(EXIT_FAILED, code, message)

    def create_worktree(self, main: Path, *, path: Path, branch: str, base_oid: str) -> None:
        self._change(
            main,
            ("worktree", "add", "-q", "-b", branch, str(path), base_oid),
            "worktree_create_failed",
            f"`git worktree add` could not create {path}",
        )

    def remove_worktree(self, main: Path, path: Path) -> None:
        self._change(
            main,
            ("worktree", "remove", str(path)),
            "worktree_remove_failed",
            f"`git worktree remove` refused or failed for {path}; it was kept",
        )

    def delete_branch(self, main: Path, branch: str) -> None:
        self._change(
            main,
            ("branch", "-d", "--", branch),
            "branch_delete_failed",
            f"`git branch -d {branch}` refused or failed; the branch was kept",
        )
