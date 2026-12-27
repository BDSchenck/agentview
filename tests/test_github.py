"""Where a landed change stands on GitHub: the states, when it is asked, and what is shown."""

from __future__ import annotations

import json
import sys
import threading
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from agentview import cli
from agentview.managed import changes_landing
from agentview.model import Agent, attention
from agentview.render import render_snapshot
from agentview.snapshot import SnapshotBuilder
from agentview.sources import github
from agentview.sources.github import Change, PullRequestReader, fetch_pulls
from agentview.sources.jobs import JobReader
from agentview.sources.programs import ProgramError
from conftest import ESC, NOW, commit_file, git, make_agent, make_snapshot, plain
from fakegh import URL, FakeGitHub, check, commit_id, status
from rig import Rig

API = Change("api", Path("/r/harbor"), "agentview/api", "main", "normal")
RISKY = Change("api", Path("/r/harbor"), "agentview/api", "main", "risky")
GREEN = [check(), check(conclusion="SKIPPED"), status("SUCCESS")]


def pull(fake: FakeGitHub, change: Change = API):  # type: ignore[no-untyped-def]
    pulls, notices = PullRequestReader(lambda: [change], fake).read(NOW, wait=True)
    assert notices == ()
    return pulls.get("api")


# --------------------------------------------------------------------------- the states


@pytest.mark.parametrize(
    ("rollup", "state", "checks", "review"),
    [
        ([], "in_review", None, None),
        ([check()], "in_review", "passed", None),
        ([check(), status("PENDING")], "in_review", "passed", None),
        ([check(), check("IN_PROGRESS", "")], "checks_running", "running", None),
        ([check(), check("QUEUED", ""), status("SUCCESS")], "checks_running", "running", "passed"),
        ([status("PENDING", "ci/build"), status("SUCCESS")], "checks_running", "running", "passed"),
        ([check(conclusion="FAILURE"), check("QUEUED", "")], "checks_failed", "failed", None),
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
    ],
)
def test_every_state(rollup, state: str, checks: str | None, review: str | None) -> None:  # type: ignore[no-untyped-def]
    found = pull(FakeGitHub(on={commit_id(1): rollup}))
    assert (found.state, found.checks, found.review) == (state, checks, review)
    assert (found.number, found.url, found.commit) == (12, URL, commit_id(1))


@pytest.mark.parametrize(
    ("rollup", "state"),
    [(GREEN, "needs_your_ok"), ([check()], "in_review"), ([check("QUEUED", "")], "checks_running"),
     ([check(), status("FAILURE")], "changes_requested")],
)  # fmt: skip
def test_a_risky_change_needs_the_user_only_once_everything_passed(rollup, state: str) -> None:  # type: ignore[no-untyped-def]
    assert pull(FakeGitHub(on={commit_id(1): rollup}), RISKY).state == state


@pytest.mark.parametrize(
    ("merge_state", "decision", "normal", "risky"),
    [
        ("HAS_HOOKS", "", "ready_to_merge", "needs_your_ok"),
        ("BEHIND", "", "in_review", "in_review"),
        ("DIRTY", "", "in_review", "in_review"),  # conflicts
        ("DRAFT", "", "in_review", "in_review"),
        ("UNSTABLE", "", "in_review", "in_review"),  # a check that this list does not hold
        ("UNKNOWN", "", "in_review", "in_review"),
        ("BLOCKED", "", "in_review", "in_review"),  # a required check has not been reported
        ("BLOCKED", "REVIEW_REQUIRED", "in_review", "needs_your_ok"),
    ],
)
def test_nothing_is_called_ready_that_github_would_not_merge(
    merge_state: str, decision: str, normal: str, risky: str
) -> None:
    fake = FakeGitHub(on={commit_id(1): GREEN}, merge_state=merge_state, decision=decision)
    assert (pull(fake).state, pull(fake, RISKY).state) == (normal, risky)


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
    fake.rows = [None, {}, fake.row(number=True), fake.row(url=None), fork, fake.row()]
    assert pull(fake).number == 12
    fake.rows = []
    assert pull(fake) is None


# --------------------------------------------------------------------------- when it is asked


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
        changes, fetch, monotonic=lambda: clock.seconds, utcnow=lambda: clock.now
    )

    def read(after: float = 0.0):  # type: ignore[no-untyped-def]
        clock.seconds += after
        return reader.read(clock.now, wait=True)

    return read


def test_nothing_is_asked_without_a_landing() -> None:
    fake = FakeGitHub()
    changes: list[Change] = []
    read = reading(lambda: changes, fake)
    assert read() == ({}, ()) and fake.asked == []
    changes.append(API)
    assert "api" in read()[0] and len(fake.asked) == 1
    changes.clear()
    assert read(600) == ({}, ()) and len(fake.asked) == 1


def test_each_repository_is_asked_at_most_once_a_minute() -> None:
    fake = FakeGitHub()
    orbit = Change("web", Path("/r/orbit"), "agentview/web", "main", "tiny")
    docs = Change("docs", API.repo, "agentview/docs", "main", "tiny")
    changes = [API, orbit]
    read = reading(lambda: changes, fake)
    for _ in range(59):
        assert set(read(1.0)[0]) == {"api", "web"}
    assert fake.asked == [API, orbit]
    changes.append(docs)  # of a repository that was asked within the last minute
    assert "docs" not in read()[0]
    assert set(read(2.0)[0]) == {"api", "web", "docs"}
    assert sorted(c.session_id for c in fake.asked[2:]) == ["api", "docs", "web"]


