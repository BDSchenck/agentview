"""Keys and mouse clicks for the full-screen readout, without any dependency.

The terminal is put in a mode that delivers keys one at a time as VT escape sequences, with
SGR mouse reporting and bracketed paste on, so one decoder serves every platform:

- **Windows**: the console input mode gets ``ENABLE_VIRTUAL_TERMINAL_INPUT`` (line input, echo
  and Quick Edit off) and keys are read with ``msvcrt``. If a console ignores VT input, its
  arrow keys still arrive as the CRT's two-character codes, which are decoded too.
- **macOS and Linux**: ``termios`` cbreak mode (Ctrl+C still interrupts) and ``select``.

The mode the terminal had before the readout started is read once and is the only mode ever
restored: on exit, on any error while entering or leaving, on SIGTERM, around job-control
suspension (Ctrl+Z), and after a child program, whatever that child left behind.
:meth:`KeyReader.suspend` lends the terminal to such a child (``claude attach``); until it
ends, nothing here touches the terminal.
"""

from __future__ import annotations

import os
import re
import signal
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import IO, Any, Literal

Name = Literal["up", "down", "enter", "quit", "escape", "click"]

MODES_ON = "\x1b[?1000h\x1b[?1006h\x1b[?2004h"  # button presses (SGR form), bracketed paste
MODES_OFF = "\x1b[?2004l\x1b[?1006l\x1b[?1000l"
ESCAPE_WAIT = 0.05  # a lone Escape this old is the Escape key, not the start of a sequence
SEQUENCE_WAIT = 0.5  # any other unfinished sequence this old will never be finished: dropped
MAX_PENDING = 64  # longer unfinished input is garbage: dropped, with what follows it

_SGR_MOUSE = re.compile(r"\x1b\[<(\d{1,4});(\d{1,4});(\d{1,4})([Mm])")
# The start of a CSI, SS3, legacy mouse or string (OSC, DCS, ...) sequence, and nothing else.
_INCOMPLETE = re.compile(
    r"\x1b(\[[0-?]*[ -/]*|\[\[|\[M[\s\S]{0,2}|O[0-?]*|[\]P_^X][^\x07\x1b]*\x1b?)?"
)
_PASTE_START, _PASTE_END = "\x1b[200~", "\x1b[201~"
_SEQUENCES = {
    "\x1b[A": "up",
    "\x1bOA": "up",
    "\x1b[B": "down",
    "\x1bOB": "down",
}
_CRT = {"H": "up", "P": "down"}  # after "\xe0" or "\x00": Windows' own arrow-key codes
_CHARACTERS = {
    "\r": "enter",
    "\n": "enter",
    "k": "up",
    "j": "down",
    "q": "quit",
    "Q": "quit",
    "\x03": "quit",  # Ctrl+C delivered as a byte rather than a signal
}
# Sequences that mean nothing here, skipped whole: function keys, replies, legacy mouse reports.
_OTHER = re.compile(
    r"\x1b(\[M[\s\S]{3}|\[\[[A-Z]|\[[0-?]*[ -/]*[@-~]|O[0-?]*[ -~]|[\]P_^X][^\x07\x1b]*(?:\x07|\x1b\\)|[^\x1b])"
)


@dataclass(frozen=True)
class Event:
    name: Name
    column: int = 0  # a click's cell, 0-based
    row: int = 0


