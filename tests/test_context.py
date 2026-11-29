"""Each agent's context use: read from the latest API call, rounded to the nearest 10k."""

from __future__ import annotations

import io
from datetime import timezone
from pathlib import Path

import pytest
from rich.console import Console

from agentview.model import snapshot_to_dict
from agentview.render import format_context, render_snapshot
from agentview.snapshot import SnapshotBuilder
from agentview.sources.transcripts import context_tokens
from conftest import NOW, tool_use, transcript_path, write_jsonl, write_session

SID = "00000000-0000-4000-8000-000000000001"


def usage(inp: int, created: int, read: int) -> dict[str, int]:
    return {
        "input_tokens": inp,
        "cache_creation_input_tokens": created,
        "cache_read_input_tokens": read,
        "output_tokens": 999,  # output is not context until the next call sends it back
    }


@pytest.mark.parametrize(
    ("tokens", "shown"),
    [(None, ""), (0, "<10k"), (4_999, "<10k"), (5_000, "10k"), (124_999, "120k"),
     (125_000, "130k"), (994_999, "990k"), (995_000, "1m"), (1_249_999, "1.2m"), (10**30, f"{10**24}m")],
)  # fmt: skip
def test_rounds_to_the_nearest_10k(tokens: int | None, shown: str) -> None:
    assert format_context(tokens) == shown


def test_counts_input_and_both_caches() -> None:
    assert context_tokens(usage(3, 1_000, 120_000)) == 121_003
    assert context_tokens({"input_tokens": 10}) == 10
    for bad in (None, [], {"input_tokens": -1}, {"input_tokens": True}, {"input_tokens": "9"}, {}):
        assert context_tokens(bad) is None


def test_latest_call_wins_and_shows_in_wide_layouts(claude_home: Path) -> None:
    cwd = claude_home.parent
    write_session(claude_home, "1.json", sessionId=SID, cwd=str(cwd), name="api")
    write_jsonl(
        transcript_path(claude_home, str(cwd), SID),
        [
            tool_use("Read", {"file_path": "a"}, usage=usage(1, 2_000, 180_000)),
            # After /compact the context is small again; the latest call is what counts.
            tool_use("Read", {"file_path": "b"}, tool_id="t2", msg_id="m2", usage=usage(1, 500, 41_000)),
        ],
    )  # fmt: skip
    snap = SnapshotBuilder(claude_home=claude_home, local_tz=timezone.utc).build(NOW)
    assert snap.agents[0].context_tokens == 41_501
    assert snapshot_to_dict(snap)["agents"][0]["context_tokens"] == 41_501

    def text(width: int) -> str:
        console = Console(width=width, file=io.StringIO(), record=True, color_system=None)
        console.print(render_snapshot(snap, width=width))
        return console.export_text()

    assert "40k ctx" in text(110)
    assert "ctx" not in text(70)  # no room to label it, so it is left out
