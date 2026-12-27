"""A stand-in for ``codex exec``, shaped like the output of Codex 0.180. The task says what to do.

Where ``CODEX_HOME`` exists it also keeps a session file and holds its writer lock, as Codex does.
"""

from __future__ import annotations

import json
import os
import signal
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SESSION = "01a00000-0000-7000-8000-000000000001"


def install(path: Path) -> Path:
    """An executable at ``path`` that runs this file."""
    path.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{__file__}" "$@"\n')
    path.chmod(0o755)
    return path


def say(kind: str, **fields: Any) -> None:
    print(json.dumps({"type": kind, **fields}), flush=True)


class Session:
    """The rollout and the lock. The operating system lets go of the lock when the process ends."""

    def __init__(self, home: Path, cwd: str) -> None:
        import fcntl

        self.lock = home / "thread-writer-locks" / f"{SESSION}.lock"
        self.lock.parent.mkdir(exist_ok=True)
        self.held = self.lock.open("w")
        fcntl.flock(self.held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        now = datetime.now(timezone.utc)
        folder = home / "sessions" / now.strftime("%Y/%m/%d")
        folder.mkdir(parents=True, exist_ok=True)
        name = f"rollout-{now.strftime('%Y-%m-%dT%H-%M-%S')}-{SESSION}.jsonl"
        self.path = next(home.glob(f"sessions/*/*/*/*-{SESSION}.jsonl"), folder / name)
        if not self.path.exists():
            self.add("session_meta", id=SESSION, cwd=cwd, source="exec")

    def add(self, record: str, **payload: Any) -> None:
        stamp = datetime.now(timezone.utc).isoformat()
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"timestamp": stamp, "type": record, "payload": payload}) + "\n")

    def end(self, **payload: Any) -> None:
        self.add("event_msg", type="task_complete", turn_id="t", **payload)
        self.lock.unlink()


def main() -> int:
    argv = sys.argv[1:]
    task = argv[-1]
    Path(os.environ["FAKE_CODEX_LOG"]).write_text(
        json.dumps({"argv": argv, "stdin": sys.stdin.read(), "env": dict(os.environ)}),
        encoding="utf-8",
    )
    print("Reading additional input from stdin.", file=sys.stderr)
    if "signed out" in task:
        print("Error: Not logged in. Run `codex login` or set CODEX_API_KEY.", file=sys.stderr)
        return 1
    if "silent" in task:
        time.sleep(60)
    home = Path(os.environ["CODEX_HOME"])
    session = Session(home, argv[argv.index("-C") + 1]) if home.is_dir() else None
    if session:
        session.add("event_msg", type="task_started", turn_id="t")
        session.add("event_msg", type="user_message", message=task)
    say("thread.started", thread_id=SESSION)
    say("item.completed", item={"id": "item_0", "type": "error", "message": "a warning"})
    say("turn.started")
    if "limit" in task:
        error = {"message": "You\u2019ve hit your usage limit. Upgrade to Pro."}
        if session:
            session.end(error=error)
        say("turn.failed", error=error)
        return 1
    if "quiet" not in task:
        say("item.started", item={"id": "item_1", "type": "command_execution"})
    if "crash" in task:
        time.sleep(0.1)
        os.kill(os.getpid(), signal.SIGKILL)
    if "slow" in task or "quiet" in task:
        time.sleep(60)
    Path(argv[argv.index("-o") + 1]).write_text("All done.", encoding="utf-8")
    if session:
        session.end(last_agent_message="All done.")
    say("turn.completed", usage={})
    return 0


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(1))
    raise SystemExit(main())
