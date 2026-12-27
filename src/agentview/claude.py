"""A small adapter for Claude Code's background-agent commands.

agentview starts and ends agents only through Claude Code's own CLI:

- ``claude --bg -n NAME [--model MODEL] [--effort LEVEL] [--dangerously-skip-permissions] TASK``
  starts one, run from its worktree. It prints ``backgrounded · <job id> · <name>``.
- ``claude agents --json --all`` lists sessions; a background job has an ``id``.
- ``claude stop <job id>`` ends one. Its entry stays listed, without ``pid`` or ``status``, as
  it does when Claude Code ends a finished job's process itself. Stopping such a job fails.
- ``claude rm <job id>`` drops the stopped entry from Claude Code's list.

agentview never signals or kills a process itself, and never passes ``rm``'s discard or force
options. Every command is an argument list; nothing goes through a shell.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeVar

from agentview.errors import EXIT_FAILED, EXIT_UNAVAILABLE, CommandError
from agentview.paths import batch_file_unsafe, normalize_path, sanitize_display
from agentview.sources.sessions import JOB_ID, UUID

MAX_TASK_BYTES = 8 * 1024
EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")
# Aliases (opus, opus[1m]), full names and provider ids (Bedrock ARNs, Vertex's name@date). It
# must never be read as an option, and none of these characters means anything to cmd.exe.
_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@\[\]-]{0,199}")
LAUNCH_TIMEOUT = 60.0
QUERY_TIMEOUT = 20.0
CONFIRM_TIMEOUT = 15.0
POLL_INTERVAL = 0.5
_LAUNCHED = re.compile(r"^backgrounded\s+\S\s+([0-9a-f]{8})\s+\S\s+(\S+)\s*$", re.MULTILINE)
_UNTRUSTED = "Workspace not trusted"
MAX_REASON = 300  # characters of Claude Code's own error text to pass on
# Error codes that mean `claude --bg` said that it failed and never said that it started anything.
NOT_STARTED = frozenset({"workspace_untrusted", "launch_failed"})

Runner = Callable[..., "subprocess.CompletedProcess[bytes]"]
T = TypeVar("T")


class ClaudeError(CommandError):
    """A Claude Code command failed or could not be confirmed."""


@dataclass(frozen=True, slots=True)
class NativeAgent:
    """One background job from ``claude agents --json --all``."""

    job_id: str
    session_id: str | None
    name: str | None
    cwd: Path | None
    pid: int | None
    status: str | None
    state: str | None

    @property
    def running(self) -> bool:
        return self.pid is not None


def task_problem(task: str) -> str | None:
    """Why ``task`` cannot be passed to Claude Code, or ``None`` when it can."""
    if not task.strip():
        return "the task is empty"
    if "\0" in task:
        return "the task contains a NUL character"
    if task.lstrip().startswith("-"):
        return "the task must not start with '-' (it would be read as an option)"
    try:
        size = len(task.encode("utf-8"))
    except UnicodeEncodeError:
        return "the task is not valid text"
    if size > MAX_TASK_BYTES:
        return f"the task is longer than {MAX_TASK_BYTES} bytes"
    return None


def model_problem(model: str) -> str | None:
    """Why ``model`` cannot be passed to Claude Code, or ``None`` when it can. Only the form is
    checked: which models exist is Claude Code's to say."""
    if _MODEL.fullmatch(model):
        return None
    return (
        "use a model alias or full name: at most 200 letters, digits and . _ : / @ [ ] -, "
        "starting with a letter or digit"
    )


def effort_problem(effort: str) -> str | None:
    """Why ``effort`` cannot be passed to Claude Code, or ``None`` when it can."""
    return None if effort in EFFORT_LEVELS else f"use one of {', '.join(EFFORT_LEVELS)}"


def parse_launch(output: str, name: str) -> str | None:
    """The job id from ``claude --bg`` output, if it names exactly this agent."""
    matches = _LAUNCHED.findall(output)
    if len(matches) != 1 or matches[0][1] != name:
        return None
    job_id: str = matches[0][0]
    return job_id


