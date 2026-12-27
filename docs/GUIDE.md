# Guide

- [The readout](#the-readout): opening an agent, what the words mean, choosing what is shown
- [agentmanager](#agentmanager): setup, working with it, how it keeps its place, permissions
- [spawn, land and close](#spawn-land-and-close): model, longer tasks, pull requests, what close
  checks, the log
- [Codex agents](#codex-agents)
- [Privacy](#privacy) and [limitations](#limitations)

## The readout

### Opening an agent

In `--watch`, ↑/↓ (or j/k) highlights an agent, and Enter or a click on its row opens its session in
that same pane, so you can answer a question or approve a prompt: `claude attach <job id>`, or
`codex resume <id>` for a [Codex agent](#codex-agents) that has finished. The readout returns when
that command exits. How you leave an attached session is up to Claude Code: in v2.1.332, Ctrl+Z leaves
it running.

Only background agents open like this; an interactive session already has a terminal of its own.
Clicks need a terminal that reports them (Windows Terminal, iTerm2, most Linux terminals, tmux).

When there are more agents than lines, AGENTS scrolls with the highlight and says how many are above
and below. Esc removes the highlight and returns to the most urgent ones.

### Reading the header and the statuses

The header counts what wants you, most urgent first. AGENTS is in the same order, after
agentmanager:

| Header | Agents |
|---|---|
| `need you` | waiting for an answer or an approval, or built a risky change that waits for your OK |
| `failed` | ended with an error |
| `ready to review` | ended with committed, unmerged work |
| `to check` | ended with uncommitted work, stopped, or ended with nothing to merge |
| `working` | busy, or between steps; agentmanager itself is not counted |
| `to close` | merged, so `agentview close` can remove them |

- `needs you 6h` is the time since the agent began to wait.
- `quiet 25m` marks a busy agent when neither it nor its subagents have recorded anything for over 10
  minutes. That need not be a problem: a long build is just as silent.
- `120k ctx` is how much of its context window the agent used in its last call.
- `○` marks an agent whose process Claude Code has ended. It stays listed while its worktree exists,
  and opens like any other.
- A stopped or failed agent also says when its worktree still holds unmerged commits or uncommitted
  work.
- An agent whose work is being landed shows [where its pull request stands](#land) instead of `ready
  to review`, and is counted only when it `needs your OK`. The agent `land-NAME` is counted like any
  other.

### Choosing what is shown

`--root` can be repeated, or set once with `AGENTVIEW_ROOTS` (`os.pathsep`-separated).
agentview finds Claude Code's files through `CLAUDE_CONFIG_DIR`, defaulting to `~/.claude`, and
Codex's through `CODEX_HOME`, defaulting to `~/.codex`.

## agentmanager

### Setup

Claude Code only starts background agents in folders it trusts. Once per repository, run `claude` in
it and accept the trust prompt; worktrees created beside it are then trusted too. Spawn needs the
`claude` command on `PATH`, in a version with background agents (`claude --bg`; tested with v2.1.332).

`agentview manager` opens the readout in a split pane in tmux and Windows Terminal. In other terminals
it prints the command to run in a second window.

`agentview manager --continue` reopens the last agentmanager conversation held in the current
directory, or starts a new one if there is none or agentmanager is still open there. If agentmanager had
[open work](#how-it-keeps-its-place), it goes on with that by itself. `--remote-control [NAME]`
connects the session to Claude Code's Remote Control, so you can reach it from your phone or
claude.ai/code. Together they suit a machine that starts agentmanager by itself.

### Working with agentmanager

You can hand agentmanager a whole piece of work and let it run:

```text
Add rate limiting to the API and a settings page for it. Land each part once its checks pass.
```

- **It writes a brief first**: your own words, what is not included, and examples that show when it is
  done. It shows you that of normal work, and waits for your yes on anything risky.
- **It fits the process to the work**: a question needs no brief and no landing, a few tiny changes go
  together, and of large work the first part is built alone, to correct the plan for the rest.
- **Claude builds.** If you allow Codex, agentmanager uses it for independent tests, audits and work that a
  builder has failed at, and for new work when Claude reaches its usage limit.
- **It splits the work** by the files each agent owns, starts independent parts together (about
  three or four at a time unless you ask for more) and lists what is queued. Work that depends on
  another part waits until that part is merged, so it asks you first unless, as here, your
  request already allows that.
- **It talks to its agents** with Claude Code's own messaging tools. It is told when one
  goes idle, and can send corrections, follow-up work and results another agent needs. It does
  not answer questions or permission requests meant for you. If your Claude Code
  lacks these tools it says so and works without them.
- **It has finished work reviewed by someone else**, with [`agentview land`](#land), and then shows you
  each example of the brief working. It reviews and merges by itself only if you ask for that.
- **It asks before landing, merging or closing** anything unless your request already says to, as
  "merge all four into main and close the agents" does, and before the first push to GitHub from a
  repository.

These are [instructions to a Claude Code session](../src/agentview/AGENTMANAGER.md), not guarantees.
What `close` checks is enforced.

### How it keeps its place

Claude Code compacts a long conversation into a summary, and a crash or a power cut can end one. So
agentmanager is told to keep what matters in files that only it writes: a brief for each request in
`~/.agentview/briefs/`, with your own words, and its open promises in `~/.agentview/now.md`.

`agentview manager` gives its session two hooks for this. They are on that session's command line, not in
your settings, so your other sessions do not have them, nor do the agents that it starts.

- **When it starts, resumes, or has been cleared or compacted** (`SessionStart`), it gets the line
  "Reconcile before acting; these notes may be stale." and the content of `now.md`. Without that file it
  gets nothing. If the file cannot be read or is over 6 KiB, it gets one line that says so and where else to
  look.
- **Before a compaction** (`PreCompact`), it gets a short instruction on what the summary has to keep.
  Claude Code shows you that text when it is done.

After `agentview manager --continue`, agentmanager goes on with the work in `now.md` without waiting for a
message, unless an agentmanager is still open, in this or any other directory: then the work is left to that
one. If there is no conversation to reopen, it goes on in a new one. That one, or a reopened one that began
with `/clear`, is not red in Claude Code until you type `/color red`; `agentview manager` says when that is
so. To have it forget its open work, delete `now.md` or empty it. When a piece of work is done, `/clear`
starts a fresh conversation at little cost; agentmanager is shown `now.md` again, and reads the briefs it needs.

### Permissions

**Permissions are bypassed by default.** agentmanager and the agents it spawns run with
`--dangerously-skip-permissions`, so they act without asking. Each worker's worktree keeps its
changes apart from everyone else's, but it is not a sandbox: an agent can run any command you
could. Pass `--ask-permissions` to `agentview manager` to keep Claude Code's prompts for
agentmanager and every agent it spawns, or to a single `agentview spawn`. Agents then show
`needs you` until you open them and approve. Claude Code may ask
you to accept bypass mode once interactively, and refuses it when running as root on Linux.

## spawn, land and close

`agentview spawn NAME` creates the branch `agentview/NAME` and the worktree `<repo>-NAME` beside the
repository, and starts a background agent there. The main checkout must be on the `--base` branch:
that is where the work is merged back. All three commands also take `--json` and print one JSON object,
which is how agentmanager reads their results.

### Choosing an agent's model and effort

`--model` takes an alias such as `sonnet` or a full model name, and `--effort` takes `low`, `medium`,
`high`, `xhigh` or `max`:

```bash
agentview spawn typos --repo . --base main --model sonnet --effort low --task "Fix the typos in docs/. Commit."
```

Without them Claude Code uses its own defaults. agentmanager leaves them out unless the work is
clearly simple or hard, or you say which to use. agentview checks the form of a model name, not
whether your account can use it.

### Giving an agent a longer task

Inside double quotes, a shell expands backticks and `$`, so a task that mentions code can arrive
changed. `--task-file` reads it from a UTF-8 file, or from standard input with `-`, and passes it on
byte for byte (at most 8 KiB). Quote the heredoc's marker:

```bash
agentview spawn api --repo . --base main --task-file - <<'END_TASK'
Make `GET /health` return $VERSION. Add tests. Commit the finished work.
END_TASK
```

### Land

```bash
agentview land api --repo . --brief-file ~/api-brief.md --weight normal
```

hands the finished work of the agent `api` to a new Claude Code agent, `land-api`, in a worktree of its
own. It has not seen the work being built. Its [instructions](../src/agentview/GITMANAGER.md) are to
review the change against the brief, run the repository's checks, send the builder what is wrong, open a
pull request, and once GitHub has merged it, update your main checkout and close the builder. Then
`agentview close land-api --repo . --merged-into main` removes it too.

- **The brief** is what you asked for and what shows that it is done, at most 8 KiB. Keep it outside
  the repository, where it would count as an uncommitted file. agentview keeps a copy that only you can
  read until `land-api` is closed.
- **The weight** is what a mistake would cost: `tiny`, `normal` or `risky`. A risky change waits for
  your OK: open `land-api` and say yes. Keep it open until `api` is closed. If you would rather merge it
  on GitHub yourself, choose "Create a merge commit" and tell `land-api` (after a squash or rebase, `close`
  refuses, because the agent's own commits are not in `main`).
- **Land refuses** when the builder is still at work or needs you, has uncommitted work or nothing to
  merge, is being landed already, or when the brief is missing or empty.
- **You need** the [`gh`](https://cli.github.com) command, signed in. Everything happens in `origin`'s
  repository, also when that is a fork. The agent acts as you there.
- **GitHub is the gate.** The agent records its verdict as the commit status `review` and turns on
  auto-merge. So the base branch needs a rule that requires your checks and `review`, on a branch that is
  up to date, and the repository must allow auto-merge. With workflows but no such rule, the agent stops
  and says so. Without workflows or rules, or without GitHub, it moves your main checkout forward to
  exactly the commit it tested, and pushes that if there is an `origin`. agentview sets no rules itself.

While `land-api` exists, the row of `api` shows what GitHub says about the newest commit of its pull
request, read once a minute:

| Row | Meaning |
|---|---|
| `in review` | anything else, such as: no verdict yet, checks that have not begun, a newer commit of `api`, a conflict, or a rule in the way |
| `checks running`, `checks failed` | the repository's own checks |
| `changes requested` | the `review` status failed |
| `ready to merge` | everything passed, and GitHub would merge it |
| `needs your OK` | everything else passed, and the change is risky: open `land-api` and say yes |

The row is a hint, read from what GitHub has reported so far: `needs your OK` can appear before every check
has been reported. The rule on GitHub still keeps the change out until all the checks it requires have passed.

An answer older than five minutes shows its age (`7m old: checks running`), and after an hour it goes.
Before there is a pull request, or without a working `gh`, the row looks as usual; `--json` says why
GitHub could not be read (`pull_request_error`).

### What close checks

Close stops the agent (`claude stop`), removes it from Claude Code's list (`claude rm`),
removes its worktree and deletes its branch. Before it stops anything, it refuses if the agent

- is busy or waiting on you, by Claude Code's account or agentview's;
- has unfinished subagents;
- shares its worktree with another session, or agentview cannot read enough to rule that out;
- has work in its worktree that is uncommitted, untracked, hidden from `git status` or not merged, or
  ignored files other than caches such as `__pycache__`, `node_modules` and `.venv`.

If something changes after the agent is stopped, close keeps the worktree and branch and reports
exactly which steps were done. Nothing is forced, and agentview never signals an agent's process
itself. An agent whose process Claude Code has already ended is closed in the same way; there is just
nothing left to stop.

If agentmanager itself last ran a command inside the worktree, it counts as working there. Close then
says so; any separate command run from the main checkout moves it out.

### What happened while you were away

Ask agentmanager, or run `agentview log --since 12h` (`30m`, `2d` and `1w` work too):

```text
2026-01-15 09:12 started: api in harbor from 4f1c2ab90 job 1b2c3d4e
2026-01-15 10:40 close refused: api in harbor (unmerged)
2026-01-15 10:52 closed: api in harbor merged at 9d03e7711
```

It holds what `agentview spawn`, `land`, `send` and `close` did, not what the agents did. A command whose
arguments could not be read, or that was killed, leaves no entry. Agents of another Claude home
(`CLAUDE_CONFIG_DIR`) have a history of their own. About a thousand to two thousand of the newest
entries are kept. Delete `~/.agentview/history/` to clear it; nothing depends on it.

## Codex agents

The readout lists OpenAI Codex CLI sessions beside Claude Code's, marked `codex`, on every system. On
Linux, agentview can also start them. You need the `codex` command on `PATH` and to be signed in
(`codex login`):

```bash
agentview spawn api --repo . --base main --agent codex --task "Add GET /health with tests. Commit."
agentview wait api --repo . --timeout 1h
agentview send api --repo . --message "Also cover the error case. Commit."
agentview close api --repo . --merged-into main
```

Everything about the worktree, branch, history and `close` is as for a Claude Code agent. What differs:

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

## Privacy

agentview installs no hooks and changes no settings, and uses the network only for work that you land. Only
agentmanager's own session has two hooks, [which print its notes](#how-it-keeps-its-place) and need no
network.

- **`agentview land` is the one part that causes network use.** The agent it starts pushes the branch and
  opens a pull request on GitHub, with your account; on a public repository everybody can read both, and
  every commit behind them.
  Until that agent is closed, the readout runs `gh pr list` for that branch, at most once a minute, or
  once for a single snapshot. If you never use `land`, none of this happens.
- **The readout only reads**: Claude Code's sessions and transcripts, `claude agents`, Codex's sessions,
  and Git with `--no-optional-locks`, so it never takes Git's index lock from a working agent
  ([what it reads, and how much](ARCHITECTURE.md)). Git itself still honours your repository
  configuration, as it does for `git status` (Git LFS filters, for example). That includes
  repositories agentview finds through an agent's working directory, not only the ones you name with
  `--root`.
- **`spawn`, `land`, `send` and `close` change things on purpose**: worktrees and branches named
  `agentview/<name>`, and the agents in them. Under `~/.agentview/` they keep a small record per agent
  (names, ids and paths, never the task), the brief of a change that is being landed, and the [log](#what-happened-while-you-were-away) (the same,
  plus times, commit ids and result codes), which only you can read.
- **agentmanager's own files**, `~/.agentview/now.md` and `~/.agentview/briefs/`, can quote you. agentview
  never writes `now.md`, but makes it readable by you only whenever it reads it.
- **A Codex agent's output** can quote its task and files. That of its latest run is kept in
  `~/.agentview/codex/`, readable by you only, until the agent is closed; that of a launch that failed
  stays there until you delete it.
- **Your screen**: prompts, paths and commands appear in the readout and in `--json`, so use the
  rendered `--demo` for public screenshots (`--demo --json` still contains its temporary folder's path
  and the demo's process id). `--demo` only writes inside its own temporary folder and removes it on
  exit.

`agentview manager`, and any session you open from the readout, are Claude Code or Codex doing whatever
you ask.

## Limitations

- Claude Code's local file formats are undocumented and can change. agentview reads them
  defensively and was developed against Claude Code v2.1.
- It shows sessions on this machine only, not other hosts or WSL distributions.
- Working phrases and subagent state are inferred from transcripts.
- Codex does not record that it waits for an approval, so a Codex conversation of your own shows as
  working then.
- agentmanager is always red here, and in Claude Code [with two exceptions](#how-it-keeps-its-place). Other
  agents' colours are stable per session but may not match a colour chosen with `/color`, which agentview
  does not read.
- The shared-worktree warning means two active agents are in one worktree, not that they
  touched the same file.
- The branch graph is a schematic; the exact ahead/behind numbers are printed beside it. They compare
  a linked worktree with the main checkout's branch, and the main checkout with the trunk named beside
  the repository.
- land and close manage only agents that agentview started, in the repository you name; they
  never adopt other sessions. Close refuses rather than forcing anything, so cleaning up abandoned work
  is a manual job.
- `spawn`, `land` and `close` need `claude` on `PATH` for Codex agents too, to see who is in a worktree.
- Agent-team teammates appear as subagents of their lead (tested in in-process mode; split-pane
  teammates are untested).
- In a partial clone, Git older than 2.46 may fetch missing objects while agentview measures a
  worktree (newer Git honours the `GIT_NO_LAZY_FETCH` setting agentview passes).
