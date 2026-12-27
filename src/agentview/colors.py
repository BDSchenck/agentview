"""The whole colour scheme: eight agent colours and six repository colours.

Agents use the eight names Claude Code's ``/color`` command offers. agentmanager is always
``MANAGER_COLOR``, which ``agentview manager`` also sets inside Claude Code. Every other agent
gets a stable colour from a hash of its session id, which may differ from the colour picked
inside Claude Code.
"""

from __future__ import annotations

import zlib

from agentview.model import AgentColor

AGENT_COLOR_NAMES: tuple[AgentColor, ...] = (
    "red",
    "blue",
    "green",
    "yellow",
    "purple",
    "orange",
    "pink",
    "cyan",
)

MANAGER_COLOR: AgentColor = "red"

AGENT_STYLES: dict[AgentColor, str] = {
    "red": "#ef4444",
    "blue": "#60a5fa",
    "green": "#4ade80",
    "yellow": "#facc15",
    "purple": "#c084fc",
    "orange": "#fb923c",
    "pink": "#f472b6",
    "cyan": "#22d3ee",
}

REPO_STYLES: tuple[str, ...] = (
    "#60a5fa",
    "#4ade80",
    "#c084fc",
    "#fb923c",
    "#22d3ee",
    "#f472b6",
)


def agent_color(session_id: str) -> AgentColor:
    """A stable colour name for a session (independent of Python's hash randomisation)."""
    return AGENT_COLOR_NAMES[zlib.crc32(session_id.encode("utf-8")) % len(AGENT_COLOR_NAMES)]


def repo_color(index: int) -> str:
    """The colour of the ``index``-th repository in display order."""
    return REPO_STYLES[index % len(REPO_STYLES)]
