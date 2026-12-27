"""A stand-in for GitHub as ``gh pr list --json`` shows it (the shape is gh 2.46's).

Checks and statuses belong to a commit, as they do on GitHub: after a push the pull request shows
those of its new head only.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from agentview.sources.github import Change
from agentview.sources.programs import ProgramError

URL = "https://github.com/example/harbor/pull/12"


def commit_id(n: int) -> str:
    return f"{n:040x}"


def check(status: str = "COMPLETED", conclusion: str = "SUCCESS", name: str = "test") -> Any:
    return {
        "__typename": "CheckRun", "name": name, "workflowName": "CI", "status": status,
        "conclusion": conclusion, "detailsUrl": "", "startedAt": "", "completedAt": "",
    }  # fmt: skip


def status(state: str, context: str = "review") -> Any:
    return {
        "__typename": "StatusContext", "context": context, "state": state, "targetUrl": "",
        "startedAt": "",
    }  # fmt: skip


@dataclass
class FakeGitHub:
    """One pull request, from the branch ``agentview/api``. An instance is a reader's ``fetch``."""

    head: str = commit_id(1)
    on: dict[str, list[Any]] = field(default_factory=dict)  # commit -> its checks and statuses
    merge_state: str = "CLEAN"
    decision: str = ""
    rows: list[Any] | None = None  # to answer something else
    down: bool = False
    asked: list[Change] = field(default_factory=list)

    def __call__(self, change: Change) -> bytes:
        self.asked.append(change)
        if self.down:
            raise ProgramError("it ended with exit code 1")
        return json.dumps(self.answer()).encode()

    def answer(self) -> list[Any]:
        return [self.row()] if self.rows is None else self.rows

    def row(self, **changes: Any) -> dict[str, Any]:
        return {
            "number": 12,
            "url": URL,
            "headRefOid": self.head,
            "isCrossRepository": False,
            "mergeStateStatus": self.merge_state,
            "reviewDecision": self.decision,
            "statusCheckRollup": self.on.get(self.head, []),
            **changes,
        }