class Decoder:
    """Turns terminal input into events, keeping unfinished sequences and paste state."""

    def __init__(self) -> None:
        self.pending = ""
        self.pending_since = 0.0
        self.pasting = False
        self.skipping = False  # inside garbage: ignore input until it pauses
        self._last_input = 0.0

    def feed(self, data: str, now: float) -> list[Event]:
        if self.skipping:
            if now - self._last_input < SEQUENCE_WAIT:
                if data:
                    self._last_input = now
                return []
            self.skipping = False
        events: list[Event] = []
        if data and self.pending and not self.pasting and not self._continues(data):
            # What was waiting had its time before this arrived: it is not its end.
            events = self.feed("", now)
        if data.startswith(_PASTE_START[1:]) and not self.pending and not self.pasting:
            # A paste whose Escape had already been taken for the key. Nobody types this.
            data = "\x1b" + data
        if data:
            self._last_input = now
            if not self.pending:
                self.pending_since = now
            self.pending += data
        age = now - self.pending_since
        stale = age >= (ESCAPE_WAIT if self.pending == "\x1b" else SEQUENCE_WAIT)
        if stale and not data and self.pending != "\x1b" and not self.pasting:
            self.pending = ""  # its end never came; the next key must not complete it
        decoded, rest = self._decode(self.pending, final=stale and not data)
        events += decoded
        if len(rest) > MAX_PENDING:
            rest, self.skipping = "", True
        if rest != self.pending:
            self.pending_since = now
        self.pending = rest
        return events

    def _continues(self, data: str) -> bool:
        """Whether ``data`` carries on what is pending, however late it is: the watch loop can
        take longer between two polls than a sequence is given. A paste must never be missed,
        since what follows would then be read as commands."""
        whole = self.pending + data
        return whole.startswith(_PASTE_START) or (self.pending == "\x1b" and data[0] in "[O")

    def _decode(self, data: str, *, final: bool) -> tuple[list[Event], str]:
        events: list[Event] = []
        i = 0
        while i < len(data):
            if self.pasting:  # pasted text is never a command
                end = data.find(_PASTE_END, i)
                if end < 0:
                    tail = data[-(len(_PASTE_END) - 1) :]
                    keep = next(
                        (tail[k:] for k in range(len(tail)) if _PASTE_END.startswith(tail[k:])), ""
                    )
                    return events, keep
                self.pasting = False
                i = end + len(_PASTE_END)
                continue
            char = data[i]
            if char in ("\xe0", "\x00"):
                if i + 1 >= len(data):
                    return events, data[i:]
                name = _CRT.get(data[i + 1])
                if name is not None:
                    events.append(Event(name))  # type: ignore[arg-type]
                i += 2
                continue
            if char != "\x1b":
                name = _CHARACTERS.get(char)
                if name is not None:
                    events.append(Event(name))  # type: ignore[arg-type]
                i += 1
                continue
            rest = data[i:]
            if rest.startswith(_PASTE_START):
                self.pasting = True
                i += len(_PASTE_START)
                continue
            mouse = _SGR_MOUSE.match(rest)
            if mouse is not None:
                button, column, row, kind = mouse.groups()
                if kind == "M" and int(button) == 0:  # a left-button press
                    events.append(Event("click", int(column) - 1, int(row) - 1))
                i += mouse.end()
                continue
            if _INCOMPLETE.fullmatch(rest) and not (final and rest == "\x1b"):
                return events, rest  # the rest of the sequence has not arrived yet
            sequence = next((s for s in _SEQUENCES if rest.startswith(s)), None)
            if sequence is not None:
                events.append(Event(_SEQUENCES[sequence]))  # type: ignore[arg-type]
                i += len(sequence)
                continue
            other = _OTHER.match(rest)
            if other is not None:
                i += other.end()
                continue
            if rest == "\x1b" or rest.startswith("\x1b\x1b"):
                events.append(Event("escape"))
            i += 1
        return events, ""


def parse(data: str) -> tuple[list[Event], str]:
    """Decode ``data`` in one go; returns the events and any unfinished trailing input.

    A trailing lone Escape counts as the Escape key here (there is nothing more to wait for).
    """
    decoder = Decoder()
    events = decoder.feed(data, 0.0)
    events += decoder.feed("", ESCAPE_WAIT)
    return events, decoder.pending


def input_is_terminal() -> bool:
    try:
        return sys.stdin is not None and sys.stdin.isatty()
    except (AttributeError, ValueError, OSError):
        return False


