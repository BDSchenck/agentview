"""Claude Code transcripts: ``<claude home>/projects/<slug>/<session-id>.jsonl``.

A transcript can be tens of megabytes and a single line can be hundreds of kilobytes, so the
reader only ever looks at a bounded tail of the file. That tail answers "what is this session
doing right now": its latest human prompt, its current activity and its recent tool calls.
"""

from __future__ import annotations

import json
import os
import re
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from stat import S_ISLNK, S_ISREG
from typing import Any, BinaryIO

from agentview.model import ActivityKind, SessionRecord, Subagent, ToolCall, TranscriptSummary
from agentview.paths import is_dir, is_file, project_slug, sanitize_display

TAIL_WINDOWS = (256 * 1024, 1024 * 1024, 4 * 1024 * 1024)
MAX_LINE_BYTES = 1024 * 1024
TASK_WINDOW = 512 * 1024  # how far into a transcript its first prompt is looked for
MAX_TOOLS = 50
MAX_PROMPT_CHARS = 500
MAX_RESULT_CHARS = 300
MAX_TARGET_CHARS = 240
MAX_META_BYTES = 64 * 1024
SUBAGENT_RECENT = timedelta(seconds=120)
SUBAGENT_ACTIVITY_WINDOW = timedelta(hours=1)
MAX_SUBAGENT_FILES = 20
MAX_TOOL_NAME_CHARS = 60
LOCATE_TTL = 10.0

_RELEVANT_TYPES = {"user", "assistant", "ai-title", "last-prompt"}
_INTERNAL_PREFIXES = (
    "<system-reminder>",
    "<command-",
    "<local-command-",
    "<task-notification>",
    "[Request interrupted by user",
)
_TEST_COMMAND = re.compile(
    r"(?:^|[\s;&|(])(?:python3?\s+-m\s+pytest|py\.test|pytest|python3?\s+-m\s+unittest"
    r"|(?:npm|pnpm|yarn|bun)\s+(?:run\s+)?test|npx\s+(?:vitest|jest)|vitest|jest"
    r"|cargo\s+test|go\s+test|dotnet\s+test)(?=$|[\s;&|)])"
)

_TOOL_PHRASES = {
    "Agent": "waiting on a subagent",
    "Task": "waiting on a subagent",
    "Edit": "editing",
    "MultiEdit": "editing",
    "Write": "writing a file",
    "NotebookEdit": "editing a notebook",
    "Read": "reading",
    "Grep": "searching the code",
    "Glob": "searching the code",
    "WebFetch": "reading the web",
    "WebSearch": "searching the web",
    "Skill": "running a skill",
    "Workflow": "running a workflow",
    "TodoWrite": "planning",
    "SendMessage": "sending a message",
}
_SHELL_TOOLS = {"Bash", "PowerShell"}
_FILE_TOOLS = {"Read", "Edit", "MultiEdit", "Write", "NotebookEdit"}


# --------------------------------------------------------------------------- interpretation


def parse_timestamp(value: Any) -> datetime | None:
    """Parse an ISO-8601 transcript timestamp (``...Z``) into an aware UTC datetime."""
    if not isinstance(value, str) or not value:
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        # Python 3.10 only accepts 3 or 6 fractional digits; drop the fraction and retry.
        trimmed = re.sub(r"\.\d+", "", text)
        try:
            parsed = datetime.fromisoformat(trimmed)
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    try:
        return parsed.astimezone(timezone.utc)
    except (OverflowError, ValueError):  # e.g. year 1 with a positive offset
        return None


def is_subagent_transcript(path: Path | None) -> bool:
    """Is this a subagent's own transcript (``<session>/subagents/agent-*.jsonl``)?

    Every record in such a file is marked ``isSidechain``. In a parent transcript that flag
    marks a subagent's records mixed in with the session's own, which are skipped there.
    """
    return path is not None and path.parent.name == "subagents" and path.name.startswith("agent-")


def is_test_command(command: str) -> bool:
    """Does this shell command look like it runs a test suite?"""
    return bool(_TEST_COMMAND.search(command))


def doing_phrase(tool: str, tool_input: Mapping[str, Any]) -> str:
    """A short lower-case phrase describing what a tool call is doing."""
    if tool in _SHELL_TOOLS:
        command = tool_input.get("command")
        if isinstance(command, str) and is_test_command(command):
            return "running tests"
        return "running a command"
    return _TOOL_PHRASES.get(tool, f"running {tool}")


