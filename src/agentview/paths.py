"""Where Claude Code and Codex keep their files, comparing paths, and making text and commands from
other programs safe to use."""

from __future__ import annotations

import ntpath
import os
import posixpath
import re
from collections.abc import Mapping, Sequence
from pathlib import Path

ROOTS_ENV = "AGENTVIEW_ROOTS"


def claude_home(env: Mapping[str, str] | None = None, home: Path | None = None) -> Path:
    """Return Claude Code's config directory: ``$CLAUDE_CONFIG_DIR`` or ``~/.claude``."""
    env = os.environ if env is None else env
    configured = env.get("CLAUDE_CONFIG_DIR", "").strip()
    if configured:
        return Path(configured).expanduser().absolute()
    return (home or Path.home()) / ".claude"


def codex_home(env: Mapping[str, str] | None = None, home: Path | None = None) -> Path:
    """Return Codex's directory: ``$CODEX_HOME`` or ``~/.codex``."""
    env = os.environ if env is None else env
    configured = env.get("CODEX_HOME", "").strip()
    if configured:
        return Path(configured).expanduser().absolute()
    return (home or Path.home()) / ".codex"


def configured_roots(
    cli_roots: Sequence[str], env: Mapping[str, str] | None = None, cwd: Path | None = None
) -> tuple[Path, ...]:
    """Extra directories to scan for repositories.

    ``--root`` values replace ``$AGENTVIEW_ROOTS`` (which is ``os.pathsep`` separated).
    """
    env = os.environ if env is None else env
    base = cwd or Path.cwd()
    raw = list(cli_roots) or [p for p in env.get(ROOTS_ENV, "").split(os.pathsep) if p.strip()]
    roots: list[Path] = []
    for item in raw:
        path = Path(item.strip()).expanduser()
        roots.append(path if path.is_absolute() else base / path)
    return tuple(roots)


def normalize_path(path: str | Path, *, windows: bool | None = None) -> str:
    """A canonical string for comparing paths, never for opening them.

    Resolves symlinks and Windows short names where the path exists, collapses ``.`` and
    ``..``, uses ``/`` separators, drops trailing separators and case-folds on Windows.
    """
    windows = (os.name == "nt") if windows is None else windows
    text = str(path)
    if windows == (os.name == "nt"):
        try:
            text = os.path.realpath(text)
        except (OSError, ValueError):
            pass
    if windows:
        text = ntpath.normpath(text.replace("/", "\\")).replace("\\", "/").casefold()
    else:
        text = posixpath.normpath(text)
    if len(text) > 1 and text.endswith("/") and not re.fullmatch(r"[a-z]:/", text):
        text = text.rstrip("/")
    return text


def _parts(normalized: str) -> list[str]:
    if normalized == "/":
        return [""]
    return normalized.rstrip("/").split("/")


def is_within(child: str | Path, parent: str | Path, *, windows: bool | None = None) -> bool:
    """True when ``child`` is ``parent`` or inside it, comparing whole path components."""
    c = _parts(normalize_path(child, windows=windows))
    p = _parts(normalize_path(parent, windows=windows))
    if p == [""]:
        return c[0] == ""
    return len(c) >= len(p) and c[: len(p)] == p


def is_dir(path: Path) -> bool:
    """``path.is_dir()``, treating an unreadable or unnameable path as absent.

    On Python 3.10 the pathlib probes raise for errors such as ``EACCES`` or ``ENAMETOOLONG``;
    one odd path must not abort a whole refresh.
    """
    try:
        return path.is_dir()
    except (OSError, ValueError):
        return False


def is_file(path: Path) -> bool:
    """``path.is_file()``, treating an unreadable or unnameable path as absent."""
    try:
        return path.is_file()
    except (OSError, ValueError):
        return False


def exists(path: Path) -> bool:
    """``path.exists()``, treating an unreadable or unnameable path as absent."""
    try:
        return path.exists()
    except (OSError, ValueError):
        return False


def absolute_path(value: object) -> Path | None:
    """A folder named in another program's data, or ``None``. A relative one would say where
    agentview is, not where that program is."""
    if not isinstance(value, str) or "\0" in value or not Path(value).is_absolute():
        return None
    return Path(value)


def project_slug(cwd: str) -> str:
    """The folder name Claude Code uses under ``projects/`` for a working directory."""
    return re.sub(r"[^A-Za-z0-9]", "-", cwd)


# Windows runs .cmd/.bat files through cmd.exe even from an argument list, and cmd.exe still
# interprets these characters, so arguments containing them are never passed to a batch file.
_BATCH_UNSAFE = re.compile(r'["%!^&|<>\r\n]')


def batch_file_unsafe(command: Sequence[str]) -> bool:
    """True when ``command`` runs a Windows batch file and any part of it is unsafe for cmd.exe."""
    if not command[0].lower().endswith((".cmd", ".bat")):
        return False
    return any(_BATCH_UNSAFE.search(part) for part in command)


_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-_]")
_BIDI = re.compile("[‎‏‪-‮⁦-⁩]")
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_SPACE = re.compile(r"\s+")
_SURROGATE = re.compile(r"[\ud800-\udfff]")  # unpaired: JSON allows them, encoders do not


def sanitize_display(value: str, *, limit: int | None = None) -> str:
    """Make text from another program safe to show on one terminal line.

    Removes escape sequences, control and bidi-override characters, replaces unpaired
    surrogates with U+FFFD, collapses whitespace and optionally truncates with an ellipsis.
    """
    text = _ANSI.sub("", value)
    text = _BIDI.sub("", text)
    text = _SURROGATE.sub("�", text)
    text = _SPACE.sub(" ", text.replace("\t", " ").replace("\r", " ").replace("\n", " "))
    text = _CONTROL.sub("", text).strip()
    if limit is not None and len(text) > limit:
        text = text[: max(limit - 1, 0)].rstrip() + "…"
    return text
