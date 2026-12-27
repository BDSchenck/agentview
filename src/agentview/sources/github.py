"""Where a change that is being landed stands on GitHub: ``gh pr list --json``, read only.

This is the only reader that uses the network. It asks nothing until ``agentview land`` has been
used, then only about the changes that have a land agent, at most once a minute for each repository,
and in a thread of its own, so that the watch loop never waits for it. When ``gh`` is missing,
signed out or offline there is nothing to show, and only ``--json`` says why.

A change is called ready only when everything about it is known to be good; otherwise it is in review.

One small question per branch: listing a busy repository's pull requests with their checks takes
GitHub ten seconds, when it does not fail.
"""

from __future__ import annotations

import os
import re
import shutil
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal

from agentview.model import PullRequest, PullState, Verdict
from agentview.sources.git import GitReader, git_environment
from agentview.sources.programs import ProgramError, json_list, output_of

ASK_EVERY = 60.0
TIME_LIMIT = 10.0
ONE_SHOT_WAIT = 3.0  # how long a single snapshot waits for the answers
FORGET_AFTER = timedelta(hours=1)  # how long the last answer is shown without a new one
MAX_ANSWER_BYTES = 4 * 1024 * 1024
REVIEW = "review"  # the commit status in which a land agent records its verdict
FIELDS = "number,url,headRefOid,isCrossRepository,mergeStateStatus,statusCheckRollup"
# As gh's own `pr checks` sorts them; whatever is in neither has not ended.
_PASSED = frozenset({"SUCCESS", "NEUTRAL"})
_FAILED = frozenset({"FAILURE", "ERROR", "CANCELLED", "TIMED_OUT", "ACTION_REQUIRED"})
# What GitHub says of a pull request that is up to date and has no conflict. While the review waits for
# the user, a rule that requires it blocks the merge, or it counts as one check that has not passed.
_MERGEABLE = {
    "passed": ("CLEAN", "HAS_HOOKS"),
    "waiting": ("CLEAN", "HAS_HOOKS", "BLOCKED", "UNSTABLE"),
}
_REVIEW: dict[str, Verdict] = {"passed": "passed", "failed": "failed", "running": "waiting"}
_COMMIT = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_HOST = r"([A-Za-z0-9][\w.-]+)"
_REMOTE = (
    re.compile(  # https://host/owner/repo.git, ssh://git@host:22/owner/repo, git@host:owner/repo
        rf"(?:(?:https?|ssh|git)://(?:[^@/]+@)?{_HOST}(?::\d+)?/|(?:[^@/:]+@)?{_HOST}:)"
        r"(\w[\w.-]*)/([\w.-]+?)(?:\.git)?/?"
    )
)


@dataclass(frozen=True, slots=True)
class Change:
    """A builder's branch that a land agent is taking to its base branch."""

    session_id: str  # the builder's
    repo: Path  # the main checkout
    branch: str
    base: str


@dataclass(frozen=True, slots=True)
class Known:
    """What is known by now, by the builder's session id."""

    pulls: dict[str, PullRequest]  # the last answer, for an hour
    problems: dict[str, str]  # why the last question has no answer
    notices: tuple[str, ...]


Fetch = Callable[[Change], bytes]
Git = Callable[..., "bytes | None"]  # GitReader.run: a folder and arguments; None on any failure


def find_gh() -> str | None:
    return shutil.which("gh")


def repository_name(url: str) -> str | None:
    """``host/owner/repo`` from a remote's URL, without any credentials in it."""
    match = _REMOTE.fullmatch(url.strip())
    if match is None:
        return None
    host = match[1] or match[2]
    return f"{'github.com' if host == 'ssh.github.com' else host}/{match[3]}/{match[4]}"


def fetch_pulls(change: Change) -> bytes:
    """The open pull requests from the change's branch into its base, in origin's repository. gh
    must be told which one: in a clone of a fork it would choose the original."""
    url = GitReader().run(change.repo, "remote", "get-url", "origin")
    if url is None:
        return b"[]"  # nothing was pushed anywhere
    name = repository_name(os.fsdecode(url))
    found = find_gh()
    if name is None or found is None:
        raise ProgramError("there is no gh" if found is None else "origin is not on GitHub")
    dropped = ("GH_FORCE_TTY", "CLICOLOR_FORCE")  # they would colour the JSON
    env = {k: v for k, v in git_environment().items() if k.upper() not in dropped}
    env.update({"GH_PROMPT_DISABLED": "1", "GH_NO_UPDATE_NOTIFIER": "1"})
    command = [found, "pr", "list", "--repo", name, "--state", "open", "--head", change.branch]
    command += ["--base", change.base, "--json", FIELDS]
    return output_of(
        command, env=env, timeout=TIME_LIMIT, limit=MAX_ANSWER_BYTES, own_session=False
    )


@dataclass
class _Repository:
    asked: float | None = None
    asking: threading.Thread | None = None
    # By branch: when GitHub was asked and what it said, and why it did not answer the last time.
    answers: dict[str, tuple[datetime, list[Any]]] = field(default_factory=dict)
    failed: dict[str, str] = field(default_factory=dict)


