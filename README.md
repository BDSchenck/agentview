# agentview

[![CI](https://github.com/BDSchenck/agentview/actions/workflows/ci.yml/badge.svg)](https://github.com/BDSchenck/agentview/actions/workflows/ci.yml)
![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue)
![Typed: mypy strict](https://img.shields.io/badge/mypy-strict-blue)
![Windows, macOS, Linux](https://img.shields.io/badge/os-windows%20%7C%20macos%20%7C%20linux-lightgrey)
[![MIT license](https://img.shields.io/badge/license-MIT-green)](LICENSE)

**A live terminal readout for Claude Code agents and Git worktrees, and a manager that starts
and closes agents in worktrees of their own.**

**Runs on Windows, macOS and Linux.**

<img src="docs/demo.svg" alt="Left: agentmanager's Claude Code session. Right: the agentview readout. agentmanager spawns four agents into new Git worktrees; they edit, test and commit; then it merges their work and closes them, leaving it alone again" width="100%">

<sub>Two prompts: delegate four tasks, then merge and close. Left, agentmanager's Claude Code session (simulated from the demo's transcript); right, agentview. The sessions, their output and the question answered from the readout are scripted; the Git worktrees, commits and merges are real, read by the same code agentview uses for live sessions. ([still frame](docs/screenshot.svg))</sub>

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

- **AGENTS**: every live interactive Claude Code session and background agent (`--all` adds
  other kinds and ended ones), with what it's doing right now (`editing`, `running tests`,
  `waiting on a subagent`), a loud **`needs you`** when it's blocked on you, how full its
  context window is (`120k ctx`, to the nearest 10k; `1.2m`, to the nearest 100k, above a million), its latest
  prompt, and any running subagents or agent-team teammates.
  agentmanager is always listed first.
- **ACTIVITY**: the most recent tool calls across all agents, with file paths shown relative
  to their worktree.
- **WORKTREES**: every worktree of every repository the agents touch, with a small branch
  graph against trunk, ahead/behind counts, uncommitted changes, the agents working in it,
  and a **shared worktree** warning when two active agents are in the same one.
- **TODAY**: how many sessions were active today, with their tool calls and tokens. Agents
  that have since closed still count.

## Install

agentview needs Python 3.10+ and Git. Install it from GitHub:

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
agentview --root ~/code   # also show repositories under ~/code with no agent in them
agentview --all           # also show other session kinds and ended sessions
```

In `--watch`, ↑/↓ (or j/k) highlights an agent, and Enter or a click on its row runs
`claude attach <job id>` in that same pane, so you can answer a question or approve a prompt.
The readout resumes when that command exits; how you leave an attached session is up to
Claude Code (in v2.1.332, Ctrl+Z leaves it running and brings the readout back). Only background agents can be opened like this; an interactive session is already
in a terminal of its own. Clicks need a terminal that reports them (Windows Terminal, iTerm2,
most Linux terminals, tmux). This is new in 0.1.0 and has had less real-world use than the
rest of the readout.

`--root` can be repeated, or set once with `AGENTVIEW_ROOTS` (`os.pathsep`-separated).
agentview finds Claude Code's files through `CLAUDE_CONFIG_DIR`, defaulting to `~/.claude`.

## agentmanager

```bash
agentview manager --root ~/code/harbor --root ~/code/orbit
```

This opens the readout in a split pane (tmux, or Windows Terminal) and starts a Claude Code
session named **agentmanager** in the current pane, with a [brief](src/agentview/AGENTMANAGER.md)
that teaches it the workflow in the demo:

1. **You ask for work.** agentmanager splits it into focused tasks and starts one agent per
   task, each a Claude Code background agent in a new worktree on its own branch:

   ```bash
   agentview spawn api --repo . --base main --task "Add health responses and tests. Commit the finished work."
   ```

   The agents show up in the readout as they start. Look in on one, or answer its question,
   with the `claude attach <id>` command that spawn prints.

2. **You ask it to wrap up.** agentmanager reviews each agent's work, merges it with ordinary
   Git, runs the tests, and closes the agent:

   ```bash
   agentview close api --repo . --merged-into main
   ```

   Close stops the agent (`claude stop`), removes it from Claude Code's list (`claude rm`),
   removes its worktree and deletes its branch. It checks everything before stopping
   anything, and refuses if the agent is busy or waiting on you (by Claude Code's account or
   agentview's), has unfinished subagents, shares its worktree with another session (or
   agentview cannot read enough to rule that out), or if the worktree has uncommitted, untracked or hidden changes, ignored files other than caches like
   `__pycache__`, or work that is not merged. If something changes after the agent is stopped,
   close keeps the worktree and branch and reports exactly which steps were done. Nothing is
   forced, and agentview never signals an agent's process itself.

agentmanager asks before merging or closing anything unless your request already says to, as
"merge all four into main and close the agents" does. Both commands also take `--json` and
print one JSON object, which is how agentmanager reads their results.

**Permissions are bypassed by default.** agentmanager and the agents it spawns run with
`--dangerously-skip-permissions`, so they act without asking. Each worker's worktree keeps its
changes apart from everyone else's, but it is not a sandbox: an agent can run any command you
could. Pass `--ask-permissions` to `agentview manager` to keep Claude Code's prompts for
agentmanager and every agent it spawns, or to a single `agentview spawn`. Agents then show
`needs you` until you open them and approve. Claude Code may ask
you to accept bypass mode once interactively, and refuses it when running as root on Linux.

**One-time setup per repository:** Claude Code only starts background agents in folders it
trusts. Run `claude` once in the repository and accept the trust prompt; worktrees created
beside it are then trusted too. Spawn needs a Claude Code with background agents
(`claude --bg`; tested with v2.1.332) and the `claude` command on `PATH`.

In other terminals, `agentview manager` prints the command to run the readout in a second
window.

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

agentview reads three local sources and joins them into one snapshot per frame:

| Source | What it gives |
|---|---|
| `~/.claude/sessions/*.json` | One file per running session: its status (`busy`, `idle`, `waiting`), name, folder and kind (`interactive`, or `bg` for a background agent). Every entry gets a PID liveness check, since crashed sessions can leave files behind. |
| `~/.claude/projects/<folder>/<session>.jsonl` | Transcripts. Only a bounded tail is read (256 KB, widening to 4 MB if needed) to find the latest prompt, the current activity, recent tool calls and subagents. TODAY totals read forward incrementally instead. |
| `git worktree list`, `git status`, `git rev-list`, `git diff --shortstat` | Repository and worktree state, read-only, cached, and bounded per refresh in watch mode. |

Each agent is placed in the worktree that contains its current working directory. File paths
in tool calls are placed the same way. The renderer and `--json` both read the same immutable
snapshot. See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the details and the JSON schema.

The readout in the demo isn't faked. The demo writes a synthetic Claude Code home and real
Git repositories into a temporary folder and plays a 26-second script against them: worktrees
are really added, edited, committed, merged and removed, and the normal readers do the rest.
What the sessions say is scripted: the commands shown are never run, and their output (test
results, spawn and close JSON) is prepared text, except the list of commits before the merge,
which is really read from the demo's repositories. The toy projects' final state is
real, though, and the test suite checks that their tests pass and the quick start works. The
left pane is drawn from agentmanager's transcript in Claude Code's style; it is not Claude
Code. The README animation is recorded the same way by
[`scripts/record_demo.py`](scripts/record_demo.py), using nothing but Rich's SVG export and
some CSS.

## Privacy

Collecting a snapshot only reads: local Claude Code files, and local Git queries with
`--no-optional-locks`, so it never takes Git's index lock from a working agent. It doesn't
upload anything, install hooks or change any settings, and it strips escape sequences from
everything it prints. `agentview spawn` and `close` change things on purpose: they create and remove worktrees and branches named `agentview/<name>`, start and
stop agents through Claude Code's own commands, and keep a small record per agent (names, ids
and paths, never the task) under `~/.agentview/`. Git
itself still honours your repository configuration, as it does for `git status` (Git LFS
filters, for example), and that includes repositories agentview finds through an agent's
working directory, not only the ones you name with `--root`. Prompts, paths and commands can
appear on screen and in `--json`, so use the rendered `--demo` readout for public screenshots
(`--demo --json` still contains its temporary folder's path and the demo's process id).
`--demo` only writes inside its own temporary folder and removes it on exit; `agentview
manager`, and any session you open from the readout, are Claude Code doing whatever you ask.

## Limitations

- Claude Code's local file formats are undocumented and can change. agentview reads them
  defensively and was developed against Claude Code v2.1.
- It shows sessions on this machine only, not other hosts or WSL distributions.
- Working phrases and subagent state are inferred from transcripts.
- Agent colours are stable per session but may not match the colour chosen with `/color`,
  because Claude Code doesn't record that choice anywhere agentview can read.
- The shared-worktree warning means two active agents are in one worktree, not that they
  touched the same file.
- The branch graph is a schematic. The exact ahead/behind numbers are printed beside it.
- spawn and close manage only agents that spawn started, in the repository you name; they
  never adopt other sessions. Merging is left to ordinary Git. Close refuses rather than
  forcing anything, so cleaning up abandoned work is a manual job.
- Background agents need Claude Code with `claude --bg`. Agent-team teammates appear as
  subagents of their lead (tested in in-process mode; split-pane teammates are untested).
- In a partial clone, Git older than 2.46 may fetch missing objects while agentview measures a
  worktree (newer Git honours the `GIT_NO_LAZY_FETCH` setting agentview passes).

## Troubleshooting

- **"no agents running"**: agentview shows live interactive sessions and background agents
  from `~/.claude/sessions` (or `$CLAUDE_CONFIG_DIR/sessions`). Run `agentview --all` to
  include other kinds and ended sessions, and `agentview --json` to see exactly what was read.
- **A repository is missing**: only repositories that an agent is working in are shown, unless
  you add `--root DIR` (or `AGENTVIEW_ROOTS`).
- **Worktree numbers show `?`**: Git could not measure that worktree within its 2-second
  timeout, or `git` is not on `PATH` (a notice line says so).
- **`agentview manager` refuses to start Claude on Windows**: an npm-installed `claude.cmd` is
  a batch file, which Windows runs through `cmd.exe`, so agentview refuses to run it when its
  path or the brief's path contains `%`, `&`, `^`, `!`, `|`, `<`, `>` or quotes. Install the
  native Claude Code binary, or use plainer paths. The same applies to `agentview spawn`, whose
  task is passed as an argument.
- **spawn says Claude Code does not trust the repository**: run `claude` once in the folder it
  names, accept the trust prompt, and run the same spawn again. The new worktree and branch
  are removed first; if anything changed them in the meantime they are kept, and the message
  says how to remove them.
- **spawn says the launch is unconfirmed**: the worktree and its record were kept. Check
  `claude agents` and the readout before trying again, so you don't start a second copy.
  `agentview close <name> --repo . --merged-into <base>` cleans up an unused worktree.
- **close refuses**: it says why, normally before stopping anything (if the worktree changed
  during shutdown, the agent is stopped but the worktree is kept, and `completed` says so).
  Wait for a busy agent, answer one that needs you (`claude attach <id>`), commit or remove
  stray files, or merge the work first.
- **"another agentview spawn or close is running"**: they run one at a time, and each waits up
  to two minutes for its turn. If none is running, delete the lock file the message names.

## Development

See [CONTRIBUTING.md](CONTRIBUTING.md), and [SECURITY.md](SECURITY.md) for what agentview trusts.
Licensed under the [MIT license](LICENSE).
