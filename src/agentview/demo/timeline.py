"""The demo's 26-second script: from one agent to five and back, in two prompts.

agentmanager starts alone beside two small repositories, harbor and orbit.

- **Prompt 1** (t=2): agentmanager spawns four background agents at once, each in a new worktree
  on its own branch. One soon stops to ask the user a question ("needs you"): the user selects it
  in the readout, presses Enter to open its session there, answers in Claude Code's question
  popup, and leaves. They read, edit, test and commit real changes, and one runs a subagent.
- **Prompt 2** (t=16.75): agentmanager reviews the branches, merges them into ``main``, runs the
  tests, and closes the four agents. Their worktrees and branches go with them.

At the end only agentmanager is left, and both ``main`` branches hold the finished work. Every
command shown is display text, written exactly as the real CLI takes it; the world performs the
matching Git changes itself. The recorder draws one frame per event time, so the gap after an
event is how long it stays on screen.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import TYPE_CHECKING

from agentview.lifecycle import Outcome
from agentview.managed import ManagedAgent
from agentview.model import MANAGER_NAME

if TYPE_CHECKING:
    from agentview.demo.world import DemoWorld

Action = Callable[["DemoWorld"], None]
Event = tuple[float, Action]

M = MANAGER_NAME
PROMPT_1 = (
    "Spin up four agents: harbor gets a health endpoint, a dashboard empty state and CLI smoke "
    "tests; orbit gets a quick start. Each tests and commits its work."
)
PROMPT_2 = "Looks good. Merge all four into main and close the agents."
# The user types each prompt quickly into agentmanager's input box: (start, text, seconds).
# The recorder draws extra frames over these windows so the typing animates.
TYPING = ((0.5, PROMPT_1, 1.25), (15.5, PROMPT_2, 0.75))
QUESTION = "Document `--short` too, or only the default command?"
ANSWER = "Both"
# agentmanager's update when docs asks: the call to action stands alone, as Claude Code
# sets apart a line it really wants read, with the key to press in blue.
NEEDS_YOU = (
    "All four are working; api's review is running.\n\n"
    "**docs needs you:** select it in the readout and press `Enter`."
)
CHOICES = (
    ("Default only", "Keep the quick start to one command."),
    (ANSWER, "Add `--short` as a second example."),
)
TASKS = {
    "api": "Add health responses and tests. Commit the finished work.",
    "ui": "Improve the dashboard empty state and its test. Commit the finished work.",
    "tests": "Add a CLI entrypoint smoke test. Commit the finished work.",
    "docs": "Write and verify the quick-start example. Commit the finished work.",
}
REPO_ARGS = {"api": ".", "ui": ".", "tests": ".", "docs": "../orbit"}
TESTS = "python -m unittest discover -s tests -v"
HARBOR_README = (
    "# harbor\n\nA tiny service and dashboard example.\n\n"
    "Run the CLI with `python -m src.cli`.\n"
    "Run tests with `python -m unittest discover -s tests -v`.\n"
)
ORBIT_README = "# orbit\n\nA tiny command-line example.\n\nSee `docs/quickstart.md`.\n"
LOOK = "agentview --json --root . --root ../orbit"


def spawn_command(key: str) -> str:
    return f'agentview spawn {key} --repo {REPO_ARGS[key]} --base main --task "{TASKS[key]}" --json'


def close_command(key: str) -> str:
    return f"agentview close {key} --repo {REPO_ARGS[key]} --merged-into main --json"


# --------------------------------------------------------------------------- file contents

API = (
    'def status():\n    return {"ok": True}\n\n\n'
    "def health(ready=True):\n"
    "    if ready:\n"
    '        return 200, {"status": "ok"}\n'
    '    return 503, {"status": "unavailable"}\n'
)
API_TESTS = (
    "import unittest\n\nfrom src.api import health, status\n\n\n"
    "class ApiTests(unittest.TestCase):\n"
    "    def test_status(self):\n"
    '        self.assertEqual(status(), {"ok": True})\n\n'
    "    def test_health_ready(self):\n"
    '        self.assertEqual(health(), (200, {"status": "ok"}))\n\n'
    "    def test_health_unavailable(self):\n"
    '        self.assertEqual(health(ready=False), (503, {"status": "unavailable"}))\n'
)
EMPTY_STATE = "No projects yet. Create your first project."
DASHBOARD = f'def empty_state():\n    return "{EMPTY_STATE}"\n'
DASHBOARD_TESTS = (
    "import unittest\n\nfrom src.dashboard import empty_state\n\n\n"
    "class DashboardTests(unittest.TestCase):\n"
    "    def test_empty_state(self):\n"
    f'        self.assertEqual(empty_state(), "{EMPTY_STATE}")\n'
)
CLI_TESTS = (
    "import subprocess\nimport sys\nimport unittest\n\nfrom src.cli import main\n\n\n"
    "class CliTests(unittest.TestCase):\n"
    "    def test_main(self):\n"
    '        self.assertEqual(main(), "harbor ready")\n\n'
    "    def test_module_entrypoint(self):\n"
    "        result = subprocess.run(\n"
    '            [sys.executable, "-m", "src.cli"],\n'
    "            capture_output=True,\n"
    "            text=True,\n"
    "            check=False,\n"
    "        )\n"
    "        self.assertEqual(result.returncode, 0)\n"
    '        self.assertEqual(result.stdout.strip(), "harbor ready")\n'
)
QUICKSTART_DRAFT = (
    "# Quick start\n\nYou need Python 3.10 or newer. No packages need installing.\n\n"
    "From the repository directory, run:\n\n    python src/orbit.py\n\n"
    "Expected output:\n\n    orbit ready\n"
)
QUICKSTART = (
    QUICKSTART_DRAFT
    + "\nFor a shorter result:\n\n    python src/orbit.py --short\n\nExpected output:\n\n    ready\n"
)
EXAMPLE_DRAFT = "$ python src/orbit.py\norbit ready\n"
EXAMPLE = EXAMPLE_DRAFT + "$ python src/orbit.py --short\nready\n"


# --------------------------------------------------------------------------- helpers


def _edit(key: str, worktree: str, path: str, old: str, new: str, contents: str) -> Action:
    def apply(w: DemoWorld) -> None:
        w.tool(key, "Edit", {"file_path": path, "old_string": old, "new_string": new})
        w.write_file(worktree, path, contents)

    return apply


def _write(key: str, worktree: str, path: str, contents: str) -> Action:
    def apply(w: DemoWorld) -> None:
        w.tool(key, "Write", {"file_path": path, "content": contents})
        w.write_file(worktree, path, contents)

    return apply


def _commit(key: str, worktree: str, paths: tuple[str, ...], message: str) -> Action:
    def apply(w: DemoWorld) -> None:
        w.tool(
            key, "Bash", {"command": f"git add -- {' '.join(paths)} && git commit -m '{message}'"}
        )
        w.commit(worktree, message, paths=paths)

    return apply


def _finish(key: str, text: str) -> Action:
    def apply(w: DemoWorld) -> None:
        w.reply(key, text)
        w.status(key, "idle")

    return apply


def _lifecycle_result(w: DemoWorld, key: str, command: str) -> str:
    """The JSON a real spawn or close would print, built with the real result type."""
    from agentview.demo.world import _BY_KEY

    agent = _BY_KEY[key]
    main = w.worktree_paths[agent.repo]
    record = ManagedAgent(
        session_id=agent.session_id,
        job_id=agent.session_id[:8],
        name=key,
        repo=main,
        common_dir=main / ".git",
        worktree=w.worktree_paths[agent.worktree],
        branch=agent.branch,
        base="main",
    )
    if command == "spawn":
        outcome = Outcome("spawn", record, ["worktree_created", "session_started"])
        outcome.attach_command = f"claude attach {agent.session_id[:8]}"
    else:
        steps = ["session_stopped", "session_removed", "worktree_removed", "branch_deleted"]
        outcome = Outcome("close", record, [*steps, "record_deleted"])
    return json.dumps(outcome.to_json())


def _spawn(key: str) -> Action:
    def apply(w: DemoWorld) -> None:
        # The result lands when agentmanager's next step starts, so the command shows running.
        result = _lifecycle_result(w, key, "spawn")
        w.tool(
            M, "Bash", {"command": spawn_command(key), "description": f"Start {key}"}, result=result
        )
        w.add_worktree(key)
        w.open_session(key)
        w.prompt(key, TASKS[key])

    return apply


def _bash(key: str, command: str, *, split: bool = False, result: str = "ok") -> Action:
    return lambda w: w.tool(
        key, "Bash", {"command": command, "description": "demo"}, split=split, result=result
    )


def _read(key: str, path: str, result: str = "") -> Action:
    return lambda w: w.tool(key, "Read", {"file_path": path}, result=result)


# What agentmanager's commands print (shown collapsed in its pane).
LOOKED = (
    '{"schema_version": 1, "demo": false, "agents": [{"name": "agentmanager", "status": "busy"}],'
    '\n "repos": [{"label": "harbor", "trunk": "main"}, {"label": "orbit", "trunk": "main"}],'
    '\n "today": {"agents": 1}}'
)
LOOKED_AGAIN = (
    '{"schema_version": 1, "agents": [{"name": "agentmanager"}, {"name": "docs", "status_text":'
    ' "needs you"}, {"name": "api", "status_text": "waiting on a subagent"}, ...],\n "repos": [...]}'
)
FINISHED = (
    '{"schema_version": 1, "agents": [{"name": "agentmanager"}, {"name": "api", "status": "idle"},'
    " ...]}"
)
DONE = (
    '{"schema_version": 1, "agents": [{"name": "agentmanager", "status": "busy"}], "repos": [...]}'
)


def _tests_ran(count: int) -> str:
    """``unittest -v`` output for harbor's tests (4 before the CLI tests are merged, 6 after)."""
    names = [
        "test_health_ready (tests.test_api.ApiTests.test_health_ready) ... ok",
        "test_health_unavailable (tests.test_api.ApiTests.test_health_unavailable) ... ok",
        "test_status (tests.test_api.ApiTests.test_status) ... ok",
        "test_main (tests.test_cli.CliTests.test_main) ... ok",
        "test_module_entrypoint (tests.test_cli.CliTests.test_module_entrypoint) ... ok",
        "test_empty_state (tests.test_dashboard.DashboardTests.test_empty_state) ... ok",
    ]
    shown = names if count == 6 else [n for n in names if "test_cli" not in n]
    return "\n".join([*shown, "", "-" * 70, f"Ran {count} tests in 0.041s", "", "OK"])