class PullRequestReader:
    """``changes`` says what is being landed now. ``fetch`` and ``git`` are injectable, for the
    tests."""

    def __init__(
        self,
        changes: Callable[[], Sequence[Change]],
        fetch: Fetch = fetch_pulls,
        *,
        git: Git | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        utcnow: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        self._changes = changes
        self._fetch = fetch
        self._git = git or GitReader().run
        self._monotonic = monotonic
        self._utcnow = utcnow
        self._repositories: dict[Path, _Repository] = {}

    def read(self, now: datetime, *, wait: bool = False) -> Known:
        """What is known by now. ``wait`` is for a single snapshot, which has no later frame to
        show an answer in."""
        changes = self._changes()
        for repo in dict.fromkeys(change.repo for change in changes):
            self._ask(repo, [change for change in changes if change.repo == repo])
        if wait:
            deadline = self._monotonic() + ONE_SHOT_WAIT
            for repository in self._repositories.values():
                if repository.asking is not None:
                    repository.asking.join(max(deadline - self._monotonic(), 0.0))
        pulls: dict[str, PullRequest] = {}
        problems: dict[str, str] = {}
        old = False
        for change in changes:
            repository = self._repositories[change.repo]
            answer = repository.answers.get(change.branch)
            reason = repository.failed.get(change.branch)
            if reason is None and answer is None:
                reason = "it has not answered yet"
            if reason is not None:
                problems[change.session_id] = f"GitHub could not be read: {reason}"
            if answer is not None and now - answer[0] <= FORGET_AFTER:
                pull = _pull_request(answer[1], change, answer[0], self._git)
                if pull is not None:
                    pulls[change.session_id] = pull
                    old = old or reason is not None
        notice = "GitHub cannot be read; pull requests are shown as last seen"
        return Known(pulls, problems, (notice,) if old else ())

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
        for change in changes:
            asked_at = self._utcnow()
            try:
                known.answers[change.branch] = asked_at, json_list(self._fetch(change))
                known.failed.pop(change.branch, None)
            except ProgramError as error:
                known.failed[change.branch] = str(error)
            except Exception:  # noqa: BLE001 - whatever it is, it must not reach the screen
                known.failed[change.branch] = "unexpected answer"


def _pull_request(
    rows: Sequence[Any], change: Change, read_at: datetime, git: Git
) -> PullRequest | None:
    """The change's own pull request. One from a fork can have a branch of the same name."""
    for row in rows:
        if not isinstance(row, dict) or row.get("isCrossRepository") is not False:
            continue
        number, url, commit = row.get("number"), row.get("url"), row.get("headRefOid")
        if type(number) is not int or not isinstance(url, str) or not isinstance(commit, str):
            continue
        if not _COMMIT.fullmatch(commit):
            continue
        checks, review = _verdicts(row.get("statusCheckRollup"))
        state: PullState
        if not _is_the_branch(change, commit, git):
            state = "in_review"  # the builder has gone on since: the rest is about older code
        elif review == "failed":
            state = "changes_requested"
        elif checks == "failed":
            state = "checks_failed"
        elif checks == "running":
            state = "checks_running"
        elif row.get("mergeStateStatus") in _MERGEABLE.get(review or "", ()) and (
            checks == "passed" or _has_no_workflows(change, commit, git)
        ):
            state = "ready_to_merge" if review == "passed" else "needs_your_ok"
        else:
            state = "in_review"
        return PullRequest(number, url, state, checks, review, commit, read_at)
    return None


def _has_no_workflows(change: Change, commit: str, git: Git) -> bool:
    """Known to have none. With any, that no check is reported can mean that none has begun."""
    return git(change.repo, "ls-tree", "--name-only", commit, ".github/workflows/") == b""


def _is_the_branch(change: Change, commit: str, git: Git) -> bool:
    """Whether the pull request holds the builder's branch as it is now, with nothing but merges on
    top. A commit of its own there is one that the builder has taken back."""
    tip = f"refs/heads/{change.branch}"
    if git(change.repo, "merge-base", "--is-ancestor", tip, commit) is None:
        return False
    span = f"{tip}..{commit}"
    return git(change.repo, "rev-list", "--first-parent", "--no-merges", "-n1", span) == b""


def _verdicts(
    rollup: Any,
) -> tuple[Literal["running", "failed", "passed"] | None, Verdict | None]:
    """The checks taken together, and the review, which waits for the user while it is pending. GitHub
    lists those of the pull request's head commit only, so an earlier commit's are not among them."""
    review: Verdict | None = None
    results = set()
    for entry in _newest(rollup if isinstance(rollup, list) else []):
        result = _result(entry) if isinstance(entry, dict) else "running"
        if isinstance(entry, dict) and entry.get("context") == REVIEW:  # check runs have a "name"
            review = _REVIEW.get(result)
        else:
            results.add(result)
    for checks in ("failed", "running", "passed"):
        if checks in results:
            return checks, review
    return None, review


def _newest(rollup: Sequence[Any]) -> list[Any]:
    """Without the check runs that a newer one of the same workflow and name replaces. One that has
    not completed is the newest, because it may not have a time yet."""

    def age(run: dict[str, Any]) -> tuple[bool, str]:
        return run.get("status") != "COMPLETED", str(run.get("startedAt") or "")

    kept: list[Any] = []
    runs: dict[tuple[str, str], dict[str, Any]] = {}
    for entry in rollup:
        if not isinstance(entry, dict) or "name" not in entry:
            kept.append(entry)
            continue
        key = str(entry.get("workflowName")), str(entry["name"])
        if key not in runs or age(entry) >= age(runs[key]):
            runs[key] = entry
    return [*kept, *runs.values()]


def _result(entry: dict[str, Any]) -> Literal["running", "failed", "passed", "skipped"]:
    """Of a commit status, which has a ``state``, or of a check run, whose ``conclusion`` counts
    once it is completed. A skipped one does not count at all: it has tested nothing."""
    word = entry.get("state")
    if word is None and entry.get("status") == "COMPLETED":
        word = entry.get("conclusion")
    if word == "SKIPPED":
        return "skipped"
    return "failed" if word in _FAILED else "passed" if word in _PASSED else "running"
