"""KeyReader on a real POSIX pseudo-terminal: modes, signals, job control and a child program."""

from __future__ import annotations

import os
import select
import signal
import subprocess
import sys
import textwrap
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

if sys.platform == "win32":
    pytest.skip("pseudo-terminals are POSIX only", allow_module_level=True)

import fcntl
import pty
import termios

SRC = Path(__file__).resolve().parent.parent / "src"
PROLOGUE = """
import os, signal, subprocess, sys, time
from agentview import keys
from agentview.keys import KeyReader
"""


# Leads the session and outlives the program: macOS revokes a terminal when its leader ends,
# and the mode has to be read after that. Reports the program's pid, then how it ended.
LEADER = """
import os, signal, sys
report, control = int(sys.argv[1]), int(sys.argv[2])
pid = os.fork()
if pid == 0:
    os.execv(sys.executable, [sys.executable, "-c", sys.argv[3]])
for number in (signal.SIGINT, signal.SIGTTOU):
    signal.signal(number, signal.SIG_IGN)
os.write(report, f"{pid}\\n".encode())
status = os.waitpid(pid, 0)[1]
code = os.WEXITSTATUS(status) if os.WIFEXITED(status) else -os.WTERMSIG(status)
os.write(report, f"{code}\\n".encode())
os.read(control, 1)
"""
# Set by the kernel itself, not by anyone changing the mode.
TRANSIENT = getattr(termios, "PENDIN", 0x20000000 if sys.platform == "darwin" else 0)


class Program:
    """A Python program in a session of its own on a fresh pseudo-terminal."""

    def __init__(self, body: str) -> None:
        self.master, slave = pty.openpty()
        self.slave = slave
        self.before = self.mode
        self.output = b""
        report, report_out = os.pipe()
        control_in, self.control = os.pipe()

        def own_terminal() -> None:
            os.setsid()
            fcntl.ioctl(slave, termios.TIOCSCTTY, 0)

        self.leader = subprocess.Popen(
            [
                sys.executable,
                "-c",
                LEADER,
                str(report_out),
                str(control_in),
                PROLOGUE + textwrap.dedent(body),
            ],
            stdin=slave,
            stdout=slave,
            stderr=slave,
            preexec_fn=own_terminal,
            pass_fds=(report_out, control_in),
            env={**os.environ, "PYTHONPATH": str(SRC)},
        )
        os.close(report_out)
        os.close(control_in)
        self.report = os.fdopen(report, "rb")
        self.pid = int(self.report.readline())

    def read(self, seconds: float = 0.05) -> None:
        if select.select([self.master], [], [], seconds)[0]:
            self.output += os.read(self.master, 4096)

    def until(self, condition: Callable[[], bool], what: str) -> None:
        deadline = time.monotonic() + 10
        while not condition():
            self.read()
            assert time.monotonic() < deadline, f"{what}; output: {self.output!r}"

    def says(self, text: str) -> None:
        self.until(lambda: text.encode() in self.output, f"never said {text!r}")

    @property
    def mode(self) -> int:
        return int(termios.tcgetattr(self.slave)[3]) & ~TRANSIENT

    @property
    def cooked(self) -> bool:
        return self.mode == self.before

    def ended(self) -> int:
        self.until(
            lambda: bool(select.select([self.report], [], [], 0)[0]), "the program never ended"
        )
        code = int(self.report.readline())
        self.read()  # what it said last
        return code

    def close(self) -> None:
        try:
            os.killpg(self.leader.pid, signal.SIGKILL)  # the program is in its group
        except (ProcessLookupError, PermissionError):
            pass  # all of it has ended; macOS says the second while nobody has waited for the leader
        self.leader.wait(timeout=10)  # and if that is not why, this says so
        self.report.close()
        for fd in (self.control, self.master, self.slave):
            os.close(fd)


@pytest.fixture
def run() -> Iterator[Callable[[str], Program]]:
    programs: list[Program] = []

    def start(body: str) -> Program:
        programs.append(Program(body))
        return programs[-1]

    yield start
    for program in programs:
        program.close()


POLLING = """
    with KeyReader() as reader:
        print("ready", reader.active, flush=True)
        end = time.monotonic() + 20
        while time.monotonic() < end:
            for event in reader.poll():
                print("event", event.name, flush=True)
                if event.name == "quit":
                    sys.exit(0)
            time.sleep(0.02)
"""


def test_keys_arrive_and_the_mode_is_restored_on_quit(run) -> None:
    program = run(POLLING)
    program.says("ready True")
    assert not program.cooked
    os.write(program.master, b"\x1b[B")
    program.says("event down")
    os.write(program.master, b"q")
    assert program.ended() == 0 and program.cooked


@pytest.mark.parametrize("number", [signal.SIGTERM, signal.SIGINT])
def test_an_interrupt_restores_the_mode(run, number: signal.Signals) -> None:
    program = run(POLLING)
    program.says("ready True")
    os.kill(program.pid, number)
    assert program.ended() != 0 and program.cooked


@pytest.mark.parametrize("point", ["before", "after"])
@pytest.mark.parametrize("number", ["SIGTERM", "SIGINT"])
def test_an_interrupt_while_entering_restores_the_mode(run, point: str, number: str) -> None:
    program = run(f"""
        real = keys._set_raw
        def interrupted(baseline):
            if {point == "after"}:
                real(baseline)
            os.kill(os.getpid(), signal.{number})
            time.sleep(5)
        keys._set_raw = interrupted
        with KeyReader():
            print("entered", flush=True)
    """)
    assert program.ended() != 0 and program.cooked
    assert b"entered" not in program.output


