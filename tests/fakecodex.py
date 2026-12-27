"""A stand-in for ``codex exec``, shaped like the output of Codex 0.180. The task says what to do."""

from __future__ import annotations

import json
import os
import signal
import sys
import time
from pathlib import Path
from typing import Any

SESSION = "01a00000-0000-7000-8000-000000000001"


def say(kind: str, **fields: Any) -> None:
    print(json.dumps({"type": kind, **fields}), flush=True)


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
    say("thread.started", thread_id=SESSION)
    say("item.completed", item={"id": "item_0", "type": "error", "message": "a warning"})
    say("turn.started")
    if "limit" in task:
        say("turn.failed", error={"message": "You\u2019ve hit your usage limit. Upgrade to Pro."})
        return 1
    if "quiet" not in task:
        say("item.started", item={"id": "item_1", "type": "command_execution"})
    if "slow" in task or "quiet" in task:
        time.sleep(60)
    Path(argv[argv.index("-o") + 1]).write_text("All done.", encoding="utf-8")
    say("turn.completed", usage={})
    return 0


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(1))
    raise SystemExit(main())
