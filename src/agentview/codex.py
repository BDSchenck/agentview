"""A small adapter for running the OpenAI Codex CLI in the background.

``codex exec`` has no background mode of its own, so agentview starts it detached, with its input
closed and its output going to private files:

- ``codex exec --json -C WORKTREE -o FILE [options] -- TASK`` runs one task and exits. Its first
  event names the session (``thread.started``).
- ``codex exec … resume SESSION -- MESSAGE`` gives an idle session its next task.

Codex has no command that stops such a run either. :func:`stop` therefore signals the process, and
only one whose id and start time are both those saved at launch. SIGTERM lets Codex record that
its turn was interrupted; nothing stronger is ever sent.

**Permissions.** A run never asks: ``codex exec`` cannot. By default its commands are confined by
Codex's sandbox, with a permission profile made for the worktree (see
:func:`permission_profile`). It is a guard against accidents rather than a wall: commands can read
the user's files, reach the network, and so talk to local services that would act for them.
"""

from __future__ import annotations

import json
import os
import signal
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from agentview.claude import ClaudeError, claude_environment, model_problem, task_problem
from agentview.manager import batch_file_unsafe
from agentview.paths import codex_home, exists, normalize_path
from agentview.sources.codex import (
    NOT_SIGNED_IN,
    THREAD_ID,
    USAGE_LIMIT,
    WriterLocks,
    failure_reason,
)

EFFORT_LEVELS = ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra")
# Error codes that mean no run was left behind. ``launch_unconfirmed`` is not one of them.
NOT_STARTED = frozenset(
    {
        "codex_signed_out",
        "codex_unavailable",
        "codex_usage_limit",
        "git_failed",
        "launch_failed",
        "launch_timeout",
        "no_run_directory",
        "not_a_worktree",
        "unsafe_batch_command",
    }
)
PROFILE = "agentview-worktree"
START_TIMEOUT = 30.0  # for the session's id
SETTLE = 3.0  # then, how long to watch for a turn that fails at once (a usage limit)
STOP_TIMEOUT = 15.0
GIT_TIMEOUT = 10.0
POLL_INTERVAL = 0.05
MAX_OUTPUT_BYTES = 1024 * 1024
# Files of the main repository that a commit in a linked worktree does not touch. The first two
# can hold commands that Git runs, the others are the main checkout's own.
_PROTECTED = ("config", "hooks", "HEAD", "index", "worktrees")

Permissions = Literal["worktree", "bypass"]


class CodexError(ClaudeError):
    """A Codex command failed or could not be confirmed. The message is safe to show."""


@dataclass(frozen=True, slots=True)
class CodexRun:
    """One ``codex exec`` process and where its output goes."""

    thread_id: str
    pid: int
    process_start: str | None  # as the system reports it; None where agentview cannot tell
    directory: Path  # holds the three files below; readable by the user only

    @property
    def events(self) -> Path:
        return self.directory / "events.jsonl"

    @property
    def errors(self) -> Path:
        return self.directory / "stderr.log"

    @property
    def last_message(self) -> Path:
        return self.directory / "last-message.txt"


def effort_problem(effort: str) -> str | None:
    """Why ``effort`` cannot be passed to Codex, or ``None`` when it can."""
    return None if effort in EFFORT_LEVELS else f"use one of {', '.join(EFFORT_LEVELS)}"


def runs_directory(user_home: Path | None = None) -> Path:
    return (user_home or Path.home()) / ".agentview" / "codex"


def remove_run(directory: Path, runs: Path) -> bool:
    """Delete a run's folder: the three files agentview made there, then the folder. Anything that
    is not directly inside ``runs``, is a link, or holds something else is left. True once gone."""
    if directory.parent != runs or directory.name in ("", ".", "..") or directory.is_symlink():
        return False
    run = CodexRun("", 0, None, directory)
    try:
        if not exists(directory):
            return True
        if {p.name for p in directory.iterdir()} - {
            p.name for p in (run.events, run.errors, run.last_message)
        }:
            return False
        for path in (run.events, run.errors, run.last_message):
            path.unlink(missing_ok=True)
        directory.rmdir()
    except OSError:
        return False
    return True