class KeyReader:
    """Raw keys and clicks from the terminal while it is entered (a context manager).

    ``active`` is False when standard input is not an interactive terminal, or while this
    process does not have it: the caller should then not advertise any keys.
    """

    def __init__(self, stream: IO[str] | None = None) -> None:
        self.stream = stream if stream is not None else sys.stdout
        self._decoder = Decoder()
        self._baseline: Any = None  # the mode before the readout started; read exactly once
        self._lent = False  # a child program has the terminal
        self._modes_on = False  # mouse reports and bracketed paste may still be on
        self._terminated: int | None = None  # a SIGTERM that came while it was lent
        self._paused = False  # stopped by Ctrl+Z: take the terminal back once in the foreground
        self._signals: dict[int, Any] = {}
        self.active = False  # the terminal is (or may be) in our mode

    def __enter__(self) -> KeyReader:
        try:
            self._install_signals()
            self._start()
        except BaseException:  # an interrupt at any point while entering
            self._leave()
            raise
        return self

    def __exit__(self, *exc: object) -> None:
        self._leave()

    def _leave(self) -> None:
        self._paused = False  # no signal handler takes the terminal again
        try:
            self._stop()
            if self.active:
                print(
                    "agentview: could not restore the terminal's input mode; run `reset`.",
                    file=sys.stderr,
                )
        finally:
            self._remove_signals()

    @property
    def foreground(self) -> bool:
        """Whether this process may draw on the terminal (not as a background job)."""
        return not input_is_terminal() or _foreground()

    def poll(self) -> list[Event]:
        """Every event that has arrived; never blocks."""
        if self._paused and not self.active:
            self._resume()
        if not self.active:
            return []
        try:
            data = _read_available()
        except (OSError, ValueError):
            data = ""
        return self._decoder.feed(data, time.monotonic())

    @contextmanager
    def suspend(self) -> Iterator[None]:
        """Lend the terminal, as it was before the readout started, to a child program.

        The terminal is taken back only once the body has ended, which must mean the child has:
        a SIGTERM meanwhile waits for it, and an interrupted body leaves the terminal alone.
        Raises OSError, without running the child, if the terminal could not be handed over."""
        had = self._baseline is not None and self.active
        self._lent = True
        try:
            self._stop()
            if self.active:
                raise OSError("could not restore the terminal's input mode")
            if self._modes_on:  # the child would get mouse reports it did not ask for
                raise OSError("could not turn off the terminal's mouse reports")
            yield
        except Exception:
            pass_on = True
            raise
        except BaseException:  # interrupted: the child may still be running, so hands off
            pass_on = False
            raise
        else:
            pass_on = True
        finally:
            if pass_on:
                self._lent = False
                if self._terminated is not None:  # it waited for the child; now it counts
                    self._restore()  # whatever mode the child left
                    raise SystemExit(128 + self._terminated)
                if had and not self.active:
                    self._paused = True  # if it cannot be taken now, poll tries again
                    self._resume()

    # ---------------------------------------------------------------- mode

    def _start(self) -> None:
        if self.active or self._lent or not input_is_terminal():
            return
        if not _foreground():
            self._paused = True  # started, or continued, in the background: poll tries again
            return
        try:
            if self._baseline is None:
                self._baseline = _read_mode()
        except _RAW_ERRORS:
            return  # not a usable console: the readout still works, just without keys
        self._decoder = Decoder()
        self.active = True  # before the mode changes, so an interrupt anywhere is undone
        try:
            _set_raw(self._baseline)
        except _RAW_ERRORS:
            self._stop()
            return
        except BaseException:
            self._stop()
            raise
        self._modes_on = True
        try:
            self.stream.write(MODES_ON)
            self.stream.flush()
        except BaseException:
            self._stop()
            raise

    def _resume(self) -> None:
        """Take the terminal again; if that fails, ``poll`` retries."""
        try:
            self._start()
        except (OSError, RuntimeError, ValueError):
            return
        if self.active:
            self._paused = False

    def _stop(self) -> None:
        """Restore the original mode. ``active`` stays True if even a second try failed."""
        if not self.active:
            return
        try:
            for _ in range(2):
                try:
                    self.stream.write(MODES_OFF)
                    self.stream.flush()
                    self._modes_on = False
                    break
                except Exception:  # noqa: BLE001 - the input mode is restored regardless
                    continue
        finally:
            try:
                restored = self._restore()
            except BaseException:  # interrupted while restoring: finish, then let it through
                self.active = not self._restore()
                raise
            self.active = not restored

    def _restore(self) -> bool:
        for _ in range(2):
            try:
                _set_mode(self._baseline)
                return True
            except _RAW_ERRORS:
                continue
        return False

    # ---------------------------------------------------------------- signals

    def _install_signals(self) -> None:
        """Restore the terminal on SIGTERM, and around Ctrl+Z suspension (POSIX)."""
        if threading.current_thread() is not threading.main_thread():
            return

        def on_term(signum: int, frame: Any) -> None:
            if self._lent:
                self._terminated = signum
                return
            raise SystemExit(128 + signum)  # unwinds through __exit__, which restores

        wanted: dict[int, Any] = {signal.SIGTERM: on_term}
        if sys.platform != "win32":

            def on_stop(signum: int, frame: Any) -> None:
                if not self._lent:  # a child's terminal is the child's to look after
                    self._paused = self._paused or self.active
                    self._stop()
                signal.signal(signal.SIGTSTP, signal.SIG_DFL)
                os.kill(os.getpid(), signal.SIGTSTP)  # really stop, with the terminal restored

            def on_continue(signum: int, frame: Any) -> None:
                signal.signal(signal.SIGTSTP, on_stop)
                if self._lent:
                    return
                if self.active:  # stopped without warning (SIGSTOP): its mode may have changed
                    self._paused = True
                    self.active = False
                if self._paused:
                    self._resume()

            wanted[signal.SIGTSTP] = on_stop
            wanted[signal.SIGCONT] = on_continue
        for number, handler in wanted.items():
            try:
                self._signals[number] = signal.getsignal(number)
                signal.signal(number, handler)
            except (OSError, ValueError):
                self._signals.pop(number, None)

    def _remove_signals(self) -> None:
        for number, previous in self._signals.items():
            try:
                signal.signal(number, previous)
            except (OSError, ValueError, TypeError):
                continue
        self._signals.clear()


