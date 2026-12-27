from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from agentview import cli, history
from agentview.history import Event

HISTORY_FILE = history.history_file  # the real one; conftest replaces it during tests
NOW = datetime(2026, 1, 15, 12, 0, tzinfo=timezone.utc)
EVENT = Event(
    time=NOW,
    command="close",
    result="refused",
    code="unmerged",
    name="api",
    repo="/code/harbor",
    branch="agentview/api",
    base="main",
    session_id="00000001-0000-4000-8000-000000000000",
    job_id="00000001",
    commit="a" * 40,
    completed=(),
)


def test_round_trip_in_a_private_file(history_path: Path) -> None:
    done = replace(EVENT, result="done", code=None, completed=("session_stopped",))
    history.append(history_path, done)
    history.append(history_path, replace(EVENT, time=NOW - timedelta(hours=1)))
    events, skipped = history.read(history_path)
    assert events == [replace(EVENT, time=NOW - timedelta(hours=1)), done] and skipped == 0
    if os.name != "nt":
        assert history_path.stat().st_mode & 0o777 == 0o600
        assert history_path.parent.stat().st_mode & 0o777 == 0o700


def test_one_history_per_claude_home_outside_the_records(tmp_path: Path) -> None:
    one, two = HISTORY_FILE(tmp_path / "a"), HISTORY_FILE(tmp_path / "b")
    assert one != two and one.parent == two.parent == Path.home() / ".agentview" / "history"


def test_corrupt_lines_are_skipped_and_spoil_only_themselves(history_path: Path) -> None:
    history.append(history_path, EVENT)
    good = json.loads(history_path.read_text())
    bad = [
        b"\xff\xfe\x00", b"{", b"[]", b"null", b"[" * 100_000,
        *(json.dumps({**good, **change}).encode() for change in (
            {"time": "yesterday"}, {"time": 5}, {"command": ["close"]}, {"result": "great"},
            {"name": 7}, {"completed": "x"}, {"completed": [1]}, {"schema_version": 2},
        )),
        json.dumps({"schema_version": 1}).encode(),
    ]  # fmt: skip
    with history_path.open("ab") as fh:
        fh.write(b"\n".join(bad) + b'\n{"cut short')
    history.append(history_path, EVENT)
    assert history.read(history_path) == ([EVENT, EVENT], len(bad) + 1)


def test_the_size_is_capped_and_the_previous_file_is_kept(history_path: Path) -> None:
    for minute in range(60):
        event = replace(EVENT, time=NOW + timedelta(minutes=minute))
        history.append(history_path, event, max_bytes=4000)
    files = [p for p in history_path.parent.iterdir() if p.suffix != ".lock"]
    assert len(files) == 2 and all(p.stat().st_size <= 4000 for p in files)
    events, skipped = history.read(history_path)
    assert skipped == 0 and len(events) > 8
    assert events[-1].time == NOW + timedelta(minutes=59)
    gaps = {b.time - a.time for a, b in zip(events, events[1:], strict=False)}
    assert gaps == {timedelta(minutes=1)}  # the newest entries, without holes


def test_without_the_lock_it_still_appends_but_does_not_rotate(
    history_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(history, "LOCK_WAIT", 0.0)
    monkeypatch.setattr(history, "_try_lock", lambda handle: False)
    for _ in range(3):
        history.append(history_path, EVENT, max_bytes=10)
    assert history.read(history_path) == ([EVENT] * 3, 0)
    assert not history_path.with_name(history_path.name + ".1").exists()


def test_concurrent_writers_lose_nothing(history_path: Path) -> None:
    code = (
        "import sys; from pathlib import Path; from dataclasses import replace\n"
        "sys.path.insert(0, sys.argv[1]); import test_history as t\n"
        "for i in range(40): t.history.append(Path(sys.argv[2]), "
        "replace(t.EVENT, name=f'{sys.argv[3]}-{i}'), max_bytes=40_000)\n"
    )
    argv = [sys.executable, "-c", code, str(Path(__file__).parent), str(history_path)]
    writers = [subprocess.Popen([*argv, f"w{n}"]) for n in range(4)]
    assert [w.wait(60) for w in writers] == [0] * 4
    events, skipped = history.read(history_path)  # rotated once: both files hold them all
    assert skipped == 0
    assert {e.name for e in events} == {f"w{n}-{i}" for n in range(4) for i in range(40)}


@pytest.mark.parametrize(
    ("text", "expected"),
    [("30m", timedelta(minutes=30)), ("12h", timedelta(hours=12)), ("2d", timedelta(days=2)),
     ("9999w", timedelta(weeks=9999))],
)  # fmt: skip
def test_since(text: str, expected: timedelta) -> None:
    assert history.parse_since(text) == expected
    datetime.now(timezone.utc) - expected  # never out of range


def test_log_shows_recent_events(history_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    now = datetime.now(timezone.utc)
    old = replace(EVENT, time=now - timedelta(days=3), name="old")
    spawned = replace(
        EVENT, time=now, command="spawn", result="done", code=None, repo="/c/h\x1b[31m"
    )
    for event in (old, spawned, replace(EVENT, time=now)):
        history.append(history_path, event)
    with history_path.open("ab") as fh:
        fh.write(b"junk\n")
    assert cli.main(["log", "--since", "12h"]) == 0
    out, err = capsys.readouterr()
    first, second = out.splitlines()
    assert first.endswith("started: api in h from aaaaaaaaa job 00000001")
    assert second.endswith("close refused: api in harbor (unmerged)")
    assert "1 unreadable" in err
    assert cli.main(["log", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert [e["name"] for e in payload["events"]] == ["old", "api", "api"]
    assert (payload["schema_version"], payload["since"], payload["skipped_lines"]) == (1, None, 1)


def test_an_empty_log_creates_nothing(history_path: Path, capsys) -> None:
    assert cli.main(["log"]) == 0
    assert "No agents were started or closed yet." in capsys.readouterr().out
    assert not history_path.parent.exists()


def test_an_unreadable_log_is_an_error(history_path: Path, capsys) -> None:
    history_path.mkdir(parents=True)
    assert cli.main(["log"]) == 1
    assert "could not read" in capsys.readouterr().err