# --------------------------------------------------------------------------- permissions


def permission_profile(git_dir: Path, common_dir: Path) -> str:
    """The sandbox of a run in the linked worktree whose Git folder is ``git_dir``, as TOML.

    It extends Codex's ``:workspace`` (read anything; write the worktree and the temporary
    folders). Committing also writes the repository's shared Git folder: objects, branches and
    their logs, and lock files beside them. What it does not need there stays read-only,
    including the files that could make Git run a command outside the sandbox later."""
    access = {str(common_dir): "write"}
    access.update({str(common_dir / name): "read" for name in _PROTECTED})
    access[str(git_dir)] = "write"
    access.update({str(git_dir / name): "read" for name in ("commondir", "gitdir")})
    # A JSON string is also a TOML string, once non-ASCII characters are left as they are.
    entries = ",".join(
        f"{json.dumps(path, ensure_ascii=False)}={json.dumps(mode)}"
        for path, mode in access.items()
    )
    return f'{{extends=":workspace",filesystem={{{entries}}},network={{enabled=true}}}}'


def permission_options(permissions: Permissions, git_dir: Path, common_dir: Path) -> list[str]:
    if permissions == "bypass":
        return ["--dangerously-bypass-approvals-and-sandbox"]
    return [
        *("-c", 'approval_policy="never"'),
        *("-c", f'default_permissions="{PROFILE}"'),
        *("-c", f"permissions.{PROFILE}={permission_profile(git_dir, common_dir)}"),
    ]


def _cache_directory() -> Path:
    """A private folder in the temporary directory for package caches: the usual one, under the
    user's home, is read-only in the sandbox, and uv and npm fail without a cache."""
    getuid = getattr(os, "getuid", None)
    if getuid is not None:
        shared = Path("/tmp") / f"agentview-cache-{getuid()}"
        try:
            shared.mkdir(mode=0o700, exist_ok=True)
            info = shared.lstat()
            if stat.S_ISDIR(info.st_mode) and info.st_uid == getuid() and not info.st_mode & 0o077:
                return shared
        except OSError:
            pass
    return Path(tempfile.mkdtemp(prefix="agentview-cache-"))


def open_command(
    thread_id: str, *, executable: str = "codex", folder: Path | None = None
) -> list[str]:
    """The command that opens an ended run for the user to continue by hand.

    Codex saves the name of a session's permission profile, but agentview's exists only on the
    command line of its runs, and Codex refuses to open a session whose profile it cannot find. So
    this names permissions of its own: Codex's usual sandbox, asking for the rest. The user is there
    to answer. Without ``--no-daemon`` a background server of Codex's would hold the session for a
    while after the user has left it. ``folder`` keeps Codex from asking which one to use."""
    options = ["--sandbox", "workspace-write", "--ask-for-approval", "on-request", "--no-daemon"]
    if folder is not None:
        options += ["-C", str(folder)]
    return [executable, "resume", *options, thread_id]


# --------------------------------------------------------------------------- processes


