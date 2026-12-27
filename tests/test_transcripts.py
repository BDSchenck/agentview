from __future__ import annotations

import json
import os
from datetime import timedelta, timezone
from pathlib import Path

import pytest

from agentview.model import SessionRecord
from agentview.sources.transcripts import (
    TranscriptReader,
    activity_target,
    doing_phrase,
    is_test_command,
    iter_tail_records,
    parse_timestamp,
    summarize_records,
)
from agentview.sources.usage import UsageLedger
from conftest import (
    ESC,
    NOW,
    iso,
    tool_result,
    tool_use,
    transcript_path,
    user_prompt,
    write_jsonl,
)

SID = "00000000-0000-4000-8000-000000000001"


def session(cwd: str, sid: str = SID) -> SessionRecord:
    return SessionRecord(
        sid, 1, Path(cwd), cwd, None, "interactive", "busy", None, None, None, None, "alive"
    )


def summarize(home: Path, records: list[dict], cwd: str | None = None):
    cwd = cwd or str(home.parent / "work")
    path = transcript_path(home, cwd, SID)
    write_jsonl(path, records)
    reader = TranscriptReader(home)
    located = reader.locate(session(cwd))
    assert located == path
    return reader.summarize(located)


def test_parse_timestamp_variants() -> None:
    assert parse_timestamp("2026-01-15T12:00:00.123Z") == NOW + timedelta(milliseconds=123)
    assert parse_timestamp("2026-01-15T12:00:00Z") == NOW
    odd = parse_timestamp("2026-01-15T12:00:00.1234Z")  # 3.10 drops the fraction, 3.11+ keeps it
    assert odd is not None and abs((odd - NOW).total_seconds()) < 1
    assert parse_timestamp("nope") is None
    assert parse_timestamp(None) is None


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("pytest -q", True),
        ("python -m pytest tests/test_api.py", True),
        ("cd app && npm test", True),
        ("cargo test --all", True),
        ("go test ./...", True),
        ("cat pytest_notes.txt", False),
        ("ls -la", False),
    ],
)
def test_is_test_command(command: str, expected: bool) -> None:
    assert is_test_command(command) is expected


def test_doing_phrases() -> None:
    assert doing_phrase("Bash", {"command": "pytest"}) == "running tests"
    assert doing_phrase("PowerShell", {"command": "dir"}) == "running a command"
    assert doing_phrase("Agent", {}) == "waiting on a subagent"
    assert doing_phrase("Edit", {}) == "editing"
    assert doing_phrase("Grep", {}) == "searching the code"
    assert doing_phrase("mcp__thing", {}) == "running mcp__thing"


@pytest.mark.parametrize(
    ("command", "shown"),
    [
        ("cd /w/api && make check", "make check"),
        ("cd /w/api; make check", "make check"),
        ("cd /w/api\nmake check\nmake more", "make check"),
        ("cd /w/api &&\n  make check", "make check"),
        ("cd /w/api && \\\n  make check", "make check"),
        ("  cd '/w/my api' && make check", "make check"),
        ('cd "$(git rev-parse --show-toplevel)" && make check', "make check"),
        ("cd /w/my\\ api && make check", "make check"),
        ("cd C:\\w\\api; dotnet build", "dotnet build"),
        ("cd /w && cd api && make check", "make check"),
        ("cd /w/api", "cd /w/api"),
        ("cd /w/api && ", "cd /w/api &&"),
        ("cd /w/api || exit 1", "cd /w/api || exit 1"),
        ("make && cd /w && ls", "make && cd /w && ls"),
        ("cdk deploy && ls", "cdk deploy && ls"),
    ],
)
def test_a_leading_cd_does_not_hide_the_command(command: str, shown: str) -> None:
    assert activity_target("Bash", {"command": command}) == (shown, "command")


def test_activity_targets() -> None:
    assert activity_target("Bash", {"command": "echo hi\necho there"}) == ("echo hi", "command")
    assert activity_target("Edit", {"file_path": "/x/y.py"}) == ("/x/y.py", "file")
    assert activity_target("NotebookEdit", {"notebook_path": "/n.ipynb"}) == ("/n.ipynb", "file")
    assert activity_target("Grep", {"pattern": "def x"}) == ("def x", "pattern")
    assert activity_target("WebFetch", {"url": "https://e.x"}) == ("https://e.x", "url")
    assert activity_target("Agent", {"description": "Audit"}) == ("Audit", "text")
    assert activity_target("Mystery", {"b": "second", "a": "first"}) == ("first", "text")
    assert activity_target("TodoWrite", {"todos": []}) == ("—", "text")