def _diff(key: str) -> str:
    """The start of the diff agentmanager reviews before merging."""
    changes = {
        "api": ("src/api.py", API),
        "ui": ("src/dashboard.py", DASHBOARD),
        "tests": ("tests/test_cli.py", CLI_TESTS),
        "docs": ("docs/quickstart.md", QUICKSTART),
    }
    path, contents = changes[key]
    added = "\n".join(f"+{line}" for line in contents.splitlines())
    return f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n{added}"


def _merged(key: str) -> str:
    changed = {"api": 2, "ui": 2, "tests": 1, "docs": 2}[key]
    return f"Merge made by the 'ort' strategy.\n {changed} files changed"


def _merge(key: str) -> Action:
    def apply(w: DemoWorld) -> None:
        command = f"git -C {REPO_ARGS[key]} merge --no-ff --no-edit agentview/{key}"
        w.tool(M, "Bash", {"command": command}, result=_merged(key))
        w.merge(key)

    return apply


def _close(key: str) -> Action:
    def apply(w: DemoWorld) -> None:
        result = _lifecycle_result(w, key, "close")
        w.tool(
            M, "Bash", {"command": close_command(key), "description": f"Close {key}"}, result=result
        )
        w.close_session(key)
        w.remove_worktree(key)

    return apply


