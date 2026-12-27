"""Where a landed change stands on GitHub: the states, when it is asked, and what is shown."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from agentview import cli
from agentview.managed import ManagedStore, changes_landing, managed_directory
from agentview.model import Agent, attention
from agentview.render import render_snapshot
from agentview.snapshot import SnapshotBuilder
from agentview.sources import github
from agentview.sources.github import Change, Known, PullRequestReader, fetch_pulls, repository_name
from agentview.sources.jobs import JobReader
from agentview.sources.programs import ProgramError
from conftest import ESC, NOW, commit_file, git, init_repo, make_agent, make_snapshot, plain
from fakegh import URL, FakeGitHub, check, commit_id, status
from rig import Rig

API = Change("api", Path("/r/harbor"), "agentview/api", "main")
OK = status("SUCCESS")
WAITS = status("PENDING")  # reviewed, and it needs the user's yes
GREEN = [check(), check(conclusion="SKIPPED", name="docs"), OK]
ASKS = [check(), WAITS]


def fits(cwd: Path, *args: str) -> bytes:
    """Git's answer when the pull request holds the builder's work, in a repository without
    workflows. Real answers are used below."""
    return b""


def pull(fake: FakeGitHub, change: Change = API):  # type: ignore[no-untyped-def]
    known = PullRequestReader(lambda: [change], fake, git=fits).read(NOW, wait=True)
    assert known.problems == {} and known.notices == ()
    return known.pulls.get("api")


# --------------------------------------------------------------------------- the states


@pytest.mark.parametrize(
    ("rollup", "state", "checks", "review"),
    [
        ([], "in_review", None, None),
        ([check()], "in_review", "passed", None),
        (ASKS, "needs_your_ok", "passed", "waiting"),
        ([check(), check("IN_PROGRESS", "")], "checks_running", "running", None),
        ([check(), check("QUEUED", ""), status("SUCCESS")], "checks_running", "running", "passed"),
        ([status("PENDING", "ci/build"), status("SUCCESS")], "checks_running", "running", "passed"),
        (
            [check(conclusion="FAILURE"), check("QUEUED", "", "lint")],
            "checks_failed",
            "failed",
            None,
        ),
        ([check(conclusion="TIMED_OUT"), status("SUCCESS")], "checks_failed", "failed", "passed"),
        ([status("ERROR", "ci/build"), status("SUCCESS")], "checks_failed", "failed", "passed"),
        ([check(), status("FAILURE")], "changes_requested", "passed", "failed"),
        ([check("QUEUED", ""), status("FAILURE")], "changes_requested", "running", "failed"),
        ([check(), status("ERROR")], "changes_requested", "passed", "failed"),
        (GREEN, "ready_to_merge", "passed", "passed"),
        ([status("SUCCESS")], "ready_to_merge", None, "passed"),  # a repository without checks
        # Neither a check run nor another status called review is the verdict.
        ([check(name="review")], "in_review", "passed", None),
        ([check(), status("SUCCESS", "review-bot")], "in_review", "passed", None),
        # What this version does not know has not passed.
        ([check("COMPLETED", "ODD"), status("SUCCESS")], "checks_running", "running", "passed"),
        (["odd", status("SUCCESS")], "checks_running", "running", "passed"),
        # Only the newest run of a check counts, and one that has not ended is the newest.
        (
            [check(conclusion="FAILURE", at="T1"), check(at="T2"), OK],
            "ready_to_merge",
            "passed",
            "passed",
        ),
        (
            [check(at="T2"), check(conclusion="CANCELLED", at="T1"), OK],
            "ready_to_merge",
            "passed",
            "passed",
        ),
        (
            [check(at="T1"), check(conclusion="FAILURE", at="T2"), OK],
            "checks_failed",
            "failed",
            "passed",
        ),
        ([check("QUEUED", ""), check(at="T2"), OK], "checks_running", "running", "passed"),
        (
            [check(conclusion="FAILURE", at="T1"), check(name="lint", at="T2"), OK],
            "checks_failed",
            "failed",
            "passed",
        ),
    ],
)
def test_every_state(rollup, state: str, checks: str | None, review: str | None) -> None:  # type: ignore[no-untyped-def]
    found = pull(FakeGitHub(on={commit_id(1): rollup}))
    assert (found.state, found.checks, found.review) == (state, checks, review)
    assert (found.number, found.url, found.commit) == (12, URL, commit_id(1))


@pytest.mark.parametrize(
    ("rollup", "state"),
    [(ASKS, "needs_your_ok"), ([check("QUEUED", ""), WAITS], "checks_running"),
     ([check(conclusion="FAILURE"), WAITS], "checks_failed"), (GREEN, "ready_to_merge")],
)  # fmt: skip
def test_a_change_needs_the_user_only_once_everything_else_passed(rollup, state: str) -> None:  # type: ignore[no-untyped-def]
    # A rule that requires the review blocks the merge until the user has said yes.
    assert pull(FakeGitHub(on={commit_id(1): rollup}, merge_state="BLOCKED")).state == (
        "in_review" if state == "ready_to_merge" else state
    )
    assert pull(FakeGitHub(on={commit_id(1): rollup})).state == state


@pytest.mark.parametrize(
    "merge_state", ["BEHIND", "DIRTY", "DRAFT", "UNSTABLE", "BLOCKED", "UNKNOWN", "", None]
)
def test_nothing_is_called_ready_that_github_would_not_merge(merge_state: str | None) -> None:
    fake = FakeGitHub(on={commit_id(1): GREEN}, merge_state=merge_state)  # type: ignore[arg-type]
    assert pull(fake).state == "in_review"
    fake.on = {commit_id(1): ASKS}
    asks = merge_state in ("BLOCKED", "UNSTABLE")  # by the review that waits
    assert pull(fake).state == ("needs_your_ok" if asks else "in_review")
    fake.merge_state = "HAS_HOOKS"
    assert pull(fake).state == "needs_your_ok"


def test_a_verdict_counts_only_for_the_head_commit() -> None:
    fake = FakeGitHub(on={commit_id(1): GREEN})
    assert pull(fake).state == "ready_to_merge"
    fake.head = commit_id(2)
    found = pull(fake)
    assert (found.state, found.review, found.commit) == ("in_review", None, commit_id(2))
    fake.on[commit_id(2)] = [check(), status("FAILURE")]
    assert pull(fake).state == "changes_requested"


def test_only_the_changes_own_pull_request_counts() -> None:
    fake = FakeGitHub(on={commit_id(1): GREEN})
    fork = fake.row(isCrossRepository=True, number=99)
    fake.rows = [fork]
    assert pull(fake) is None
    fake.rows = [
        None, {}, fake.row(number=True), fake.row(url=None),
        fake.row(headRefOid="--output=x"), fork, fake.row(),
    ]  # fmt: skip
    assert (pull(fake).number, pull(fake).commit) == (12, commit_id(1))
    fake.rows = []
    assert pull(fake) is None


# --------------------------------------------------------------------------- when it is asked


NOTHING = Known({}, {}, ())


class Clock:
    """The reader's two clocks, moved by hand."""

    def __init__(self) -> None:
        self.seconds = 1000.0

    @property
    def now(self) -> datetime:
        return NOW + timedelta(seconds=self.seconds)


