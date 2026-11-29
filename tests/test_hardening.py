"""Hostile and unusual input: escape sequences, malformed files, odd paths and shutdown races."""

from __future__ import annotations

import io
import json
import os
import subprocess
import threading
from dataclasses import replace
from datetime import date, timedelta, timezone
from pathlib import Path

import pytest
from rich.console import Console

from agentview import manager
from agentview.cli import _LiveDemo
from agentview.demo import DemoWorld
from agentview.model import Activity, Agent, Repo, Snapshot, Today, Worktree
from agentview.render import render_snapshot
from agentview.sources.git import GitReader, git_environment
from agentview.sources.sessions import parse_registry_entry, pid_liveness
from agentview.sources.transcripts import (
    TranscriptReader,
    parse_timestamp,
    summarize_records,
)
from agentview.sources.usage import UsageLedger
from conftest import NOW, commit_file, git, init_repo, tool_use, transcript_path, write_jsonl

ESC = "\x1b[2J\x1b]0;pwned\x07"
DEEP = "[" * 100_000 + "]" * 100_000
DEEP_SMALL = "[" * 30_000 + "]" * 30_000  # nested too deep, yet under the registry size cap


def alive(_pid: int) -> str:
    return "alive"


# --------------------------------------------------------------------------- terminal safety


def hostile_snapshot() -> Snapshot:
    wt = Worktree(
        id="/r/x",
        repo_id="/r/.git",
        path=Path("/r/x"),
        label=f"wt{ESC}",
        branch=f"feat{ESC}",
        head_sha="abcdef1234567",
        is_main=False,
        is_bare=False,
        is_detached=False,
        is_prunable=False,
        ahead=1,
        behind=0,
        added=1,
        deleted=0,
        changed=0,
        untracked=0,
        last_commit_at=NOW,
        agent_ids=("a",),
        shared=False,
        stale=False,
    )
    agent = Agent(
        id="a",
        pid=1,
        name=f"name{ESC}",
        color="blue",
        kind="interactive",
        liveness="alive",
        status="busy",
        status_text=f"running Evil{ESC}",
        status_since=NOW,
        waiting_for=None,
        cwd=Path(f"/elsewhere/dir{ESC}"),
        repo_id=None,
        worktree_id=None,
        latest_prompt=None,
        latest_prompt_at=None,
        last_activity_at=NOW,
        started_at=NOW,
        subagents=(),
    )
    activity = (
        Activity(
            "1", "a", None, NOW, "n", "blue", f"Tool{ESC}", f"/f{ESC}", "file", None, None, None
        ),
        Activity(
            "2", "a", None, NOW, "n", "blue", "Read", "/r/x/f", "file", "/r/.git", "/r/x", f"f{ESC}"
        ),
    )
    repo = Repo("/r/.git", Path("/r"), f"repo{ESC}", "#60a5fa", f"main{ESC}", (wt,))
    return Snapshot(
        1, NOW, False, (agent,), activity, (repo,), Today(date(2026, 1, 15), 1, 0, 0, 0), (ESC,)
    )


@pytest.mark.parametrize("width", [110, 70, 50])
def test_no_escape_sequence_reaches_the_terminal(width: int) -> None:
    # color_system=None: any ESC in the output could only have come from the data.
    console = Console(width=width, record=True, file=io.StringIO(), color_system=None)
    console.print(render_snapshot(hostile_snapshot(), width=width))
    out = console.export_text()
    assert "\x1b" not in out and "\x07" not in out
    assert "pwned" not in out  # the whole OSC sequence goes, payload included
    assert "name" in out and "repo" in out  # the surrounding text survives


def test_tool_names_are_sanitized_at_the_source() -> None:
    records = [(0, tool_use(f"Evil{ESC}", {"x": "y"}))]
    summary = summarize_records(records, None)
    assert summary.tools[0].tool == "Evil"
    assert "\x1b" not in (summary.doing or "")


# --------------------------------------------------------------------------- malformed input