def _review(repo: str, keys: tuple[str, ...]) -> Action:
    """agentmanager lists the commits it is about to merge (real hashes, read from the world)."""

    def apply(w: DemoWorld) -> None:
        branches = [f"agentview/{key}" for key in keys]
        revs = [f"main..{branches[0]}", *branches[1:]]
        log = w.git(w.worktree_paths[repo], "log", "--oneline", *revs)
        command = f"git -C {REPO_ARGS[keys[0]]} log --oneline {' '.join(revs)}"
        w.tool(M, "Bash", {"command": command}, result=log.strip())

    return apply


def _merge_all(keys: tuple[str, ...]) -> Action:
    """Merge several branches of one repository, one ``--no-ff`` merge each."""

    def apply(w: DemoWorld) -> None:
        command = (
            f"for b in {' '.join(keys)}; do git -C {REPO_ARGS[keys[0]]} merge --no-ff --no-edit "
            "agentview/$b || break; done"
        )
        w.tool(M, "Bash", {"command": command}, result="\n".join(_merged(key) for key in keys))
        for key in keys:
            w.merge(key)

    return apply


def _ask(w: DemoWorld) -> None:
    """docs asks with Claude Code's AskUserQuestion tool and waits ("needs you")."""
    question = {
        "question": QUESTION,
        "header": "Docs",
        "options": [{"label": label, "description": text} for label, text in CHOICES],
        "multiSelect": False,
    }
    answered = (
        f'User has answered your questions: "{QUESTION}"="{ANSWER}". '
        "You can now continue with the user's answers in mind."
    )
    w.tool("docs", "AskUserQuestion", {"questions": [question]}, result=answered)
    w.status("docs", "waiting", "input needed")  # what Claude Code really writes