def _first_line(text: str) -> str:
    for line in text.splitlines():
        if line.strip():
            return line
    return text


# ``cd PATH`` and what separates it from the next command; PATH may be quoted or escaped.
_LEADING_CD = re.compile(
    r"""\s*cd[ \t]+(?:"[^"]*"|'[^']*'|\\.|[^\s;&|<>()'"\\])+[ \t]*(?:&&|;(?!;)|\r?\n)(?:\s|\\\r?\n)*"""
)


def without_leading_cd(command: str) -> str:
    """The command after any leading ``cd PATH &&`` (or ``;``, or a newline), which hides what
    an agent really runs. A ``cd`` with nothing after it is kept."""
    start = 0
    while (found := _LEADING_CD.match(command, start)) and command[found.end() :].strip():
        start = found.end()
    return command[start:]


def activity_target(tool: str, tool_input: Mapping[str, Any]) -> tuple[str, ActivityKind]:
    """What a tool call acts on, for the ACTIVITY feed."""

    def pick(*keys: str) -> str | None:
        for key in keys:
            value = tool_input.get(key)
            if isinstance(value, str) and value.strip():
                return value
        return None

    if tool in _SHELL_TOOLS:
        command = pick("command")
        if command:
            shown = _first_line(without_leading_cd(command))
            return sanitize_display(shown, limit=MAX_TARGET_CHARS), "command"
    elif tool in _FILE_TOOLS:
        path = pick("file_path", "notebook_path", "path")
        if path:
            return path, "file"
    elif tool in ("Grep", "Glob"):
        pattern = pick("pattern")
        if pattern:
            return sanitize_display(pattern, limit=MAX_TARGET_CHARS), "pattern"
    elif tool == "WebFetch":
        url = pick("url")
        if url:
            return sanitize_display(url, limit=MAX_TARGET_CHARS), "url"
    elif tool == "WebSearch":
        query = pick("query")
        if query:
            return sanitize_display(query, limit=MAX_TARGET_CHARS), "query"
    elif tool in ("Agent", "Task"):
        description = pick("description", "prompt")
        if description:
            return sanitize_display(description, limit=MAX_TARGET_CHARS), "text"
    elif tool == "Skill":
        skill = pick("skill", "name")
        if skill:
            return sanitize_display(skill, limit=MAX_TARGET_CHARS), "text"
    for key in sorted(tool_input):
        value = tool_input[key]
        if isinstance(value, str) and value.strip() and len(value) <= 400:
            return sanitize_display(value, limit=MAX_TARGET_CHARS), "text"
    return "—", "text"


def _prompt_text(record: Mapping[str, Any]) -> str | None:
    """The human prompt in a ``user`` record, or ``None`` if it is not one."""
    if record.get("isMeta") is True:
        return None
    origin = record.get("origin")
    if isinstance(origin, dict) and origin.get("kind") not in (None, "human"):
        return None
    message = record.get("message")
    if not isinstance(message, dict):
        return None
    content = message.get("content")
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_result":
                return None
            if block.get("type") == "text" and isinstance(block.get("text"), str):
                parts.append(block["text"])
        text = "\n".join(parts)
    else:
        return None
    stripped = text.lstrip()
    if not stripped or stripped.startswith(_INTERNAL_PREFIXES):
        return None
    cleaned = sanitize_display(stripped, limit=MAX_PROMPT_CHARS)
    return cleaned or None


_HEADING = re.compile(r"#{1,6}\s|\*\*[^*]+\*\*:?$|[^.!?]{1,40}:$")
_FILLER = re.compile(r"(?:all )?done[.!]*$|summary$", re.IGNORECASE)
_RULE_LINE = re.compile(r"[-*_=|:\s]+$")


def closing_line(text: str) -> str | None:
    """The first line of a message that says something: not a heading, a rule, a code block or "Done.",
    unless there is nothing else."""
    heading: str | None = None
    fenced = False
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith(("```", "~~~")):
            fenced = not fenced
            continue
        if fenced or not line or _RULE_LINE.match(line):
            continue
        shown = re.sub(r"^(?:#{1,6}|[-*+>]|\d+[.)])\s+", "", line).replace("**", "")
        shown = sanitize_display(shown, limit=MAX_RESULT_CHARS)
        if not shown:
            continue
        if not _HEADING.match(line) and not _FILLER.match(shown):
            return shown
        heading = heading or shown
    return heading


