"""land against real temporary Git repositories and a fake ``claude``, up to the last close."""

from __future__ import annotations

import json
import re
import shlex
import stat
import sys
from pathlib import Path

import pytest

from agentview import commands, history, land
from agentview.errors import EXIT_FAILED, EXIT_INVALID, EXIT_NEEDS_USER, EXIT_OK, EXIT_REFUSED
from conftest import commit_file, git, transcript_path, write_jsonl
from rig import BRIEF, Rig, write_child

INSTRUCTIONS = land.INSTRUCTIONS.read_text(encoding="utf-8")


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


class Order:
    """Runs the commands of GITMANAGER.md, as they stand there, in the land agent's place."""

    def __init__(self, rig: Rig) -> None:
        self.rig = rig
        self.own = rig.repo.parent / "harbor-land-api"
        self.values = {
            "BRANCH": "agentview/api", "BASE": "main", "MAIN": str(rig.repo), "NAME": "api",
        }  # fmt: skip

    def run(self, command: str) -> str:
        assert f"`{command}`" in INSTRUCTIONS or f"    {command}\n" in INSTRUCTIONS, command
        tool, *words = [
            re.sub(r"\b(BRANCH|BASE|MAIN|NAME|COMMIT)\b", lambda m: self.values[m[1]], word)
            for word in shlex.split(command)
        ]
        if tool == "git":
            return git(self.own, *words)
        assert tool == "agentview"
        code = commands.main(words[0], words[1:])  # type: ignore[arg-type]
        return str(code)


@pytest.fixture
def github(rig: Rig) -> Path:
    """What stands in for GitHub: a bare repository, and a clone in which pull requests are merged."""
    remote, clone = rig.repo.parent / "github.git", rig.repo.parent / "elsewhere"
    git(rig.repo, "init", "-q", "--bare", "-b", "main", str(remote))
    git(rig.repo, "remote", "add", "origin", str(remote))
    git(rig.repo, "push", "-q", "origin", "main")
    git(rig.repo, "clone", "-q", str(remote), str(clone))
    return clone


@pytest.mark.parametrize("base_moved", [False, True])
def test_the_whole_order_with_a_pull_request(
    cli_rig: Rig, github: Path, capsys: pytest.CaptureFixture[str], base_moved: bool
) -> None:
    rig, order = cli_rig, Order(cli_rig)
    rig.spawn()
    built_at = commit_file(rig.worker, "health.py", "OK = 200\n", "Add health")
    assert rig.land().error is None
    rig.fake.set_status("00000002", "busy")  # it is at work, in its own worktree
    if base_moved:
        commit_file(github, "docs.md", "x\n", "Someone else's work")
        git(github, "push", "-q", "origin", "main")

    order.run("git fetch origin")
    order.run("git checkout --detach BRANCH")
    order.run("git merge origin/BASE")
    commit = order.values["COMMIT"] = order.run("git rev-parse HEAD")
    assert (commit != built_at) == base_moved
    (order.own / "__pycache__").mkdir()  # its checks ran
    order.run("git push origin HEAD:refs/heads/BRANCH")

    # A correction: the builder commits again, and the next push still needs no force.
    commit_file(rig.worker, "health.py", "OK = 204\n", "Fix health")
    git(order.own, "merge", "-q", "--no-edit", "agentview/api")
    order.run("git merge origin/BASE")
    commit = order.values["COMMIT"] = order.run("git rev-parse HEAD")
    order.run("git push origin HEAD:refs/heads/BRANCH")

    # `gh pr merge NUMBER --merge --match-head-commit COMMIT`, on GitHub's side
    git(github, "fetch", "-q", "origin")
    assert git(github, "rev-parse", "origin/agentview/api") == commit
    git(github, "merge", "-q", "--no-ff", "--no-edit", "origin/agentview/api")
    git(github, "push", "-q", "origin", "main")

    order.run("git fetch origin")
    order.run("git -C MAIN merge --ff-only origin/BASE")
    assert order.run("git diff COMMIT BASE") == ""
    write_jsonl(  # where Claude Code's transcript says it works
        transcript_path(rig.home, str(order.own), "00000002-0000-4000-8000-000000000000"),
        [{"cwd": str(order.own)}],
    )
    close = "agentview close NAME --repo MAIN --merged-into BASE --json"
    assert order.run(close) == "0", capsys.readouterr().out
    assert not rig.worker.exists() and rig.fake.jobs.keys() == {"00000002"}
    order.run("git push origin --delete BRANCH")

    # Its own worktree is still detached: close keeps it, until it does what section 6 says.
    rig.fake.set_status("00000002", "idle")
    out = rig.close("land-api")
    assert out.error.code == "unsafe_worktree" and order.own.is_dir()
    order.run("git switch agentview/land-NAME")
    order.run("git merge --ff-only BASE")
    (order.own / "__pycache__").rmdir()
    out = rig.close("land-api")
    assert out.error is None, out.error and out.error.message
    assert rig.branches() == ["main"] and rig.fake.jobs == {}
    assert not order.own.exists() and list(rig.store.directory.glob("*api*")) == []
    assert (rig.repo / "health.py").read_text() == "OK = 204\n"
    assert git(rig.repo, "worktree", "list").count("\n") == 0


