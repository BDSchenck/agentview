# Security

agentview is alpha software that runs locally, as you, and has no server or telemetry.

## What it trusts

| Input | Treatment |
|---|---|
| Session registry, transcripts and subagent files | Untrusted text. Only regular files are opened, size-bounded, and never through a link in place of the file or a subagent folder. Malformed entries are skipped. |
| Prompts, names, paths, branches | Escape sequences, control and bidi characters are stripped before anything is drawn. |
| Repository configuration | Trusted, as it is when you run `git status` yourself: clean filters can run. |
| The `claude`, `codex` and `git` commands | Trusted, as found on your `PATH`. |

## What can change things

- The readout only reads. Opening an agent from it runs `claude attach` or `codex resume` in that
  pane.
- `agentview spawn` and `close` create and remove worktrees and branches and start and stop
  background agents, through Claude Code's own commands and unforced Git.
- With `--agent codex`, and for `agentview send`, agentview runs `codex exec` itself. Codex's sandbox
  limits its writes unless `--no-sandbox` is given; it does not limit what it reads or the network.
- Close refuses whenever it cannot establish that nothing would be lost. Its checks narrow, but
  cannot remove, the moment between the last check and Git's removal.

**Agents run without permission prompts by default.** A worktree separates changes; it is not a
sandbox. Use `--ask-permissions` to keep Claude Code's prompts.

## Reporting a problem

If the repository's Security tab offers "Report a vulnerability", please use it. Otherwise open an
issue asking for a private contact, without the details. Only the latest release is supported.
