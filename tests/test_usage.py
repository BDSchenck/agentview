from __future__ import annotations

import json
from datetime import timedelta, timezone
from pathlib import Path

from agentview.sources.usage import UsageLedger
from conftest import NOW, tool_use, write_jsonl

USAGE = {
    "input_tokens": 10,
    "cache_creation_input_tokens": 20,
    "cache_read_input_tokens": 30,
    "output_tokens": 5,
}


def test_counts_tools_and_tokens(tmp_path: Path) -> None:
    path = tmp_path / "a.jsonl"
    write_jsonl(
        path,
        [
            tool_use("Read", {}, tool_id="t1", msg_id="m1", usage=USAGE),
            tool_use("Edit", {}, tool_id="t2", msg_id="m2", usage=USAGE),
        ],
    )
    totals = UsageLedger(local_tz=timezone.utc).update([path], NOW)
    assert (totals.tool_calls, totals.tokens_in, totals.tokens_out) == (2, 120, 10)


def test_repeated_message_usage_counts_once(tmp_path: Path) -> None:
    path = tmp_path / "a.jsonl"
    write_jsonl(
        path,
        [
            tool_use("Read", {}, tool_id="t1", msg_id="m1", usage=USAGE),
            tool_use("Edit", {}, tool_id="t2", msg_id="m1", usage=USAGE),
        ],
    )
    totals = UsageLedger(local_tz=timezone.utc).update([path], NOW)
    assert (totals.tool_calls, totals.tokens_in, totals.tokens_out) == (2, 60, 5)


def test_incremental_append_and_partial_line(tmp_path: Path) -> None:
    path = tmp_path / "a.jsonl"
    ledger = UsageLedger(local_tz=timezone.utc)
    write_jsonl(path, [tool_use("Read", {}, tool_id="t1", msg_id="m1")])
    assert ledger.update([path], NOW).tool_calls == 1
    partial = json.dumps(tool_use("Edit", {}, tool_id="t2", msg_id="m2"))
    with path.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(partial[:40])
    assert ledger.update([path], NOW).tool_calls == 1
    with path.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(partial[40:] + "\n")
    assert ledger.update([path], NOW).tool_calls == 2
    assert ledger.update([path], NOW).tool_calls == 2  # nothing new, nothing double-counted


def test_other_days_and_sidechains_excluded(tmp_path: Path) -> None:
    path = tmp_path / "a.jsonl"
    side = tool_use("Read", {}, tool_id="t3", msg_id="m3")
    side["isSidechain"] = True
    write_jsonl(
        path,
        [
            tool_use("Read", {}, NOW - timedelta(days=1), tool_id="t1", msg_id="m1"),
            tool_use("Read", {}, tool_id="t2", msg_id="m2"),
            side,
        ],
    )
    assert UsageLedger(local_tz=timezone.utc).update([path], NOW).tool_calls == 1


def test_local_day_uses_timezone(tmp_path: Path) -> None:
    path = tmp_path / "a.jsonl"
    late_utc = NOW.replace(hour=23, minute=30)
    write_jsonl(path, [tool_use("Read", {}, late_utc, tool_id="t1")])
    plus_two = timezone(timedelta(hours=2))  # 01:30 the next day locally
    assert UsageLedger(local_tz=plus_two).update([path], late_utc).tool_calls == 1
    assert UsageLedger(local_tz=plus_two).update([path], NOW).tool_calls == 0


def test_truncation_resets_and_dropped_paths_leave_totals(tmp_path: Path) -> None:
    a, b = tmp_path / "a.jsonl", tmp_path / "b.jsonl"
    write_jsonl(a, [tool_use("Read", {}, tool_id=f"t{i}", msg_id=f"m{i}") for i in range(3)])
    write_jsonl(b, [tool_use("Read", {}, tool_id="u1", msg_id="n1")])
    ledger = UsageLedger(local_tz=timezone.utc)
    assert ledger.update([a, b], NOW).tool_calls == 4
    write_jsonl(a, [tool_use("Read", {}, tool_id="t9", msg_id="m9")])
    assert ledger.update([a, b], NOW).tool_calls == 2
    assert ledger.update([b], NOW).tool_calls == 1


def test_day_rollover_resets(tmp_path: Path) -> None:
    path = tmp_path / "a.jsonl"
    write_jsonl(path, [tool_use("Read", {}, tool_id="t1")])
    ledger = UsageLedger(local_tz=timezone.utc)
    assert ledger.update([path], NOW).tool_calls == 1
    assert ledger.update([path], NOW + timedelta(days=1)).tool_calls == 0


def test_oversized_line_skipped(tmp_path: Path) -> None:
    path = tmp_path / "a.jsonl"
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write('{"type":"assistant","pad":"' + "z" * (2 * 1024 * 1024) + '"}\n')
        fh.write(json.dumps(tool_use("Read", {}, tool_id="t1")) + "\n")
    assert UsageLedger(local_tz=timezone.utc).update([path], NOW).tool_calls == 1