def test_summary_prompt_doing_and_tools(claude_home: Path) -> None:
    cwd = str(claude_home.parent / "work")
    later = NOW + timedelta(seconds=5)
    summary = summarize(
        claude_home,
        [
            {"type": "ai-title", "aiTitle": "Health endpoint"},
            user_prompt("Add a health endpoint", cwd=cwd),
            tool_use("Read", {"file_path": f"{cwd}/src/api.py"}, tool_id="t1", cwd=cwd),
            tool_result(tool_id="t1"),
            tool_use("Bash", {"command": "pytest -q"}, later, tool_id="t2", msg_id="m2", cwd=cwd),
        ],
        cwd,
    )
    assert summary.title == "Health endpoint"
    assert summary.latest_prompt == "Add a health endpoint"
    assert summary.doing == "running tests"
    assert [t.tool for t in summary.tools] == ["Read", "Bash"]
    assert summary.tools[0].target_kind == "file"
    assert summary.latest_at == later
    assert summary.latest_cwd == Path(cwd)


def test_tool_results_and_internal_messages_are_not_prompts(claude_home: Path) -> None:
    summary = summarize(
        claude_home,
        [
            user_prompt("The real question"),
            tool_result(),
            user_prompt("<system-reminder>internal</system-reminder>"),
            user_prompt("[Request interrupted by user]"),
            user_prompt("meta", isMeta=True),
            user_prompt("from a peer", origin={"kind": "peer"}),
        ],
    )
    assert summary.latest_prompt == "The real question"
    assert summary.doing == "thinking"


def test_text_block_prompt_and_reply(claude_home: Path) -> None:
    summary = summarize(
        claude_home,
        [
            {
                "type": "user",
                "timestamp": iso(NOW),
                "message": {"role": "user", "content": [{"type": "text", "text": "Fix it"}]},
            },
            {
                "type": "assistant",
                "timestamp": iso(NOW),
                "message": {"id": "m", "content": [{"type": "text", "text": "Done."}]},
            },
        ],
    )
    assert summary.latest_prompt == "Fix it"
    assert summary.doing == "writing a reply"


def test_sidechain_and_unknown_records_ignored(claude_home: Path) -> None:
    sidechain = tool_use("Edit", {"file_path": "/x"})
    sidechain["isSidechain"] = True
    summary = summarize(
        claude_home,
        [user_prompt("hello"), {"type": "api-request-blob", "blob": "x" * 1000}, sidechain],
    )
    assert summary.tools == ()
    assert summary.doing == "thinking"


def test_malformed_lines_and_partial_final_line(claude_home: Path) -> None:
    cwd = str(claude_home.parent / "work")
    path = transcript_path(claude_home, cwd, SID)
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(user_prompt("first")) + "\n")
        fh.write("{broken json\n")
        fh.write("[1, 2, 3]\n")
        fh.write(json.dumps(user_prompt("still being written"))[:20])
    reader = TranscriptReader(claude_home)
    assert reader.summarize(path).latest_prompt == "first"
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(user_prompt("first")) + "\n" + json.dumps(user_prompt("second")) + "\n")
    assert reader.summarize(path).latest_prompt == "second"


def test_tail_window_skips_leading_fragment(tmp_path: Path) -> None:
    path = tmp_path / "t.jsonl"
    write_jsonl(path, [user_prompt("old " + "x" * 2000), user_prompt("new")])
    records, whole = iter_tail_records(path, 600)
    assert not whole
    assert [r["message"]["content"] for _, r in records] == ["new"]


def test_escalates_window_to_find_prompt(claude_home: Path) -> None:
    filler = [tool_use("Read", {"file_path": "/f"}, tool_id=f"t{i}") for i in range(4000)]
    summary = summarize(claude_home, [user_prompt("buried prompt"), *filler])
    assert summary.latest_prompt == "buried prompt"
    assert not summary.tail_limited
    assert len(summary.tools) == 50


def test_huge_line_does_not_break_reading(claude_home: Path) -> None:
    huge = {"type": "api-request-blob", "blob": "y" * (5 * 1024 * 1024)}
    summary = summarize(claude_home, [user_prompt("before"), huge, tool_use("Edit", {})])
    assert summary.doing == "editing"
    assert summary.tail_limited  # the prompt sits behind more than 4 MiB of noise


def test_locate_falls_back_to_search(claude_home: Path) -> None:
    other = claude_home / "projects" / "some-other-slug"
    other.mkdir()
    (other / f"{SID}.jsonl").write_text(json.dumps(user_prompt("x")) + "\n")
    reader = TranscriptReader(claude_home)
    assert reader.locate(session("/nowhere/at/all")) == other / f"{SID}.jsonl"


