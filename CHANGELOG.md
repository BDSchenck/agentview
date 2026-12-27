# Changelog

## Unreleased

### Seeing what needs you

- The header starts with what wants you (`2 need you, 1 ready to review, 3 working, 1 to close`), and
  AGENTS is listed in the same order. On a small screen ACTIVITY and WORKTREES give up their lines
  first, and AGENTS scrolls with the selection in `--watch`, so every agent can be reached.
- Background agents show how they ended: ready to review, uncommitted work, no changes, failed,
  stopped, or merged and closable. A stopped or failed one says when its worktree still holds work.
- Each background agent shows its original task and, once finished, the first line of its report. It
  stays listed after Claude Code ends its process, while its worktree exists; Enter reopens it.
- `needs you 6h` says for how long, and `quiet 25m` marks a busy agent that has recorded nothing for
  over 10 minutes, its subagents included.
- ACTIVITY shows the real command instead of the `cd PATH &&` before it.
- A new worktree no longer looks ahead by commits that are not pushed yet: linked worktrees are compared
  with the main checkout's branch, and only the main checkout with origin.
- agentmanager is red here, and in Claude Code too unless it goes on with open work in a conversation that
  has no colour yet, which `agentview manager` then says.

### Starting and closing agents

- `agentview spawn` takes `--model`, `--effort`, and `--task-file PATH` (`-` for standard input), which
  passes a task on exactly as written, so that a shell cannot expand anything in it.
- When Claude Code fails to start an agent, spawn passes on its reason and removes the new worktree and
  branch if nothing has touched them, so that a retry works. A launch that may have succeeded is never
  undone.
- `agentview log [--since 12h]` shows what spawn, land, send and close did, including refusals. The
  history is a private file of limited size: names, repositories, branches, ids and times, never task
  text.
- `agentview wait NAME [--timeout 30m]` returns when an agent stops working or needs you, with one line
  and an exit code.
- `agentview close` removes an ignored `.venv` or `.hypothesis` with the worktree, as it does
  `node_modules`, and says how to go on when only agentmanager's own last command is in the way.

### Landing finished work

- `agentview land NAME --brief-file FILE --weight tiny|normal|risky` starts a new Claude Code agent,
  `land-NAME`, that reviews another agent's finished work against the brief and opens a pull request,
  which GitHub merges by itself once the review and all checks are green. A risky change also needs your
  OK. It needs `gh`, signed in, and rules on GitHub that require the checks and the review.
- The row of the agent that built it shows where the pull request stands: `in review`, `checks running`,
  `checks failed`, `changes requested`, `ready to merge` or `needs your OK`, which the header counts as
  needing you. `--json` has the same in `pull_request`.
- This is the first part of agentview that causes network use, and only when it is used.

### agentmanager

- It messages its agents through Claude Code's own tools, and holds dependent work until what it needs is
  merged.
- It writes down what you asked for as a brief before it starts agents, has finished work landed instead
  of reviewing it itself, and then shows you each example of the brief working.
- It keeps its place through a compaction, a crash or a restart. It writes its open work to
  `~/.agentview/now.md`, and its own session has two hooks, given on its command line and not in your
  settings: one shows it that file when it starts, resumes, or has been cleared or compacted, the other says
  what a compaction has to keep.
- It fits the process to the size of the work, and if you allow Codex, uses it for tests, audits and work
  that a builder has failed at.
- `agentview manager --continue` reopens the directory's last conversation, and goes on by itself if work was
  open and no other agentmanager is running. `--remote-control [NAME]` connects it to Claude Code's Remote
  Control.

### OpenAI Codex

- The readout lists Codex CLI sessions too, marked `codex`: every running one, and `codex exec` runs
  whose worktree still exists. Enter opens a finished one.
- On Linux, `agentview spawn --agent codex` starts a Codex agent in a worktree of its own, confined by
  Codex's sandbox unless `--no-sandbox` is given; `agentview send NAME --message TEXT` (or
  `--message-file`) gives it its next message, and `agentview close` closes it once it has ended.
- Close refuses, for any agent, while another Codex session runs in its worktree.

### For scripts

- `--json --brief` leaves out the `activity` list, which is most of the snapshot.
- Agents gain `provider`, `job_state`, `outcome`, `outcome_text`, `task`, `result`, `quiet_since`,
  `pull_request` and `pull_request_error`; worktrees gain `unmerged` and `merged`.
- `pid` is `null` for an agent whose process has ended, and `status_since` is `null` for one that needs
  you when the time it began to wait is not known. `activity[].target` leaves out a leading `cd PATH &&`.

### Platforms

- Only Linux is tested from now on. macOS and Windows should keep working, but nothing checks that.

### Fixed

- `agentview close` no longer fails when an agent's process ends just before it is stopped.
- On Linux, a session file left behind by a crash is no longer taken for a running session when its
  process id has been reused.
- A missing `git` is reported as such when `PATH` holds a folder that cannot be read, as is common in
  WSL.
- A damaged agent record is reported as such, not as another running command, when its path or the
  agent's name contains "lock".
- A spawn, land, send or close that is killed no longer holds up the next ones, except on Windows.
- `agentview manager --continue` finds the newest conversation however long it is.

## 0.1.0 (2026-11-29)

- Live readout of Claude Code agents: status, `needs you`, latest prompt, running subagents.
- ACTIVITY feed of recent tool calls, with file paths relative to their worktree.
- WORKTREES view with branch graphs, ahead/behind, uncommitted changes, agent markers and a
  shared-worktree warning.
- TODAY totals of tool calls and tokens.
- `--json` snapshots (schema v1), `--watch`, `--all` and `--root`.
- In `--watch`, arrow keys or a click select an agent, and Enter (or the click) runs
  `claude attach` in the readout's pane; the readout resumes when that command exits.
- `agentview manager`, which launches the agentmanager companion session beside the readout,
  with permissions bypassed by default (`--ask-permissions` keeps Claude Code's prompts).
- `agentview spawn` starts a Claude Code background agent in a new worktree on its own branch;
  `agentview close` stops it and removes its worktree and branch once its work is merged,
  refusing whenever that could lose work: before stopping anything, or, if the worktree
  changes during shutdown, by keeping it and reporting what was done. Both use only Claude
  Code's own commands and unforced Git, and print one JSON object with `--json`.
- Background agents (`kind: bg`) are shown by default; agentmanager is pinned first; worktrees
  appear and disappear as soon as agents do; agent-team teammates show their names.
- Each agent's context use, rounded to the nearest 10k (`120k ctx`; nearest 100k from a million), and `context_tokens` in
  `--json`.
- `--demo`, a synthetic world exercising the real readers: two prompts take agentmanager from
  alone to five agents and back, with real worktrees, commits, merges and passing toy tests.
  Recorded as an animated 1080p SVG with agentmanager's Claude Code session beside the readout
  (`--demo --with-manager`), including a background agent's question answered from the
  readout. The sessions and their output are scripted; the Git work is real.
- Defensive readers: escape sequences are stripped from everything displayed, malformed or
  hostile session files and transcripts are skipped, and Git queries run without inherited
  `GIT_*` settings, optional locks or lazy fetches.
