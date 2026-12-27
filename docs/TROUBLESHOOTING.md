# Troubleshooting

## The readout

- **"no agents running"**: agentview shows live interactive sessions and background agents
  from `~/.claude/sessions` (or `$CLAUDE_CONFIG_DIR/sessions`). Run `agentview --all` to
  include other kinds and ended sessions, and `agentview --json` to see exactly what was read.
- **A repository is missing**: only repositories that an agent is working in are shown, unless
  you add `--root DIR` (or `AGENTVIEW_ROOTS`).
- **Worktree numbers show `?`**: Git could not measure that worktree within its 2-second
  timeout, or `git` is not on `PATH` (a notice line says so).

- **An agent that is being landed shows no pull request**: there must be an open one from its branch in
  `origin`'s repository, whose URL must name GitHub itself and not an SSH alias, and `gh` must be on
  `PATH` and signed in (`gh auth status`). `pull_request_error` in `agentview --json` says what went wrong.
- **It stays `in review` although all is green**: GitHub would not merge it yet, or no check besides
  `review` was reported although the repository has workflows, or the agent has committed since.

## agentmanager

- **`agentview manager` refuses to start Claude on Windows**: an npm-installed `claude.cmd` is
  a batch file, which Windows runs through `cmd.exe`, so agentview refuses to run it when its
  path or the brief's path contains `%`, `&`, `^`, `!`, `|`, `<`, `>` or quotes. Install the
  native Claude Code binary, or use plainer paths. The same applies to `agentview spawn`, whose
  task is passed as an argument.
- **agentmanager says it cannot message agents**: your Claude Code does not offer `ListAgents` and
  `SendMessage`. Updating it may help. Spawn, close and the readout work without them.
- **An agent does not react to agentmanager's message**: an agent started with
  `--ask-permissions` may hold it until you approve it, so open the agent. One whose process has
  ended cannot receive messages until you open it again (`claude attach <id>`).

## Starting an agent

When a launch definitely failed and nothing has touched the new worktree and branch, spawn removes
them, so the same command can be run again. Otherwise it keeps them and says how to continue.

- **Claude Code does not trust the repository**: run `claude` once in the folder that spawn names,
  accept the trust prompt, and run the same spawn again.
- **Claude Code did not start the agent**: spawn repeats Claude Code's reason, such as a usage limit.
  Fix the cause and run the same spawn again.
- **The launch is unconfirmed**: an agent may be running. Check `claude agents` and the readout before
  trying again, so you don't start a second copy.
  `agentview close <name> --repo . --merged-into <base>` cleans up an unused worktree.
- **spawn accepts a model, but the agent fails straight away**: open it to see whether Claude Code knows
  that model. agentview only checks that the name consists of letters, digits and `. _ : / @ [ ] -`.
- **Codex is not signed in, or has reached its usage limit** (`send` says so too): run `codex login`, or
  wait for the limit to reset, then repeat the command.
- **A Codex agent cannot write somewhere**: start it with `--no-sandbox` if the task needs more than
  [its sandbox](GUIDE.md#codex-agents) allows.

## Landing

- **land refuses**: it says why and what to do. "There is an agent `land-<name>` already" also means one
  that has finished: close it to start again.
- **close refuses `land-<name>`**: it stopped with its worktree on another commit, or left files there.
  Open it and ask it to do section 6 of its instructions.

## Closing an agent

- **close refuses**: it says why, normally before stopping anything (if the worktree changed
  during shutdown, the agent is stopped but the worktree is kept, and `completed` says so).
  Wait for a busy agent, answer one that needs you (`claude attach <id>`), commit or remove
  stray files, or merge the work first.
- **send or close says a Codex agent is still running or open**: wait for it (`agentview wait <name>
  --repo .`), or quit the `codex` that has its session open.
- **"another agentview spawn, land, send or close is running"**: they run one at a time, and each waits up
  to two minutes for its turn. Retry when the other one has ended. One that was killed holds nobody up,
  so there is no lock file to delete, except on Windows, where the message names it.
