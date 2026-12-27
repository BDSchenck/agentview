"""Where a change that is being landed stands on GitHub: ``gh pr list --json``, read only.

This is the only reader that uses the network. It asks nothing until ``agentview land`` has been
used, then only about the changes that have a land agent, at most once a minute for each repository,
and in a thread of its own, so that the watch loop never waits for it. When ``gh`` is missing,
signed out or offline there is simply nothing to show.

One small question per branch: listing a busy repository's pull requests with their checks takes
GitHub ten seconds, when it does not fail.
"""

from __future__ import annotations

import shutil
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal

from agentview.model import PullRequest, PullState, Weight
from agentview.sources.git import git_environment
from agentview.sources.programs import ProgramError, json_list, output_of

ASK_EVERY = 60.0
TIME_LIMIT = 10.0
FORGET_AFTER = timedelta(
    hours=1
)  # how long the last answer is shown, with its age, without a new one
MAX_ANSWER_BYTES = 4 * 1024 * 1024
REVIEW = "review"  # the commit status in which a land agent records its verdict
FIELDS = "number,url,headRefOid,isCrossRepository,mergeStateStatus,reviewDecision,statusCheckRollup"
# As gh's own `pr checks` sorts them; whatever is in neither has not ended.
_PASSED = frozenset({"SUCCESS", "NEUTRAL", "SKIPPED"})
_FAILED = frozenset({"FAILURE", "ERROR", "CANCELLED", "TIMED_OUT", "ACTION_REQUIRED"})


@dataclass(frozen=True, slots=True)
class Change:
    """A builder's branch that a land agent is taking to its base branch."""

    session_id: str  # the builder's
    repo: Path  # the main checkout
    branch: str
    base: str
    weight: Weight


Fetch = Callable[[Change], bytes]


def find_gh() -> str | None:
    return shutil.which("gh")


def fetch_pulls(change: Change) -> bytes:
    """The open pull requests from the change's branch into its base."""
    found = find_gh()
    if found is None:
        raise ProgramError("there is no gh")
    # GH_REPO would ask about another repository, and the others would colour the JSON.
    dropped = ("GH_REPO", "GH_FORCE_TTY", "CLICOLOR_FORCE")
    env = {k: v for k, v in git_environment().items() if k.upper() not in dropped}
    env.update({"GH_PROMPT_DISABLED": "1", "GH_NO_UPDATE_NOTIFIER": "1"})
    command = [found, "pr", "list", "--state", "open", "--head", change.branch]
    command += ["--base", change.base, "--json", FIELDS]
    return output_of(command, cwd=change.repo, env=env, timeout=TIME_LIMIT, limit=MAX_ANSWER_BYTES)


@dataclass
class _Repository:
    asked: float | None = None
    asking: threading.Thread | None = None
    answers: dict[str, tuple[datetime, list[Any]]] = field(default_factory=dict)  # by branch
    failed: frozenset[str] = frozenset()  # the branches without an answer the last time