def _is_tool_result(record: Mapping[str, Any]) -> bool:
    message = record.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    return isinstance(content, list) and any(
        isinstance(b, dict) and b.get("type") == "tool_result" for b in content
    )


def _absolute_path(value: Any) -> Path | None:
    if isinstance(value, str) and value.strip():
        path = Path(value)
        if path.is_absolute():
            return path
    return None


def summarize_records(
    records: list[tuple[int, dict[str, Any]]], path: Path | None
) -> TranscriptSummary:
    """Interpret transcript records (in file order) into a summary.

    ``records`` holds ``(byte_offset, record)`` pairs; the offset gives tool calls without an id
    a stable identity.
    """
    latest_cwd: Path | None = None
    latest_at: datetime | None = None
    title: str | None = None
    prompt: str | None = None
    prompt_at: datetime | None = None
    fallback_prompt: str | None = None
    doing: str | None = None
    tools: dict[str, ToolCall] = {}
    context: int | None = None
    closing: str | None = None
    skip_sidechains = not is_subagent_transcript(path)

    for offset, record in records:
        kind = record.get("type")
        if not isinstance(kind, str) or kind not in _RELEVANT_TYPES:
            continue
        if skip_sidechains and record.get("isSidechain") is True:
            continue
        cwd = _absolute_path(record.get("cwd"))
        if cwd is not None:
            latest_cwd = cwd
        at = parse_timestamp(record.get("timestamp"))
        if at is not None and (latest_at is None or at > latest_at):
            latest_at = at

        if kind == "ai-title":
            if isinstance(record.get("aiTitle"), str):
                title = sanitize_display(record["aiTitle"], limit=120) or title
        elif kind == "last-prompt":
            for key in ("lastPrompt", "prompt"):
                if isinstance(record.get(key), str):
                    fallback_prompt = sanitize_display(record[key], limit=MAX_PROMPT_CHARS)
        elif kind == "assistant":
            message = record.get("message")
            if isinstance(message, dict):
                context = context_tokens(message.get("usage")) or context
            content = message.get("content") if isinstance(message, dict) else None
            if not isinstance(content, list):
                continue
            for index, block in enumerate(content):
                if not isinstance(block, dict):
                    continue
                block_type = block.get("type")
                if block_type == "tool_use" and isinstance(block.get("name"), str):
                    name = sanitize_display(block["name"], limit=MAX_TOOL_NAME_CHARS) or "?"
                    raw_input = block.get("input")
                    tool_input: dict[str, Any] = raw_input if isinstance(raw_input, dict) else {}
                    target, target_kind = activity_target(name, tool_input)
                    call_id = block.get("id") if isinstance(block.get("id"), str) else None
                    call_id = call_id or f"offset:{offset}:{index}"
                    tools.pop(call_id, None)
                    tools[call_id] = ToolCall(call_id, at, name, target, target_kind, cwd)
                    doing = doing_phrase(name, tool_input)
                    closing = None
                elif block_type == "thinking":
                    doing = "thinking"
                elif block_type == "text" and str(block.get("text", "")).strip():
                    doing = "writing a reply"
                    closing = closing_line(str(block["text"]))
        elif kind == "user":
            if _is_tool_result(record):
                doing = "thinking"
                continue
            text = _prompt_text(record)
            if text is not None:
                prompt, prompt_at, doing, closing = text, at, "thinking", None

    recent = tuple(list(tools.values())[-MAX_TOOLS:])
    return TranscriptSummary(
        path=path,
        latest_cwd=latest_cwd,
        latest_at=latest_at,
        title=title,
        latest_prompt=prompt or fallback_prompt,
        latest_prompt_at=prompt_at,
        doing=doing,
        tools=recent,
        tail_limited=False,
        context_tokens=context,
        closing_text=closing,
    )


def context_tokens(usage: Any) -> int | None:
    """How full the context window was for one API call: everything sent as input.

    That is ``input_tokens`` plus both cache counts. The latest assistant record's usage is the
    agent's current context size (it drops again after ``/compact``).
    """
    if not isinstance(usage, dict):
        return None
    total = 0
    for key in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"):
        value = usage.get(key, 0)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            return None
        total += value
    return total or None


# --------------------------------------------------------------------------- file reading