def test_malformed_records_are_skipped(tmp_path: Path) -> None:
    records = [
        (0, {"type": [], "message": {}}),
        (1, {"type": {"a": 1}}),
        (2, tool_use("Read", {"file_path": "/x"})),
    ]
    assert [t.tool for t in summarize_records(records, None).tools] == ["Read"]


def test_deeply_nested_json_is_skipped(claude_home: Path) -> None:
    sid = "00000000-0000-4000-8000-000000000001"
    path = transcript_path(claude_home, "/w", sid)
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write(DEEP + "\n")
        fh.write(json.dumps(tool_use("Read", {})) + "\n")
    assert [t.tool for t in TranscriptReader(claude_home).summarize(path).tools] == ["Read"]
    assert UsageLedger(local_tz=timezone.utc).update([path], NOW).tool_calls == 1
    (claude_home / "sessions" / "deep.json").write_text(DEEP_SMALL, encoding="utf-8")
    from agentview.sources.sessions import SessionReader

    records, notices = SessionReader(claude_home).read()
    assert records == () and notices == ("skipped 1 unreadable session file(s)",)


def test_out_of_range_values() -> None:
    base = {"sessionId": "abc", "cwd": str(Path.cwd())}
    assert parse_registry_entry({**base, "pid": 2**40}, alive) is None
    assert pid_liveness(2**40) == "dead"
    assert parse_timestamp("0001-01-01T00:00:00+05:00") is None


@pytest.mark.parametrize("sid", ["../escape", "/tmp/other", "a/b", "*", "x?", "[x]", "", "a" * 200])
def test_unsafe_session_ids_are_rejected(sid: str) -> None:
    entry = {"sessionId": sid, "pid": 1, "cwd": str(Path.cwd())}
    assert parse_registry_entry(entry, alive) is None


def test_uuid_session_ids_are_accepted() -> None:
    entry = {"sessionId": "0f1e2d3c-0000-4000-8000-000000000001", "pid": 1, "cwd": str(Path.cwd())}
    assert parse_registry_entry(entry, alive) is not None


# --------------------------------------------------------------------------- usage ledger


def test_replaced_transcript_is_reread(tmp_path: Path) -> None:
    path = tmp_path / "a.jsonl"
    write_jsonl(path, [tool_use("Read", {}, tool_id="t1", msg_id="m1")])
    ledger = UsageLedger(local_tz=timezone.utc)
    assert ledger.update([path], NOW).tool_calls == 1
    replacement = tmp_path / "b.jsonl"  # same size, different content, new file
    write_jsonl(replacement, [tool_use("Read", {}, tool_id="t2", msg_id="m2")])
    os.replace(replacement, path)
    totals = ledger.update([path], NOW)
    assert totals.tool_calls == 1
    assert ledger._streams[path].tool_ids == {"t2"}


def test_oversized_line_is_skipped_across_refreshes(tmp_path: Path) -> None:
    path = tmp_path / "a.jsonl"
    ledger = UsageLedger(local_tz=timezone.utc)
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write('{"type":"assistant","pad":"' + "z" * (2 * 1024 * 1024))
    assert ledger.update([path], NOW).tool_calls == 0
    # The rest of the same oversized line looks like a record on its own; it must not count.
    with path.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(tool_use("Read", {}, tool_id="bad")) + "\n")
        fh.write(json.dumps(tool_use("Read", {}, tool_id="good")) + "\n")
    ledger.update([path], NOW)
    assert ledger._streams[path].tool_ids == {"good"}


# --------------------------------------------------------------------------- git


def test_git_environment_drops_inherited_git_variables() -> None:
    env = git_environment(
        {
            "PATH": "/bin",
            "GIT_TRACE": "/tmp/trace",
            "GIT_OBJECT_DIRECTORY": "/tmp/objects",
            "GIT_CONFIG_PARAMETERS": "'core.pager'='evil'",
            "GIT_DIR": "/elsewhere",
        }
    )
    assert env["PATH"] == "/bin"
    assert not {"GIT_TRACE", "GIT_OBJECT_DIRECTORY", "GIT_CONFIG_PARAMETERS", "GIT_DIR"} & set(env)
    assert env["GIT_NO_LAZY_FETCH"] == "1" and env["GIT_TERMINAL_PROMPT"] == "0"


