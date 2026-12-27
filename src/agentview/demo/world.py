"""A synthetic, self-contained world for ``agentview --demo``.

Nothing here is drawn directly. The demo writes the same files Claude Code would (a session
registry and JSONL transcripts) into a temporary Claude home, and changes real Git repositories
next to it: worktrees are added and removed, work is committed and merged, branches are deleted.
agentview's normal readers then read that world exactly as they read a live one, so the demo
exercises the production code path end to end.

The story: agentmanager starts alone beside two small repositories. One prompt has it spawn
four background agents, each in a new worktree; a second has it merge their work and close
them, which leaves agentmanager alone again with the work on ``main``. Commands that appear in
transcripts are display text only and are never executed; the world performs the matching Git
changes itself, through explicit argument lists.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from agentview.paths import project_slug
from agentview.sources.git import git_environment

if TYPE_CHECKING:
    from agentview.demo.manager_pane import Conversation
    from agentview.snapshot import SnapshotBuilder

DEMO_BASE = datetime(2026, 1, 15, 12, 0, 0, tzinfo=timezone.utc)
LOOP_SECONDS = 26.0
# The screen sits still this long before the timeline's clock starts (typing begins at 0.5 s),
# so a viewer sees the empty session for two seconds before anything happens.
START_HOLD = 1.5
SNAPSHOT_TIME = 6.5
DAY = 86400.0
GIT_TIMEOUT = 30.0
MANAGER = "agentmanager"


@dataclass(frozen=True)
class DemoAgent:
    key: str
    session_id: str  # chosen so the five agents get five different colours
    kind: Literal["interactive", "bg"]
    repo: str  # key into DemoWorld.worktree_paths (its main checkout)
    worktree: str
    branch: str


AGENTS: tuple[DemoAgent, ...] = (
    DemoAgent(MANAGER, "a6700001-0000-4000-8000-000000000001", "interactive", "harbor", "harbor", "main"),
    DemoAgent("api", "a6700002-0000-4000-8000-000000000001", "bg", "harbor", "harbor-api", "agentview/api"),
    DemoAgent("ui", "a6700003-0000-4000-8000-000000000002", "bg", "harbor", "harbor-ui", "agentview/ui"),
    DemoAgent("tests", "a6700004-0000-4000-8000-000000000001", "bg", "harbor", "harbor-tests", "agentview/tests"),
    DemoAgent("docs", "a6700005-0000-4000-8000-000000000001", "bg", "orbit", "orbit-docs", "agentview/docs"),
)  # fmt: skip
_BY_KEY = {a.key: a for a in AGENTS}
_CONTEXT_START = {MANAGER: 46_000, "api": 31_000, "ui": 14_000, "tests": 9_000, "docs": 52_000}

HARBOR_FILES = {
    ".gitignore": "__pycache__/\n*.py[cod]\n",
    "README.md": (
        "# harbor\n\nA tiny service and dashboard example.\n\n"
        "Run the CLI with `python -m src.cli`.\n"
        "Run tests with `python -m unittest discover -s tests -v`.\n"
    ),
    "src/__init__.py": "",
    "src/api.py": 'def status():\n    return {"ok": True}\n',
    "src/dashboard.py": 'def empty_state():\n    return "Nothing here."\n',
    "src/cli.py": (
        'def main():\n    return "harbor ready"\n\n\nif __name__ == "__main__":\n    print(main())\n'
    ),
    "tests/__init__.py": "",
    "tests/test_api.py": (
        "import unittest\n\nfrom src.api import status\n\n\n"
        "class ApiTests(unittest.TestCase):\n"
        "    def test_status(self):\n"
        '        self.assertEqual(status(), {"ok": True})\n'
    ),
    "tests/test_dashboard.py": (
        "import unittest\n\nfrom src.dashboard import empty_state\n\n\n"
        "class DashboardTests(unittest.TestCase):\n"
        "    def test_empty_state(self):\n"
        '        self.assertEqual(empty_state(), "Nothing here.")\n'
    ),
}
ORBIT_FILES = {
    ".gitignore": "__pycache__/\n*.py[cod]\n",
    "README.md": "# orbit\n\nA tiny command-line example.\n\nSee `docs/quickstart.md`.\n",
    "docs/quickstart.md": "# Quick start\n\nExample coming soon.\n",
    "src/orbit.py": (
        "import argparse\n\n\ndef main():\n"
        "    parser = argparse.ArgumentParser()\n"
        '    parser.add_argument("--short", action="store_true")\n'
        "    args = parser.parse_args()\n"
        '    print("ready" if args.short else "orbit ready")\n\n\n'
        'if __name__ == "__main__":\n    main()\n'
    ),
}


def _git_env() -> dict[str, str]:
    """No inherited ``GIT_*`` settings, no user or system config: the demo is self-contained."""
    env = git_environment()
    env.update(
        {
            "GIT_AUTHOR_NAME": "Agentview Demo",
            "GIT_AUTHOR_EMAIL": "demo@example.invalid",
            "GIT_COMMITTER_NAME": "Agentview Demo",
            "GIT_COMMITTER_EMAIL": "demo@example.invalid",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
        }
    )
    return env


def _remove_tree(path: Path) -> None:
    """Delete a directory tree, including Git's read-only object files on Windows."""

    def make_writable(func: Any, target: str, _exc: Any) -> None:
        os.chmod(target, stat.S_IWRITE)
        func(target)

    for attempt in range(5):
        try:
            if sys.version_info >= (3, 12):
                shutil.rmtree(path, onexc=make_writable)
            else:
                shutil.rmtree(path, onerror=make_writable)
            return
        except FileNotFoundError:
            return
        except OSError:
            if attempt == 4:
                raise
            time.sleep(0.2)


