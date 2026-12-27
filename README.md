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

## Why

When several coding agents are running at once, the hard part is remembering who is doing
what, which worktree each one is in, and which session is waiting on you. agentview keeps all
of that in one terminal, and pairs it with **agentmanager**, a Claude Code session that helps you
coordinate the rest: it can start agents in fresh worktrees and close them once their work is
merged.

## What it shows

- **What wants you, first**: the header starts with counts such as `2 need you, 1 ready to review,
  3 working`, and AGENTS is listed in that order, after agentmanager.
- **AGENTS**: every live interactive Claude Code session and background agent (`--all` adds
  other kinds and ended ones), with what it's doing right now (`editing`, `running tests`,
  `waiting on a subagent`), a loud **`needs you`** when it's blocked on you, how full its
  context window is (`120k ctx`), and any running subagents or agent-team teammates.
- **What came out of it**: a background agent keeps its original task on screen, and when it ends
  its turn, the first line of its own report and what its worktree holds: `ready to review`,
  `finished with uncommitted work`, `finished with no changes`, `failed`, `stopped`, or
  `merged, can be closed`. It stays listed (as `○`) after Claude Code ends its process, for as long
  as its worktree exists. "Ready" means committed and unmerged, not that the work is correct.
- **ACTIVITY**: the most recent tool calls across all agents, with file paths shown relative
  to their worktree.
- **WORKTREES**: every worktree of every repository the agents touch, with a small branch
  graph and ahead/behind counts against the main checkout's branch (origin for the main checkout), uncommitted changes, the agents working in it,
  and a **shared worktree** warning when two active agents are in the same one.
- **TODAY**: how many sessions were active today, with their tool calls and tokens. Agents
  that have since closed still count.

## Install

agentview needs Python 3.10+ and Git.

```bash
pipx install "git+https://github.com/BDSchenck/agentview.git@v0.1.0"
# or
uvx --from "git+https://github.com/BDSchenck/agentview.git@v0.1.0" agentview --demo
# or
python -m pip install "git+https://github.com/BDSchenck/agentview.git@v0.1.0"
```

| | Windows | macOS | Linux |
|---|:---:|:---:|:---:|
| Readout, `--watch`, `--demo`, `--json` | ✓ | ✓ | ✓ |
| Keyboard and mouse selection | ✓ | ✓ | ✓ |
| `spawn`, `close` and `manager` | ✓ | ✓ | ✓ |
| `manager` opens the split pane for you | Windows Terminal | tmux | tmux |

Every change is tested on all three, on Python 3.10 and 3.13.

## Usage

```bash
agentview                 # one snapshot
agentview --watch         # full-screen, refreshes every second (q or Ctrl+C to exit)
agentview --demo          # the synthetic demo above; no Claude Code needed
agentview --demo --with-manager   # as in the animation: agentmanager's session beside it
agentview --json          # the whole snapshot as JSON, for scripts and agents
agentview --json --brief  # the same without recent tool calls, which are most of it
agentview log --since 12h # what spawn, send and close did, including refusals
agentview --root ~/code   # also show repositories under ~/code with no agent in them
agentview --all           # also show other session kinds and ended sessions
```

In `--watch`, ↑/↓ highlights an agent and **Enter (or a click) opens its Claude Code session in the
same pane**: answer its question, press Ctrl+Z, and the readout is back. This works for background
agents ([details](docs/GUIDE.md#opening-an-agent)).

## agentmanager

```bash
agentview manager --root ~/code/harbor --root ~/code/orbit
```

This starts a Claude Code session named **agentmanager** with the readout beside it, and a
[brief](src/agentview/AGENTMANAGER.md) that teaches it this workflow:

1. **You ask for work.** It starts one background agent per task, each on its own branch in a new
   worktree:

   ```bash
   agentview spawn api --repo . --base main --task "Add health responses and tests. Commit the finished work."
   ```

   Longer tasks go in through `--task-file` (`-` for standard input), where the shell cannot
   change them. It can choose a `--model` and `--effort` for each, holds work that depends on
   another agent's, and messages agents with corrections through Claude Code's own tools.

2. **It checks what comes back.** It reviews the diff against the task and runs the repository's
   checks before telling you the work is ready
   ([how it works with agents](docs/GUIDE.md#working-with-agentmanager)).

   With `--agent codex` a task goes to the OpenAI Codex CLI instead, in its own sandbox
   ([Codex agents](docs/GUIDE.md#codex-agents), Linux only).

3. **You ask it to wrap up.** It merges each agent's work with ordinary Git, runs the
   tests, and closes the agent, removing its worktree and branch:

   ```bash
   agentview close api --repo . --merged-into main
   ```

**Close refuses rather than lose work.** It checks that the agent is idle, that nobody else is in
its worktree, and that everything is committed and merged. It never forces anything
([what it checks](docs/GUIDE.md#what-close-checks)).

> [!WARNING]
> **Permissions are bypassed by default.** agentmanager and the agents it spawns run with
> `--dangerously-skip-permissions`. A worktree keeps their changes apart, but it is not a sandbox.
> Pass `--ask-permissions` to keep Claude Code's prompts ([details](docs/GUIDE.md#permissions)).

## How it works

```mermaid
flowchart LR
  S[Session registry] --> B[SnapshotBuilder]
  T[Transcript tails] --> B
  U[Usage ledger] --> B
  G[Read-only Git queries] --> B
  B --> M[(Immutable snapshot)]
  M --> R[Terminal readout]
  M --> J[--json]
  J --> A[agentmanager]
  A -- spawn / close --> C[Guarded lifecycle]
  C --> W[Worktrees and background agents]
```

agentview joins three local sources into one immutable snapshot per frame: Claude Code's session
registry, bounded tails of its transcripts, and read-only Git queries. The terminal readout and
`--json` both read that snapshot. The demo isn't a mock-up of it: it writes a synthetic Claude Code
home, changes real Git repositories in a temporary folder, and lets the normal readers do the rest.

- **Local and private.** No server, telemetry, hooks or settings changes, and it never takes Git's
  index lock from a working agent ([privacy](docs/GUIDE.md#privacy)).
- **Defensive.** Malformed or hostile session files are skipped, and escape sequences are stripped
  from everything displayed ([what it trusts](SECURITY.md)).
- **Tested.** Over 500 tests on Windows, macOS and Linux, including real Git repositories and real
  pseudo-terminals, with strict typing throughout.

## More

- [Guide](docs/GUIDE.md): opening agents, closing them, permissions, privacy and limitations
- [Troubleshooting](docs/TROUBLESHOOTING.md)
- [Architecture](docs/ARCHITECTURE.md), including the JSON schema
- [Contributing](CONTRIBUTING.md) · [Changelog](CHANGELOG.md) · [Security](SECURITY.md)

Licensed under the [MIT license](LICENSE).