def iter_tail_records(path: Path, window: int) -> tuple[list[tuple[int, dict[str, Any]]], bool]:
    """Parse the complete JSON lines in the last ``window`` bytes of ``path``.

    Returns ``(records, covered_whole_file)``. The partial line at the start of the window, an
    unterminated final line, oversized lines and malformed JSON are all skipped.
    """
    with open_regular(path) as fh:
        size = fh.seek(0, 2)
        start = max(0, size - window)
        fh.seek(start)
        data = fh.read(size - start)
    position = start
    if start > 0:
        newline = data.find(b"\n")
        if newline < 0:
            return [], False
        position += newline + 1
        data = data[newline + 1 :]
    records: list[tuple[int, dict[str, Any]]] = []
    for line in _complete_lines(data):
        offset = position
        position += len(line) + 1
        if len(line) > MAX_LINE_BYTES or not line.strip():
            continue
        try:
            record = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(record, dict):
            records.append((offset, record))
    return records, start == 0


def _complete_lines(data: bytes) -> Iterator[bytes]:
    lines = data.split(b"\n")
    yield from lines[:-1]  # the last piece has no newline yet: it is still being written


@dataclass
class _CacheEntry:
    key: tuple[int, int]
    summary: TranscriptSummary


class TranscriptReader:
    """Locates and summarises transcripts, caching each summary until its file changes."""

    def __init__(
        self, claude_home: Path, *, monotonic: Callable[[], float] = time.monotonic
    ) -> None:
        self.projects = claude_home / "projects"
        self._monotonic = monotonic
        self._summaries: dict[Path, _CacheEntry] = {}
        # path -> (file identity, bytes looked at, the first prompt if it was among them)
        self._tasks: dict[Path, tuple[tuple[int, int], int, str | None]] = {}
        self._located: dict[str, tuple[float, Path | None]] = {}

    def locate(self, session: SessionRecord) -> Path | None:
        """Find a session's transcript, falling back to a one-level search by session id."""
        exact = self.projects / project_slug(session.cwd_raw) / f"{session.session_id}.jsonl"
        if is_file(exact):  # can fail for a slug too long for the file system
            return exact
        now = self._monotonic()
        cached = self._located.get(session.session_id)
        if cached and now - cached[0] < LOCATE_TTL:
            return cached[1]
        # Session ids are validated as plain file names, so this lookup is literal.
        name = f"{session.session_id}.jsonl"
        candidates: list[tuple[int, str, Path]] = []
        try:
            folders = [p for p in self.projects.iterdir() if is_dir(p)]
        except OSError:
            folders = []
        for folder in folders:
            try:
                candidate = folder / name
                info = candidate.stat()
            except OSError:
                continue  # missing, or deleted while we looked
            if S_ISREG(info.st_mode):  # never a device, pipe or folder that could block
                candidates.append((info.st_mtime_ns, str(candidate), candidate))
        found = max(candidates)[2] if candidates else None
        self._located[session.session_id] = (now, found)
        return found

    def summarize(self, path: Path | None) -> TranscriptSummary:
        """Summarise a transcript's tail, widening the window if the answer is not in it."""
        if path is None:
            return _empty_summary(None)
        try:
            stat = path.stat()
        except OSError:
            return _empty_summary(path)
        key = (stat.st_size, stat.st_mtime_ns)
        cached = self._summaries.get(path)
        if cached and cached.key == key:
            return cached.summary
        summary = _empty_summary(path)
        for window in TAIL_WINDOWS:
            try:
                records, whole = iter_tail_records(path, window)
            except OSError:
                break
            summary = summarize_records(records, path)
            if (summary.latest_prompt and summary.doing) or whole:
                break
        else:
            summary = _with_tail_limited(summary)
        self._summaries[path] = _CacheEntry(key, summary)
        return summary

    def first_prompt(self, path: Path | None) -> str | None:
        """The session's first human prompt, from a bounded read of the start of its transcript.

        Kept once found; until then the file is read again only while it is still growing
        within the window."""
        if path is None:
            return None
        try:
            info = path.stat()
            identity = (info.st_dev, info.st_ino)
            cached = self._tasks.get(path)
            if cached is not None and cached[0] == identity and info.st_size >= cached[1]:
                if cached[2] is not None or min(info.st_size, TASK_WINDOW) == cached[1]:
                    return cached[2]
            with open_regular(path) as fh:
                data = fh.read(TASK_WINDOW)
        except OSError:
            return None
        found: str | None = None
        for line in _complete_lines(data):
            if b'"user"' not in line:
                continue
            try:
                record = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if not isinstance(record, dict) or record.get("type") != "user":
                continue
            if record.get("isSidechain") is not True:
                found = _prompt_text(record)
                if found is not None:
                    break
        self._tasks[path] = (identity, len(data), found)
        return found

    def subagent_files(self, parent_path: Path, session_id: str) -> list[Path]:
        """All subagent transcripts of a session (running or finished)."""
        try:
            return _subagents_in(parent_path.parent / session_id)
        except OSError:
            return []

    def subagents_written_at(self, parent_path: Path, session_id: str) -> datetime | None:
        """When any of a session's subagents, running or finished, last wrote its transcript."""
        written: list[datetime] = []
        for path in self.subagent_files(parent_path, session_id):
            try:
                written.append(datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc))
            except (OSError, OverflowError, ValueError):
                continue
        return max(written, default=None)

    def project_folders(self) -> tuple[list[Path], bool]:
        """The project folders, and whether all of them could be listed."""
        try:
            return [Path(e.path) for e in os.scandir(self.projects) if e.is_dir()], True
        except FileNotFoundError:
            return [], True
        except OSError:
            return [], False

    def recent_subagents(
        self, session: SessionRecord, parent_path: Path | None, now: datetime
    ) -> list[tuple[Subagent, TranscriptSummary, bool]]:
        """Subagents written to in the last hour, as ``(subagent, summary, running)``.

        ``running`` means not marked finished and written to in the last two minutes. Finished
        subagents are still returned so their recent tool calls stay in ACTIVITY.
        """
        if parent_path is None:
            return []
        dated: list[tuple[datetime, Path]] = []
        for path in self.subagent_files(parent_path, session.session_id):
            try:
                modified = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
            except (OSError, OverflowError, ValueError):
                continue
            if now - modified <= SUBAGENT_ACTIVITY_WINDOW:
                dated.append((modified, path))
        dated.sort(reverse=True)
        result: list[tuple[Subagent, TranscriptSummary, bool]] = []
        for modified, path in sorted(dated[:MAX_SUBAGENT_FILES], key=lambda item: item[1]):
            meta = _read_meta(path.with_name(path.name[: -len(".jsonl")] + ".meta.json"))
            running = meta.get("finished") is not True and now - modified <= SUBAGENT_RECENT
            summary = self.summarize(path)
            result.append((_subagent(session, path, meta, summary, modified), summary, running))
        return result

    def running_subagents(
        self, session: SessionRecord, parent_path: Path | None, now: datetime
    ) -> list[tuple[Subagent, TranscriptSummary]]:
        """Subagents that look alive: not marked finished and written to recently."""
        return [
            (sub, summary)
            for sub, summary, running in self.recent_subagents(session, parent_path, now)
            if running
        ]


