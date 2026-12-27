from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from agentview.sources.sessions import SessionReader, parse_registry_entry, pid_liveness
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
