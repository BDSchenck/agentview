# Security

agentview is alpha software that runs locally, as you, and has no server or telemetry.

## What it trusts

| Input | Treatment |
|---|---|
| Session registry, transcripts and subagent files | Untrusted text. Only regular files are opened, size-bounded, and never through a link in place of the file or a subagent folder. Malformed entries are skipped. |
| Prompts, names, paths, branches | Escape sequences, control and bidi characters are stripped before anything is drawn. |
| Repository configuration | Trusted, as it is when you run `git status` yourself: clean filters can run. |
| agentmanager's notes (`~/.agentview/now.md`) | Shown to agentmanager as they are, with the reminder that they may be stale. Only a regular file of at most 6 KiB, never through a link, and made private (0600). |
| What GitHub answers (`gh pr list`) | Untrusted text. Pull requests from forks are ignored. |
| The `claude`, `codex`, `gh` and `git` commands | Trusted, as found on your `PATH`. |

## What can change things

- The readout only reads. Opening an agent from it runs `claude attach` or `codex resume` in that
  pane.
- `agentview spawn` and `close` create and remove worktrees and branches and start and stop
  background agents, through Claude Code's own commands and unforced Git.
- `agentview land` starts a Claude Code agent whose instructions are to push the branch, open a pull
  request and turn on auto-merge on GitHub, as you. The repository's rules keep a change out whose checks
  failed; only the agent's instructions keep a risky one waiting for your OK. Any process that can use your `gh` can set that status, so it is no proof against
  an agent that means harm.
- `agentview manager` gives the session it starts two Claude Code hooks, on its command line and not in your
  settings. They run a file of agentview's, without a shell, that prints agentmanager's notes and what a
  compaction has to keep. They change nothing but the mode of the notes, and use no network. The
  agents that it spawns or lands with do not have them.
- With `--agent codex`, and for `agentview send`, agentview runs `codex exec` itself. Codex's sandbox
  limits its writes unless `--no-sandbox` is given; it does not limit what it reads or the network.
- Close refuses whenever it cannot establish that nothing would be lost. Its checks narrow, but
  cannot remove, the moment between the last check and Git's removal.

**Agents run without permission prompts by default.** A worktree separates changes; it is not a
sandbox. Use `--ask-permissions` to keep Claude Code's prompts.

## Reporting a problem

If the repository's Security tab offers "Report a vulnerability", please use it. Otherwise open an
issue asking for a private contact, without the details. Only the latest release is supported.