def test_the_watch_loop_never_waits_for_the_answer() -> None:
    answer, asked = threading.Event(), []

    def slow(change: Change) -> bytes:
        asked.append(change)
        assert answer.wait(20)
        return json.dumps([FakeGitHub().row()]).encode()

    clock = Clock()
    reader = PullRequestReader(lambda: [API], slow, monotonic=lambda: clock.seconds)
    started = time.monotonic()
    for _ in range(5):
        assert reader.read(NOW) == ({}, ())
        clock.seconds += 61  # however long it takes, a second question does not join the first
    assert time.monotonic() - started < 5
    answer.set()
    reader._repositories[API.repo].asking.join(20)  # type: ignore[union-attr]
    assert len(asked) == 1 and "api" in reader.read(NOW)[0]


def test_an_old_answer_is_kept_for_a_while_with_a_notice_and_the_time_it_was_read() -> None:
    fake = FakeGitHub(on={commit_id(1): GREEN})
    read = reading(lambda: [API], fake)
    first = read()[0]["api"]
    fake.down = True
    pulls, notices = read(120)
    assert pulls["api"] == first  # its read_at has not moved
    assert len(notices) == 1 and "GitHub cannot be read" in notices[0]
    assert read(3500) == ({}, ())  # an hour later: nothing, not even a notice
    fake.down = False
    assert read(61)[0]["api"].read_at > first.read_at


@pytest.mark.parametrize("answer", [b"", b"{}", b"not json", b"[" * 100_000, None])
def test_what_never_worked_is_silent(answer: bytes | None) -> None:
    def fetch(change: Change) -> bytes:
        if answer is None:
            raise RuntimeError("a bug")
        return answer

    assert reading(lambda: [API], fetch)() == ({}, ())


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


def test_gh_is_asked_about_one_branch_in_the_main_checkout(
    script, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:  # type: ignore[no-untyped-def]
    for name in ("GH_REPO", "GH_FORCE_TTY", "CLICOLOR_FORCE", "GIT_DIR"):
        monkeypatch.setenv(name, "elsewhere")
    script('printf "%s|" "$@" "$PWD" "$GH_REPO$GH_FORCE_TTY$CLICOLOR_FORCE$GIT_DIR" "$GH_PROMPT_DISABLED"')  # fmt: skip
    change = Change("api", tmp_path.resolve(), "agentview/api", "main", "normal")
    assert fetch_pulls(change).decode().split("|") == [
        "pr", "list", "--state", "open", "--head", "agentview/api", "--base", "main",
        "--json", github.FIELDS, str(tmp_path.resolve()), "", "1", "",
    ]  # fmt: skip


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
    script, tmp_path: Path, capfd, monkeypatch: pytest.MonkeyPatch, body: str | None, said: str
) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr(github, "TIME_LIMIT", 0.3)
    if body is not None:
        script(body)
    change = Change("api", tmp_path, "agentview/api", "main", "normal")
    with pytest.raises(ProgramError, match=said):
        fetch_pulls(change)
    assert PullRequestReader(lambda: [change]).read(NOW, wait=True) == ({}, ())
    assert capfd.readouterr() == ("", "")


def test_a_missing_gh_is_nothing_to_show() -> None:
    with pytest.raises(ProgramError, match="no gh"):  # conftest: tests never find the real one
        fetch_pulls(API)
    assert PullRequestReader(lambda: [API]).read(NOW, wait=True) == ({}, ())


# --------------------------------------------------------------------------- the readout


class Landing:
    """The rig's builder api with a land agent, and a readout of both."""

    def __init__(self, rig: Rig, weight: str = "normal") -> None:
        self.rig, self.github = rig, FakeGitHub()
        rig.spawn()
        commit_file(rig.worker, "health.py", "OK = 200\n", "Add health")
        assert rig.land(weight=weight).error is None
        rig.fake.set_status("00000002", "busy")

    def snapshot(self):  # type: ignore[no-untyped-def]
        inventory = ["claude", "agents", "--json", "--all"]
        builder = SnapshotBuilder(
            claude_home=self.rig.home,
            jobs=JobReader(lambda: self.rig.fake(inventory).stdout),
            pulls=PullRequestReader(lambda: changes_landing(self.rig.store), self.github),
        )
        return builder.build(datetime.now(timezone.utc), refresh_all=True)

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


def test_agents_without_a_landing_cause_no_question(rig: Rig) -> None:
    rig.spawn()
    commit_file(rig.worker, "health.py", "OK = 200\n", "Add health")
    assert changes_landing(rig.store) == []
    assert rig.land().error is None
    (rig.store.directory / "broken.json").write_text("{")  # passed over, not a crash
    assert [c.weight for c in changes_landing(rig.store)] == ["normal"]


def test_a_risky_change_that_passed_is_counted_as_needing_the_user(rig: Rig) -> None:
    landing = Landing(rig, "risky")
    landing.github.on[commit_id(1)] = GREEN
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
    landing.github.on[commit_id(1)] = GREEN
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
        "review": "passed", "commit": commit_id(1),
    }  # fmt: skip
    assert agents["land-api"]["pull_request"] is None


# --------------------------------------------------------------------------- how it is drawn


WORDS = {
    "in_review": ([], API, "in review"),
    "checks_running": ([check("QUEUED", "")], API, "checks running"),
    "checks_failed": ([check(conclusion="FAILURE")], API, "checks failed"),
    "changes_requested": ([check(), status("FAILURE")], API, "changes requested"),
    "ready_to_merge": (GREEN, API, "ready to merge"),
    "needs_your_ok": (GREEN, RISKY, "needs your OK"),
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
    found = pull(FakeGitHub(on={commit_id(1): GREEN}), RISKY)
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