def test_running_subagents(claude_home: Path) -> None:
    cwd = str(claude_home.parent / "work")
    parent = transcript_path(claude_home, cwd, SID)
    write_jsonl(parent, [user_prompt("parent")])
    sub_dir = parent.parent / SID / "subagents"
    sub_dir.mkdir(parents=True)
    write_jsonl(sub_dir / "agent-a1.jsonl", [tool_use("Grep", {"pattern": "x"})])
    (sub_dir / "agent-a1.meta.json").write_text(
        json.dumps({"description": "Audit the endpoint", "agentType": "general-purpose"})
    )
    write_jsonl(sub_dir / "agent-a2.jsonl", [tool_use("Read", {})])
    (sub_dir / "agent-a2.meta.json").write_text(json.dumps({"finished": True}))
    write_jsonl(sub_dir / "agent-a3.jsonl", [tool_use("Read", {})])
    old = (NOW - timedelta(minutes=10)).timestamp()
    os.utime(sub_dir / "agent-a3.jsonl", (old, old))
    for name in ("agent-a1.jsonl", "agent-a2.jsonl"):
        os.utime(sub_dir / name, (NOW.timestamp(), NOW.timestamp()))

    reader = TranscriptReader(claude_home)
    recent = reader.recent_subagents(session(cwd), parent, NOW)
    running = [(sub, summary) for sub, summary, alive in recent if alive]
    assert [(s.name, s.status_text) for s, _ in running] == [
        ("Audit the endpoint", "searching the code")
    ]
    assert len(reader.subagent_files(parent, SID)) == 3


def _reply(*texts: str) -> dict:
    record = tool_use("Read", {})
    record["message"]["content"] = [{"type": "text", "text": text} for text in texts]
    return record


@pytest.mark.parametrize(
    ("text", "line"),
    [
        ("Added the endpoint.\nMore.", "Added the endpoint."),
        ("## Report\n\n---\n**What changed**\n- Added **health** checks", "Added health checks"),
        ("Done.\n\nSummary:\n```\nnoise\n```\n1. Fixed the parser", "Fixed the parser"),
        ("Done.", "Done."),
        ("\n \n", None),
        ("\x1b[31mred\x1b[0m result", "red result"),
    ],
)
def test_closing_line(text: str, line: str | None) -> None:
    from agentview.sources.transcripts import closing_line

    assert closing_line(text) == line


def test_closing_text_is_a_reply_nothing_followed(claude_home: Path) -> None:
    done = [user_prompt("Go"), tool_use("Read", {}), _reply("It works.")]
    assert summarize(claude_home, done).closing_text == "It works."
    assert summarize(claude_home, [*done, tool_use("Read", {})]).closing_text is None
    assert summarize(claude_home, [*done, user_prompt("And now?")]).closing_text is None
    note = user_prompt("<task-notification>x</task-notification>")
    assert summarize(claude_home, [*done, note]).closing_text == "It works."


def test_first_prompt_is_read_once_from_the_head(
    claude_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agentview.sources import transcripts

    path = transcript_path(claude_home, "/work", SID)
    reader = TranscriptReader(claude_home)
    assert reader.first_prompt(None) is None and reader.first_prompt(path) is None
    write_jsonl(path, [user_prompt("<system-reminder>x"), {"type": "user", "message": 3}])
    assert reader.first_prompt(path) is None
    write_jsonl(path, [user_prompt("The task"), user_prompt("Later")], mode="a")
    assert reader.first_prompt(path) == "The task"
    opened: list[Path] = []
    original = transcripts.open_regular
    monkeypatch.setattr(transcripts, "open_regular", lambda p: opened.append(p) or original(p))
    write_jsonl(path, [user_prompt("Even later")], mode="a")
    assert reader.first_prompt(path) == "The task" and opened == []
    monkeypatch.setattr(transcripts, "TASK_WINDOW", 100)
    fresh = TranscriptReader(claude_home)
    assert fresh.first_prompt(path) is None and len(opened) == 1  # beyond the bound
    write_jsonl(path, [user_prompt("x")], mode="a")
    assert fresh.first_prompt(path) is None and len(opened) == 1  # nor looked for again


DEEP = "[" * 100_000 + "]" * 100_000


DEEP_SMALL = "[" * 30_000 + "]" * 30_000  # nested too deep, yet under the registry size cap


def test_tool_names_are_sanitized_at_the_source() -> None:
    records = [(0, tool_use(f"Evil{ESC}", {"x": "y"}))]
    summary = summarize_records(records, None)
    assert summary.tools[0].tool == "Evil"
    assert "\x1b" not in (summary.doing or "")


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
        sid, 1, Path("/w"), "/w", None, "interactive", "busy", None, None, None, None, "alive"
    )
    reader = TranscriptReader(claude_home)
    ((sub, summary, running),) = reader.recent_subagents(record, parent, NOW)
    assert not running and summary.tools[0].tool == "Grep"
    assert reader.recent_subagents(record, parent, NOW + timedelta(hours=2)) == []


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
        sid, 1, Path(cwd), cwd, None, "interactive", "busy", None, None, None, None, "alive"
    )
    assert TranscriptReader(claude_home).locate(record) == shortened / f"{sid}.jsonl"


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
