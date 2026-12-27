"""land against real temporary Git repositories and a fake ``claude``, up to the last close."""

from __future__ import annotations

import hashlib
import json
import re
import shlex
import shutil
import stat
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import pytest

from agentview import commands, followup, history, land
from agentview.errors import EXIT_FAILED, EXIT_INVALID, EXIT_OK, EXIT_REFUSED
from conftest import commit_file, git, transcript_path, write_jsonl
from rig import BRIEF, Rig, write_child

INSTRUCTIONS = land.INSTRUCTIONS.read_text(encoding="utf-8")
MANAGER = land.INSTRUCTIONS.with_name("AGENTMANAGER.md").read_text(encoding="utf-8")


@pytest.fixture
def built(rig: Rig) -> Rig:
    """The builder api has finished: its work is committed on its branch."""
    assert rig.spawn().error is None
    commit_file(rig.worker, "health.py", "OK = 200\n", "Add health")
    return rig


def launches(rig: Rig) -> list[list[str]]:
    return [call for call in rig.fake.calls if call[1] == "--bg"]


# --------------------------------------------------------------------------- starting it


@pytest.mark.parametrize("weight", ["tiny", "normal", "risky"])
def test_land_starts_an_agent_that_knows_all_it_needs(built: Rig, weight: str) -> None:
    commit = git(built.worker, "rev-parse", "HEAD")
    out = built.land(weight=weight, model="opus", effort="high")
    assert out.error is None, out.error and out.error.message
    assert out.command == "land" and out.completed == ["worktree_created", "session_started"]
    agent = out.agent
    assert agent is not None and (agent.name, agent.branch) == ("land-api", "agentview/land-api")
    assert agent.worktree == built.repo.parent / "harbor-land-api" and agent.base == "main"
    assert git(agent.worktree, "rev-parse", "HEAD") == git(built.repo, "rev-parse", "main")

    *options, task = launches(built)[-1]
    assert options == [
        "claude", "--bg", "-n", "land-api", "--model", "opus", "--effort", "high",
        "--dangerously-skip-permissions",
    ]  # fmt: skip
    brief = built.store.brief_for(agent.common_dir, "land-api")
    for told in (
        str(land.INSTRUCTIONS), f"weight: {weight};", f"brief: {brief};",
        "builder: api, a Claude Code agent;", "branch: agentview/api;", f"commit: {commit};",
        "base: main;", f"main checkout: {built.repo}",
    ):  # fmt: skip
        assert told.casefold() in task.casefold()
    assert not re.search(r'["%!^&|<>\r\n]', task)  # so that a Windows batch file can take it
    assert "health check" not in task  # the brief itself stays in its file


def test_the_brief_is_kept_privately_until_the_land_agent_is_closed(built: Rig) -> None:
    built.land()
    (brief,) = built.store.directory.glob("*.md")
    assert brief.read_bytes() == BRIEF.encode()
    if sys.platform != "win32":
        assert stat.S_IMODE(brief.stat().st_mode) == 0o600
    record = next(built.store.directory.glob("land-api--*.json")).read_text()
    assert "health check" not in record
    assert json.loads(record)["landing"] == {"builder": "api", "weight": "normal"}
    assert built.close("land-api").error is None
    assert not brief.exists() and built.worker.is_dir()


def test_a_failed_launch_leaves_nothing_behind_so_that_it_can_be_repeated(built: Rig) -> None:
    built.fake.launch_error = "Usage limit reached"
    out = built.land()
    assert out.error.code == "launch_failed" and "Usage limit" in out.error.message
    assert out.command == "land" and "agentview/land-api" not in built.branches()
    assert list(built.store.directory.glob("land-api*")) == []
    built.fake.launch_error = None
    assert built.land().error is None


def test_every_builder_can_be_landed_however_long_its_name(rig: Rig) -> None:
    name = "a" * 32
    assert rig.spawn(name).error is None
    commit_file(rig.repo.parent / f"harbor-{name}", "x.py", "x = 1\n", "Add x")
    out = rig.land(name)
    assert out.error is None and out.agent is not None and out.agent.name == f"land-{name}"
    assert rig.store.read_all()[1] == out.agent  # and its record can be read back


# --------------------------------------------------------------------------- refusals


def _busy(rig: Rig) -> None:
    rig.fake.set_status("00000001", "busy")


def _waiting(rig: Rig) -> None:
    rig.fake.set_status("00000001", "waiting")


def _blocked(rig: Rig) -> None:  # by Claude Code's list; the registry lags behind
    rig.fake.jobs["00000001"].native_state = "blocked"


def _between_steps(rig: Rig) -> None:
    rig.fake.jobs["00000001"].native_state = "working"


def _subagent(rig: Rig) -> None:
    write_child(rig, "00000001-0000-4000-8000-000000000000", rig.worker)


def _modified(rig: Rig) -> None:
    (rig.worker / "health.py").write_text("OK = 500\n")


def _untracked(rig: Rig) -> None:
    (rig.worker / "notes.txt").write_text("x")


def _hidden(rig: Rig) -> None:
    git(rig.worker, "update-index", "--assume-unchanged", "health.py")


def _other_branch(rig: Rig) -> None:
    git(rig.worker, "checkout", "-q", "--detach")