def test_inherited_trace_file_is_not_written(
    tmp_path: Path, git_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = init_repo(tmp_path / "r")
    trace = tmp_path / "trace.log"
    monkeypatch.setenv("GIT_TRACE", str(trace))
    GitReader().collect([repo], [], refresh_all=True)
    assert not trace.exists()


def test_head_is_fresh_after_a_commit(tmp_path: Path, git_env: None) -> None:
    repo = init_repo(tmp_path / "r")
    reader = GitReader(monotonic=lambda: 0.0)  # a frozen clock: every cache is still "fresh"
    (state,), _ = reader.collect([repo], [], refresh_all=True)
    first = state.worktrees[0].facts.head
    new_head = commit_file(repo, "a.txt", "a\n", "second")
    (state,), _ = reader.collect([repo], [], refresh_all=True)
    assert first and state.worktrees[0].facts.head == new_head != first


def test_unborn_branch_gets_measured_after_its_first_commit(tmp_path: Path, git_env: None) -> None:
    repo = tmp_path / "empty"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    reader = GitReader(monotonic=lambda: 0.0)
    (state,), _ = reader.collect([repo], [], refresh_all=True)
    assert state.worktrees[0].facts.head is None
    commit_file(repo, "a.txt", "a\n", "first")
    (state,), _ = reader.collect([repo], [], refresh_all=True)
    facts = state.worktrees[0].facts
    assert facts.head is not None and (facts.ahead, facts.behind) == (0, 0)


# --------------------------------------------------------------------------- subagents


def test_finished_subagents_are_recent_but_not_running(claude_home: Path) -> None:
    sid = "00000000-0000-4000-8000-000000000001"
    parent = transcript_path(claude_home, "/w", sid)
    write_jsonl(parent, [])
    sub_dir = parent.parent / sid / "subagents"
    sub_dir.mkdir(parents=True)
    write_jsonl(sub_dir / "agent-a1.jsonl", [tool_use("Grep", {"pattern": "x"})])
    (sub_dir / "agent-a1.meta.json").write_text(json.dumps({"finished": True}))
    os.utime(sub_dir / "agent-a1.jsonl", (NOW.timestamp(), NOW.timestamp()))
    from agentview.model import SessionRecord

    record = SessionRecord(
        sid, 1, Path("/w"), "/w", None, "interactive", "busy", None, None, None, None, None, "alive"
    )
    reader = TranscriptReader(claude_home)
    ((sub, summary, running),) = reader.recent_subagents(record, parent, NOW)
    assert not running and summary.tools[0].tool == "Grep"
    assert reader.running_subagents(record, parent, NOW) == []
    assert reader.recent_subagents(record, parent, NOW + timedelta(hours=2)) == []


# --------------------------------------------------------------------------- manager


def test_batch_files_never_get_interpretable_arguments() -> None:
    brief = "--append-system-prompt-file"
    assert manager.batch_file_unsafe(["C:/npm/claude.cmd", brief, "C:/a&b/x.md"])
    assert manager.batch_file_unsafe(["C:/npm/CLAUDE.BAT", brief, "C:/100%/x.md"])
    assert not manager.batch_file_unsafe(["C:/npm/claude.cmd", brief, "C:/Program Files/x.md"])
    assert not manager.batch_file_unsafe(["C:/bin/claude.exe", brief, "C:/a&b/x.md"])


def test_launch_refuses_an_unsafe_batch_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys
) -> None:
    monkeypatch.setattr(manager.shutil, "which", lambda name: "C:/npm/claude.cmd")
    monkeypatch.setattr(manager, "batch_file_unsafe", lambda command: True)
    monkeypatch.setattr(subprocess, "Popen", lambda command: pytest.fail("must not start claude"))
    code = manager.launch(
        roots=[], interval=1.0, include_all=False, no_split=True, env={}, cwd=tmp_path
    )
    assert code == manager.EXIT_UNAVAILABLE
    assert "batch file" in capsys.readouterr().err


