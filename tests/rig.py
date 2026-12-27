"""A repository, a Claude home and a fake ``claude``, wired to spawn, land and close."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from agentview import close, land, lifecycle, spawn
from agentview.claude import ClaudeClient
from agentview.git_control import GitControl
from agentview.managed import ManagedStore
from conftest import commit_file, git, init_repo
from fakeclaude import FakeClaude

TASK = "Add health responses & tests. Commit the finished work."
BRIEF = 'Request: "add a health check"\nDone when: GET /health answers 200 — caf\u00e9\n'


class Rig:
    """A repository, a Claude home, a fake claude and the lifecycle objects wired together."""

    def __init__(self, tmp_path: Path) -> None:
        self.repo = init_repo(tmp_path / "harbor")
        self.home = tmp_path / "claude"
        (self.home / "sessions").mkdir(parents=True)
        (self.home / "projects").mkdir()
        self.store = ManagedStore(tmp_path / "managed")
        self.fake = FakeClaude(self.home)
        self.claude = ClaudeClient(
            "claude", runner=self.fake, sleep=lambda s: None, monotonic=self._tick
        )
        self.git_calls: list[list[str]] = []
        self.git = GitControl(runner=self._git)
        self._clock = 0.0

    def _tick(self) -> float:
        self._clock += 1.0
        return self._clock

    def _git(self, command: list[str], **kwargs):
        self.git_calls.append(command)
        return subprocess.run(command, **kwargs)

    def spawn(self, name: str = "api", task: str = TASK, **kw) -> lifecycle.Outcome:
        return spawn.spawn(
            name,
            repo=self.repo,
            base=kw.pop("base", "main"),
            task=task,
            store=self.store,
            claude=self.claude,
            git=self.git,
            home=self.home,
            **kw,
        )

    def land(self, selector: str = "api", brief: str = BRIEF, **kw) -> lifecycle.Outcome:
        return land.land(
            selector,
            repo=self.repo,
            brief=brief,
            weight=kw.pop("weight", "normal"),
            store=self.store,
            claude=self.claude,
            git=self.git,
            home=self.home,
            **kw,
        )

    def close(self, selector: str = "api", merged_into: str = "main") -> lifecycle.Outcome:
        return close.close(
            selector,
            repo=self.repo,
            merged_into=merged_into,
            store=self.store,
            claude=self.claude,
            git=self.git,
            home=self.home,
        )

    @property
    def worker(self) -> Path:
        return self.repo.parent / "harbor-api"

    def finish_work(self) -> None:
        """The agent commits; agentmanager merges it into main."""
        commit_file(self.worker, "health.py", "OK = 200\n", "Add health")
        git(self.repo, "merge", "-q", "--no-ff", "--no-edit", "agentview/api")

    def branches(self) -> list[str]:
        return git(self.repo, "branch", "--format=%(refname:short)").split()


OTHER = "0000000f-0000-4000-8000-000000000001"


UNTRUSTED = "Workspace not trusted. Run `claude` once and accept the trust prompt, then retry."


def write_child(rig: Rig, session_id: str, cwd: Path | None, finished: bool = False) -> Path:
    """A subagent of ``session_id`` in harbor's project folder; the parent has no transcript."""
    from agentview.paths import project_slug

    folder = rig.home / "projects" / project_slug(str(rig.repo)) / session_id / "subagents"
    folder.mkdir(parents=True, exist_ok=True)
    child = folder / "agent-x.jsonl"
    record = {"type": "user", "message": {"role": "user", "content": "x"}}
    if cwd is not None:
        record["cwd"] = str(cwd)
    child.write_text(json.dumps(record) + "\n")
    (folder / "agent-x.meta.json").write_text(json.dumps({"finished": finished}))
    return child
