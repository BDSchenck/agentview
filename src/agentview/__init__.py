"""agentview: a live terminal readout for Claude Code agents and Git worktrees."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("agentview")
except PackageNotFoundError:  # running from a source tree without installed metadata
    __version__ = "0+unknown"

__all__ = ["__version__"]
