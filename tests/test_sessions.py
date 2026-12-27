from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from agentview.sources.sessions import SessionReader, parse_registry_entry, pid_liveness
from agentview.sources.transcripts import parse_timestamp
from conftest import NOW, ms, write_session


def always(value):
    return lambda pid: value


def test_reads_valid_entry(claude_home: Path) -> None:
    write_session(claude_home, "123.json", name="api", waitingFor="Approve?", status="waiting")
    records, notices = SessionReader(claude_home, liveness=always("alive")).read()
    assert notices == ()
    (record,) = records
    assert record.name == "api"
    assert record.raw_status == "waiting"
    assert record.waiting_for == "Approve?"
    assert record.kind == "interactive"
    assert record.updated_at == NOW


def test_missing_registry_is_empty(tmp_path: Path) -> None:
    assert SessionReader(tmp_path / "nope").read() == ((), ())


def test_ignores_key_files_and_reports_bad_json(claude_home: Path) -> None:
    write_session(claude_home, "1.json")
    (claude_home / "sessions" / "1.abc.key").write_text("secret")
    (claude_home / "sessions" / "2.json").write_text("{not json")
    (claude_home / "sessions" / "3.json").write_text('{"sessionId": "x", "pid": true, "cwd": "/"}')
    records, notices = SessionReader(claude_home, liveness=always("alive")).read()
    assert len(records) == 1
    assert notices == ("skipped 2 unreadable session file(s)",)


def test_oversized_file_skipped(claude_home: Path) -> None:
    (claude_home / "sessions" / "big.json").write_text(" " * (70 * 1024))
    records, notices = SessionReader(claude_home).read()
    assert records == ()
    assert notices


def test_arbitrary_filenames_accepted(claude_home: Path) -> None:
    write_session(claude_home, "demo-api.json")
    records, _ = SessionReader(claude_home, liveness=always("alive")).read()
    assert len(records) == 1


def test_duplicate_session_prefers_alive_then_newest(claude_home: Path) -> None:
    write_session(claude_home, "a.json", pid=111, updatedAt=ms(NOW) - 5000)
    write_session(claude_home, "b.json", pid=222, updatedAt=ms(NOW))
    liveness = {111: "alive", 222: "dead"}
    records, _ = SessionReader(claude_home, liveness=lambda pid: liveness[pid]).read()
    assert [r.pid for r in records] == [111]

    liveness[111] = "dead"
    records, _ = SessionReader(claude_home, liveness=lambda pid: liveness[pid]).read()
    assert [r.pid for r in records] == [222]


def test_parse_rejects_relative_cwd() -> None:
    entry = {"sessionId": "s", "pid": 5, "cwd": "relative/path"}
    assert parse_registry_entry(entry, always("alive")) is None


def test_current_process_is_alive() -> None:
    assert pid_liveness(os.getpid()) == "alive"


def test_exited_process_is_dead() -> None:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    assert pid_liveness(proc.pid) == "dead"


@pytest.mark.skipif(sys.platform != "linux", reason="start times are compared on Linux only")
def test_a_reused_pid_is_not_the_old_session() -> None:
    stat = Path("/proc/self/stat").read_text(encoding="utf-8")
    started = stat.rpartition(")")[2].split()[19]
    entry = {"pid": os.getpid(), "sessionId": "s", "cwd": "/w"}
    for recorded, expected in (
        (started, "alive"),
        (str(int(started) + 1), "dead"),
        (None, "alive"),
    ):
        record = parse_registry_entry({**entry, "procStart": recorded}, pid_liveness)
        assert record is not None and record.liveness == expected


def alive(_pid: int) -> str:
    return "alive"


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
