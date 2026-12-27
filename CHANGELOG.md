# Changelog

## Unreleased

- Background agents show how they ended: ready to review, uncommitted work, no changes, failed,
  stopped, or merged and closable. This combines `claude agents --json --all` with their
  worktree's Git state.
- AGENTS shows each background agent's original task and, once finished, the first line of its
  report.
- Finished background agents stay listed after Claude Code ends their process, while their
  worktree exists; Enter reopens them.
- The header starts with what needs you, and AGENTS is ordered the same way. ACTIVITY gives way
  when height is tight.
- An agent that needs you shows for how long (`needs you 6h`), and a busy one with no recorded
  activity for over 10 minutes, its subagents' included, shows `quiet 25m`.
- The header also counts ended agents that left a loose end (`2 to check`: uncommitted work, stopped,
  or nothing to merge) and merged ones (`1 to close`). It no longer counts agentmanager as working.
- A stopped or failed agent says when its worktree still holds unmerged commits or uncommitted work.
- ACTIVITY and `activity[].target` leave out a leading `cd PATH &&`, so the real command shows. A
  subagent's own name is shown when there is no room for its parent's too.
- In `--watch`, AGENTS scrolls with the selection, so every agent can be reached on a small screen,
  and WORKTREES gives up its lines before any agent is hidden.
- `--json` adds `quiet_since` to agents. `status_since` is `null` for an agent that needs you when the
  time it began to wait is not known.
- `--json` adds `job_state`, `outcome`, `outcome_text`, `task` and `result` to agents, and
  `unmerged` and `merged` to worktrees. `pid` is `null` for an agent whose process has ended.
- OpenAI Codex CLI sessions are listed too: every running one, and `codex exec` runs whose worktree
  still exists, with their status, activity, subagents and outcome. `--json` adds `provider`
  (`claude` or `codex`) to agents.
- `agentview spawn --agent codex` starts a Codex agent in a worktree of its own (Linux only), confined by
  Codex's sandbox unless `--no-sandbox` is given. `agentview close` closes it once it has ended. Close
  now also refuses, for any agent, while another Codex session runs in its worktree.
- `agentview send NAME --message TEXT` (or `--message-file`) gives a finished Codex agent its next
  message.
- `agentview wait NAME [--timeout 30m]` returns when an agent of either kind stops working or needs
  you, with one line and an exit code.
- Codex agents are marked `codex` in the readout. Enter opens a finished one with `codex resume`.
- `agentview spawn` takes `--model` and `--effort` and passes them to Claude Code. The JSON result
  includes them when given.
- `agentview manager --continue` reopens the directory's last agentmanager conversation, and
  `--remote-control [NAME]` connects it to Claude Code's Remote Control.
- On Linux, a session file left behind by a crash or power cut is no longer taken for a running
  session when its process id has been reused.
- `agentview close` no longer fails when an agent's process ends just before it is stopped.
- agentmanager is now told to message its agents through Claude Code's own tools, check finished
  work before reporting it, and hold dependent work until what it needs is merged.
- agentmanager is always red: in the readout, and in Claude Code, which `agentview manager` now
  starts with `/color red`.
- A damaged agent record is reported as such, not as another running command, when its path or the
  agent's name contains "lock".
- A missing `git` is reported as such when `PATH` holds a folder that cannot be read, as is common
  in WSL.
- `agentview close` treats an ignored `.venv` folder as regenerable, like `node_modules`, and
  removes it with the worktree.
- `agentview log [--since 12h] [--json]` shows what spawn and close did, including refusals and
  their codes. They now keep this history in a private file of limited size under `~/.agentview/`:
  names, repositories, branches, ids, times and commit ids, never task text.
- `agentview spawn --task-file PATH` reads the task from a file, or from standard input with `-`,
  exactly as written, so a shell cannot expand anything in it.
- When Claude Code fails to start an agent, spawn passes on its reason. If the launch definitely
  failed and nothing has touched the new worktree and branch, spawn removes them again so that a
  retry works. A launch that may have succeeded is still never undone.
- `agentview --json --brief` leaves out the `activity` list, which is most of the snapshot.
- Linked worktrees' graph, `ahead` and `behind` now compare them with the main checkout's branch
  instead of `origin/HEAD`, so a new worktree no longer looks ahead by commits that are not pushed
  yet. The main checkout is still compared with origin.
- When close refuses only because agentmanager's own last command ran in the worktree, it says how
  to move out of it.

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