if sys.platform == "win32":
    import ctypes
    import msvcrt
    from ctypes import wintypes

    _ENABLE_PROCESSED_INPUT = 0x0001
    _ENABLE_LINE_INPUT = 0x0002
    _ENABLE_ECHO_INPUT = 0x0004
    _ENABLE_QUICK_EDIT_MODE = 0x0040
    _ENABLE_EXTENDED_FLAGS = 0x0080
    _ENABLE_VIRTUAL_TERMINAL_INPUT = 0x0200
    _RAW_ERRORS: tuple[type[BaseException], ...] = (OSError, ValueError, AttributeError)

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.GetStdHandle.argtypes = [wintypes.DWORD]
    _kernel32.GetStdHandle.restype = wintypes.HANDLE
    _kernel32.GetConsoleMode.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    _kernel32.GetConsoleMode.restype = wintypes.BOOL
    _kernel32.SetConsoleMode.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    _kernel32.SetConsoleMode.restype = wintypes.BOOL

    def _console_input() -> Any:
        return _kernel32.GetStdHandle(wintypes.DWORD(-10 & 0xFFFFFFFF))  # STD_INPUT_HANDLE

    def _foreground() -> bool:
        return True

    def _read_mode() -> Any:
        mode = wintypes.DWORD()
        if not _kernel32.GetConsoleMode(_console_input(), ctypes.byref(mode)):
            raise OSError("standard input is not a console")
        # Without this flag, restoring would leave Quick Edit as we set it.
        return mode.value | _ENABLE_EXTENDED_FLAGS

    def _set_mode(mode: Any) -> None:
        if not _kernel32.SetConsoleMode(_console_input(), mode):
            raise OSError("could not set the console input mode")

    def _set_raw(baseline: Any) -> None:
        raw = (baseline | _ENABLE_VIRTUAL_TERMINAL_INPUT) & ~(
            _ENABLE_LINE_INPUT | _ENABLE_ECHO_INPUT | _ENABLE_QUICK_EDIT_MODE
        )
        _set_mode(raw | _ENABLE_PROCESSED_INPUT)  # Ctrl+C still interrupts

    def _read_available() -> str:
        chars: list[str] = []
        while msvcrt.kbhit() and len(chars) < 4096:
            chars.append(msvcrt.getwch())
        return "".join(chars)

else:
    import select
    import termios

    _RAW_ERRORS = (OSError, ValueError, AttributeError, termios.error)

    def _foreground() -> bool:
        """Whether this process may touch the terminal; a background job would be stopped."""
        try:
            return os.tcgetpgrp(sys.stdin.fileno()) == os.getpgrp()
        except (OSError, ValueError, AttributeError):
            return False

    def _read_mode() -> Any:
        return termios.tcgetattr(sys.stdin.fileno())

    def _set_mode(mode: Any) -> None:
        termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, mode)

    def _set_raw(baseline: Any) -> None:
        raw = list(baseline)
        raw[3] &= ~(termios.ECHO | termios.ICANON)  # cbreak: Ctrl+C still interrupts
        raw[6] = list(baseline[6])
        raw[6][termios.VMIN], raw[6][termios.VTIME] = 1, 0
        _set_mode(raw)

    def _read_available() -> str:
        fd = sys.stdin.fileno()
        data = b""
        while len(data) < 4096 and select.select([fd], [], [], 0)[0]:
            chunk = os.read(fd, 1024)
            if not chunk:
                break
            data += chunk
        return data.decode("utf-8", errors="replace")