class PullRequestReader:
    """``changes`` says what is being landed now. ``fetch`` is injectable, for the tests."""

    def __init__(
        self,
        changes: Callable[[], Sequence[Change]],
        fetch: Fetch = fetch_pulls,
        *,
        monotonic: Callable[[], float] = time.monotonic,
        utcnow: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        self._changes = changes
        self._fetch = fetch
        self._monotonic = monotonic
        self._utcnow = utcnow
        self._repositories: dict[Path, _Repository] = {}

    def read(
        self, now: datetime, *, wait: bool = False
    ) -> tuple[dict[str, PullRequest], tuple[str, ...]]:
        """The pull requests known by now, by the builder's session id, and notices. ``wait`` is
        for a single snapshot, which has no later frame to show the answer in."""
        changes = self._changes()
        for repo in dict.fromkeys(change.repo for change in changes):
            self._ask(repo, [change for change in changes if change.repo == repo])
        if wait:
            deadline = self._monotonic() + TIME_LIMIT
            for repository in self._repositories.values():
                if repository.asking is not None:
                    repository.asking.join(max(deadline - self._monotonic(), 0.0))
        pulls: dict[str, PullRequest] = {}
        old = False
        for change in changes:
            repository = self._repositories[change.repo]
            read_at, rows = repository.answers.get(change.branch, (now, []))
            pull = _pull_request(rows, change, read_at)
            if pull is not None and now - read_at <= FORGET_AFTER:
                pulls[change.session_id] = pull
                old = old or change.branch in repository.failed
        return pulls, (
            "GitHub cannot be read; pull requests are shown as last seen",
        ) if old else ()

    def _ask(self, repo: Path, changes: Sequence[Change]) -> None:
        known = self._repositories.setdefault(repo, _Repository())
        if known.asking is not None and known.asking.is_alive():
            return
        now = self._monotonic()
        if known.asked is None or now - known.asked >= ASK_EVERY:
            known.asked = now
            known.asking = threading.Thread(
                target=self._answer, args=(known, changes), name="agentview-gh", daemon=True
            )
            known.asking.start()

    def _answer(self, known: _Repository, changes: Sequence[Change]) -> None:
        failed = set()
        for change in changes:
            asked_at = self._utcnow()
            try:
                known.answers[change.branch] = asked_at, json_list(self._fetch(change))
            except Exception:  # noqa: BLE001 - whatever it is, it must not reach the screen
                failed.add(change.branch)
        known.failed = frozenset(failed)


def _pull_request(rows: Sequence[Any], change: Change, read_at: datetime) -> PullRequest | None:
    """The change's own pull request. One from a fork can have a branch of the same name."""
    for row in rows:
        if not isinstance(row, dict) or row.get("isCrossRepository") is not False:
            continue
        number, url, commit = row.get("number"), row.get("url"), row.get("headRefOid")
        if type(number) is not int or not isinstance(url, str) or not isinstance(commit, str):
            continue
        checks, review = _verdicts(row.get("statusCheckRollup"))
        state: PullState
        if review == "failed":
            state = "changes_requested"
        elif checks == "failed":
            state = "checks_failed"
        elif checks == "running":
            state = "checks_running"
        elif review is None or not _mergeable(row, change):
            state = "in_review"
        else:
            state = "needs_your_ok" if change.weight == "risky" else "ready_to_merge"
        return PullRequest(number, url, state, checks, review, commit, read_at)
    return None


def _verdicts(
    rollup: Any,
) -> tuple[Literal["running", "failed", "passed"] | None, Literal["failed", "passed"] | None]:
    """The checks taken together, and the review. GitHub lists those of the pull request's head
    commit only, so a verdict on an earlier commit is not among them."""
    review: Literal["failed", "passed"] | None = None
    results = set()
    for entry in rollup if isinstance(rollup, list) else ():
        result = _result(entry) if isinstance(entry, dict) else "running"
        if isinstance(entry, dict) and entry.get("context") == REVIEW:  # check runs have a "name"
            review = result if result != "running" else None
        else:
            results.add(result)
    for checks in ("failed", "running", "passed"):
        if checks in results:
            return checks, review
    return None, review


def _result(entry: dict[str, Any]) -> Literal["running", "failed", "passed"]:
    """Of a commit status, which has a ``state``, or of a check run, whose ``conclusion`` counts
    once it is completed."""
    word = entry.get("state")
    if word is None and entry.get("status") == "COMPLETED":
        word = entry.get("conclusion")
    return "failed" if word in _FAILED else "passed" if word in _PASSED else "running"


def _mergeable(row: dict[str, Any], change: Change) -> bool:
    """By GitHub's own account: no conflict, not behind, and no rule in the way. The one rule that
    leaves a risky change ready is that a person has to approve it: that is what it waits for."""
    if row.get("mergeStateStatus") == "BLOCKED":
        return change.weight == "risky" and row.get("reviewDecision") == "REVIEW_REQUIRED"
    return row.get("mergeStateStatus") in ("CLEAN", "HAS_HOOKS")
