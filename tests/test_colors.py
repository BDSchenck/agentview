from __future__ import annotations

import zlib

from agentview.colors import (
    AGENT_COLOR_NAMES,
    AGENT_STYLES,
    REPO_STYLES,
    agent_color,
    repo_color,
)


def test_eight_claude_colour_names() -> None:
    assert AGENT_COLOR_NAMES == (
        "red",
        "blue",
        "green",
        "yellow",
        "purple",
        "orange",
        "pink",
        "cyan",
    )
    assert set(AGENT_STYLES) == set(AGENT_COLOR_NAMES)


def test_agent_colour_is_stable_crc32() -> None:
    sid = "00000000-0000-4000-8000-000000000001"
    expected = AGENT_COLOR_NAMES[zlib.crc32(sid.encode()) % 8]
    assert agent_color(sid) == expected
    assert agent_color(sid) == agent_color(sid)


def test_repo_colours_cycle() -> None:
    assert len(REPO_STYLES) == 6
    assert repo_color(0) == repo_color(6)
    assert repo_color(1) != repo_color(0)