def test_display_command_quotes_for_the_shell() -> None:
    posix = manager.display_command(["agentview", "--root", "/tmp/a;b $(x)"], windows=False)
    assert posix == "agentview --root '/tmp/a;b $(x)'"
    windows = manager.display_command(
        ["agentview", "--root", "C:\\it's here", "--root", "C:\\plain"], windows=True
    )
    assert windows == "agentview --root 'C:\\it''s here' --root C:\\plain"
    assert (
        manager.display_command(["C:\\a b\\x.exe", "-v"], windows=True) == "& 'C:\\a b\\x.exe' -v"
    )


def test_windows_terminal_escapes_the_directory_too(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(manager.shutil, "which", lambda name: f"C:/bin/{name}.exe")
    odd = tmp_path / "work;new-tab"
    _, commands = manager.split_commands({"WT_SESSION": "x"}, odd, ["py"])
    directory = commands[0][commands[0].index("-d") + 1]
    assert directory.endswith("work\\;new-tab")


@pytest.mark.parametrize("value", ["nan", "inf", "-1", "0.1"])
def test_manager_rejects_bad_intervals(value: str) -> None:
    with pytest.raises(SystemExit):
        manager.build_parser().parse_args(["--interval", value])


# --------------------------------------------------------------------------- demo lifecycle


def test_failed_demo_build_cleans_up(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def explode(self: DemoWorld) -> None:
        raise RuntimeError("git broke")

    monkeypatch.setattr(DemoWorld, "_build_repos", explode)
    with pytest.raises(RuntimeError), DemoWorld(parent_dir=tmp_path):
        pass
    assert list(tmp_path.iterdir()) == []


def test_live_demo_close_stops_the_timeline() -> None:
    class FakeWorld:
        now = NOW

        def __init__(self) -> None:
            self.steps = 0
            self.stepped = threading.Event()

        def advance_to(self, seconds: float) -> None:
            self.steps += 1
            self.stepped.set()

        def restart(self) -> None:
            self.steps += 1

    world = FakeWorld()
    demo = _LiveDemo(world, lambda: None)  # type: ignore[arg-type]
    assert world.stepped.wait(5)
    demo.close()
    assert not demo.thread.is_alive()
    steps = world.steps
    with pytest.raises(RuntimeError):
        demo.snapshot()
    assert world.steps == steps


# --------------------------------------------------------------------------- height fitting


def _lines(snapshot: Snapshot, width: int, height: int) -> list[str]:
    console = Console(width=width, record=True, file=io.StringIO(), color_system=None)
    console.print(render_snapshot(snapshot, width=width, height=height, watch=True))
    return console.export_text().rstrip("\n").splitlines()


def _busy_snapshot(notices: tuple[str, ...] = ()) -> Snapshot:
    base = hostile_snapshot()
    template = base.repos[0].worktrees[0]
    worktrees = tuple(replace(template, id=f"/r/w{i}", label=f"w{i}") for i in range(12))
    repo = Repo("/r/.git", Path("/r"), "big", "#60a5fa", "main", worktrees)
    agents = tuple(replace(base.agents[0], id=f"a{i}") for i in range(10))
    return replace(base, agents=agents, activity=base.activity * 10, repos=(repo,), notices=notices)


EMPTY = Snapshot(1, NOW, False, (), (), (), Today(date(2026, 1, 15), 0, 0, 0, 0), ())


@pytest.mark.parametrize("height", range(12, 41))
@pytest.mark.parametrize(
    "snap",
    [EMPTY, replace(EMPTY, notices=("n",)), _busy_snapshot(), _busy_snapshot(("n",))],
    ids=["empty", "empty-notice", "busy", "busy-notice"],
)
def test_output_never_exceeds_the_height(snap: Snapshot, height: int) -> None:
    lines = _lines(snap, 100, height)
    assert len(lines) <= height
    assert not any("… 0 more" in line for line in lines)


# --------------------------------------------------------------------------- round two


def test_subagent_files_count_their_sidechain_records(claude_home: Path) -> None:
    sid = "00000000-0000-4000-8000-000000000001"
    parent = transcript_path(claude_home, "/w", sid)
    side = tool_use("Grep", {"pattern": "x"}, tool_id="side", msg_id="side")
    side["isSidechain"] = True
    write_jsonl(parent, [side])  # in the parent, a sidechain record is not the session's own
    child = parent.parent / sid / "subagents" / "agent-a1.jsonl"
    sub_cwd = claude_home.parent / "sub"
    child.parent.mkdir(parents=True)
    record = tool_use("Grep", {"pattern": "y"}, tool_id="child", msg_id="child", cwd=str(sub_cwd))
    record["isSidechain"] = True  # as Claude Code writes every record of a subagent file
    write_jsonl(child, [record])
    reader = TranscriptReader(claude_home)
    assert reader.summarize(parent).tools == ()
    summary = reader.summarize(child)
    assert [t.tool for t in summary.tools] == ["Grep"]
    assert summary.doing == "searching the code" and summary.latest_cwd == sub_cwd
    ledger = UsageLedger(local_tz=timezone.utc)
    ledger.update([parent, child], NOW)
    assert ledger._streams[parent].tool_ids == set()
    assert ledger._streams[child].tool_ids == {"child"}


def test_branch_switch_shows_up_before_the_listing_expires(tmp_path: Path, git_env: None) -> None:
    from agentview.sources.git import DISCOVERY_TTL, FACTS_TTL

    repo = init_repo(tmp_path / "r")
    clock = [0.0]
    reader = GitReader(monotonic=lambda: clock[0])
    (state,), _ = reader.collect([repo], [], refresh_all=False)
    assert state.worktrees[0].facts.branch == "main"
    git(repo, "switch", "-q", "-c", "feature")
    commit_file(repo, "f.txt", "f\n", "feature work")
    clock[0] = (FACTS_TTL + DISCOVERY_TTL) / 2  # facts expired, worktree listing still cached
    (state,), _ = reader.collect([repo], [], refresh_all=False)
    facts = state.worktrees[0].facts
    assert state.worktrees[0].entry.branch == "main"  # the cached listing is stale...
    assert facts.identity and facts.branch == "feature"  # ...but the measurement is not
    git(repo, "switch", "-q", "--orphan", "fresh")
    clock[0] += FACTS_TTL
    (state,), _ = reader.collect([repo], [], refresh_all=False)
    facts = state.worktrees[0].facts
    assert (facts.identity, facts.head, facts.branch) == (True, None, "fresh")


def test_unrepresentable_dates_do_not_crash(tmp_path: Path) -> None:
    from agentview.sources.git import _from_epoch

    assert _from_epoch("9" * 30) is None and _from_epoch(None) is None
    path = tmp_path / "a.jsonl"
    ancient = tool_use("Read", {}, tool_id="old")
    ancient["timestamp"] = "0001-01-01T00:00:00Z"
    write_jsonl(path, [ancient, tool_use("Read", {}, tool_id="new")])
    west = timezone(timedelta(hours=-5))  # year 1 UTC is year 0 here: unrepresentable
    ledger = UsageLedger(local_tz=west)
    ledger.update([path], NOW)
    assert ledger._streams[path].tool_ids == {"new"}


def test_huge_token_counts_render() -> None:
    from agentview.render import format_count

    assert format_count(10**400).endswith("m")
    assert [format_count(v) for v in (999, 1_000, 44_100, 999_949, 2_500_000)] == [
        "999",
        "1k",
        "44.1k",
        "999.9k",
        "2.5m",
    ]


def test_unpaired_surrogates_are_safe(claude_home: Path, capsys) -> None:
    from agentview.cli import _print_json
    from agentview.paths import sanitize_display

    assert sanitize_display("a\ud800b") == "a\ufffdb"
    snap = replace(hostile_snapshot(), notices=("lone \ud800 surrogate",))
    _print_json(snap)
    out = capsys.readouterr().out
    assert json.loads(out)["notices"] == ["lone \ud800 surrogate"]
    assert out.isascii()


def test_relative_targets_keep_unusual_names(tmp_path: Path) -> None:
    from agentview.snapshot import _relative

    base = tmp_path / "wt"
    assert _relative(base / "..notes" / "a.md", base) == "..notes/a.md"
    assert _relative(tmp_path / "other" / "a.md", base) is None
    if os.name != "nt":
        assert _relative(base / r"a\b.py", base) == r"a\b.py"  # a backslash in a name


def test_batch_file_path_itself_is_checked() -> None:
    assert manager.batch_file_unsafe(["C:/tools/%BIN%/claude.cmd", "-n", "agentmanager"])


# --------------------------------------------------------------------------- round three


def test_unprobeable_exact_path_falls_back_to_search(
    claude_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import errno

    from agentview.model import SessionRecord

    sid = "00000000-0000-4000-8000-000000000001"
    shortened = claude_home / "projects" / "shortened-slug"
    shortened.mkdir()
    (shortened / f"{sid}.jsonl").write_text(json.dumps(tool_use("Read", {})) + "\n")
    original = Path.is_file

    def is_file(self: Path) -> bool:
        if "very-long" in str(self):
            raise OSError(errno.ENAMETOOLONG, "File name too long")
        return original(self)

    monkeypatch.setattr(Path, "is_file", is_file)
    cwd = str(claude_home.parent / "very-long")
    record = SessionRecord(
        sid, 1, Path(cwd), cwd, None, "interactive", "busy", None, None, None, None, None, "alive"
    )
    assert TranscriptReader(claude_home).locate(record) == shortened / f"{sid}.jsonl"


def test_unreadable_discovery_candidate_is_skipped(
    tmp_path: Path, git_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = init_repo(tmp_path / "good")
    (tmp_path / "locked").mkdir()
    original = Path.is_dir

    def is_dir(self: Path) -> bool:
        if self.name == "locked":
            raise PermissionError("denied")
        return original(self)

    monkeypatch.setattr(Path, "is_dir", is_dir)
    repos, notices = GitReader().collect([tmp_path / "locked"], [tmp_path], refresh_all=True)
    assert [r.path.name for r in repos] == [repo.name] and notices == ()


def test_two_sessions_that_share_a_job_id_cannot_be_attached_to(claude_home: Path) -> None:
    from agentview.sources.sessions import SessionReader
    from conftest import write_session

    first = "aaaaaaaa-0000-4000-8000-000000000001"
    second = "aaaaaaaa-0000-4000-8000-000000000002"
    third = "bbbbbbbb-0000-4000-8000-000000000003"
    for number, sid in enumerate((first, second, third)):
        write_session(claude_home, f"{number}.json", sessionId=sid, kind="bg", jobId=sid[:8])
    records, _ = SessionReader(claude_home).read()
    assert {r.session_id: r.job_id for r in records} == {
        first: None,
        second: None,
        third: third[:8],
    }


@pytest.mark.skipif(os.name == "nt", reason="needs symbolic links and pipes")
def test_links_and_pipes_are_never_read_as_session_files(tmp_path: Path) -> None:
    from agentview.sources.sessions import SessionReader
    from agentview.sources.transcripts import (
        TranscriptReader,
        open_regular,
        read_meta,
        session_evidence,
    )

    real = tmp_path / "real.jsonl"
    real.write_text("{}")
    (tmp_path / "link.jsonl").symlink_to(real)
    os.mkfifo(tmp_path / "pipe.jsonl")
    for name in ("link.jsonl", "pipe.jsonl"):
        with pytest.raises(OSError):
            open_regular(tmp_path / name)  # returns at once: never waits for a writer
        assert read_meta(tmp_path / name) == {}
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "agent-a.jsonl").write_text("{}")
    session = tmp_path / "home" / "projects" / "p" / "sid"
    session.mkdir(parents=True)
    (session / "subagents").symlink_to(outside)
    reader = TranscriptReader(tmp_path / "home")
    assert reader.subagent_files(session, "sid") == []
    folders, complete = reader.project_folders()
    assert complete and session_evidence(folders, "sid") == ([], [], False)  # and close is told
    with pytest.raises(OSError):  # a path found before the folder was replaced by a link
        open_regular(session / "subagents" / "agent-a.jsonl")
    sessions = tmp_path / "home" / "sessions"
    sessions.mkdir()
    os.mkfifo(sessions / "pipe.json")
    (sessions / "link.json").symlink_to(real)
    records, notices = SessionReader(tmp_path / "home").read()
    assert records == () and notices == ("skipped 2 unreadable session file(s)",)


def test_the_manager_pane_strips_escapes_everywhere() -> None:
    from agentview.demo.manager_pane import Conversation, Entry, pane_lines

    evil = "x\x1b[31my\x07"
    question = Entry("tool", evil, tool="AskUserQuestion", header=evil, options=((evil, evil),))
    entries = (
        Entry("prompt", evil),
        Entry("reply", evil),
        Entry("tool", evil, tool="Bash"),
        question,
    )
    pane = pane_lines(
        Conversation(entries, True, evil, session=evil, cwd=evil, repo=evil, branch=evil), 77, 80
    )
    text = "\n".join(line.plain for line in pane)
    assert "\x1b" not in text and "\x07" not in text and "xy" in text


def test_the_manager_prints_no_escapes(capsys, monkeypatch: pytest.MonkeyPatch) -> None:
    from agentview import manager

    manager._open_view([Path("/code/\x1b[31mred")], 1.0, False, True, {}, Path("/code"))
    monkeypatch.setattr(manager.shutil, "which", lambda name: "/x\x1b[31m&/claude.cmd")
    manager.launch(
        roots=(), interval=1.0, include_all=False, no_split=True, env={}, cwd=Path("/code")
    )
    out, err = capsys.readouterr()
    assert "red" in out and "claude.cmd" in err and "\x1b" not in out + err


def test_the_latest_folder_is_certain_only_when_nothing_newer_was_skipped(tmp_path: Path) -> None:
    from agentview.sources.transcripts import MAX_LINE_BYTES, TAIL_WINDOWS, latest_cwd

    path = tmp_path / "s.jsonl"
    here = json.dumps({"type": "user", "cwd": str(tmp_path)}) + "\n"
    path.write_text(here + json.dumps({"type": "summary"}) + "\n")
    assert latest_cwd(path) == (tmp_path, True)
    path.write_text("")
    assert latest_cwd(path) == (None, True)  # nothing said: not a doubt
    for newer in ("not json", '{"half": ', "x" * (MAX_LINE_BYTES + 1), '{"cwd": "relative"}'):
        path.write_text(here + newer)
        assert latest_cwd(path) == (None, False), newer[:20]
    filler = json.dumps({"type": "user", "x": "x" * 500_000}) + "\n"
    path.write_text(here + filler * (TAIL_WINDOWS[-1] // 500_000 + 1))
    assert latest_cwd(path) == (None, False)  # too far back
    assert latest_cwd(tmp_path / "missing.jsonl") == (None, False)


def test_a_jobs_relative_folder_is_unknown() -> None:
    from agentview.claude import parse_inventory

    row = {"id": "0000000a", "kind": "background", "cwd": "somewhere", "pid": 1}
    assert parse_inventory(json.dumps([row]).encode())[0].cwd is None
