# Changelog

## Unreleased

- agentmanager is always red: in the readout, and in Claude Code, which `agentview manager` now
  starts with `/color red`.
- A missing `git` is reported as such when `PATH` holds a folder that cannot be read, as is common
  in WSL.
- `agentview close` treats an ignored `.venv` folder as regenerable, like `node_modules`, and
  removes it with the worktree.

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