def _process(pid: int) -> tuple[str, bool] | None:
    """When a process started, as the system words it, and whether it is only waiting to be
    collected by its parent. ``None``: no such process, or a system where this cannot be told."""
    if pid <= 0 or sys.platform == "win32":
        return None
    if sys.platform == "linux":
        try:
            text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
        fields = text.rpartition(")")[2].split()  # the name before ")" may hold spaces
        return (fields[19], fields[0] in ("Z", "X")) if len(fields) > 19 else None
    try:
        result = subprocess.run(
            ["ps", "-o", "stat=,lstart=", "-p", str(pid)],
            capture_output=True,
            stdin=subprocess.DEVNULL,
            env={**os.environ, "LC_ALL": "C", "TZ": "UTC"},
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    state, _, started = result.stdout.decode("ascii", errors="replace").strip().partition(" ")
    return (started.strip(), state.startswith("Z")) if started.strip() else None


def is_running(pid: int, started: str | None) -> bool:
    """Whether the process saved at launch is still running, and not another one with its pid."""
    process = _process(pid)
    return process is not None and process == (started, False)


def stop(
    pid: int,
    started: str | None,
    *,
    timeout: float = STOP_TIMEOUT,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> bool:
    """End a run by the pid and process start saved at launch. True when it was running and has
    ended; False when it was no longer running (its pid may be another process's by now)."""
    if started is None or sys.platform == "win32":
        raise CodexError(
            1, "stop_unsupported", "agentview cannot tell whether that process is the agent's"
        )
    # A pidfd stays with its process: the pid cannot pass to another one after the check.
    handle: int | None = None
    try:
        if sys.platform == "linux" and hasattr(os, "pidfd_open"):
            try:
                handle = os.pidfd_open(pid)
            except ProcessLookupError:
                return False
            except OSError:
                handle = None  # an old kernel
        if not is_running(pid, started):
            return False
        try:
            if sys.platform == "linux" and handle is not None:
                signal.pidfd_send_signal(handle, signal.SIGTERM)
            else:
                os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            return False
        except OSError as exc:
            raise CodexError(1, "stop_failed", f"could not signal process {pid}") from exc
    finally:
        if handle is not None:
            os.close(handle)
    deadline = monotonic() + timeout
    while is_running(pid, started):
        if monotonic() >= deadline:
            raise CodexError(1, "stop_unconfirmed", f"Codex process {pid} is still running")
        sleep(POLL_INTERVAL)
    return True


# --------------------------------------------------------------------------- running Codex


@dataclass(frozen=True, slots=True)
class _Progress:
    """What a run's event stream says so far."""

    thread_id: str | None = None
    failure: str | None = None
    settled: bool = False  # the model has answered, or the turn is over


def read_progress(events: Path) -> _Progress:
    """Interpret the ``--json`` output. Unknown events are ignored."""
    try:
        with events.open("rb") as fh:
            lines = fh.read(MAX_OUTPUT_BYTES).split(b"\n")[:-1]
    except OSError:
        return _Progress()
    thread_id = failure = None
    settled = False
    for line in lines:
        try:
            event: Any = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(event, dict):
            continue
        kind, item = event.get("type"), event.get("item")
        if kind == "thread.started" and thread_id is None:
            value = event.get("thread_id")
            thread_id = value if isinstance(value, str) and THREAD_ID.fullmatch(value) else None
        elif kind == "turn.failed":
            error = event.get("error")
            message = error.get("message") if isinstance(error, dict) else None
            failure, settled = failure_reason(message if isinstance(message, str) else ""), True
        elif kind == "turn.completed":
            settled = True
        elif isinstance(item, dict) and item.get("type") != "error":  # errors include warnings
            settled = True
    return _Progress(thread_id, failure, settled)


def _last_error(path: Path) -> str:
    """The reason in Codex's error output: its last ``Error:`` line, or else its last line."""
    try:
        with path.open("rb") as fh:
            text = fh.read(MAX_OUTPUT_BYTES).decode("utf-8", errors="replace")
    except OSError:
        return ""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    errors = [line[len("Error:") :] for line in lines if line.startswith("Error:")]
    return (errors or lines or [""])[-1]


class CodexClient:
    def __init__(
        self,
        executable: str,
        *,
        env: Mapping[str, str] | None = None,
        runs: Path | None = None,
        start_timeout: float = START_TIMEOUT,
        settle: float = SETTLE,
    ) -> None:
        self.executable = executable
        self.env = claude_environment(env)
        self.runs = runs or runs_directory()
        self._start_timeout = start_timeout
        self._settle = settle

    def launch(
        self,
        worktree: Path,
        task: str,
        *,
        model: str | None = None,
        effort: str | None = None,
        permissions: Permissions = "worktree",
    ) -> CodexRun:
        """Start a new session on ``task`` in a linked worktree. Returns once Codex has named it
        and either its turn is under way or ``settle`` seconds have passed without a failure."""
        return self._start(worktree, task, None, model, effort, permissions)

    def resume(
        self,
        thread_id: str,
        worktree: Path,
        message: str,
        *,
        model: str | None = None,
        effort: str | None = None,
        permissions: Permissions = "worktree",
    ) -> CodexRun:
        """Give an idle session its next message. The permissions are applied afresh."""
        if not THREAD_ID.fullmatch(thread_id):
            raise CodexError(2, "invalid_session", "that is not a Codex session id")
        if WriterLocks(codex_home(self.env)).state(thread_id)[0] == "alive":
            raise CodexError(
                3,
                "agent_busy",
                "that Codex session is still running and cannot take a message.",
                "Wait until it has finished, or stop it first.",
            )
        return self._start(worktree, message, thread_id, model, effort, permissions)

    def command(
        self,
        worktree: Path,
        text: str,
        *,
        last_message: Path,
        permission_options: Sequence[str],
        thread_id: str | None = None,
        model: str | None = None,
        effort: str | None = None,
    ) -> list[str]:
        command = [self.executable, "exec", "--json", "-C", str(worktree), "-o", str(last_message)]
        if model is not None:
            command += ["--model", model]
        if effort is not None:
            command += ["--effort", effort]
        command += permission_options
        if thread_id is not None:
            command += ["resume", thread_id]
        return [*command, "--", text]  # so that a task is never read as an option or a subcommand

    def _start(
        self,
        worktree: Path,
        text: str,
        thread_id: str | None,
        model: str | None,
        effort: str | None,
        permissions: Permissions,
    ) -> CodexRun:
        for problem in (
            task_problem(text),
            model_problem(model) if model is not None else None,
            effort_problem(effort) if effort is not None else None,
        ):
            if problem:
                raise CodexError(2, "invalid_argument", problem)
        git_dir, common_dir = self._git_folders(worktree)
        directory = self._run_directory()
        # Until there is a process, nothing refers to the files by a session or pid.
        run = CodexRun("", 0, None, directory)
        command = self.command(
            worktree,
            text,
            last_message=run.last_message,
            permission_options=permission_options(permissions, git_dir, common_dir),
            thread_id=thread_id,
            model=model,
            effort=effort,
        )
        if batch_file_unsafe(command):
            raise CodexError(
                3,
                "unsafe_batch_command",
                "codex is a Windows batch file and an argument contains characters cmd.exe "
                "would interpret.",
                "Install the native Codex binary.",
            )
        env = dict(self.env)
        if permissions == "worktree" and os.name != "nt":
            cache = str(_cache_directory())
            env.update(XDG_CACHE_HOME=cache, npm_config_cache=str(Path(cache) / "npm"))
        process = self._spawn(command, worktree, env, run)
        seen = _process(process.pid)  # not collected yet, so it is there even if it has ended
        try:
            found = self._wait_started(process, run)
        except KeyboardInterrupt:
            self._abandon(process)
            raise
        if thread_id is not None and found != thread_id:
            self._abandon(process)
            raise CodexError(1, "launch_unconfirmed", "Codex resumed another session; stopped it.")
        process.returncode = process.returncode or 0  # detached on purpose: do not warn about it
        return CodexRun(found, process.pid, seen[0] if seen else None, directory)

    def _git_folders(self, worktree: Path) -> tuple[Path, Path]:
        try:
            result = subprocess.run(
                ["git", "-C", str(worktree), "rev-parse"]
                + ["--show-toplevel", "--absolute-git-dir", "--git-common-dir"],
                env=self.env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=GIT_TIMEOUT,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise CodexError(1, "git_failed", f"could not run git in {worktree}") from exc
        lines = os.fsdecode(result.stdout).splitlines()
        if result.returncode == 0 and len(lines) == 3:
            top, git_dir = Path(lines[0]), Path(lines[1])
            common_dir = Path(os.path.realpath(worktree / lines[2]))
            if normalize_path(top) == normalize_path(worktree) and git_dir != common_dir:
                if normalize_path(git_dir.parent) == normalize_path(common_dir / "worktrees"):
                    return git_dir, common_dir
        raise CodexError(2, "not_a_worktree", f"{worktree} is not a linked Git worktree")

    def _run_directory(self) -> Path:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-")
        try:
            self.runs.mkdir(parents=True, exist_ok=True, mode=0o700)
            return Path(tempfile.mkdtemp(prefix=stamp, dir=self.runs))  # mode 0700
        except OSError as exc:
            raise CodexError(1, "no_run_directory", f"could not write to {self.runs}") from exc

    def _spawn(
        self, command: Sequence[str], cwd: Path, env: Mapping[str, str], run: CodexRun
    ) -> subprocess.Popen[bytes]:
        options: dict[str, Any] = {"start_new_session": True}
        if sys.platform == "win32":
            options = {
                "creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
            }
        try:
            for path in (run.events, run.errors, run.last_message):
                os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
            with run.events.open("ab") as events, run.errors.open("ab") as errors:
                return subprocess.Popen(
                    list(command),
                    cwd=cwd,
                    env=dict(env),
                    stdin=subprocess.DEVNULL,
                    stdout=events,
                    stderr=errors,
                    **options,
                )
        except FileNotFoundError as exc:
            raise CodexError(3, "codex_unavailable", "the 'codex' command was not found") from exc
        except OSError as exc:
            raise CodexError(1, "launch_failed", "could not run `codex exec`") from exc

    def _wait_started(self, process: subprocess.Popen[bytes], run: CodexRun) -> str:
        """The session's id. Raises when the run fails, or says nothing, in the time allowed."""
        deadline = time.monotonic() + self._start_timeout
        settled_by: float | None = None
        while True:
            ended = process.poll() is not None  # asked first: then its output is complete
            progress = read_progress(run.events)
            now = time.monotonic()
            if progress.failure is not None:
                self._abandon(process)
                raise self._failed(progress.failure, run)
            if progress.thread_id is not None:
                settled_by = settled_by or now + self._settle
                if progress.settled or now >= settled_by:
                    return progress.thread_id
            if ended:
                raise self._failed(failure_reason(_last_error(run.errors)), run)
            if progress.thread_id is None and now >= deadline:
                self._abandon(process)
                raise CodexError(
                    1,
                    "launch_timeout",
                    f"Codex did not start a session within {self._start_timeout:.0f} seconds; "
                    "it was stopped.",
                    f"Its output is in {run.directory}.",
                )
            time.sleep(POLL_INTERVAL)

    @staticmethod
    def _failed(reason: str, run: CodexRun) -> CodexError:
        hint = f"Its output is in {run.directory}."
        if reason == NOT_SIGNED_IN:
            return CodexError(3, "codex_signed_out", f"{reason}.", "Run `codex login`, then retry.")
        if reason == USAGE_LIMIT:
            return CodexError(3, "codex_usage_limit", f"{reason}.", hint)
        return CodexError(1, "launch_failed", f"`codex exec` failed: {reason}", hint)

    @staticmethod
    def _abandon(process: subprocess.Popen[bytes]) -> None:
        """End a run this call started and nobody was told about. It is our own child, so its
        pid cannot have passed to another process."""
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(STOP_TIMEOUT)
            except subprocess.TimeoutExpired as exc:
                raise CodexError(
                    1,
                    "launch_unconfirmed",
                    f"Codex did not start properly and process {process.pid} is still running.",
                ) from exc
