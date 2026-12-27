# Troubleshooting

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
- **spawn refuses a model or effort**: `--effort` takes `low`, `medium`, `high`, `xhigh` or `max`.
  `--model` takes an alias or full model name made of letters, digits and `. _ : / @ [ ] -`. If
  spawn accepts a model but the agent fails straight away, open it to see whether Claude Code
  knows that model.
- **agentmanager says it cannot message agents**: your Claude Code does not offer `ListAgents` and
  `SendMessage`. Updating it may help. Spawn, close and the readout work without them.
- **An agent does not react to agentmanager's message**: an agent started with
  `--ask-permissions` may hold it until you approve it, so open the agent. One whose process has
  ended cannot receive messages until you open it again (`claude attach <id>`).
- **spawn says Claude Code did not start the agent**: it repeats Claude Code's reason, such as a usage
  limit. The new worktree and branch are removed if they are untouched, so fix the cause and run the
  same spawn again.
- **spawn says the launch is unconfirmed**: the worktree and its record were kept. Check
  `claude agents` and the readout before trying again, so you don't start a second copy.
  `agentview close <name> --repo . --merged-into <base>` cleans up an unused worktree.
- **spawn or send says Codex is not signed in, or has reached its usage limit**: run `codex login`, or
  wait for the limit to reset, then repeat the command. A failed spawn removes its untouched worktree.
- **A Codex agent cannot write somewhere**: its sandbox covers its worktree and temporary folders only.
  Start it with `--no-sandbox` if the task needs more.
- **send or close says a Codex agent is still running or open**: wait for it (`agentview wait <name>
  --repo .`), or quit the `codex` that has its session open.
- **close refuses**: it says why, normally before stopping anything (if the worktree changed
  during shutdown, the agent is stopped but the worktree is kept, and `completed` says so).
  Wait for a busy agent, answer one that needs you (`claude attach <id>`), commit or remove
  stray files, or merge the work first.
- **"another agentview spawn, send or close is running"**: they run one at a time, and each waits up
  to two minutes for its turn. If none is running, delete the lock file the message names.
