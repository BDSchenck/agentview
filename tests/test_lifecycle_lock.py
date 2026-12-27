"""Lifecycle commands take turns, even across a crash."""

from __future__ import annotations

import os
import re
import select
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from types import FrameType

import pytest

from agentview.managed import LockError, ManagedStore

pytest.importorskip("fcntl")

TIMEOUT = 15
READY, GO, LOCKED, EXIT = b"R", b"G", b"L", b"X"


@pytest.fixture(autouse=True)
def time_limit() -> Iterator[None]:
    """Bound even a lock that blocks forever instead of observing lock_wait."""

    def expired(signum: int, frame: FrameType | None) -> None:
        pytest.fail("timed out waiting for the lifecycle lock")

    previous = signal.signal(signal.SIGALRM, expired)
    try:
        signal.alarm(TIMEOUT)
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)


def run_agent() -> None:
    """Answer the test until it closes the socket, even if the command dies."""
    signal.alarm(2 * TIMEOUT)
    os.write(1, LOCKED)
    while question := os.read(0, 1):
        os.write(1, question)


def run_command(directory: Path, agent: bool) -> None:
    """Wait for the start, then report entry and stay inside until released."""
    signal.alarm(2 * TIMEOUT)
    store = ManagedStore(directory, lock_wait=TIMEOUT)
    inside = directory.parent / "inside"
    os.write(1, READY)
    assert os.read(0, 1) == GO
    with store.lock():
        if agent:
            # Let the new program inherit anything the command left inheritable.
            child = subprocess.Popen(
                [sys.executable, __file__, "agent"], close_fds=False, start_new_session=True
            )
            assert child.wait(timeout=TIMEOUT) == 0
        else:
            # An overlap fails here even if the parent misses one of the reports.
            inside.mkdir()
            os.write(1, LOCKED)
            assert os.read(0, 1) == EXIT
            inside.rmdir()


@contextmanager
def command(
    directory: Path, *, agent: bool = False, start: bool = True
) -> Iterator[tuple[subprocess.Popen[bytes], socket.socket]]:
    control, child = socket.socketpair()
    with control:
        control.settimeout(TIMEOUT)
        with child:
            process = subprocess.Popen(
                [sys.executable, __file__, "launch" if agent else "hold", str(directory)],
                stdin=child.fileno(),
                stdout=child.fileno(),
            )
        try:
            if start:
                assert control.recv(1) == READY
                control.sendall(GO)
                assert control.recv(1) == LOCKED
            yield process, control
        finally:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=TIMEOUT)


@pytest.mark.parametrize("agent", [False, True], ids=["alone", "with-background-agent"])
def test_sigkill_frees_the_lock(tmp_path: Path, agent: bool) -> None:
    store = ManagedStore(tmp_path / "managed", lock_wait=0)
    with command(store.directory, agent=agent) as (holder, control):
        holder.kill()
        assert holder.wait(timeout=TIMEOUT) == -signal.SIGKILL
        if agent:
            control.sendall(b"?")
            assert control.recv(1) == b"?"
        with store.lock():
            if agent:
                # The agent is still running after the next command got in.
                control.sendall(b"?")
                assert control.recv(1) == b"?"


def test_a_live_holder_makes_another_command_wait(tmp_path: Path) -> None:
    store = ManagedStore(tmp_path / "managed", lock_wait=0.3)
    with command(store.directory) as (holder, control):
        start = time.monotonic()
        with pytest.raises(LockError) as error:
            with store.lock():
                pytest.fail("two holders")
        assert store.lock_wait <= time.monotonic() - start < 5
        control.sendall(EXIT)
        assert holder.wait(timeout=TIMEOUT) == 0
    message = str(error.value).replace(str(store.directory), "")
    assert not re.search(r"\b(delete|remove|unlink|rm)\b", message, re.I)


def test_commands_starting_together_take_turns(tmp_path: Path) -> None:
    store = ManagedStore(tmp_path / "managed", lock_wait=0)
    with ExitStack() as stack:
        commands = [stack.enter_context(command(store.directory, start=False)) for _ in range(6)]
        pending = {control: process for process, control in commands}
        for control in pending:
            assert control.recv(1) == READY
        # Start five together. Send the sixth in as the first leaves.
        _, late = commands[-1]
        for _, control in commands[:-1]:
            control.sendall(GO)

        while pending:
            ready, _, _ = select.select(pending, [], [], TIMEOUT)
            assert len(ready) == 1
            control = ready[0]
            assert control.recv(1) == LOCKED
            # A fresh arrival must see the same holder as the queued commands,
            # including right after the previous command has exited.
            with pytest.raises(LockError):
                with store.lock():
                    pytest.fail("a new arrival got in alongside the holder")
            control.sendall(EXIT)
            if len(pending) == len(commands):
                late.sendall(GO)
            assert pending.pop(control).wait(timeout=TIMEOUT) == 0

    with store.lock():
        pass


def test_a_lock_file_from_an_older_version_does_not_block(tmp_path: Path) -> None:
    store = ManagedStore(tmp_path / "managed", lock_wait=0)
    store.directory.mkdir(mode=0o700)
    path = store.directory / "lifecycle.lock"
    path.touch(mode=0o600)
    path.write_text(f"{os.getpid()}\n")  # Even a pid now in use need not own the lock.
    with store.lock():
        pass


def test_an_exception_releases_the_lock(tmp_path: Path) -> None:
    store = ManagedStore(tmp_path / "managed", lock_wait=0)
    with pytest.raises(ValueError, match="interrupted"):
        with store.lock():
            raise ValueError("interrupted")
    with ManagedStore(store.directory, lock_wait=0).lock():
        pass


def test_directory_and_lock_are_private(tmp_path: Path) -> None:
    store = ManagedStore(tmp_path / "managed", lock_wait=0)
    previous = os.umask(0)
    try:
        with store.lock():
            assert (store.directory / "lifecycle.lock").stat().st_mode & 0o777 == 0o600
            assert store.directory.stat().st_mode & 0o777 == 0o700
    finally:
        os.umask(previous)


if __name__ == "__main__":
    if sys.argv[1] == "agent":
        run_agent()
    else:
        run_command(Path(sys.argv[2]), sys.argv[1] == "launch")