class DemoWorld:
    """Owns a temporary directory holding a fake Claude home and real Git repositories.

    Time is simulated: :meth:`advance_to` applies every timeline event up to ``t`` seconds after
    ``base_time``, and :attr:`now` is the simulated clock. Use it as a context manager.
    """

    def __init__(self, *, base_time: datetime = DEMO_BASE, parent_dir: Path | None = None) -> None:
        self.base_time = base_time
        self._parent_dir = parent_dir
        self.root: Path | None = None
        self._env = _git_env()
        self._reset_state()

    def _reset_state(self) -> None:
        self._t = 0.0
        self._applied = 0
        self._counters: dict[str, int] = {}
        self._pending: dict[str, tuple[str, str]] = {}  # key -> (tool id, its result text)
        # What the user is typing into a session: (text, when they started, how long it takes).
        self._draft: dict[str, tuple[str, float, float]] = {}
        self._cwd: dict[str, Path] = {}
        self._attached: str | None = None  # the background agent open in the readout's pane
        self._selected: str | None = None  # the agent highlighted in the readout
        self._choice = 0  # the highlighted answer in its open question
        self._started: dict[str, float] = {}
        self._busy_since: dict[str, float] = {}  # when each session last started working
        self._events: list[tuple[float, Any]] = []

    # ---------------------------------------------------------------- lifecycle

    def __enter__(self) -> DemoWorld:
        self.build()
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def build(self) -> None:
        from agentview.demo.timeline import timeline

        self.root = Path(tempfile.mkdtemp(prefix="agentview-demo-", dir=self._parent_dir)).resolve()
        try:
            (self.claude_home / "sessions").mkdir(parents=True)
            (self.claude_home / "projects").mkdir()
            self._reset_state()
            self._build_repos()
            self._events = sorted(timeline(), key=lambda event: event[0])
            self._apply_until(0.0)
        except BaseException:
            self.close()  # __exit__ never runs when __enter__ fails, so clean up here
            raise

    def close(self) -> None:
        if self.root is not None:
            _remove_tree(self.root)
            self.root = None

    def restart(self) -> None:
        """Throw the world away and build an identical fresh one at ``t = 0``."""
        self.close()
        self.build()

    # ---------------------------------------------------------------- locations

    def _require_root(self) -> Path:
        if self.root is None:
            raise RuntimeError("the demo world has not been built")
        return self.root

    @property
    def claude_home(self) -> Path:
        return self._require_root() / "claude"

    @property
    def repos_dir(self) -> Path:
        return self._require_root() / "repos"

    @property
    def roots(self) -> tuple[Path, ...]:
        return (self.repos_dir,)

    @property
    def reader_env(self) -> dict[str, str]:
        """Git settings for reading the world: no user or system config (a global ignore rule
        could hide demo files), and no walking up out of the demo into a real repository."""
        return {
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CEILING_DIRECTORIES": str(self._require_root()),
        }

    def manager_conversation(self) -> Conversation:
        """agentmanager's session, for the left pane of the side-by-side demo."""
        return self._conversation(MANAGER)

    def attached_conversation(self) -> Conversation | None:
        """The background agent the user has opened from the readout (``claude attach``), shown
        in the readout's pane until they leave it."""
        return self._conversation(self._attached) if self._attached else None

    @property
    def selected(self) -> str | None:
        """The agent highlighted in the readout."""
        return self._selected

    def select(self, key: str | None) -> None:
        """The user moves the readout's highlight onto an agent (or off them all)."""
        self._selected = key

    def _conversation(self, key: str) -> Conversation:
        from agentview.demo.manager_pane import read_conversation

        folder = "harbor" if key == MANAGER else _BY_KEY[key].worktree
        from agentview.colors import AGENT_STYLES, agent_color

        names = tuple((a.key, AGENT_STYLES[agent_color(a.session_id)]) for a in AGENTS)
        conversation = read_conversation(
            self.transcript(key),
            working=self._busy(key),
            draft=self.drafting(key),
            pending=self._pending.get(key, ("", ""))[0] or None,
            session=key,
            cwd=f"~/code/{folder}",
            choice=self._choice,
        )
        elapsed = self._t - self._busy_since.get(key, self._t)
        return replace(conversation, names=names, elapsed=elapsed)

    def attach(self, key: str) -> None:
        """The user opens a background agent from the readout: its session takes that pane."""
        self._attached = key
        self._choice = 0

    def detach(self) -> None:
        """The user leaves the session; the readout comes back."""
        self._attached = None

    def highlight(self, choice: int) -> None:
        """The user moves the highlight in an open question."""
        self._choice = choice

    def _busy(self, key: str) -> bool:
        try:
            entry = json.loads(self.registry_file(key).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        return bool(entry.get("status") == "busy")

    def snapshot_builder(self, *, include_all: bool = False) -> SnapshotBuilder:
        """A builder that reads this world exactly as agentview reads a live machine."""
        from agentview.snapshot import SnapshotBuilder
        from agentview.sources.git import GitReader
        from agentview.sources.jobs import JobReader

        return SnapshotBuilder(
            claude_home=self.claude_home,
            roots=self.roots,
            include_all=include_all,
            local_tz=timezone.utc,
            git=GitReader(extra_env=self.reader_env),
            jobs=JobReader(self.jobs_json, ttl=0.0),  # never the real claude
        )

    @property
    def worktree_paths(self) -> dict[str, Path]:
        """Main checkouts and worker worktrees are siblings, as ``agentview spawn`` makes them."""
        names = ("harbor", "orbit", "harbor-api", "harbor-ui", "harbor-tests", "orbit-docs")
        return {name: self.repos_dir / name for name in names}

    def transcript(self, key: str) -> Path:
        agent = _BY_KEY[key]
        cwd = str(self.worktree_paths[agent.worktree])
        return self.claude_home / "projects" / project_slug(cwd) / f"{agent.session_id}.jsonl"

    def subagent_dir(self, key: str) -> Path:
        return self.transcript(key).parent / _BY_KEY[key].session_id / "subagents"

    def registry_file(self, key: str) -> Path:
        return self.claude_home / "sessions" / f"demo-{key}.json"

    # ---------------------------------------------------------------- time

    @property
    def now(self) -> datetime:
        return self.at(self._t)

    def at(self, seconds: float) -> datetime:
        return self.base_time + timedelta(seconds=seconds)

    def advance_to(self, seconds: float) -> None:
        """Apply every event scheduled at or before ``seconds``. Time never runs backwards."""
        if seconds < self._t:
            raise ValueError("demo time cannot go backwards; call restart()")
        self._apply_until(seconds)
        self._t = seconds

    def _apply_until(self, seconds: float) -> None:
        while self._applied < len(self._events) and self._events[self._applied][0] <= seconds:
            when, action = self._events[self._applied]
            self._t = max(self._t, when)
            action(self)
            self._applied += 1

    # ---------------------------------------------------------------- git

    def git(self, cwd: Path, *args: str, at: float | None = None) -> str:
        moment = self.at(self._t if at is None else at)
        stamp = f"{int(moment.timestamp())} +0000"
        env = dict(self._env, GIT_AUTHOR_DATE=stamp, GIT_COMMITTER_DATE=stamp)
        result = subprocess.run(
            ["git", "-c", "core.autocrlf=false", "-c", "commit.gpgsign=false", *args],
            cwd=cwd,
            env=env,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            check=True,
            stdin=subprocess.DEVNULL,
            timeout=GIT_TIMEOUT,
        )
        return result.stdout

    def write_file(self, worktree: str, relative: str, text: str) -> None:
        """Replace a file's whole contents (an Edit in the transcript shows the change)."""
        path = self.worktree_paths[worktree] / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8"))

    def commit(
        self, worktree: str, message: str, *, paths: Sequence[str] = (), at: float | None = None
    ) -> None:
        cwd = self.worktree_paths[worktree]
        self.git(cwd, "add", *(("--", *paths) if paths else ("-A",)), at=at)
        self.git(cwd, "commit", "-q", "-m", message, at=at)

    def _build_repos(self) -> None:
        for repo, files in (("harbor", HARBOR_FILES), ("orbit", ORBIT_FILES)):
            path = self.worktree_paths[repo]
            path.mkdir(parents=True)
            self.git(path, "init", "-q", "--template=", "-b", "main")  # no template, no hooks
            for name, text in files.items():
                self.write_file(repo, name, text)
            self.commit(repo, f"Start {repo}", at=-2 * DAY)

    def add_worktree(self, key: str) -> None:
        agent = _BY_KEY[key]
        main = self.worktree_paths[agent.repo]
        path = str(self.worktree_paths[agent.worktree])
        self.git(main, "worktree", "add", "-q", "-b", agent.branch, path, "main")

    def merge(self, key: str) -> None:
        agent = _BY_KEY[key]
        main = self.worktree_paths[agent.repo]
        self.git(
            main, "merge", "-q", "--no-ff", "--no-edit", "-m", f"Merge {agent.branch}", agent.branch
        )

    def remove_worktree(self, key: str) -> None:
        """Plain ``git worktree remove`` and ``git branch -d``, as ``agentview close`` runs."""
        agent = _BY_KEY[key]
        main = self.worktree_paths[agent.repo]
        self.git(main, "worktree", "remove", str(self.worktree_paths[agent.worktree]))
        self.git(main, "branch", "-q", "-d", agent.branch)

    # ---------------------------------------------------------------- Claude Code files

    def open_session(self, key: str, status: str = "busy") -> None:
        """Register a session the way Claude Code does when it starts."""
        self._cwd[key] = self.worktree_paths[_BY_KEY[key].worktree]
        self._started[key] = self._t
        self.transcript(key).parent.mkdir(parents=True, exist_ok=True)
        self.transcript(key).touch()
        self.status(key, status)

    def jobs_json(self) -> bytes:
        """What ``claude agents --json --all`` would print for this world's background agents."""
        states = {"busy": "working", "waiting": "blocked"}
        rows = []
        for agent in AGENTS:
            try:
                entry = json.loads(self.registry_file(agent.key).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if agent.kind != "bg":
                continue
            row = {k: entry[k] for k in ("pid", "sessionId", "cwd", "startedAt", "name", "status")}
            row |= {"kind": "background", "id": entry["jobId"]}
            row["state"] = states.get(entry["status"], "done")
            if "waitingFor" in entry:
                row["waitingFor"] = entry["waitingFor"]
            rows.append(row)
        return json.dumps(rows).encode("utf-8")

    def close_session(self, key: str) -> None:
        """What ``claude stop`` leaves: no registry entry. The transcript stays, as Claude's does."""
        self._flush_result(key)
        self.registry_file(key).unlink(missing_ok=True)

    def status(self, key: str, status: str, waiting_for: str | None = None) -> None:
        """Rewrite an agent's registry entry, the way Claude Code does on a status change."""
        agent = _BY_KEY[key]
        if status == "busy":
            self._busy_since.setdefault(key, self._t)
        else:
            self._busy_since.pop(key, None)
        payload: dict[str, Any] = {
            "pid": os.getpid(),
            "sessionId": agent.session_id,
            "cwd": str(self.worktree_paths[agent.worktree]),
            "startedAt": int(self.at(self._started[key]).timestamp() * 1000),
            "version": "demo",
            "kind": agent.kind,
            "entrypoint": "cli",
            "name": agent.key,
            "status": status,
            "updatedAt": int(self.now.timestamp() * 1000),
            "statusUpdatedAt": int(self.now.timestamp() * 1000),
        }
        if agent.kind == "bg":  # background agents carry the short id `claude stop` takes
            payload["jobId"] = agent.session_id[:8]
            payload["nameSource"] = "peer"
        if waiting_for:
            payload["waitingFor"] = waiting_for
        target = self.registry_file(key)
        temporary = target.with_suffix(".tmp")
        temporary.write_text(json.dumps(payload), encoding="utf-8")
        os.replace(temporary, target)

    def _stamp(self) -> str:
        return self.now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{self.now.microsecond // 1000:03d}Z"

    def _append(self, path: Path, record: dict[str, Any]) -> None:
        with path.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(record) + "\n")
        moment = self.now.timestamp()
        os.utime(path, (moment, moment))

    def _record(self, key: str, kind: str, message: dict[str, Any], **extra: Any) -> dict[str, Any]:
        number = self._counters.get(key, 0) + 1
        self._counters[key] = number
        record = {
            "type": kind,
            "uuid": f"{_BY_KEY[key].session_id[:8]}-{key}-{number:04d}",
            "timestamp": self._stamp(),
            "sessionId": _BY_KEY[key].session_id,
            "cwd": str(self._cwd[key]),
            "isSidechain": False,
            "message": message,
        }
        record.update(extra)
        return record

    def _usage(self, key: str) -> dict[str, int]:
        """Plausible usage: the context grows a little with every record, as a real one does."""
        n = self._counters.get(key, 0)
        start = _CONTEXT_START.get(key, 18_000)  # system prompt, tools, CLAUDE.md, files read
        return {
            "input_tokens": 120,
            "cache_creation_input_tokens": 900,
            "cache_read_input_tokens": start + 2_400 * n,
            "output_tokens": 60 + 4 * n,
        }

    def _flush_result(self, key: str, content: str | None = None) -> None:
        pending = self._pending.pop(key, None)
        if pending is None:
            return
        tool_id, prepared = pending
        text = prepared if content is None else content
        result = [{"type": "tool_result", "tool_use_id": tool_id, "content": text}]
        self._append(
            self.transcript(key), self._record(key, "user", {"role": "user", "content": result})
        )

    def draft(self, key: str, text: str, seconds: float = 0.0) -> None:
        """The user starts typing a prompt into the input box, finishing ``seconds`` from now.
        It is shown as typed so far, and is not sent until :meth:`prompt`."""
        self._draft[key] = (text, self._t, seconds)

    def drafting(self, key: str) -> str:
        """What the user has typed so far."""
        text, start, seconds = self._draft.get(key, ("", 0.0, 0.0))
        if seconds <= 0:
            return text
        done = min(max((self._t - start) / seconds, 0.0), 1.0)
        return text[: round(len(text) * done)]

    def prompt(self, key: str, text: str) -> None:
        self._draft.pop(key, None)
        self._flush_result(key)
        message = {"role": "user", "content": text}
        self._append(
            self.transcript(key), self._record(key, "user", message, origin={"kind": "human"})
        )

    def tool(
        self,
        key: str,
        name: str,
        tool_input: dict[str, Any],
        *,
        split: bool = False,
        result: str = "ok",
    ) -> None:
        """Append an assistant tool call. ``split`` writes it as two records of one message.

        ``result`` is the tool's output, written when the next record follows.
        """
        self._flush_result(key)
        number = self._counters.get(key, 0) + 1
        tool_id = f"toolu_demo_{key}_{number:04d}"
        message_id = f"msg_demo_{key}_{number:04d}"
        usage = self._usage(key)
        block = {"type": "tool_use", "id": tool_id, "name": name, "input": tool_input}
        if split:
            thinking = {"type": "thinking", "thinking": "", "signature": "demo"}
            self._append(
                self.transcript(key),
                self._record(
                    key,
                    "assistant",
                    {"id": message_id, "role": "assistant", "content": [thinking], "usage": usage},
                ),
            )
        self._append(
            self.transcript(key),
            self._record(
                key,
                "assistant",
                {"id": message_id, "role": "assistant", "content": [block], "usage": usage},
            ),
        )
        self._pending[key] = (tool_id, result)

    def result(self, key: str, content: str | None = None) -> None:
        self._flush_result(key, content)

    def reply(self, key: str, text: str) -> None:
        self._flush_result(key)
        number = self._counters.get(key, 0) + 1
        message = {
            "id": f"msg_demo_{key}_{number:04d}",
            "role": "assistant",
            "content": [{"type": "text", "text": text}],
            "usage": self._usage(key),
        }
        self._append(self.transcript(key), self._record(key, "assistant", message))

    # ---------------------------------------------------------------- subagents

    def spawn_subagent(self, key: str, sub: str, description: str, *, name: str) -> None:
        directory = self.subagent_dir(key)
        directory.mkdir(parents=True, exist_ok=True)
        self._write_meta(key, sub, description, name=name, finished=False)
        (directory / f"agent-{sub}.jsonl").touch()

    def _write_meta(
        self, key: str, sub: str, description: str, *, name: str, finished: bool
    ) -> None:
        meta = {
            "agentType": "general-purpose",
            "name": name,
            "description": description,
            "spawnDepth": 1,
            "finished": finished,
        }
        (self.subagent_dir(key) / f"agent-{sub}.meta.json").write_text(json.dumps(meta))

    def sub_tool(self, key: str, sub: str, name: str, tool_input: dict[str, Any]) -> None:
        path = self.subagent_dir(key) / f"agent-{sub}.jsonl"
        sub_key = f"{key}:{sub}"
        self._counters[sub_key] = self._counters.get(sub_key, 0) + 1
        n = self._counters[sub_key]
        block = {
            "type": "tool_use",
            "id": f"toolu_demo_{sub}_{n:04d}",
            "name": name,
            "input": tool_input,
        }
        record = {
            "type": "assistant",
            "uuid": f"{sub}-{n:04d}",
            "timestamp": self._stamp(),
            "cwd": str(self._cwd[key]),
            "isSidechain": True,  # Claude Code marks every record in a subagent file
            "message": {
                "id": f"msg_demo_{sub}_{n:04d}",
                "role": "assistant",
                "content": [block],
                "usage": {"input_tokens": 60, "output_tokens": 20},
            },
        }
        self._append(path, record)

    def finish_subagent(
        self, key: str, sub: str, description: str, text: str, *, name: str
    ) -> None:
        path = self.subagent_dir(key) / f"agent-{sub}.jsonl"
        record = {
            "type": "assistant",
            "timestamp": self._stamp(),
            "cwd": str(self._cwd[key]),
            "isSidechain": True,
            "message": {
                "id": f"msg_demo_{sub}_done",
                "role": "assistant",
                "content": [{"type": "text", "text": text}],
            },
        }
        self._append(path, record)
        self._write_meta(key, sub, description, name=name, finished=True)
