"""agentmanager's hooks, run the way Claude Code runs them: a program and its arguments, no shell."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from agentview import manager, notes

SECRET = "the user's own words"


@pytest.fixture
def now(tmp_path: Path) -> Path:
    """now.md in a home directory of its own."""
    (tmp_path / "home" / ".agentview").mkdir(parents=True)
    return tmp_path / "home" / ".agentview" / "now.md"


def _hooks(event: str) -> list[dict]:
    return json.loads(manager.hook_settings(sys.executable))["hooks"][event]


def run_hook(event: str, home: Path, **env: str) -> str:
    [group] = _hooks(event)
    [hook] = group["hooks"]
    started = time.monotonic()
    result = subprocess.run(
        [hook["command"], *hook["args"]],
        cwd=home,
        env={**os.environ, "HOME": str(home), "USERPROFILE": str(home), **env},
        input=b'{"hook_event_name": "x"}',
        capture_output=True,
        timeout=hook["timeout"],
    )
    assert (result.returncode, result.stderr) == (0, b"")
    assert time.monotonic() - started < 1
    return result.stdout.decode("utf-8")


def at_start(now: Path, **env: str) -> str:
    return run_hook("SessionStart", now.parent.parent, **env)


def test_a_start_a_resume_a_clear_and_a_compaction_have_hooks() -> None:
    settings = json.loads(manager.hook_settings(sys.executable))
    assert list(settings) == ["hooks"] and list(settings["hooks"]) == ["SessionStart", "PreCompact"]
    [start] = _hooks("SessionStart")
    assert start["matcher"].split("|") == ["startup", "resume", "clear", "compact"]
    assert ["matcher" in group for group in _hooks("PreCompact")] == [False]  # by hand or not


def test_the_session_gets_one_line_and_its_notes(now: Path) -> None:
    text = "# harbor\n- land api — waits for checks\n"
    now.write_text(text, encoding="utf-8")
    line = "Reconcile before acting; these notes may be stale.\n"
    assert at_start(now) == line + text
    assert at_start(now, LC_ALL="C", PYTHONIOENCODING="ascii") == line + text


def test_without_notes_nothing_is_printed(now: Path) -> None:
    assert at_start(now) == ""
    now.write_text(" \n", encoding="utf-8")
    assert at_start(now) == ""
    now.unlink()
    now.parent.rmdir()
    assert at_start(now) == ""


def _is_one_line_that_says(printed: str, reason: str) -> None:
    assert reason in printed and printed.count("\n") == 1 and printed.endswith("\n")
    for place in ("~/.agentview/briefs/", "agentview --json", "agentview log", "pull requests"):
        assert place in printed
    assert SECRET not in printed and "Reconcile" not in printed


def test_notes_over_six_kib_are_left_out_whole(now: Path) -> None:
    text = SECRET.ljust(6 * 1024, "x")
    now.write_text(text, encoding="utf-8")
    assert at_start(now).endswith(text)
    now.write_text(text + "x", encoding="utf-8")
    _is_one_line_that_says(at_start(now), "over 6 KiB")


def test_notes_that_are_not_text_are_left_out(now: Path) -> None:
    now.write_bytes(SECRET.encode() + b"\xff\n")
    _is_one_line_that_says(at_start(now), "not UTF-8")


def test_something_else_in_place_of_the_notes_is_left_out(now: Path) -> None:
    now.mkdir()
    _is_one_line_that_says(at_start(now), "now.md is left out")


@pytest.mark.skipif(os.name != "posix", reason="POSIX files")
def test_links_pipes_and_locked_files_are_left_out(now: Path) -> None:
    other = now.with_name("other.md")
    other.write_text(SECRET, encoding="utf-8")
    other.chmod(0o644)
    now.symlink_to(other)
    _is_one_line_that_says(at_start(now), "now.md is left out")
    assert other.stat().st_mode & 0o777 == 0o644
    now.unlink()
    os.mkfifo(now)  # opening one waits for a writer, unless told not to
    _is_one_line_that_says(at_start(now), "not a regular file")
    now.unlink()
    now.write_text(SECRET, encoding="utf-8")
    now.chmod(0)
    if os.geteuid() != 0:  # root may read it all the same
        _is_one_line_that_says(at_start(now), "Permission denied")


@pytest.mark.skipif(os.name != "posix", reason="POSIX modes")
@pytest.mark.parametrize("mode", [0o644, 0o660, 0o400])
def test_the_notes_are_made_private_and_not_written(now: Path, mode: int) -> None:
    now.write_text(SECRET, encoding="utf-8")
    now.chmod(mode)
    before = now.stat()
    assert SECRET in at_start(now)
    after = now.stat()
    assert after.st_mode & 0o777 == 0o600
    assert (after.st_mtime_ns, after.st_ino) == (before.st_mtime_ns, before.st_ino)
    assert now.read_text(encoding="utf-8") == SECRET and os.listdir(now.parent) == ["now.md"]


def test_a_compaction_is_told_what_to_keep(now: Path) -> None:
    now.write_text(SECRET, encoding="utf-8")
    printed = run_hook("PreCompact", now.parent.parent)
    assert printed == notes.COMPACT and len(printed) < 400
    for kept in ("own words", "corrections", "decisions", "permissions", "promises", "interrupted"):
        assert kept in printed
    assert "each repository" in printed and "uncertain" in printed


def test_a_module_in_the_working_folder_is_not_taken_for_pythons(now: Path) -> None:
    for name in ("os.py", "pathlib.py", "stat.py", "agentview.py"):
        (now.parent.parent / name).write_text("raise SystemExit(9)\n", encoding="utf-8")
    now.write_text("- land api\n", encoding="utf-8")
    assert at_start(now, PYTHONPATH=str(now.parent.parent)).endswith("- land api\n")


def test_no_home_directory_is_no_reason_to_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    def nowhere() -> Path:
        raise RuntimeError("Could not determine home directory")

    monkeypatch.setattr(notes, "notes_file", nowhere)
    _is_one_line_that_says(notes.at_start(), "home directory")
    assert notes.has_open_work()