def _subagents_in(session_folder: Path, *, strict: bool = False) -> list[Path]:
    """``<session>/subagents/agent-*.jsonl``, regular files only and no links on the way.

    Raises OSError if a folder cannot be listed. ``strict`` also raises for links and for
    entries that cannot be examined, which otherwise are left out."""
    directory = session_folder / "subagents"
    try:
        if is_link(session_folder) or is_link(directory):
            if strict:
                raise OSError(f"{directory} is reached through a link")
            return []
        names = os.listdir(directory)
    except (FileNotFoundError, NotADirectoryError):
        return []
    found = []
    for name in sorted(names):
        if not (name.startswith("agent-") and name.endswith(".jsonl")):
            continue
        path = directory / name
        try:
            if S_ISREG(path.lstat().st_mode) and not is_link(path):
                found.append(path)
            elif strict:
                raise OSError(f"{path} is not a regular file")
        except FileNotFoundError:
            continue
        except OSError:
            if strict:
                raise
    return found


def session_evidence(folders: list[Path], session_id: str) -> tuple[list[Path], list[Path], bool]:
    """Every copy of a session's transcript and all its subagents' transcripts, in any project
    folder, and whether everything could be looked at. For close, which must know."""
    parents: list[Path] = []
    children: list[Path] = []
    complete = True
    for folder in folders:
        path = folder / f"{session_id}.jsonl"
        try:
            if is_link(path) or not S_ISREG(path.lstat().st_mode):
                complete = False
            else:
                parents.append(path)
        except FileNotFoundError:
            pass
        except OSError:
            complete = False
        try:
            children += _subagents_in(folder / session_id, strict=True)
        except OSError:
            complete = False
    return parents, children, complete