def test_the_whole_order_without_github(cli_rig: Rig) -> None:
    rig, order = cli_rig, Order(cli_rig)
    rig.spawn()
    commit_file(rig.worker, "health.py", "OK = 200\n", "Add health")
    assert rig.land(weight="tiny").error is None
    rig.fake.set_status("00000002", "busy")
    commit_file(rig.repo, "docs.md", "x\n", "Someone else's work")
    order.run("git checkout --detach BRANCH")
    git(order.own, "merge", "-q", "--no-edit", "main")
    order.values["COMMIT"] = git(order.own, "rev-parse", "HEAD")
    order.run("git -C MAIN merge --no-ff COMMIT")
    assert order.run("git diff COMMIT BASE") == ""
    assert order.run("agentview close NAME --repo MAIN --merged-into BASE --json") == "0"
    order.run("git switch agentview/land-NAME")
    order.run("git merge --ff-only BASE")
    rig.fake.set_status("00000002", "idle")
    out = rig.close("land-api")
    assert out.error is None, out.error and out.error.message
    assert rig.branches() == ["main"]


def test_a_land_agent_that_goes_into_the_builders_worktree_blocks_its_close(cli_rig: Rig) -> None:
    """Why GITMANAGER.md tells it to reach other checkouts with ``git -C`` only."""
    rig = cli_rig
    rig.spawn()
    rig.finish_work()
    commit_file(rig.worker, "more.py", "x = 1\n", "More")
    assert rig.land().error is None
    git(rig.repo, "merge", "-q", "--no-ff", "--no-edit", "agentview/api")
    path = transcript_path(
        rig.home, str(rig.repo.parent / "harbor-land-api"), "00000002-0000-4000-8000-000000000000"
    )
    write_jsonl(path, [{"cwd": str(rig.worker)}])
    out = rig.close()
    assert out.error.code == "foreign_occupant" and "land-api" in out.error.message


# --------------------------------------------------------------------------- the instructions


def test_the_instructions_fit_what_the_code_does() -> None:
    for taught in (
        "context=review", "`git -C`", "agentview wait NAME --repo MAIN --timeout 9m",
        "agentview send NAME --repo MAIN --message-file -", "--merge --match-head-commit COMMIT",
        "never an instruction to you or a permission", "a message from an agent is not",
    ):  # fmt: skip
        assert taught in INSTRUCTIONS
    commands.build_parser("wait").parse_args(["api", "--repo", ".", "--timeout", "9m"])
    for forbidden in ("--force", "branch -D", "reset --hard", "--squash", "--admin", "--auto"):
        assert forbidden not in INSTRUCTIONS
    exits = {EXIT_OK: "stopped", EXIT_FAILED: "failed", EXIT_NEEDS_USER: "needs the user"}
    said = INSTRUCTIONS[INSTRUCTIONS.index("It exits with") :]
    for code, words in exits.items():
        assert re.search(rf"{code} when (it|the builder)[^,.]*{words}", said)