def parse_inventory(data: bytes) -> tuple[NativeAgent, ...]:
    """Background jobs from ``claude agents --json --all``; interactive rows are skipped."""
    try:
        rows = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise ClaudeError(
            EXIT_FAILED, "native_inventory_failed", "could not read `claude agents`"
        ) from exc
    if not isinstance(rows, list):
        raise ClaudeError(
            EXIT_FAILED, "native_inventory_failed", "unexpected `claude agents` output"
        )
    agents: list[NativeAgent] = []
    for row in rows:
        if not isinstance(row, dict) or row.get("kind") != "background":
            continue  # interactive sessions are read from the registry instead
        job_id = row.get("id")
        pid = row.get("pid", None)
        cwd = row.get("cwd")
        valid_pid = pid is None or (isinstance(pid, int) and not isinstance(pid, bool) and pid > 0)
        if not isinstance(job_id, str) or not JOB_ID.fullmatch(job_id) or not valid_pid:
            # A malformed row must never read as "stopped" or "absent": refuse to act.
            raise ClaudeError(
                EXIT_FAILED, "native_inventory_failed", "unexpected `claude agents` entry"
            )
        agents.append(
            NativeAgent(
                job_id=job_id,
                session_id=_str(row.get("sessionId")),
                name=_str(row.get("name")),
                cwd=_folder(cwd),
                pid=pid,
                status=_str(row.get("status")),
                state=_str(row.get("state")),
            )
        )
    if len({a.job_id for a in agents}) != len(agents):
        raise ClaudeError(
            EXIT_FAILED, "native_inventory_failed", "`claude agents` listed a job twice"
        )
    return tuple(agents)


def _folder(value: Any) -> Path | None:
    """An absolute path, or None: a relative one would say where agentview is, not the job."""
    if not isinstance(value, str) or "\0" in value or not Path(value).is_absolute():
        return None
    return Path(value)