def latest_cwd(path: Path) -> tuple[Path | None, bool]:
    """The folder named by the newest record that names one, and whether that is certain.

    Nothing is skipped over: a newer line that is oversized or not JSON, a folder too far back
    to be found, or a failed read makes it uncertain."""
    window = TAIL_WINDOWS[-1]
    subagent = is_subagent_transcript(path)
    try:
        with open_regular(path) as fh:
            size = fh.seek(0, 2)
            fh.seek(max(0, size - window))
            data = fh.read(window)
    except OSError:
        return None, False
    lines = data.split(b"\n")
    if size > window:
        del lines[0]  # cut off at the front
    for line in reversed(lines):
        if not line.strip():
            continue
        try:
            record = json.loads(line) if len(line) <= MAX_LINE_BYTES else None
        except (ValueError, RecursionError):
            record = None
        if not isinstance(record, dict):
            return None, False
        if record.get("isSidechain") is True and not subagent:
            continue  # a subagent's record inside its parent's transcript
        cwd = record.get("cwd")
        if cwd is None:
            continue
        if not isinstance(cwd, str) or "\0" in cwd or not Path(cwd).is_absolute():
            return None, False
        return Path(cwd), True
    return None, size <= window


def _linked(path: Path) -> bool:
    """A link in place of the file or, for a subagent's, of the folders it belongs in."""
    places = [path]
    if path.parent.name == "subagents":
        places += [path.parent, path.parent.parent]
    return any(is_link(place) for place in places)


def is_link(path: Path) -> bool:
    """A symbolic link or a Windows junction. Raises OSError when that cannot be told."""
    info = path.lstat()
    tag = getattr(info, "st_reparse_tag", 0)
    return S_ISLNK(info.st_mode) or tag in (0xA000000C, 0xA0000003)


def open_regular(path: Path) -> BinaryIO:
    """Open a regular file for reading. Never follows a link in its place, and never blocks on
    a pipe or device that took its place since it was found (the opened file is what counts)."""
    if _linked(path):
        raise OSError(f"{path} is a link, or is reached through one")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags)
    try:
        # Checked again now that it is open: paths are remembered, and folders can be replaced.
        if not S_ISREG(os.fstat(fd).st_mode) or _linked(path):
            raise OSError(f"{path} is not a regular file")
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


def _subagent(
    session: SessionRecord,
    path: Path,
    meta: dict[str, Any],
    summary: TranscriptSummary,
    modified: datetime,
) -> Subagent:
    file_id = path.name[len("agent-") : -len(".jsonl")]
    description = meta.get("description") if isinstance(meta.get("description"), str) else None
    agent_type = meta.get("agentType") if isinstance(meta.get("agentType"), str) else None
    depth = meta.get("spawnDepth")
    # Agent-team teammates and named subagents carry a short ``name``; prefer it to the task.
    candidates = (meta.get("name"), description, agent_type, file_id[:8])
    name = next(
        (
            shown
            for value in candidates
            if isinstance(value, str) and (shown := sanitize_display(value, limit=80))
        ),
        "subagent",
    )
    return Subagent(
        id=f"{session.session_id}/{file_id}",
        parent_session_id=session.session_id,
        name=name,
        description=sanitize_display(description, limit=200) if description else None,
        agent_type=sanitize_display(agent_type, limit=80) if agent_type else None,
        spawn_depth=depth
        if isinstance(depth, int) and not isinstance(depth, bool) and depth >= 0
        else 1,
        cwd=summary.latest_cwd,
        worktree_id=None,
        status_text=summary.doing or "working",
        last_activity_at=summary.latest_at or modified,
    )


def read_meta(path: Path) -> dict[str, Any]:
    """A subagent's ``.meta.json``, or ``{}`` when it is missing, unreadable or not an object."""
    return _read_meta(path)


def _read_meta(path: Path) -> dict[str, Any]:
    try:
        with open_regular(path) as fh:
            raw = fh.read(MAX_META_BYTES + 1)
        if len(raw) > MAX_META_BYTES:
            return {}
        data = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def _empty_summary(path: Path | None) -> TranscriptSummary:
    return TranscriptSummary(path, None, None, None, None, None, None, (), False)


def _with_tail_limited(summary: TranscriptSummary) -> TranscriptSummary:
    return replace(summary, tail_limited=True)
