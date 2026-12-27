# agentview

[![CI](https://github.com/BDSchenck/agentview/actions/workflows/ci.yml/badge.svg)](https://github.com/BDSchenck/agentview/actions/workflows/ci.yml)
![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue)
![Typed: mypy strict](https://img.shields.io/badge/mypy-strict-blue)
[![MIT license](https://img.shields.io/badge/license-MIT-green)](LICENSE)

**A live terminal readout for Claude Code agents and Git worktrees, and a manager that starts
and closes agents in worktrees of their own.**

**Runs on Windows, macOS and Linux.**

<img src="docs/demo.svg" alt="Left: agentmanager's Claude Code session. Right: the agentview readout. agentmanager spawns four agents into new Git worktrees; they edit, test and commit; then it merges their work and closes them, leaving it alone again" width="100%">

<sub>The Claude Code sessions are simulated and scripted; the Git worktrees, commits and merges are real. ([still frame](docs/screenshot.svg))</sub>

## Try it in 30 seconds

No Claude Code needed: the demo builds its own temporary repositories and removes them on exit.

```bash
pipx install "git+https://github.com/BDSchenck/agentview.git@v0.1.0"
agentview --demo --with-manager
```

When several coding agents run at once, the hard part is remembering who is doing what, which
worktree each one is in, and which session is waiting on you. agentview keeps that in one terminal,
and pairs it with **agentmanager**, a Claude Code session that starts agents in fresh worktrees and
closes them once their work is merged.

## What it shows

- **What wants you, first**: the header counts it (`2 need you, 1 ready to review, 3 working`), and
  AGENTS is listed in that order, after agentmanager.
- **AGENTS**: every running Claude Code and Codex session with what it is doing right now (`editing`,
  `running tests`, `waiting on a subagent`), a loud **`needs you`** when it is blocked on you, how
  full its context window is, and its running subagents.
- **What came out of it**: a background agent's original task and, once it has ended its turn, the
  first line of its own report and what its worktree holds, such as `ready to review` or `finished
  with uncommitted work`. "Ready" means committed and unmerged, not that the work is correct.
- **ACTIVITY**: the latest tool calls of all agents, with file paths relative to their worktree.
- **WORKTREES**: every worktree of every repository the agents touch, with a small branch graph,
  uncommitted changes, the agents in it, and a **shared worktree** warning when two active agents are
  in the same one.
- **TODAY**: sessions, tool calls and tokens of the day, closed agents included.

## Install

agentview needs Python 3.10+ and Git.

```bash
pipx install "git+https://github.com/BDSchenck/agentview.git@v0.1.0"
# or
python -m pip install "git+https://github.com/BDSchenck/agentview.git@v0.1.0"
```

| | Windows | macOS | Linux |
|---|:---:|:---:|:---:|
| Readout, `--watch`, `--demo`, `--json`, keyboard and mouse | ✓ | ✓ | ✓ |
| `spawn`, `close` and `manager` | ✓ | ✓ | ✓ |
| `manager` opens the split pane for you | Windows Terminal | tmux | tmux |
| Codex agents (`spawn --agent codex`, `send`) | | | ✓ |

## Usage

```bash
agentview                 # one snapshot
agentview --watch         # full-screen, refreshes every second (q or Ctrl+C to exit)
agentview --json          # the whole snapshot as JSON; --brief leaves out the tool calls
agentview --root ~/code   # also show repositories under ~/code with no agent in them
agentview --all           # also show other session kinds and ended sessions
agentview log --since 12h # what spawn, send and close did, including refusals
```

In `--watch`, ↑/↓ highlights an agent and **Enter (or a click) opens its session in the same pane**:
answer its question, press Ctrl+Z, and the readout is back
([details](docs/GUIDE.md#opening-an-agent)).

## agentmanager

```bash
agentview manager --root ~/code/harbor --root ~/code/orbit
```

This starts a Claude Code session named **agentmanager** with the readout beside it. Ask it for work,
and it starts one background agent per task, each on its own branch in a new worktree; reviews what
comes back; and, when you say so, merges it and closes the agents. It uses commands that you can run
as well:

```bash
agentview spawn api --repo . --base main --task "Add health responses and tests. Commit the finished work."
agentview close api --repo . --merged-into main
```

**Close refuses rather than lose work.** It checks that the agent is idle, that nobody else is in
its worktree, and that everything is committed and merged. It never forces anything
([what it checks](docs/GUIDE.md#what-close-checks)).

> [!WARNING]
> **Permissions are bypassed by default.** agentmanager and the agents it spawns run with
> `--dangerously-skip-permissions`. A worktree keeps their changes apart, but it is not a sandbox.
> Pass `--ask-permissions` to keep Claude Code's prompts ([details](docs/GUIDE.md#permissions)).

## Good to know

- **Local and private.** No server, telemetry, hooks or settings changes
  ([privacy](docs/GUIDE.md#privacy)).
- **Defensive.** Malformed or hostile session files are skipped, and escape sequences are stripped
  from everything displayed ([what it trusts](SECURITY.md)).
- **Tested.** Over 800 tests on Windows, macOS and Linux, with real Git repositories and real
  pseudo-terminals, and strict typing throughout. The demo is no mock-up: it feeds the normal readers.

## More

- [Guide](docs/GUIDE.md): the readout, agentmanager, closing, Codex agents, permissions, limitations
- [Troubleshooting](docs/TROUBLESHOOTING.md)
- [Architecture](docs/ARCHITECTURE.md), including the JSON schema
- [Contributing](CONTRIBUTING.md) · [Changelog](CHANGELOG.md) · [Security](SECURITY.md)

Licensed under the [MIT license](LICENSE).