def _answered(w: DemoWorld) -> None:
    # The user, attached to docs, picked an answer; agentmanager's transcript is untouched.
    w.result("docs")
    w.status("docs", "busy")
    w.tool("docs", "Bash", {"command": "python src/orbit.py --short", "description": "demo"})


def _audit(w: DemoWorld) -> None:
    description = "Check healthy and unavailable response codes"
    w.tool(
        "api", "Agent", {"description": description, "prompt": "Review health codes."}, split=True
    )
    w.spawn_subagent("api", "audit", description, name="audit health endpoint")
    w.sub_tool("api", "audit", "Read", {"file_path": "src/api.py"})


def _audit_done(w: DemoWorld) -> None:
    w.finish_subagent(
        "api",
        "audit",
        "Check healthy and unavailable response codes",
        "Healthy and unavailable responses return 200 and 503.",
        name="audit health endpoint",
    )
    w.result("api", "Health response review passed.")


def _prompt(text: str) -> Action:
    def apply(w: DemoWorld) -> None:
        w.prompt(M, text)
        w.status(M, "busy")

    return apply


def timeline() -> list[Event]:
    """Every event as ``(seconds, action)``."""
    harbor = ("api", "ui", "tests")
    return [
        (0, lambda w: w.open_session(M, "idle")),
        (TYPING[0][0], lambda w: w.draft(M, PROMPT_1, TYPING[0][2])),
        (2, _prompt(PROMPT_1)),
        (2.25, _bash(M, LOOK, result=LOOKED)),
        (2.25, _read(M, "README.md", HARBOR_README)),
        (2.25, _read(M, "../orbit/README.md", ORBIT_README)),
        (2.75, lambda w: w.reply(M, "Both repos are clean on main. Starting the four agents.")),
        # Four spawns in one turn, as Claude Code makes parallel tool calls.
        (3, _spawn("api")),
        (3.25, _spawn("ui")),
        (3.5, _spawn("tests")),
        (3.75, _spawn("docs")),
        (4.25, lambda w: w.result(M)),  # the last spawn's result
        (4.5, _read("api", "src/api.py")),
        (4.5, lambda w: w.tool("ui", "Grep", {"pattern": "Nothing here.", "path": "src"})),
        (4.5, lambda w: w.tool("tests", "Glob", {"pattern": "tests/test_*.py"})),
        (4.5, _read("docs", "README.md", ORBIT_README)),
        (5.25, _edit("api", "harbor-api", "src/api.py", "return {", "def health(", API)),
        (5.25, _edit("api", "harbor-api", "tests/test_api.py", "import status", "test_health", API_TESTS)),
        (5.25, _edit("ui", "harbor-ui", "src/dashboard.py", "Nothing here.", EMPTY_STATE, DASHBOARD)),
        (5.25, _edit("ui", "harbor-ui", "tests/test_dashboard.py", "Nothing here.", EMPTY_STATE, DASHBOARD_TESTS)),
        (5.25, _write("tests", "harbor-tests", "tests/test_cli.py", CLI_TESTS)),
        (5.25, _edit("docs", "orbit-docs", "docs/quickstart.md", "Example coming soon.", "python src/orbit.py", QUICKSTART_DRAFT)),
        (5.25, _write("docs", "orbit-docs", "docs/example-output.txt", EXAMPLE_DRAFT)),
        (6, _bash("ui", TESTS)),
        (6, _bash("tests", TESTS)),
        (6, _audit),
        (6, _ask),
        # The busiest moment (the screenshot).
        (6.5, _bash(M, "agentview --json", result=LOOKED_AGAIN)),
        (6.5, lambda w: w.reply(M, NEEDS_YOU)),
        (6.5, lambda w: w.sub_tool("api", "audit", "Read", {"file_path": "tests/test_api.py"})),
        # The user selects docs in the readout and presses Enter: its session takes the readout's
        # pane (claude attach). They pick an answer in its question popup and leave again.
        (7.5, lambda w: w.select(M)),
        (8, lambda w: w.select("docs")),  # down one row
        (8.75, lambda w: w.attach("docs")),
        (10.25, lambda w: w.highlight(1)),
        (11, _answered),
        (11.75, lambda w: w.detach()),
        (12.25, lambda w: w.select(None)),
        (12.25, _audit_done),
        (12.25, _bash("api", TESTS, split=True)),
        (12.25, _commit("tests", "harbor-tests", ("tests/test_cli.py",), "Add CLI smoke coverage")),
        (12.25, _finish("tests", "CLI smoke coverage is committed and passing.")),
        (12.75, _commit("ui", "harbor-ui", ("src/dashboard.py", "tests/test_dashboard.py"), "Improve dashboard empty state")),
        (12.75, _finish("ui", "The dashboard empty state and its test are committed.")),
        (12.75, _edit("docs", "orbit-docs", "docs/quickstart.md", "    orbit ready", "--short", QUICKSTART)),
        (12.75, _edit("docs", "orbit-docs", "docs/example-output.txt", "orbit ready", "--short", EXAMPLE)),
        (12.75, _bash("docs", "python src/orbit.py")),
        (13.25, _commit("api", "harbor-api", ("src/api.py", "tests/test_api.py"), "Add health responses and tests")),
        (13.25, _finish("api", "The health responses and tests are committed.")),
        (13.75, _commit("docs", "orbit-docs", ("docs/quickstart.md", "docs/example-output.txt"), "Write quick-start example")),
        (13.75, _finish("docs", "The quick start and its example are committed.")),
        (14.25, _bash(M, LOOK, result=FINISHED)),
        (14.25, _finish(M, "All four agents finished, tested and committed their work.")),
        (TYPING[1][0], lambda w: w.draft(M, PROMPT_2, TYPING[1][2])),
        (16.75, _prompt(PROMPT_2)),
        # Review, merge and test as a batch, then close the four agents in parallel.
        (17.25, _review("harbor", harbor)),
        (17.5, _review("orbit", ("docs",))),
        (18, lambda w: w.reply(M, "Each branch holds one reviewed commit. Merging.")),
        (18, _merge_all(harbor)),
        (18.5, _merge("docs")),
        (19, _bash(M, TESTS, result=_tests_ran(6))),
        (19, _bash(M, "python ../orbit/src/orbit.py --short", result="ready")),
        (19.75, lambda w: w.reply(M, "Tests pass in both repos. Closing the agents.")),
        (19.75, _close("api")),
        (20.25, _close("ui")),
        (20.75, _close("tests")),
        (21.25, _close("docs")),
        (22, _bash(M, LOOK, result=DONE)),
        (22, lambda w: w.reply(M, "All four changes are merged and tested. Their agents, worktrees and branches are closed.")),
        (22.25, lambda w: w.status(M, "idle")),
    ]  # fmt: skip