def test_ctrl_z_gives_the_terminal_back_and_fg_takes_it_again(run) -> None:
    # The reader runs in a job of a small shell-like parent, as Ctrl+Z needs one to return to.
    program = run("""
        signal.signal(signal.SIGTTOU, signal.SIG_IGN)
        job = os.fork()
        if job == 0:
            os.setpgid(0, 0)
            os.tcsetpgrp(0, os.getpgrp())
            signal.signal(signal.SIGTTOU, signal.SIG_DFL)
            with KeyReader() as reader:
                print("ready", reader.active, flush=True)
                while True:
                    for event in reader.poll():
                        print("event", event.name, flush=True)
                        if event.name == "quit":
                            os._exit(0) if reader._stop() is None else None
                    time.sleep(0.02)
        os.waitpid(job, os.WUNTRACED)
        os.tcsetpgrp(0, os.getpgrp())
        print("stopped", flush=True)
        os.kill(job, signal.SIGCONT)  # bg: continued, but the terminal is not its
        time.sleep(0.5)
        print("background", flush=True)
        time.sleep(0.5)
        os.tcsetpgrp(0, job)  # fg
        os.kill(job, signal.SIGCONT)
        os.waitpid(job, 0)
        os.tcsetpgrp(0, os.getpgrp())
        print("finished", flush=True)
    """)
    program.says("ready True")
    program.until(lambda: not program.cooked, "never raw")
    os.write(program.master, b"\x1a")
    program.says("stopped")
    assert program.cooked
    program.says("background")
    assert program.cooked  # continued in the background: the terminal was left alone
    program.until(lambda: not program.cooked, "fg did not take the terminal again")
    os.write(program.master, b"\x1b[A")
    program.says("event up")
    os.write(program.master, b"q")
    program.says("finished")
    program.ended()
    assert program.cooked


CHILD = """
    with KeyReader() as reader:
        with reader.suspend():
            {during}
        print("resumed", reader.active, flush=True)
        time.sleep(0.3)
"""


def test_a_child_that_leaves_echo_off_does_not_leave_the_shell_that_way(run) -> None:
    program = run(CHILD.format(during='subprocess.run(["stty", "-echo", "-icanon"], check=True)'))
    program.says("resumed True")
    assert program.ended() == 0 and program.cooked


def test_continue_signals_leave_a_childs_terminal_alone(run) -> None:
    program = run(
        CHILD.format(
            during=(
                'subprocess.run(["stty", "-isig"], check=True); '
                "os.kill(os.getpid(), signal.SIGCONT); "
                'print("lent", flush=True); time.sleep(0.5); print("ending", flush=True)'
            )
        )
    )
    program.says("lent")
    child = program.mode
    assert child & termios.ICANON and child & termios.ECHO and not child & termios.ISIG
    program.says("resumed True")
    assert program.ended() == 0 and program.cooked


def test_sigterm_to_the_parent_alone_waits_for_the_child(run) -> None:
    """The parent is told to end; the child it lent the terminal to is alive and keeps it."""
    program = run("""
        from agentview.cli import _run_attached
        child = "import time; print('child', flush=True); time.sleep(1); print('left', flush=True); time.sleep(1)"
        with KeyReader() as reader:
            with reader.suspend():
                subprocess.run(["stty", "-isig"], check=True)
                print("problem", _run_attached([sys.executable, "-c", child]), flush=True)
            print("resumed", flush=True)
    """)
    program.says("child")
    lent = program.mode
    os.kill(program.pid, signal.SIGTERM)
    program.says("left")  # it lived on, and nobody touched its terminal meanwhile
    assert program.mode == lent
    assert b"\x1b[?1000h" not in program.output.partition(b"child")[2]
    assert program.ended() == 128 + signal.SIGTERM
    assert program.cooked and b"resumed" not in program.output


def test_a_job_started_in_the_background_neither_reads_nor_draws(run) -> None:
    program = run("""
        signal.signal(signal.SIGTTOU, signal.SIG_IGN)
        job = os.fork()
        if job == 0:
            os.setpgid(0, 0)
            time.sleep(0.2)
            with KeyReader() as reader:
                print("started", reader.active, reader.foreground, flush=True)
                while not reader.active:
                    reader.poll()
                    time.sleep(0.02)
                print("taken", reader.foreground, flush=True)
            os._exit(0)
        time.sleep(0.8)
        os.tcsetpgrp(0, job)  # fg
        os.waitpid(job, 0)
        os.tcsetpgrp(0, os.getpgrp())
    """)
    program.says("started False False")
    assert program.cooked
    program.says("taken True")
    program.ended()
    assert program.cooked


@pytest.mark.parametrize("how", ["q", "SIGTERM", "SIGHUP"])
def test_a_program_that_hangs_does_not_outlive_the_watch_screen(run, how: str) -> None:
    program = run("""
        from rich.console import Console
        from agentview import cli
        from agentview.sources.programs import output_of

        HANG = "import os, time; open('/dev/tty', 'w').write(f'<child {os.getpid()}>'); time.sleep(60)"

        def collect():
            command = [sys.executable, "-c", HANG]
            output_of(command, env=os.environ, timeout=60, limit=9, own_session=False)

        sys.exit(cli.run_watch(Console(), collect, 1.0))
    """)
    program.says("<child ")
    program.until(lambda: b">" in program.output.partition(b"<child ")[2], "no pid")
    child = int(program.output.partition(b"<child ")[2].partition(b">")[0])
    if how == "q":
        os.write(program.master, b"q")
    elif how == "SIGTERM":
        os.kill(program.pid, signal.SIGTERM)
    else:  # as the kernel does to everything in front when the terminal goes away
        os.killpg(os.getpgid(program.pid), signal.SIGHUP)

    def gone() -> bool:
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            return True
        return False

    program.until(gone, "the child is still running")