def _no_commits(rig: Rig) -> None:
    git(rig.worker, "reset", "-q", "--hard", "main")


def _merged(rig: Rig) -> None:
    git(rig.repo, "merge", "-q", "--no-ff", "--no-edit", "agentview/api")


def _landing(rig: Rig) -> None:
    assert rig.land().error is None


@pytest.mark.parametrize(
    ("state", "code", "said", "hint"),
    [
        (_busy, "agent_busy", "still working", "agentview wait api --repo"),
        (_between_steps, "agent_busy", "still working", "agentview wait api --repo"),
        (_subagent, "active_subagents", "running subagents", "agentview wait api --repo"),
        (_waiting, "agent_waiting", "needs the user", "claude attach 00000001"),
        (_blocked, "agent_waiting", "needs the user", "claude attach 00000001"),
        (_modified, "dirty_worktree", "uncommitted work", "commit what belongs"),
        (_untracked, "dirty_worktree", "uncommitted work", "commit what belongs"),
        (_hidden, "dirty_worktree", "uncommitted work", "commit what belongs"),
        (_other_branch, "unsafe_worktree", "not on agentview/api", "committed on agentview/api"),
        (_no_commits, "nothing_to_land", "no commits that main does not have", "nothing to review"),
        (_merged, "nothing_to_land", "no commits that main does not have", "close it"),
        (_landing, "already_landing", "land-api already", "agentview close land-api --repo"),
    ],
)
def test_land_refuses_work_that_is_not_ready(built: Rig, state, code, said, hint) -> None:  # type: ignore[no-untyped-def]
    state(built)
    before = len(launches(built)), built.branches()
    out = built.land()
    assert out.exit_code == EXIT_REFUSED and out.error.code == code
    assert out.error.message.startswith("Refusing to land api: ") and said in out.error.message
    assert hint in out.error.hint
    assert (len(launches(built)), built.branches()) == before


def test_land_refuses_what_is_no_builder(built: Rig) -> None:
    out = built.land("nobody")
    assert out.exit_code == EXIT_REFUSED and out.error.code == "not_managed"
    assert "'nobody'" in out.error.message and "agentview --json" in out.error.hint
    assert built.land("../x").exit_code == EXIT_INVALID
    assert built.land().error is None
    out = built.land("land-api")
    assert out.exit_code == EXIT_REFUSED and out.error.code == "is_land_agent"
    assert "landing the work of api" in out.error.message
    assert "agentview wait land-api" in out.error.hint
    assert len(launches(built)) == 2


def test_land_refuses_a_builder_that_never_started(rig: Rig) -> None:
    rig.fake.launch_output = "backgrounded somewhere\n"
    rig.spawn()
    commit_file(rig.worker, "x.py", "x = 1\n", "Add x")
    assert rig.land().error.code == "never_started"


def test_land_needs_the_main_checkout_on_the_base(built: Rig) -> None:
    git(built.repo, "checkout", "-q", "-b", "elsewhere")
    out = built.land()
    assert out.exit_code == EXIT_REFUSED and out.error.code == "unsafe_main"
    assert "Check out main" in out.error.hint and "agentview/land-api" not in built.branches()


