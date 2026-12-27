# Guide

## Opening an agent

In `--watch`, ↑/↓ (or j/k) highlights an agent, and Enter or a click on its row runs
`claude attach <job id>` in that same pane, so you can answer a question or approve a prompt.
For a Codex agent that has finished it runs `codex resume <id>` instead
(see [Codex agents](#codex-agents)). The readout resumes when that command exits; how you leave an attached session is up to
Claude Code (in v2.1.332, Ctrl+Z leaves it running and brings the readout back). Only background agents can be opened like this; an interactive session is already
in a terminal of its own. Clicks need a terminal that reports them (Windows Terminal, iTerm2,
most Linux terminals, tmux).

When there are more agents than lines, AGENTS scrolls with the highlight and says how many are
above and below. Esc removes the highlight and returns to the most urgent ones.

## Reading the header and the statuses

The header counts what wants you, most urgent first. AGENTS is in the same order, after
agentmanager:

| Header | Agents |
|---|---|
| `need you` | waiting for an answer or an approval |
| `failed` | ended with an error |
| `ready to review` | ended with committed, unmerged work |
| `to check` | ended with uncommitted work, stopped, or ended with nothing to merge |
| `working` | busy, or between steps; agentmanager itself is not counted |
| `to close` | merged, so `agentview close` can remove them |

`needs you 6h` is the time since the agent began to wait. `quiet 25m` marks a busy agent when
neither it nor its subagents have recorded anything for over 10 minutes. That is not necessarily a
problem: a long build or test run is just as silent. A stopped or failed agent also says when its
worktree still holds unmerged commits or uncommitted work.

## Choosing what is shown

`--root` can be repeated, or set once with `AGENTVIEW_ROOTS` (`os.pathsep`-separated).
agentview finds Claude Code's files through `CLAUDE_CONFIG_DIR`, defaulting to `~/.claude`.

## Choosing an agent's model and effort

`agentview spawn` takes an optional `--model` (an alias such as `sonnet`, or a full model name)
and `--effort` (`low`, `medium`, `high`, `xhigh` or `max`), and passes them to Claude Code:

```bash
agentview spawn typos --repo . --base main --model sonnet --effort low --task "Fix the typos in docs/. Commit."
```

Without them Claude Code uses its own defaults. agentmanager leaves them out unless the work is
clearly simple or hard, or you say which to use. agentview checks the form of a model name, not
whether your account can use it.

## Codex agents

The readout lists OpenAI Codex CLI sessions beside Claude Code's, marked `codex`. On Linux, agentview
can also start them. You need the `codex` command on `PATH` and to be signed in (`codex login`):

```bash
agentview spawn api --repo . --base main --agent codex --task "Add GET /health with tests. Commit."
agentview wait api --repo . --timeout 1h
agentview send api --repo . --message "Also cover the error case. Commit."
agentview close api --repo . --merged-into main
```

Everything about the worktree, branch, record, history and `close` is as for a Claude Code agent.
What differs:

- **It runs once and ends.** `codex exec` works through its task and exits. While it runs, nobody can
  open it, message it or answer it. Afterwards `agentview send` continues the same session, and Enter in
  the readout opens it with `codex resume` in that pane, in Codex's own sandbox and with its approval
  prompts (Codex may first ask whether you trust the folder). To open it yourself, use the whole
  command spawn printed: a bare `codex resume <id>` fails, because Codex cannot find the permissions
  of the run. Quit Codex again before you send or close.
- **It is sandboxed.** By default Codex's own sandbox lets it write only to its worktree, what a commit
  needs in the repository's Git folder, and temporary folders. That guards against accidents, not
  attacks: it can read your files and use the network. Package caches go to
  `/tmp/agentview-cache-<uid>`. `--no-sandbox` turns the sandbox off, for its follow-ups too.
- **It never asks.** So `--ask-permissions` is refused with `--agent codex`, also when it comes from
  `agentview manager --ask-permissions`.
- **Close never stops it.** It refuses while Codex runs, while the session is open anywhere, or when
  that cannot be told. Codex keeps the session itself; agentview deletes only the run's output.
- `--effort` also takes `none`, `minimal` and `ultra`.
- **TODAY leaves Codex out**: its agents, tool calls and tokens are not in those totals.

agentmanager's messages and idle notices (`SendMessage`) do not reach Codex agents. It uses `send`, and
runs `wait` in the background, which ends when the agent does.

`agentview wait` works for both kinds of agent. It prints one line and exits with 0 (finished), 1
(failed or stopped), 5 (needs you) or 6 (still working after `--timeout`, by default 30 minutes).
Other codes mean that it could not wait, for example 4 when no such agent is known.

## Giving an agent a longer task

Inside double quotes, a shell expands backticks and `$`, so a task that mentions code can arrive
changed. `--task-file` reads it from a UTF-8 file, or from standard input with `-`, and passes it on
byte for byte (at most 8 KiB). Quote the heredoc's marker:

```bash
agentview spawn api --repo . --base main --task-file - <<'END_TASK'
Make `GET /health` return $VERSION. Add tests. Commit the finished work.
END_TASK
```

## When an agent does not start

Spawn passes on the start of what Claude Code said. If the launch definitely failed, Claude Code lists
no new job for it and the new worktree and branch are untouched, spawn removes them, so the same
command can be run again. Otherwise it keeps them and says how to continue.

## Working with agentmanager

You can hand agentmanager a whole piece of work and let it run:

```text
Add rate limiting to the API and a settings page for it. Merge each part once its checks pass.
```

- **It splits the work** by the files each agent owns, starts independent parts together (about
  three or four at a time unless you ask for more) and lists what is queued. Work that depends on
  another part waits until that part is merged, so it asks you first unless, as here, your
  request already allows the merge.
- **It talks to its agents** with Claude Code's own messaging tools. It is told when one
  goes idle, and can send corrections, follow-up work and results another agent needs. It does
  not answer questions or permission requests meant for you. If your Claude Code
  lacks these tools it says so and works without them.
- **It checks before it reports.** It reads the agent's report, reviews the diff against the
  task, runs the repository's checks in that worktree, and gets a second review for substantial
  or risky changes. After about two rounds of corrections it gives you what remains.

These are instructions to a Claude Code session, not guarantees. What `close` checks is enforced.

## What happened while you were away

Ask agentmanager, or run `agentview log --since 12h` (`30m`, `2d` and `1w` work too):

```text
2026-01-15 09:12 started: api in harbor from 4f1c2ab90 job 1b2c3d4e
2026-01-15 10:40 close refused: api in harbor (unmerged)
2026-01-15 10:52 closed: api in harbor merged at 9d03e7711
```

It holds what `agentview spawn`, `send` and `close` did, not what the agents did. A command whose arguments
could not be read, or that was killed, leaves no entry. Agents of another Claude home
(`CLAUDE_CONFIG_DIR`) have a history of their own. About a thousand to two thousand of the newest
entries are kept. Delete `~/.agentview/history/` to clear it; nothing depends on it.

## What close checks

Close stops the agent (`claude stop`), removes it from Claude Code's list (`claude rm`),
removes its worktree and deletes its branch. It checks everything before stopping
anything, and refuses if the agent is busy or waiting on you (by Claude Code's account or
agentview's), has unfinished subagents, shares its worktree with another session (or
agentview cannot read enough to rule that out), or if the worktree has uncommitted, untracked or hidden changes, ignored files other than caches like
`__pycache__`, or work that is not merged. If something changes after the agent is stopped,
close keeps the worktree and branch and reports exactly which steps were done. Nothing is
forced, and agentview never signals an agent's process itself.

If agentmanager itself last ran a command inside the worktree, it counts as working there. Close then
says so; any separate command run from the main checkout moves it out.

Claude Code may end a finished agent's process by itself after a while. Close works then too: there
is nothing left to stop, and every other check still applies.

agentmanager asks before merging or closing anything unless your request already says to, as
"merge all four into main and close the agents" does. Both commands also take `--json` and
print one JSON object, which is how agentmanager reads their results.

## Permissions

**Permissions are bypassed by default.** agentmanager and the agents it spawns run with
`--dangerously-skip-permissions`, so they act without asking. Each worker's worktree keeps its
changes apart from everyone else's, but it is not a sandbox: an agent can run any command you
could. Pass `--ask-permissions` to `agentview manager` to keep Claude Code's prompts for
agentmanager and every agent it spawns, or to a single `agentview spawn`. Agents then show
`needs you` until you open them and approve. Claude Code may ask
you to accept bypass mode once interactively, and refuses it when running as root on Linux.

## Setup

**One-time setup per repository:** Claude Code only starts background agents in folders it
trusts. Run `claude` once in the repository and accept the trust prompt; worktrees created
beside it are then trusted too. Spawn needs a Claude Code with background agents
(`claude --bg`; tested with v2.1.332) and the `claude` command on `PATH`.

`agentview manager --continue` reopens the last agentmanager conversation held in the current
directory, or starts a new one if there is none or it is still open. `--remote-control [NAME]`
connects the session to Claude Code's Remote Control, so you can reach it from your phone or
claude.ai/code. Together they suit a machine that starts agentmanager by itself.

In other terminals, `agentview manager` prints the command to run the readout in a second
window.

## What it reads

agentview reads these local sources and joins them into one snapshot per frame:

| Source | What it gives |
|---|---|
| `~/.claude/sessions/*.json` | One file per running session: its status (`busy`, `idle`, `waiting`), name, folder and kind (`interactive`, or `bg` for a background agent). Every entry gets a PID liveness check, since crashed sessions can leave files behind. |
| `~/.claude/projects/<folder>/<session>.jsonl` | Transcripts. Only a bounded tail is read (256 KB, widening to 4 MB if needed) to find the latest prompt, the current activity, recent tool calls and subagents. TODAY totals read forward incrementally instead. |
| `claude agents --json --all` | Claude Code's own list of background agents, including finished ones: how each one ended. Asked at most every few seconds; without it the readout still works, without outcomes. |
| `~/.codex/sessions` and `thread-writer-locks` (or `$CODEX_HOME`) | Codex CLI sessions: a bounded tail of each recent one, and which are still running. |
| `git worktree list`, `git status`, `git rev-list`, `git diff --shortstat` | Repository and worktree state, read-only, cached, and bounded per refresh in watch mode. |

Each agent is placed in the worktree that contains its current working directory. File paths
in tool calls are placed the same way. The renderer and `--json` both read the same immutable
snapshot. See [ARCHITECTURE.md](ARCHITECTURE.md) for the details and the JSON schema.

## The demo

The readout in the demo isn't faked. The demo writes a synthetic Claude Code home and real
Git repositories into a temporary folder and plays a 26-second script against them: worktrees
are really added, edited, committed, merged and removed, and the normal readers do the rest.
What the sessions say is scripted: the commands shown are never run, and their output (test
results, spawn and close JSON) is prepared text, except the list of commits before the merge,
which is really read from the demo's repositories. The toy projects' final state is
real, though, and the test suite checks that their tests pass and the quick start works. The
left pane is drawn from agentmanager's transcript in Claude Code's style; it is not Claude
Code. The README animation is recorded the same way by
[`scripts/record_demo.py`](../scripts/record_demo.py), using nothing but Rich's SVG export and
some CSS.

## Privacy

Collecting a snapshot only reads: local Claude Code files, and local Git queries with
`--no-optional-locks`, so it never takes Git's index lock from a working agent. It doesn't
upload anything, install hooks or change any settings, and it strips escape sequences from
everything it prints. `agentview spawn` and `close` change things on purpose: they create and remove worktrees and branches named `agentview/<name>`, start and
stop agents through Claude Code's own commands, and keep a small record per agent (names, ids
and paths, never the task) under `~/.agentview/`, with a history of what they did (the same, plus
times, commit ids and result codes) that only you can read. `agentview send` starts Codex again. The output
of a Codex agent's latest run, which can quote its task and files, is kept in
`~/.agentview/codex/`, readable by you only, until the agent is closed; that of a launch that failed
stays there until you delete it. Git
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
- agentmanager is always red, here and in Claude Code. Other agents' colours are stable per
  session but may not match a colour chosen with `/color`, which agentview does not read.
- The shared-worktree warning means two active agents are in one worktree, not that they
  touched the same file.
- The branch graph is a schematic. The exact ahead/behind numbers are printed beside it.
  They compare a linked worktree with the main checkout's branch, and the main checkout with
  `origin/HEAD` (see [ARCHITECTURE.md](ARCHITECTURE.md#git)). The trunk named beside a repository is
  the main checkout's.
- spawn and close manage only agents that spawn started, in the repository you name; they
  never adopt other sessions. Merging is left to ordinary Git. Close refuses rather than
  forcing anything, so cleaning up abandoned work is a manual job.
- Codex agents can be started on Linux only, and `spawn` and `close` need `claude` on `PATH` for them
  too, to see who is in a worktree. Codex does not record that it waits for an approval, so a Codex
  conversation of your own shows as working then.
- Background agents need Claude Code with `claude --bg`. Agent-team teammates appear as
  subagents of their lead (tested in in-process mode; split-pane teammates are untested).
- In a partial clone, Git older than 2.46 may fetch missing objects while agentview measures a
  worktree (newer Git honours the `GIT_NO_LAZY_FETCH` setting agentview passes).