def reading(changes, fetch):  # type: ignore[no-untyped-def]
    clock = Clock()
    reader = PullRequestReader(
        changes, fetch, git=fits, monotonic=lambda: clock.seconds, utcnow=lambda: clock.now
    )

    def read(after: float = 0.0):  # type: ignore[no-untyped-def]
        clock.seconds += after
        return reader.read(clock.now, wait=True)

    return read


def test_nothing_is_asked_without_a_landing() -> None:
    fake = FakeGitHub()
    changes: list[Change] = []
    read = reading(lambda: changes, fake)
    assert read() == NOTHING and fake.asked == []
    changes.append(API)
    assert "api" in read().pulls and len(fake.asked) == 1
    changes.clear()
    assert read(600) == NOTHING and len(fake.asked) == 1


def test_each_repository_is_asked_at_most_once_a_minute() -> None:
    fake = FakeGitHub()
    orbit = Change("web", Path("/r/orbit"), "agentview/web", "main")
    docs = Change("docs", API.repo, "agentview/docs", "main")
    changes = [API, orbit]
    read = reading(lambda: changes, fake)
    for _ in range(59):
        assert set(read(1.0).pulls) == {"api", "web"}
    assert fake.asked == [API, orbit]
    changes.append(docs)  # of a repository that was asked within the last minute
    assert "not answered yet" in read().problems["docs"]
    assert set(read(2.0).pulls) == {"api", "web", "docs"}
    assert sorted(c.session_id for c in fake.asked[2:]) == ["api", "docs", "web"]