def test_a_list_that_cannot_be_read_is_not_taken_for_a_working_builder(
    built: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(built.fake, "_inventory", lambda: {"not": "a list"})
    out = built.land()
    assert out.exit_code == EXIT_FAILED and out.error.code == "native_inventory_failed"


def test_a_builder_whose_process_has_ended_can_be_landed(built: Rig) -> None:
    built.fake.end_process("00000001")
    assert built.land().error is None


# --------------------------------------------------------------------------- the command line


def land_args(rig: Rig, *more: str) -> list[str]:
    return ["api", "--repo", str(rig.repo), "--weight", "normal", *more, "--json"]


@pytest.mark.parametrize(
    ("brief", "said"),
    [(None, "Could not read the brief"), (b"", "brief is empty"), (b" \n\t\n", "brief is empty"),
     (b"\xff\xfe", "not valid UTF-8"), (b"x" * 9000, "longer than 8192")],
)  # fmt: skip
def test_a_missing_or_empty_brief_is_refused(
    cli_rig: Rig, capsys: pytest.CaptureFixture[str], brief: bytes | None, said: str
) -> None:
    cli_rig.spawn()
    commit_file(cli_rig.worker, "health.py", "OK = 200\n", "Add health")
    path = cli_rig.repo.parent / "brief.md"
    if brief is not None:
        path.write_bytes(brief)
    code = commands.main("land", land_args(cli_rig, "--brief-file", str(path)))
    error = json.loads(capsys.readouterr().out)["error"]
    assert code == EXIT_INVALID and error["code"] == "invalid_brief"
    assert said in error["message"] and "--brief-file" in error["hint"]
    assert len(launches(cli_rig)) == 1 and "agentview/land-api" not in cli_rig.branches()


@pytest.mark.parametrize(
    "argv",
    [["--weight", "normal"], ["--brief-file", "b.md"], ["--brief-file", "b.md", "--weight", "big"]],
)
def test_the_brief_and_a_known_weight_are_required(argv: list[str]) -> None:
    assert commands.main("land", ["api", "--repo", ".", *argv]) == EXIT_INVALID


def test_the_command_reports_and_remembers_a_landing(
    cli_rig: Rig, capsys: pytest.CaptureFixture[str], history_path: Path, monkeypatch
) -> None:
    rig = cli_rig
    rig.spawn()
    commit = commit_file(rig.worker, "health.py", "OK = 200\n", "Add health")
    brief = rig.repo.parent / "brief.md"
    brief.write_text(BRIEF, encoding="utf-8")
    argv = land_args(rig, "--brief-file", str(brief))
    _busy(rig)
    assert commands.main("land", argv) == EXIT_REFUSED
    rig.fake.set_status("00000001", "idle")
    monkeypatch.setenv("AGENTVIEW_ASK_PERMISSIONS", "1")  # as a manager started with that option
    capsys.readouterr()
    assert commands.main("land", argv) == EXIT_OK
    payload = json.loads(capsys.readouterr().out)
    assert payload["command"] == "land" and payload["ok"] is True
    assert payload["agent"]["name"] == "land-api"
    assert payload["agent"]["landing"] == {"builder": "api", "weight": "normal"}
    assert payload["attach_command"] == "claude attach 00000002"
    assert "--dangerously-skip-permissions" not in launches(rig)[-1]

    assert "health check" not in history_path.read_text()
    events, skipped = history.read(history_path)
    assert skipped == 0 and [(e.command, e.result, e.code, e.name) for e in events] == [
        ("land", "refused", "agent_busy", "api"),
        ("land", "done", None, "land-api"),
    ]
    assert events[1].commit == commit
    said = history._describe(events[1])
    assert "started: land-api in harbor to land " + commit[:9] + " job 00000002" in said


# --------------------------------------------------------------------------- the whole order

# Looked up here, because the command-line rig answers for every program that it is installed.
GITLEAKS = shutil.which("gitleaks")


class Stop(Exception):
    """Where GITMANAGER.md says: stop and report it."""


class Back(Exception):
    """Where it says: the change goes back."""


class Order:
    """Does what GITMANAGER.md says, with its commands as they stand there, in the land agent's
    place. ``github`` is a clone of the bare repository that stands in for GitHub."""

    def __init__(self, rig: Rig, github: Path | None = None) -> None:
        self.rig, self.github = rig, github
        self.own = rig.repo.parent / "harbor-land-api"
        self.values = {
            "BRANCH": "agentview/api", "BASE": "main", "MAIN": str(rig.repo), "NAME": "api",
            "OWNER/REPO": "example/harbor", "NUMBER": "12",
        }  # fmt: skip

    def run(self, command: str, where: Path | None = None) -> str:
        """In its own worktree, unless it asks the builder to run it."""
        assert f"`{command}`" in INSTRUCTIONS or f"    {command}\n" in INSTRUCTIONS, command
        names = r"\b(BRANCH|BASE|MAIN|NAME|COMMIT|HASH|TESTS|FILE|NUMBER|OWNER/REPO)\b"
        tool, *words = [
            re.sub(names, lambda m: self.values[m[1]], word) for word in shlex.split(command)
        ]
        if tool == "git":
            return git(where or self.own, *words)
        if tool == "gh":
            assert words[:3] == ["pr", "merge", "12"]
            return self.when_allowed(words[words.index("--match-head-commit") + 1])
        assert tool == "agentview"
        return str(commands.main(words[0], words[1:]))  # type: ignore[arg-type]

    def works(self, command: str) -> bool:
        try:
            self.run(command)
        except subprocess.CalledProcessError:
            return False
        return True

    def when_allowed(self, head: str) -> str:
        """Auto-merge: the checks and the review are green, and the rules want it up to date."""
        assert self.github is not None
        git(self.github, "fetch", "-q", "origin")
        if git(self.github, "merge-base", "origin/main", head) == git(
            self.github, "rev-parse", "origin/main"
        ):
            self.merge_on_github(head)
            self.merged = True
        return ""

    def merge_on_github(self, head: str, how: str = "--no-ff") -> str:
        """The pull request's merge button."""
        assert self.github is not None
        git(self.github, "fetch", "-q", "origin")
        git(self.github, "merge", "-q", "--ff-only", "origin/main")
        assert git(self.github, "rev-parse", "origin/agentview/api") == head
        git(self.github, "merge", "-q", how, "origin/agentview/api", "-m", "Merge pull request #12")
        if how == "--squash":
            git(self.github, "commit", "-q", "-m", "Squashed (#12)")
        git(self.github, "push", "-q", "origin", "main")
        return ""

    def someone_pushes(self, name: str = "docs.md", branch: str = "main") -> str:
        assert self.github is not None
        git(self.github, "fetch", "-q", "origin")
        git(self.github, "checkout", "-q", "-B", branch, f"origin/{branch}")
        commit = commit_file(self.github, name, f"{name}\n", f"Someone else's {name}")
        git(self.github, "push", "-q", "origin", branch)
        git(self.github, "checkout", "-q", "main")
        return commit

    def look(self, handed: str | None = None) -> str:
        """Section 1, for the commit that was handed over: the builder's newest, unless given."""
        handed = handed or git(self.rig.worker, "rev-parse", "HEAD")
        origin = "origin" in self.run("git remote").splitlines()
        if origin:
            self.run("git fetch origin")
            url = self.run("git remote get-url origin")
            if self.run("git remote get-url --push --all origin") != url:
                raise Stop("pushes go elsewhere")
        self.run("git checkout --detach BRANCH")
        if self.run("git rev-parse HEAD") != handed:
            raise Stop("the builder has gone on")
        if not self.works("git merge origin/BASE" if origin else "git merge BASE"):
            self.run("git merge --abort")
            raise Back("a conflict with the base")
        if self.works("git fetch origin BRANCH"):
            known = self.run("git log -g --format=%H BRANCH").split()
            known += self.run("git log -g --format=%H HEAD").split()
            for commit in self.run(
                "git log --format=%H origin/BRANCH --not BRANCH origin/BASE"
            ).split():
                self.values["HASH"] = commit
                if commit not in known and self.run("git show --remerge-diff --format= HASH"):
                    raise Stop("not the builder's")
            self.run("git merge -s ours origin/BRANCH")
        self.values["COMMIT"] = self.run("git rev-parse HEAD")
        self.difference = self.run(
            "git diff origin/BASE COMMIT" if origin else "git diff BASE COMMIT"
        )
        (brief,) = self.rig.store.directory.glob("*.md")
        if named := re.search(r"Test commit: (\w+)", brief.read_text(encoding="utf-8")):
            self.values["TESTS"] = named[1]
            self.check_tests()
        return self.values["COMMIT"]

    def check_tests(self) -> None:
        """Somebody else's tests are part of the change, as they were written."""
        if not self.works("git merge-base --is-ancestor TESTS COMMIT"):
            raise Back("the tests are not in it")
        files = self.run("git diff --name-only BASE...TESTS").splitlines()
        if not files:
            raise Back("no tests in the test commit")
        for self.values["FILE"] in files:
            if self.run("git diff TESTS COMMIT -- FILE"):
                raise Back("the tests were changed")

    def push(self) -> None:
        """Section 3, once the commits have been read."""
        self.run("git push origin COMMIT:refs/heads/BRANCH")

    def check_main(self) -> None:
        said = self.run("git -C MAIN status --short --branch").splitlines()
        if len(said) != 1 or not re.match(r"## main(\.\.\.|$)", said[0]):
            raise Stop("the main checkout is not on the base, or not clean")

    def merge(self) -> bool:
        """Section 5: GitHub merges once it may. False: it does not, since the base has moved."""
        self.merged = False
        self.run("gh pr merge NUMBER --repo OWNER/REPO --auto --merge --match-head-commit COMMIT")
        return self.merged

    def finish(self) -> tuple[str, str]:
        """Section 5, after it. What the base holds that was not tested, and how close ended."""
        self.run("git fetch origin")
        self.check_main()
        if not self.works("git -C MAIN merge --ff-only --no-overwrite-ignore origin/BASE"):
            raise Stop("the main checkout cannot follow")
        return self.close_builder()

    def land_here(self) -> tuple[str, str] | None:
        """The same without GitHub. None: the base has moved, so it begins again."""
        self.check_main()
        if not self.works("git merge-base --is-ancestor BASE COMMIT"):
            return None
        self.run("git -C MAIN merge --ff-only --no-overwrite-ignore COMMIT")
        return self.close_builder()

    def close_builder(self) -> tuple[str, str]:
        untested = self.run("git diff COMMIT BASE")
        if untested:
            self.run("git checkout --detach BASE")
        return untested, self.run("agentview close NAME --repo MAIN --merged-into BASE --json")

    def leave(self) -> None:
        """Section 6."""
        self.run("git switch agentview/land-NAME")
        self.run("git merge --ff-only BASE")


def on_github(rig: Rig) -> Path:
    """Gives the repository an origin. Returns the clone that acts for GitHub."""
    remote, clone = rig.repo.parent / "github.git", rig.repo.parent / "elsewhere"
    git(rig.repo, "init", "-q", "--bare", "-b", "main", str(remote))
    git(rig.repo, "remote", "add", "origin", str(remote))
    git(rig.repo, "push", "-q", "-u", "origin", "main")
    git(rig.repo, "clone", "-q", str(remote), str(clone))
    return clone


def hand_over(rig: Rig, github: Path | None = None, **kw: str) -> Order:
    """land-api is at work on what the builder api has committed."""
    out = rig.land(**kw)
    assert out.error is None and out.agent is not None
    job, session = out.agent.job_id, out.agent.session_id
    assert job is not None and session is not None
    rig.fake.set_status(job, "busy")
    order = Order(rig, github)
    write_jsonl(  # where Claude Code's transcript says it works
        transcript_path(rig.home, str(order.own), session), [{"cwd": str(order.own)}]
    )
    return order


@pytest.fixture
def order(cli_rig: Rig) -> Order:
    """The builder api has committed, and land-api is at work, in a repository on GitHub."""
    github = on_github(cli_rig)
    cli_rig.spawn()
    commit_file(cli_rig.worker, "health.py", "OK = 200\n", "Add health")
    return hand_over(cli_rig, github)


def closed(order: Order) -> None:
    """land-api can be closed now, and nothing of the landing is left."""
    rig = order.rig
    (job,) = (job for job in rig.fake.jobs.values() if job.name == "land-api")
    rig.fake.set_status(job.job_id, "idle")
    out = rig.close("land-api")
    assert out.error is None, out.error and out.error.message
    assert not order.own.exists() and list(rig.store.directory.glob("land-api*")) == []


@pytest.mark.parametrize("base_moved", [False, True])
def test_the_whole_order_with_a_pull_request(order: Order, base_moved: bool) -> None:
    rig = order.rig
    if base_moved:
        order.someone_pushes()
    first = order.look()
    assert (first != git(rig.worker, "rev-parse", "HEAD")) == base_moved
    (order.own / "__pycache__").mkdir()  # its checks ran
    order.push()

    # Sent back after the push: the builder corrects it, and the next push needs no force.
    commit_file(rig.worker, "health.py", "OK = 204\n", "Fix health")
    order.look()
    order.push()
    assert order.merge()
    assert order.finish() == ("", "0")
    assert not rig.worker.exists() and rig.fake.jobs.keys() == {"00000002"}

    # Its own worktree is still detached: close keeps it, until it does what section 6 says.
    rig.fake.set_status("00000002", "idle")
    assert rig.close("land-api").error.code == "unsafe_worktree" and order.own.is_dir()
    order.leave()
    closed(order)
    assert rig.branches() == ["main"] and rig.fake.jobs == {}
    assert (rig.repo / "health.py").read_text() == "OK = 204\n"


def secret() -> str:
    """Made up here, so that no scanner finds one in this file."""
    letters = hashlib.sha256(b"agentview").hexdigest() + hashlib.sha256(b"test").hexdigest()
    return "ghp" + "_" + letters[:36]


@pytest.mark.parametrize("hidden_in", ["commit", "message", "merge"])
def test_what_would_be_pushed_is_read_with_its_history(order: Order, hidden_in: str) -> None:
    rig, token = order.rig, secret()
    line = f'TOKEN = "{token}"\n'
    if hidden_in == "commit":
        commit_file(rig.worker, "conf.py", line, "Add conf")
    elif hidden_in == "message":
        commit_file(rig.worker, "conf.py", "x\n", f"Use {token}")
    else:  # only in the merge commit itself: neither side has it
        git(rig.repo, "commit", "-q", "--allow-empty", "-m", "Elsewhere")
        git(rig.repo, "push", "-q", "origin", "main")
        git(rig.worker, "merge", "-q", "--no-ff", "--no-commit", "main")
        commit_file(rig.worker, "conf.py", line, "Merge main")
    commit_file(rig.worker, "conf.py", "TOKEN = env()\n", "Clean up")
    order.look()
    assert token not in order.run("git diff origin/BASE COMMIT")
    assert token in order.run("git log -p --cc origin/BASE..COMMIT")
    if hidden_in == "commit" and GITLEAKS:
        found = subprocess.run(
            ["gitleaks", "git", "--redact", "--log-opts=origin/main..HEAD"],
            cwd=order.own, capture_output=True,
        )  # fmt: skip
        assert found.returncode == 1, found.stderr
    # Nothing has been pushed, so the builder can still take it out of its history.
    git(rig.worker, "reset", "-q", "--hard", "main")
    commit_file(rig.worker, "conf.py", "TOKEN = env()\n", "Add conf")
    order.look()
    assert token not in order.run("git log -p --cc origin/BASE..COMMIT")
    order.push()


def test_a_second_landing_builds_on_what_the_first_one_pushed(order: Order) -> None:
    rig = order.rig
    order.someone_pushes()
    first = order.look()
    order.push()
    order.leave()  # it gave up, and was closed
    closed(order)
    commit_file(rig.worker, "health.py", "OK = 204\n", "Fix health")
    git(rig.worker, "commit", "-q", "--amend", "-m", "Fix health, reworded")
    assert rig.land().error is None
    order.look()
    order.push()  # refused as non-fast-forward if the first one's merge were not in it
    git(order.own, "merge-base", "--is-ancestor", first, "HEAD")
    assert order.merge() and order.finish() == ("", "0")


@pytest.mark.parametrize("how", ["amended", "taken back"])
def test_what_the_builder_took_out_does_not_come_back(order: Order, how: str) -> None:
    rig = order.rig
    commit_file(rig.worker, "health.py", "OK = 200\nDEBUG = True\n", "Debug health")
    first = order.look()
    order.push()
    if how == "amended":
        (rig.worker / "health.py").write_bytes(b"OK = 200\nREADY = True\n")
        git(rig.worker, "add", "health.py")  # not -a: on Windows other files can look changed
        git(rig.worker, "commit", "-q", "--amend", "-m", "Health, without debugging")
    else:
        git(rig.worker, "reset", "-q", "--hard", "HEAD~1")
    order.someone_pushes()
    order.look()
    assert "DEBUG" not in order.run("git diff origin/BASE COMMIT")
    order.push()  # without force, since the first one is part of it
    git(order.own, "merge-base", "--is-ancestor", first, "HEAD")
    assert order.merge() and order.finish() == ("", "0")
    assert "DEBUG" not in (rig.repo / "health.py").read_text()


def test_a_commit_that_is_not_the_builders_stops_it(order: Order) -> None:
    order.look()
    order.push()
    order.someone_pushes("extra.py", "agentview/api")
    with pytest.raises(Stop, match="not the builder's"):
        order.look()
    # One that the builder has replaced since is its own.
    rig = order.rig
    git(order.github, "push", "-q", "--force", "origin", "origin/agentview/api~1:agentview/api")  # type: ignore[arg-type]
    git(rig.worker, "commit", "-q", "--amend", "-m", "Add health, reworded")
    order.look()
    order.push()


@pytest.mark.parametrize("trouble", ["other branch", "uncommitted"])
def test_the_main_checkout_is_left_alone_unless_it_is_on_the_base(
    order: Order, trouble: str
) -> None:
    repo = order.rig.repo
    order.look()
    order.push()
    if trouble == "other branch":
        git(repo, "checkout", "-q", "-b", "mainline")  # begins like the base's name
    else:
        (repo / "notes.txt").write_text("x")
    before = git(repo, "rev-parse", "HEAD")
    assert order.merge()  # on GitHub, which does not touch the main checkout
    with pytest.raises(Stop, match="main checkout"):
        order.finish()
    assert git(repo, "rev-parse", "HEAD") == before
    if trouble == "other branch":
        git(repo, "checkout", "-q", "main")
    else:
        (repo / "notes.txt").unlink()
    assert order.finish() == ("", "0")


def test_a_local_file_that_git_ignores_is_not_overwritten(order: Order) -> None:
    rig = order.rig
    commit_file(rig.worker, ".gitignore", "data/\n", "Ignore data")
    (rig.worker / "data").mkdir()
    (rig.worker / "data/sample").write_text("the builder's\n")
    git(rig.worker, "add", "-f", "data/sample")
    git(rig.worker, "commit", "-q", "-m", "Add a sample")
    git(rig.repo, "config", "core.excludesFile", str(rig.worker / ".gitignore"))
    (rig.repo / "data").mkdir()
    (rig.repo / "data/sample").write_text("the only copy\n")
    order.look()
    order.push()
    assert order.merge()
    with pytest.raises(Stop, match="cannot follow"):
        order.finish()
    assert (rig.repo / "data/sample").read_text() == "the only copy\n" and rig.worker.is_dir()


def test_only_the_commit_that_was_handed_over_is_judged(order: Order) -> None:
    handed = git(order.rig.worker, "rev-parse", "HEAD")
    commit_file(order.rig.worker, "more.py", "x\n", "One more thing")
    with pytest.raises(Stop, match="gone on"):
        order.look(handed)


def test_a_push_address_of_its_own_stops_it(order: Order, tmp_path: Path) -> None:
    git(order.rig.repo, "remote", "set-url", "--push", "origin", str(tmp_path / "elsewhere.git"))
    with pytest.raises(Stop, match="pushes go elsewhere"):
        order.look()


def test_what_only_a_merge_holds_is_not_dropped(order: Order) -> None:
    """Someone resolved something in a merge on GitHub: `-s ours` would lose it silently."""
    order.look()
    order.push()
    order.someone_pushes()
    github = order.github
    assert github is not None
    git(github, "checkout", "-q", "-B", "agentview/api", "origin/agentview/api")
    git(github, "merge", "-q", "--no-commit", "--no-ff", "origin/main")
    commit_file(github, "resolved.py", "x\n", "Merge main")
    git(github, "push", "-q", "origin", "agentview/api")
    with pytest.raises(Stop, match="not the builder's"):
        order.look()


def test_a_base_that_moves_before_the_merge_is_tested_first(order: Order) -> None:
    order.look()
    order.push()
    order.someone_pushes()
    assert not order.merge()
    order.look()
    order.push()
    assert order.merge() and order.finish() == ("", "0")


def test_an_untested_combination_is_noticed_and_checked_out(order: Order) -> None:
    order.look()
    order.push()
    order.someone_pushes()
    order.merge_on_github(order.values["COMMIT"])  # the user did not wait
    untested, close = order.finish()
    assert "docs.md" in untested and close == "0"
    assert (order.own / "docs.md").is_file() and (order.own / "health.py").is_file()
    order.leave()
    closed(order)


def test_after_a_squash_close_keeps_the_builder(
    order: Order, capsys: pytest.CaptureFixture[str]
) -> None:
    order.look()
    order.push()
    order.merge_on_github(order.values["COMMIT"], "--squash")
    capsys.readouterr()
    assert order.finish() == ("", str(EXIT_REFUSED))
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "unmerged"
    assert order.rig.worker.is_dir()


def test_waiting_for_a_land_agent_says_whether_the_builder_is_closed(order: Order) -> None:
    """A risky change is ready, and its land agent has stopped to wait for the user."""

    def wait() -> tuple[int, str]:
        return followup.wait(
            "land-api", repo=rig.repo, timeout=timedelta(0), store=rig.store, git=rig.git,
            home=rig.home, claude=lambda: rig.claude,
        )  # fmt: skip

    # The verdict is one of the checks, and pending until the user has said yes.
    assert "until every check except `review`" in " ".join(INSTRUCTIONS.split())
    rig = order.rig
    order.look()
    order.push()
    order.leave()
    rig.fake.set_status("00000002", "idle")
    assert wait() == (0, "land-api finished, but api is not closed: read what it reported")
    order.merge_on_github(order.values["COMMIT"])
    assert order.finish() == ("", "0")
    assert wait() == (0, "land-api finished")


def test_the_whole_order_without_an_origin(cli_rig: Rig) -> None:
    rig = cli_rig
    rig.spawn()
    commit_file(rig.worker, "health.py", "OK = 200\n", "Add health")
    order = hand_over(rig, weight="tiny")
    commit_file(rig.repo, "docs.md", "x\n", "Someone else's work")
    order.look()
    assert "health.py" in order.difference and "docs.md" not in order.difference
    commit_file(rig.repo, "late.md", "x\n", "And more, meanwhile")  # so it is not what was tested
    assert order.land_here() is None
    assert not order.works("git -C MAIN merge --ff-only --no-overwrite-ignore COMMIT")
    order.look()
    assert order.land_here() == ("", "0")
    order.leave()
    closed(order)
    assert rig.branches() == ["main"]


def test_a_private_repository_gets_only_what_was_tested(order: Order) -> None:
    """Without rules on GitHub, after a pause in which the user said yes."""
    rig, github = order.rig, order.github
    assert github is not None
    order.look()
    order.leave()  # its own branch is checked out again, but COMMIT is what it judged
    assert "Add health" in order.run("git log -p --cc origin/BASE..COMMIT")
    commit_file(rig.repo, "late.md", "x\n", "Not pushed, and not tested")
    assert not order.works("git merge-base --is-ancestor BASE COMMIT")
    git(rig.repo, "reset", "-q", "--hard", "HEAD~1")
    order.someone_pushes()
    assert not order.works("git push origin COMMIT:refs/heads/BASE")
    assert git(rig.repo, "log", "-1", "--format=%s") != "Add health"  # the main checkout waits
    order.look()  # nothing stands in the way of another try
    assert order.works("git merge-base --is-ancestor BASE COMMIT")
    order.run("git push origin COMMIT:refs/heads/BASE")
    order.run("git -C MAIN merge --ff-only --no-overwrite-ignore COMMIT")
    git(github, "fetch", "-q")
    assert git(github, "rev-parse", "origin/main") == order.values["COMMIT"]
    assert order.run("git diff COMMIT BASE") == ""


def test_a_land_agent_that_goes_into_the_builders_worktree_blocks_its_close(order: Order) -> None:
    """Why GITMANAGER.md tells it to reach other checkouts with ``git -C`` only."""
    rig = order.rig
    git(rig.repo, "merge", "-q", "--no-ff", "--no-edit", "agentview/api")
    path = transcript_path(rig.home, str(order.own), "00000002-0000-4000-8000-000000000000")
    write_jsonl(path, [{"cwd": str(rig.worker)}])
    out = rig.close()
    assert out.error.code == "foreign_occupant" and "land-api" in out.error.message


def test_every_command_in_the_instructions_is_complete() -> None:
    """``gh`` names the repository, or it may choose the original of a fork; agentview takes its
    own commands."""
    found = re.findall(r"`((?:gh|agentview) [^`]+)`", INSTRUCTIONS)
    found += re.findall(r"^ {4,}((?:gh|agentview) .+)$", INSTRUCTIONS, re.MULTILINE)
    gh = [command for command in found if command.startswith("gh ")]
    ours = [shlex.split(command)[1:] for command in found if command.startswith("agentview ")]
    assert len(gh) >= 5 and {words[0] for words in ours} == {"send", "wait", "close"}
    for command in gh:
        assert " --repo OWNER/REPO" in command or " repos/OWNER/REPO/" in command, command
    for name, *words in ours:
        if len(words) > 1:  # not just mentioned
            commands.build_parser(name).parse_args(words)  # type: ignore[arg-type]
    for forbidden in ("--force", "branch -D", "reset --hard", "--squash", "--admin", "--delete"):
        assert forbidden not in INSTRUCTIONS


# --------------------------------------------------------------------------- independent tests


def taught(rig: Rig, command: str, where: Path) -> str:
    """Runs a Git command of AGENTMANAGER.md as it stands there."""
    assert f"`{command}`" in MANAGER, command
    values = {"NAME": "api", "PATH": str(rig.repo)}
    tool, *words = [
        re.sub(r"\b(NAME|PATH)\b", lambda m: values[m[1]], word) for word in shlex.split(command)
    ]
    assert tool == "git"
    return git(where, *words)


def write_tests(rig: Rig, content: str = "assert OK == 200\n") -> str:
    """api-tests commits its tests. Returns the brief, which now names that commit."""
    commit_file(rig.repo.parent / "harbor-api-tests", "test_health.py", content, "Test health")
    assert "`Test commit: HASH`" in MANAGER
    commit = taught(rig, "git -C PATH rev-parse agentview/NAME-tests", rig.repo)
    return f"{BRIEF}Test commit: {commit}\n"


def take_tests(rig: Rig) -> None:
    taught(rig, "git merge --no-edit agentview/NAME-tests", rig.worker)


@pytest.mark.parametrize("base_moved", [False, True])
@pytest.mark.parametrize("origin", [True, False])
def test_independent_tests_land_with_the_change(
    cli_rig: Rig, origin: bool, base_moved: bool
) -> None:
    rig = cli_rig
    github = on_github(rig) if origin else None
    assert rig.spawn("api-tests").error is None
    brief = write_tests(rig)
    if base_moved:  # so the builder starts from a commit that the tests do not have
        commit_file(rig.repo, "docs.md", "x\n", "Someone else's work")
        if origin:
            git(rig.repo, "push", "-q", "origin", "main")
    assert rig.spawn().error is None
    take_tests(rig)
    commit_file(rig.worker, "health.py", "OK = 200\n", "Add health")

    order = hand_over(rig, github, brief=brief, weight="risky")
    order.look()
    assert "health.py" in order.difference and "test_health.py" in order.difference
    assert rig.close("api-tests").error.code == "unmerged"
    if origin:
        order.push()
        assert order.merge() and order.finish() == ("", "0")
    else:
        assert order.land_here() == ("", "0")
    order.leave()
    closed(order)
    assert rig.close("api-tests").error is None  # its commits have landed with the builder's
    assert rig.branches() == ["main"] and rig.fake.jobs == {}
    assert (rig.repo / "test_health.py").read_text() == "assert OK == 200\n"


@pytest.mark.parametrize("how", ["edited", "deleted", "copied"])
def test_a_change_without_its_independent_tests_goes_back(cli_rig: Rig, how: str) -> None:
    rig, name = cli_rig, "test_health.py"
    assert rig.spawn("api-tests").error is None
    brief = write_tests(rig)
    assert rig.spawn().error is None
    if how == "copied":  # the same files, but nobody can see where they come from
        commit_file(rig.worker, name, "assert OK == 200\n", "Copy the test")
    else:
        take_tests(rig)
        if how == "edited":
            commit_file(rig.worker, name, "assert OK\n", "Adjust the test")
        else:
            git(rig.worker, "rm", "-q", name)
            git(rig.worker, "commit", "-q", "-m", "Remove the test")
    order = hand_over(rig, brief=brief)
    with pytest.raises(Back, match="not in it" if how == "copied" else "were changed"):
        order.look()
    # Corrected by the builder, it is judged again.
    if how == "copied":
        take_tests(rig)
    else:
        git(rig.worker, "checkout", "-q", "agentview/api-tests", "--", name)
        git(rig.worker, "commit", "-q", "-m", "Restore the test")
    commit_file(rig.worker, "health.py", "OK = 200\n", "Add health")
    order.look()
    assert order.land_here() == ("", "0")


def test_a_test_commit_without_tests_goes_back(cli_rig: Rig) -> None:
    """The brief names what api-tests started from, so there is nothing to compare."""
    start = git(cli_rig.repo, "rev-parse", "main")
    cli_rig.spawn()
    commit_file(cli_rig.worker, "health.py", "OK = 200\n", "Add health")
    order = hand_over(cli_rig, brief=f"{BRIEF}Test commit: {start}\n")
    with pytest.raises(Back, match="no tests"):
        order.look()


def test_a_wrong_test_is_corrected_by_its_writer(cli_rig: Rig) -> None:
    rig = cli_rig
    assert rig.spawn("api-tests").error is None
    old = write_tests(rig, "assert OK == 201\n")
    assert rig.spawn().error is None
    take_tests(rig)
    commit_file(rig.worker, "health.py", "OK = 200\n", "Add health")
    new = write_tests(rig)
    take_tests(rig)
    order = hand_over(rig, brief=old)
    with pytest.raises(Back, match="were changed"):
        order.look()
    order.leave()
    closed(order)
    order = hand_over(rig, brief=new)  # a new landing, since the old one keeps its brief
    order.look()
    assert order.land_here() == ("", "0")
    order.leave()
    closed(order)
    assert rig.close("api-tests").error is None


@pytest.mark.parametrize("origin", [True, False])
def test_the_builder_resolves_a_conflict_with_the_base(cli_rig: Rig, origin: bool) -> None:
    rig = cli_rig
    github = on_github(rig) if origin else None
    assert rig.spawn("api-tests").error is None
    brief = write_tests(rig)
    assert rig.spawn().error is None
    take_tests(rig)
    commit_file(rig.worker, "README.md", "hello, healthy\n", "Describe health")
    order = hand_over(rig, github, brief=brief)
    if origin:  # the main checkout does not have it yet
        order.someone_pushes("README.md")
    else:
        commit_file(rig.repo, "README.md", "README.md\n", "Someone else's README.md")
    with pytest.raises(Back, match="conflict"):
        order.look()

    with pytest.raises(subprocess.CalledProcessError):
        order.run("git merge origin/BASE" if origin else "git merge BASE", rig.worker)
    commit_file(rig.worker, "README.md", "README.md, healthy\n", "Merge the base")
    order.look()
    if origin:
        order.push()
        assert order.merge() and order.finish() == ("", "0")
    else:
        assert order.land_here() == ("", "0")
    git(rig.repo, "merge-base", "--is-ancestor", order.values["TESTS"], "main")
    order.leave()
    closed(order)
    assert rig.close("api-tests").error is None
    assert rig.branches() == ["main"] and rig.fake.jobs == {}
    assert (rig.repo / "README.md").read_text() == "README.md, healthy\n"