def _str(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def claude_environment(base: Mapping[str, str] | None = None) -> dict[str, str]:
    """The caller's environment without ``GIT_*`` (they would leak into the agent's Git)."""
    source = os.environ if base is None else base
    return {k: v for k, v in source.items() if not k.upper().startswith("GIT_")}


class ClaudeClient:
    def __init__(
        self,
        executable: str,
        *,
        env: Mapping[str, str] | None = None,
        runner: Runner = subprocess.run,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.executable = executable
        self.env = claude_environment(env)
        self._runner = runner
        self._monotonic = monotonic
        self._sleep = sleep

    # ---------------------------------------------------------------- commands

    def background_command(
        self,
        name: str,
        task: str,
        *,
        ask_permissions: bool,
        model: str | None = None,
        effort: str | None = None,
    ) -> list[str]:
        command = [self.executable, "--bg", "-n", name]
        if model is not None:
            command += ["--model", model]
        if effort is not None:
            command += ["--effort", effort]
        if not ask_permissions:
            command.append("--dangerously-skip-permissions")
        command.append(task)
        return command

    def check_command(self, command: Sequence[str]) -> None:
        if batch_file_unsafe(command):
            raise ClaudeError(
                EXIT_UNAVAILABLE,
                "unsafe_batch_command",
                "claude is a Windows batch file and an argument contains characters cmd.exe "
                'would interpret (" % ! ^ & | < > or a line break).',
                "Install the native Claude Code binary, or reword the task without them.",
            )

    def _run(self, command: Sequence[str], *, cwd: Path | None, timeout: float) -> Any:
        self.check_command(command)
        try:
            return self._runner(
                list(command),
                cwd=cwd,
                env=self.env,
                capture_output=True,
                stdin=subprocess.DEVNULL,
                timeout=timeout,
                check=False,
            )
        except FileNotFoundError as exc:
            raise ClaudeError(
                EXIT_UNAVAILABLE, "claude_unavailable", "the 'claude' command was not found"
            ) from exc
        except subprocess.TimeoutExpired as exc:
            raise ClaudeError(
                EXIT_FAILED, "claude_timeout", f"`claude {command[1]}` timed out"
            ) from exc
        except OSError as exc:
            raise ClaudeError(
                EXIT_FAILED, "claude_failed", f"could not run `claude {command[1]}`"
            ) from exc

    def check_supported(self) -> None:
        """Background agents arrived in recent Claude Code versions; say so plainly if missing."""
        result = self._run([self.executable, "--help"], cwd=None, timeout=QUERY_TIMEOUT)
        text = result.stdout.decode("utf-8", errors="replace")
        if result.returncode != 0 or not re.search(r"(^|\s)--bg\b", text):
            raise ClaudeError(
                EXIT_UNAVAILABLE,
                "claude_unsupported",
                "this Claude Code has no background agents (`claude --bg`).",
                "Update Claude Code, then retry.",
            )

    def start_background(
        self,
        *,
        cwd: Path,
        name: str,
        task: str,
        ask_permissions: bool,
        trust_dir: Path,
        model: str | None = None,
        effort: str | None = None,
    ) -> str:
        """Start one background agent in ``cwd``; return its job id once Claude Code lists it."""
        command = self.background_command(
            name, task, ask_permissions=ask_permissions, model=model, effort=effort
        )
        try:
            result = self._run(command, cwd=cwd, timeout=LAUNCH_TIMEOUT)
        except ClaudeError as exc:
            if exc.code == "claude_timeout":
                raise ClaudeError(
                    EXIT_FAILED,
                    "launch_unconfirmed",
                    "Launch outcome is unconfirmed. The worktree and its record were kept.",
                    "Check `claude agents` before retrying; do not start a second copy.",
                ) from exc
            raise
        stderr = result.stderr.decode("utf-8", errors="replace")
        stdout = result.stdout.decode("utf-8", errors="replace")
        if result.returncode != 0:
            reason = sanitize_display(stderr, limit=MAX_REASON)
            if _UNTRUSTED in stderr:
                raise ClaudeError(
                    EXIT_UNAVAILABLE,
                    "workspace_untrusted",
                    f"Claude Code does not trust {trust_dir} yet.",
                    f"Run `claude` once in {trust_dir} and accept the trust prompt, then retry.",
                )
            said = f" Claude Code said: {reason}" if reason else " Claude Code gave no reason."
            if result.returncode < 0 or "backgrounded" in stdout:
                # Ended by a signal, or after announcing a job: one may be running all the same.
                raise ClaudeError(
                    EXIT_FAILED,
                    "launch_unconfirmed",
                    "`claude --bg` failed, but it may have started the agent first. The worktree "
                    f"and its record were kept.{said}",
                    "Check `claude agents` before retrying; do not start a second copy.",
                )
            raise ClaudeError(
                EXIT_FAILED, "launch_failed", f"`claude --bg` did not start the agent.{said}"
            )
        job_id = parse_launch(stdout, name)
        if job_id is None:
            raise ClaudeError(
                EXIT_FAILED,
                "launch_unconfirmed",
                "`claude --bg` did not report a job id. The worktree and its record were kept.",
                "Check `claude agents` before retrying; do not start a second copy.",
            )
        return job_id

    def list_agents(self) -> tuple[NativeAgent, ...]:
        result = self._run(
            [self.executable, "agents", "--json", "--all"], cwd=None, timeout=QUERY_TIMEOUT
        )
        if result.returncode != 0:
            raise ClaudeError(
                EXIT_FAILED, "native_inventory_failed", "`claude agents --json` failed"
            )
        return parse_inventory(result.stdout)

    def find(self, job_id: str) -> NativeAgent | None:
        return next((a for a in self.list_agents() if a.job_id == job_id), None)

    def confirm_launch(self, job_id: str, *, name: str, cwd: Path) -> NativeAgent:
        """Wait until Claude Code lists the job with the expected name and directory."""

        def matches(agent: NativeAgent | None) -> bool:
            return (
                agent is not None
                and agent.running  # listed, and running: a stopped row does not confirm a launch
                and agent.name == name
                and agent.cwd is not None
                and normalize_path(agent.cwd) == normalize_path(cwd)
                and agent.session_id is not None
                and UUID.fullmatch(agent.session_id) is not None
                and agent.session_id.startswith(job_id)
            )

        agent = self.poll(lambda: self.find(job_id), matches)
        if agent is None or not matches(agent):
            raise ClaudeError(
                EXIT_FAILED,
                "launch_unconfirmed",
                f"Claude Code did not list job {job_id} as {name} in {cwd}.",
                "Check `claude agents` before retrying; do not start a second copy.",
            )
        return agent

    def stop(self, job_id: str) -> None:
        """``claude stop`` fails on a job whose process has just ended by itself. That job is
        stopped, which is what was asked, so it is no error."""
        result = self._run([self.executable, "stop", job_id], cwd=None, timeout=QUERY_TIMEOUT)
        if result.returncode != 0:
            job = self.find(job_id)
            if job is not None and job.running:
                raise ClaudeError(EXIT_FAILED, "stop_failed", f"`claude stop {job_id}` failed")

    def wait_stopped(self, job_id: str) -> None:
        """A stopped job stays listed without a pid; a job no longer listed is not running."""
        agent = self.poll(lambda: self.find(job_id), lambda a: a is None or not a.running)
        if agent is not None and agent.running:
            raise ClaudeError(EXIT_FAILED, "stop_unconfirmed", f"job {job_id} is still running")

    def remove(self, job_id: str) -> None:
        result = self._run([self.executable, "rm", job_id], cwd=None, timeout=QUERY_TIMEOUT)
        if result.returncode != 0:
            raise ClaudeError(
                EXIT_FAILED,
                "remove_session_failed",
                f"`claude rm {job_id}` refused or failed; the worktree was kept.",
            )

    def wait_removed(self, job_id: str) -> None:
        if self.poll(lambda: self.find(job_id), lambda a: a is None) is not None:
            raise ClaudeError(
                EXIT_FAILED, "remove_session_unconfirmed", f"job {job_id} is still listed"
            )

    def poll(self, fetch: Callable[[], T], done: Callable[[T], bool]) -> T:
        """Call ``fetch`` until ``done`` accepts its value or the confirmation deadline passes."""
        deadline = self._monotonic() + CONFIRM_TIMEOUT
        while True:
            value = fetch()
            if done(value) or self._monotonic() >= deadline:
                return value
            self._sleep(POLL_INTERVAL)