def test_a_question_that_hangs_is_waited_for_shortly_or_not_at_all(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    answer, asked = threading.Event(), []

    def slow(change: Change) -> bytes:
        asked.append(change)
        assert answer.wait(20)
        return json.dumps([FakeGitHub().row()]).encode()

    clock = Clock()
    reader = PullRequestReader(lambda: [API], slow, git=fits, monotonic=lambda: clock.seconds)
    started = time.monotonic()
    for _ in range(5):
        known = reader.read(NOW)
        assert known.pulls == {} and "has not answered yet" in known.problems["api"]
        clock.seconds += 61  # however long it takes, a second question does not join the first
    assert time.monotonic() - started < 2
    monkeypatch.setattr(github, "ONE_SHOT_WAIT", 0.3)
    assert "has not answered yet" in reader.read(NOW, wait=True).problems["api"]
    assert 0.25 <= time.monotonic() - started < 5  # Windows' clock moves in steps of 16 ms
    assert len(asked) == 1
    answer.set()
    reader._repositories[API.repo].asking.join(20)  # type: ignore[union-attr]
    known = reader.read(NOW)
    assert "api" in known.pulls and known.problems == {}


def test_an_old_answer_is_kept_for_a_while_with_a_notice_and_the_time_it_was_read() -> None:
    fake = FakeGitHub(on={commit_id(1): GREEN})
    read = reading(lambda: [API], fake)
    first = read().pulls["api"]
    fake.down = True
    known = read(120)
    assert known.pulls["api"] == first  # its read_at has not moved
    assert "GitHub cannot be read" in known.notices[0] and len(known.notices) == 1
    assert known.problems == {"api": "GitHub could not be read: it ended with exit code 1"}
    known = read(3500)  # an hour later
    assert known.pulls == {} and known.notices == () and "api" in known.problems
    fake.down = False
    known = read(61)
    assert known.pulls["api"].read_at > first.read_at and known.problems == {}


@pytest.mark.parametrize("answer", [b"", b"{}", b"not json", b"[" * 100_000, None])
def test_what_never_worked_is_only_said_in_json(answer: bytes | None) -> None:
    def fetch(change: Change) -> bytes:
        if answer is None:
            raise RuntimeError("a bug")
        return answer

    known = reading(lambda: [API], fetch)()
    assert (
        known.pulls == {} and known.notices == () and "could not be read" in known.problems["api"]
    )


# --------------------------------------------------------------------------- the command


@pytest.fixture
def script(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    if sys.platform == "win32":
        pytest.skip("uses a shell script as gh")
    path = tmp_path / "gh"
    monkeypatch.setattr(github, "find_gh", lambda: str(path))

    def write(body: str) -> None:
        path.write_text(f"#!/bin/sh\n{body}\n")
        path.chmod(0o755)

    return write


@pytest.fixture
def fork(tmp_path: Path, git_env: None) -> Change:
    """A clone of a fork, for which gh by itself would choose the original."""
    repo = init_repo(tmp_path / "harbor")
    git(repo, "remote", "add", "origin", "git@github.com:me/harbor.git")
    git(repo, "remote", "add", "upstream", "https://github.com/them/harbor.git")
    return Change("api", repo, "agentview/api", "main")


def test_gh_is_asked_about_one_branch_of_origins_repository(
    script, fork: Change, monkeypatch: pytest.MonkeyPatch
) -> None:  # type: ignore[no-untyped-def]
    for name in ("GH_FORCE_TTY", "CLICOLOR_FORCE", "GIT_DIR"):
        monkeypatch.setenv(name, "elsewhere")
    script('printf "%s|" "$@" "$GH_FORCE_TTY$CLICOLOR_FORCE$GIT_DIR" "$GH_PROMPT_DISABLED"')
    assert fetch_pulls(fork).decode().split("|") == [
        "pr", "list", "--repo", "github.com/me/harbor", "--state", "open", "--head", "agentview/api",
        "--base", "main", "--json", github.FIELDS, "", "1", "",
    ]  # fmt: skip


@pytest.mark.parametrize(
    ("url", "name"),
    [
        ("https://github.com/me/harbor.git", "github.com/me/harbor"),
        ("https://me:secret@github.com/me/harbor", "github.com/me/harbor"),
        ("ssh://git@ssh.github.com:443/me/harbor.git", "github.com/me/harbor"),
        ("git@ghe.example.com:me/harbor.js.git\n", "ghe.example.com/me/harbor.js"),
        *((url, None) for url in ("/srv/me/harbor.git", "C:/me/harbor", "../me/harbor", "-x:me/y")),
    ],
)
def test_the_repository_is_read_from_origins_url(url: str, name: str | None) -> None:
    assert repository_name(url) == name


@pytest.mark.parametrize(
    ("body", "said"),
    [
        ("echo 'please run: gh auth login' >&2; exit 4", "exit code 4"),  # signed out
        ("echo 'error connecting to api.github.com' >&2; exit 1", "exit code 1"),  # offline
        ("sleep 5 & sleep 5", "too long"),
        (None, "could not be run"),
    ],
)
def test_a_gh_that_does_not_answer_is_nothing_to_show(
    script, fork: Change, capfd, monkeypatch: pytest.MonkeyPatch, body: str | None, said: str
) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr(github, "TIME_LIMIT", 0.3)
    if body is not None:
        script(body)
    known = PullRequestReader(lambda: [fork]).read(NOW, wait=True)
    assert known.pulls == {} and known.notices == () and said in known.problems["api"]
    assert capfd.readouterr() == ("", "")


def test_without_gh_or_an_origin_on_github_nothing_is_asked(
    fork: Change, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(ProgramError, match="no gh"):  # conftest: tests never find the real one
        fetch_pulls(fork)
    monkeypatch.setattr(github, "find_gh", lambda: "/nowhere/gh")
    git(fork.repo, "remote", "set-url", "origin", "/srv/me/harbor.git")
    with pytest.raises(ProgramError, match="not on GitHub"):
        fetch_pulls(fork)
    git(fork.repo, "remote", "remove", "origin")
    assert fetch_pulls(fork) == b"[]"  # so there is no pull request, which is an answer


def test_a_hanging_gh_neither_delays_json_nor_outlives_it(script, rig: Rig) -> None:  # type: ignore[no-untyped-def]
    """The whole program, as agentmanager runs it."""
    root = rig.repo.parent
    rig.store = ManagedStore(managed_directory(rig.home, user_home=root))
    Landing(rig)
    git(rig.repo, "remote", "add", "origin", "https://github.com/me/harbor.git")
    script(f"echo $$ > {root}/pid; exec sleep 60")
    path = f"{github.find_gh().removesuffix('/gh')}{os.pathsep}{os.environ['PATH']}"  # type: ignore[union-attr]
    env = {**os.environ, "HOME": str(root), "CLAUDE_CONFIG_DIR": str(rig.home), "PATH": path}
    env.pop("AGENTVIEW_ROOTS", None)
    started = time.monotonic()
    done = subprocess.run(
        [sys.executable, "-m", "agentview", "--json", "--brief"],
        env=env, cwd=root, stdout=subprocess.PIPE, timeout=30, check=True,
    )  # fmt: skip
    assert time.monotonic() - started < 8
    agents = {a["name"]: a for a in json.loads(done.stdout)["agents"]}
    assert agents["api"]["pull_request"] is None
    assert agents["api"]["pull_request_error"].startswith("GitHub could not be read: ")
    assert agents["land-api"]["pull_request_error"] is None
    assert not is_running(int((root / "pid").read_text()))


def is_running(pid: int) -> bool:
    end = time.monotonic() + 5
    while time.monotonic() < end:  # whoever inherits a killed process may take a moment to reap it
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        time.sleep(0.05)
    return True


# --------------------------------------------------------------------------- the readout


class Landing:
    """The rig's builder api with a land agent, and a readout of both."""

    def __init__(self, rig: Rig, weight: str = "normal") -> None:
        self.rig = rig
        rig.spawn()
        self.github = FakeGitHub(commit_file(rig.worker, "health.py", "OK = 200\n", "Add health"))
        assert rig.land(weight=weight).error is None
        rig.fake.set_status("00000002", "busy")

    def says(self, *rollup) -> None:  # type: ignore[no-untyped-def]
        """What GitHub has for the head of the pull request."""
        self.github.on[self.github.head] = list(rollup)

    def snapshot(self, refresh_all: bool = True):  # type: ignore[no-untyped-def]
        inventory = ["claude", "agents", "--json", "--all"]
        builder = SnapshotBuilder(
            claude_home=self.rig.home,
            jobs=JobReader(lambda: self.rig.fake(inventory).stdout),
            pulls=PullRequestReader(lambda: changes_landing(self.rig.store), self.github),
        )
        return builder.build(datetime.now(timezone.utc), refresh_all=refresh_all)

    def api(self) -> Agent:
        return next(a for a in self.snapshot().agents if a.name == "api")


def test_the_builder_shows_its_pull_request_until_it_is_closed(rig: Rig) -> None:
    landing = Landing(rig)
    assert landing.api().pull_request is not None
    assert [(c.repo, c.branch, c.base) for c in landing.github.asked] == [
        (rig.repo, "agentview/api", "main")
    ]
    land = next(a for a in landing.snapshot().agents if a.name == "land-api")
    assert land.pull_request is None
    git(rig.repo, "merge", "-q", "--no-ff", "--no-edit", "agentview/api")
    merged = landing.api()  # GitHub's answer can be a minute old, and what Git says here is not
    assert merged.outcome == "merged" and merged.pull_request is None
    assert rig.close().error is None
    asked = len(landing.github.asked)
    landing.snapshot()
    assert len(landing.github.asked) == asked


def test_the_watch_loop_shows_a_frame_while_github_is_still_silent(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    landing, answer = Landing(rig), threading.Event()
    real = landing.github.answer
    monkeypatch.setattr(landing.github, "answer", lambda: answer.wait(20) and real())
    started = time.monotonic()
    snap = landing.snapshot(refresh_all=False)
    assert time.monotonic() - started < github.ONE_SHOT_WAIT
    answer.set()
    api = next(a for a in snap.agents if a.name == "api")
    assert api.pull_request is None and "not answered yet" in (api.pull_request_error or "")
    assert "GitHub" not in plain(render_snapshot(snap, width=120), 120)


def test_code_that_the_pull_request_does_not_hold_is_never_ready(rig: Rig) -> None:
    landing = Landing(rig, "risky")
    landing.says(*ASKS)
    assert landing.api().pull_request.state == "needs_your_ok"
    commit_file(rig.worker, "health.py", "OK = 204\n", "Better")  # after the review
    found = landing.api().pull_request
    assert found.state == "in_review" and (found.checks, found.review) == ("passed", "waiting")
    # gitmanager takes the branch as it is now, and merges the base and what it had pushed into it.
    own, pushed = rig.repo.parent / "harbor-land-api", landing.github.head
    commit_file(rig.repo, "docs.md", "x\n", "Something else")
    git(own, "checkout", "-q", "--detach", "agentview/api")
    git(own, "merge", "-q", "--no-edit", "main")
    git(own, "merge", "-q", "--no-edit", "-s", "ours", pushed)
    landing.github.head = git(own, "rev-parse", "HEAD")
    landing.says(*ASKS)
    assert landing.api().pull_request.state == "needs_your_ok"
    git(rig.worker, "reset", "-q", "--hard", "HEAD~1")  # the builder takes "Better" back
    assert landing.api().pull_request.state == "in_review"
    git(rig.worker, "reset", "-q", "--hard", "HEAD@{1}")
    assert landing.api().pull_request.state == "needs_your_ok"
    landing.github.head = commit_id(1)  # pushed from elsewhere, and never fetched
    landing.says(*ASKS)
    assert landing.api().pull_request.state == "in_review"


@pytest.mark.parametrize("change", ["busy", "uncommitted"])
def test_a_builder_that_is_changing_something_comes_first(rig: Rig, change: str) -> None:
    landing = Landing(rig, "risky")
    landing.says(*ASKS)
    if change == "busy":
        rig.fake.set_status("00000001", "busy")
    else:
        (rig.worker / "health.py").write_text("OK = 500\n")
    snap = landing.snapshot()
    api = next(a for a in snap.agents if a.name == "api")
    assert api.pull_request.state == "in_review" and attention(api) != "needs_you"
    text = plain(render_snapshot(snap, width=100), 100)
    row = next(line for line in text.splitlines() if line.startswith("● api"))
    assert ("working" if change == "busy" else "uncommitted work") in row and "OK" not in row


@pytest.mark.parametrize("weight", ["normal", "risky"])
def test_checks_that_have_not_begun_are_not_taken_for_passed(rig: Rig, weight: str) -> None:
    commit_file(rig.repo, ".github/workflows/ci.yml", "on: pull_request\n", "Add CI")
    landing, verdict = Landing(rig, weight), WAITS if weight == "risky" else OK
    landing.says(verdict)
    assert landing.api().pull_request.state == "in_review"
    landing.says(verdict, check("QUEUED", ""))
    assert landing.api().pull_request.state == "checks_running"
    landing.says(verdict, check(conclusion="SKIPPED"))  # nothing was tested
    assert landing.api().pull_request.state == "in_review"
    landing.says(verdict, check(), check(name="docs", conclusion="SKIPPED"))
    ready = "needs_your_ok" if weight == "risky" else "ready_to_merge"
    assert landing.api().pull_request.state == ready


def test_a_repository_without_workflows_has_no_checks_to_wait_for(rig: Rig) -> None:
    landing = Landing(rig)
    landing.says(OK)
    assert landing.api().pull_request.state == "ready_to_merge"


def test_what_git_cannot_say_is_not_taken_for_good() -> None:
    fake = FakeGitHub(on={commit_id(1): [OK]})
    for silent in ("merge-base", "rev-list", "ls-tree"):

        def git_says(cwd: Path, command: str, *args: str, silent: str = silent) -> bytes | None:
            return None if command == silent else b""

        known = PullRequestReader(lambda: [API], fake, git=git_says).read(NOW, wait=True)
        assert known.pulls["api"].state == "in_review"


def test_a_landing_is_not_mixed_up_with_another_repositorys(rig: Rig, tmp_path: Path) -> None:
    Landing(rig)
    other = Rig(tmp_path / "other")
    other.store = rig.store  # as for one user with an agent of the same name in two repositories
    other.fake.counter = 10
    other.spawn()
    commit_file(other.worker, "x.py", "x = 1\n", "Add x")
    assert [c.repo for c in changes_landing(rig.store)] == [rig.repo]
    assert other.land(weight="risky").error is None
    found = {(c.repo, c.session_id[:8]) for c in changes_landing(rig.store)}
    assert found == {(rig.repo, "00000001"), (other.repo, "0000000b")}


def test_agents_without_a_landing_cause_no_question(rig: Rig) -> None:
    rig.spawn()
    commit_file(rig.worker, "health.py", "OK = 200\n", "Add health")
    assert changes_landing(rig.store) == []
    assert rig.land().error is None
    (rig.store.directory / "broken.json").write_text("{")  # passed over, not a crash
    assert [c.branch for c in changes_landing(rig.store)] == ["agentview/api"]


def test_a_risky_change_that_passed_is_counted_as_needing_the_user(rig: Rig) -> None:
    landing = Landing(rig, "risky")
    landing.says(*ASKS)
    snap = landing.snapshot()
    assert snap.agents[0].name == "api" and attention(snap.agents[0]) == "needs_you"
    text = plain(render_snapshot(snap, width=120), 120)
    assert text.startswith("1 needs you, 1 working")
    row = next(line for line in text.splitlines() if line.startswith("● api"))
    assert "needs your OK" in row and f"#12 needs your OK · {URL}" in text

    landing.github.on.clear()
    snap = landing.snapshot()
    text = plain(render_snapshot(snap, width=120), 120)
    assert text.startswith("1 working")  # land-api: a change in review is not to be reviewed twice
    assert "ready to review" not in text


def test_json_carries_the_same_facts(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, capsys, script
) -> None:  # type: ignore[no-untyped-def]
    landing = Landing(rig)
    landing.says(*GREEN)
    git(rig.repo, "remote", "add", "origin", "https://github.com/me/harbor.git")
    answer = rig.repo.parent / "answer.json"
    answer.write_text(json.dumps(landing.github.answer()), encoding="utf-8")
    script(f"cat {answer}")
    monkeypatch.setattr(cli, "claude_home", lambda: rig.home)
    monkeypatch.setattr(cli, "managed_directory", lambda home: rig.store.directory)
    before = datetime.now(timezone.utc) - timedelta(seconds=1)
    assert cli.main(["--json", "--brief"]) == 0
    agents = {a["name"]: a for a in json.loads(capsys.readouterr().out)["agents"]}
    found = agents["api"]["pull_request"]
    read_at = datetime.fromisoformat(found.pop("read_at").replace("Z", "+00:00"))
    assert before <= read_at <= datetime.now(timezone.utc)
    assert found == {
        "number": 12, "url": URL, "state": "ready_to_merge", "checks": "passed",
        "review": "passed", "commit": landing.github.head,
    }  # fmt: skip
    assert agents["api"]["pull_request_error"] is None
    assert agents["land-api"]["pull_request"] is None


# --------------------------------------------------------------------------- how it is drawn


WORDS = {
    "in_review": ([], API, "in review"),
    "checks_running": ([check("QUEUED", "")], API, "checks running"),
    "checks_failed": ([check(conclusion="FAILURE")], API, "checks failed"),
    "changes_requested": ([check(), status("FAILURE")], API, "changes requested"),
    "ready_to_merge": (GREEN, API, "ready to merge"),
    "needs_your_ok": (ASKS, API, "needs your OK"),
}


def shown(state: str, width: int = 100, height: int | None = None, **fields) -> str:  # type: ignore[no-untyped-def]
    rollup, change, _ = WORDS[state]
    found = pull(FakeGitHub(on={commit_id(1): rollup}), change)
    assert found.state == state
    read_at = NOW - fields.pop("age", timedelta(0))
    values = dict(status="idle", outcome="ready_to_review", outcome_text="ready to review")
    agent = make_agent(
        pull_request=replace(found, read_at=read_at),
        **{**values, **fields},
    )
    return plain(render_snapshot(make_snapshot([agent]), width=width, height=height), width)


@pytest.mark.parametrize("state", WORDS)
@pytest.mark.parametrize("width", [100, 60])
def test_the_builders_row_says_where_its_change_stands(state: str, width: int) -> None:
    text = shown(state, width)
    row = next(line for line in text.splitlines() if line.startswith("● api"))
    assert WORDS[state][2] in row and "old" not in row and "ready to review" not in text
    assert text.startswith("1 needs you") == (state == "needs_your_ok")
    assert f"#12 {WORDS[state][2]} · {URL}"[: width - 3] in text


@pytest.mark.parametrize("width", [120, 100, 60, 40])
def test_an_old_answer_shows_its_age_at_every_width(width: int) -> None:
    fresh = shown("changes_requested", width, age=timedelta(minutes=5))
    old = shown("changes_requested", width, age=timedelta(minutes=6))
    row = next(line for line in old.splitlines() if line.startswith("● api"))
    assert " old" not in fresh and "6m old: changes" in row


def test_what_the_agent_does_itself_comes_first() -> None:
    busy = shown("changes_requested", status="busy", status_text="editing", outcome="working")
    assert "● api             editing" in busy and "#12 changes requested · " in busy
    asking = shown("needs_your_ok", status="waiting", status_text="needs you", waiting_for="which?")
    assert "● api             needs you" in asking and "? which?" in asking
    assert "#12 needs your OK" in asking
    left = shown("in_review", outcome="uncommitted_work", outcome_text="uncommitted work")
    assert "● api             uncommitted work" in left and "#12 in review" in left


def test_a_change_that_needs_the_user_keeps_its_link_when_space_is_short() -> None:
    agents = [make_agent(id=f"w{i}", name=f"w{i}", latest_prompt="x") for i in range(3)]
    found = pull(FakeGitHub(on={commit_id(1): ASKS}))
    ready = make_agent(
        status="idle", outcome="ready_to_review", outcome_text="", task="t", result="r",
        pull_request=found,
    )  # fmt: skip
    text = plain(render_snapshot(make_snapshot([ready, *agents]), width=100, height=16), 100)
    assert URL in text and "reported" not in text


def test_nothing_from_github_reaches_the_terminal_as_an_escape() -> None:
    fake = FakeGitHub()
    fake.rows = [fake.row(url=f"https://x/{ESC}")]
    agent = make_agent(status="idle", pull_request=pull(fake))
    text = plain(render_snapshot(make_snapshot([agent]), width=100), 100)
    assert "\x1b" not in text and "https://x/" in text
