# Architecture

The readout is a read-only observer. It never writes to Claude Code's files or to any
repository, and it has no daemon. Every frame is one pass of *read → join → render*.

Two explicit commands, `agentview spawn` and `agentview close`, form a separate control path
(see [Spawn and close](#spawn-and-close)). They change things only through Claude Code's own
background-agent commands and plain, unforced Git operations, and the readout never calls them.

```mermaid
flowchart LR
  Registry[sessions/*.json] --> Builder[SnapshotBuilder]
  Transcripts[transcript tails] --> Builder
  Usage[incremental usage ledger] --> Builder
  Git[read-only git queries] --> Builder
  Builder --> Snapshot[(immutable Snapshot)]
  Snapshot --> Render[Rich renderer]
  Snapshot --> JSON[--json]
  Demo[demo world: temp Claude home + real repos] -.writes.-> Registry
  Demo -.writes.-> Transcripts
  Demo -.commits.-> Git
```

## Modules

| Module | Responsibility |
|---|---|
| `sources/sessions.py` | Parse `sessions/*.json`, validate each entry, check PID liveness, drop duplicate session ids. |
| `sources/transcripts.py` | Find a session's transcript, read a bounded tail, and work out the latest human prompt, current activity, recent tool calls and running subagents. |
| `sources/usage.py` | TODAY totals: reads transcripts forward from a saved offset and dedupes tokens by API message id. |
| `sources/git.py` | Discover repositories and worktrees and measure them, with TTL caches. |
| `snapshot.py` | Join everything: agents ↔ worktrees, tool calls ↔ worktrees, shared-worktree flags, ordering. |
| `model.py` | Frozen dataclasses and JSON serialisation. |
| `render.py` | Rich layout for wide, narrow and tiny terminals, plus height fitting in watch mode. |
| `cli.py` | Flags, the watch loop (collection on a worker thread, rendering and keys on the main thread, opening a selected agent with `claude attach`), and demo driving. |
| `keys.py` | Raw keys and SGR mouse clicks for the watch loop (Windows console VT input or POSIX cbreak), with bracketed paste, so where the terminal marks pasted text it is never a command. The mode from before the readout started is read once and is the only one ever restored: on any error entering or leaving, on SIGTERM, around Ctrl+Z, and around a child session. |
| `manager.py` | The `agentview manager` launcher. |
| `lifecycle.py` | `agentview spawn` and `close`: argument parsing, the step sequences, refusals and the result/JSON shape. |
| `claude.py` | The adapter for `claude --bg`, `claude agents --json --all`, `claude stop` and `claude rm`. |
| `git_control.py` | Fresh, uncached Git checks and the only Git changes: `worktree add -b`, `worktree remove`, `branch -d`. |
| `managed.py` | One small record per spawned agent, and the lifecycle lock. |
| `demo/` | The synthetic world and its 26-second timeline. |
| `colors.py` | Eight agent colours and six repository colours. That's the whole colour system. |

## Sessions

Claude Code rewrites `sessions/<pid>.json` on every status change. Entries are validated: they
need a session id that is a plain file name (letters, digits, `.`, `_` and `-`; it names the
transcript file), a positive 32-bit PID and an absolute cwd, and files over 64 KiB are refused. Each entry then gets a liveness check: `os.kill(pid, 0)` on POSIX, or `OpenProcess` +
`GetExitCodeProcess` on Windows. By default agentview shows live sessions of kind
`interactive` and `bg` (Claude Code background agents, which also carry an 8-character
`jobId`); `--all` adds other kinds and dead ones. A session whose registry name is
`agentmanager` is listed first; that is presentation only and grants nothing.

Status mapping: `waiting` → **needs you**; `idle` → *idle Nm*; `busy` → the phrase inferred
from the transcript (or *working*).

## Transcripts

Transcripts live at `projects/<slug>/<session-id>.jsonl`, where the slug is the session's cwd
with every non-alphanumeric character replaced by `-`. When that file is missing (for example a
path long enough that Claude Code shortened the folder name), agentview looks for
`<session-id>.jsonl` in every project folder and takes the newest.

Files can be tens of megabytes and single lines can be hundreds of kilobytes, so only the last
256 KB is read at first, widening to 1 MB and then 4 MB if the latest prompt or activity isn't
in the window. Lines over 1 MiB, malformed JSON and an unterminated final line are skipped.
Summaries are cached until the file's size or mtime changes.

- **Context used**: input plus both cache token counts of the latest assistant record's
  `usage`, which is how much of the context window the agent's last API call sent (it drops
  again after `/compact`). Wide layouts show it rounded, as `120k ctx`
  (nearest 10k) or, from a million, `1.2m ctx` (nearest 100k).
- **Latest prompt**: the last `user` record from a human. Tool results, meta records, system
  reminders, slash-command envelopes and interruption notices are skipped.
- **Activity phrase**: taken from the last meaningful record. Each tool has its own phrase, a
  shell command that runs a test suite reads as *running tests*, a thinking block or tool
  result reads as *thinking*, and assistant text reads as *writing a reply*.
- **Where**: the `cwd` of the latest record, which is more current than the registry's launch
  directory.
- **Subagents**: `<session-id>/subagents/agent-*.jsonl` with a `.meta.json`. A subagent counts
  as running when it isn't marked finished and was written in the last two minutes. Subagents
  written in the last hour (the newest 20) also feed ACTIVITY, so a finished subagent's recent
  calls don't vanish the moment it ends. Claude Code marks every record in a subagent's own
  file `isSidechain`; those records are read there, but skipped inside a parent transcript.

## TODAY

Totals need the whole day, not a tail, so `UsageLedger` reads each transcript forward and saves
its offset. The first read is a full pass that only parses lines containing `"assistant"`; after
that only appended bytes are read. Token usage repeats across the records of one API message,
so it's deduplicated by `message.id`, across files too: history copied into a forked or moved
session counts once. `tokens_in` = input + cache creation + cache read.
A file starts over when it shrinks or is replaced by a different file (a new device/inode),
and everything resets when the local date changes. TODAY covers every session active today:
the live ones (of any kind), those seen live earlier in this run, and any whose transcript, or a
subagent's, holds an assistant record dated today (files under `projects/` are rescanned at most
every 10 seconds), so a closed agent's work still counts. Session files are opened only if they
are regular files, and never through a link in place of the file or of a subagent folder.

## Git

Every command is `git --no-optional-locks -c core.fsmonitor=false -C <dir> …`, started from an
argument list (no shell) with a 2-second timeout. Every inherited `GIT_*` variable is dropped
(so `GIT_DIR`, `GIT_TRACE` or injected `GIT_CONFIG_*` settings can't redirect or alter a
query), and `GIT_NO_LAZY_FETCH=1` keeps a partial clone from reaching the network (Git 2.46
and later honour it; older Git may fetch missing objects while measuring a partial clone).
Repositories are discovered from agent working directories and from `--root` directories plus
their immediate children, then deduplicated by their common Git directory.

Git still honours the repository's own configuration, exactly as when you run `git status`
yourself. In particular, clean filters you have configured (Git LFS, for example) can run when
Git compares working-tree files. agentview treats your repository configuration as trusted.

Trunk is `origin/HEAD` if set, else `main`, else `master`, else the main worktree's branch.
Per worktree: `status --porcelain=v2 --branch -z` (change counts plus HEAD, branch and detached
state, so every measurement carries a fresh identity even while the worktree list is cached),
`log -1 --format=%ct`, `rev-list --left-right --count trunk...HEAD` and `diff --shortstat HEAD`.

One-shot and `--json` re-list worktrees and measure everything. In watch mode the worktree
list is cached for 10 s, and measurements older than 3 s are refreshed for at most three
worktrees per frame, oldest first. Collection runs on a worker thread, so the screen stays
responsive even when Git is slow; each command is bounded by its own timeout, not by a budget
for the whole frame.

## Joining

An agent belongs to the worktree with the longest path that contains its cwd. Paths are
compared as normalised components, which handles case and separators on Windows, resolves
short names, and keeps `app-old` from matching `app`. File targets in tool calls are placed the
same way and shown relative to their worktree. A worktree is **shared** when two or more of its
agents are `busy` or `waiting`.

When the set of visible sessions or their working directories changes, the builder drops Git's
discovery cache (measurements are kept), so a worktree created or removed along with an agent
appears or disappears on the next frame instead of after the 10-second discovery interval.

## JSON schema (v1)

`agentview --json` prints one object. Every dataclass field appears under the same name. Times
are UTC RFC 3339 with milliseconds (`2026-01-15T12:00:32.000Z`), path fields (`cwd`, `path`)
use `/`, and values that couldn't be measured are `null` (never `0`). For file tools,
`activity[].target` is the path exactly as the tool received it (a Windows path keeps its `\`);
other targets are sanitised and shortened for display. `relative_target` uses `/`.

```text
Snapshot  schema_version, generated_at, demo, agents[], activity[], repos[], today, notices[]
Agent     id, pid, name, color, kind, liveness, status, status_text, status_since, waiting_for,
          cwd, repo_id, worktree_id, latest_prompt, latest_prompt_at, last_activity_at,
          started_at, subagents[], context_tokens, job_id
Subagent  id, parent_session_id, name, description, agent_type, spawn_depth, cwd, worktree_id,
          status_text, last_activity_at
Activity  id, session_id, subagent_id, timestamp, agent_name, agent_color, tool, target,
          target_kind, repo_id, worktree_id, relative_target
Repo      id, path, label, color, trunk, worktrees[]
Worktree  id, repo_id, path, label, branch, head_sha, is_main, is_bare, is_detached,
          is_prunable, ahead, behind, added, deleted, changed, untracked, last_commit_at,
          agent_ids[], shared, stale
Today     local_date, agents, tool_calls, tokens_in, tokens_out
```

`status` is one of `busy`, `idle`, `waiting`, `unknown` or `dead`. `color` is one of the eight
Claude Code colour names. `activity` holds at most the newest 100 calls.

## The demo

`DemoWorld` creates `agentview-demo-*` in the system temp directory, containing:

- `claude/`: a Claude home whose registry entries (PID = the demo process, so they are alive)
  and transcripts come and go during the script: agentmanager is `interactive`, the four
  workers are `bg` with a `jobId`, as real background agents are;
- `repos/harbor` and `repos/orbit`: two small real repositories. Worker worktrees are created
  beside them (`repos/harbor-api` and so on), exactly where `agentview spawn` would put them.

`demo/timeline.py` is a list of `(seconds, action)` pairs telling the two-prompt story:
agentmanager spawns four agents in one turn (t=3 to 3.75), they edit, test and commit, and one
runs a subagent. One asks a question with Claude Code's AskUserQuestion tool (t=6); the
user selects it in the readout and presses Enter, so its session takes the readout's pane,
picks an answer in the popup and leaves it again (t=7.5 to 11.75). Then
agentmanager reviews and merges the branches with `--no-ff` and closes the four agents
(t=17.25 to 21.25). `advance_to(t)` applies everything up to `t`: writing transcript
records, adding and removing registry entries, and running the matching Git commands
(`worktree add`, commits, `merge`, `worktree remove`, `branch -d`) with fixed author dates.
Commands shown in transcripts are display text written exactly as the real CLI takes them (a
test parses them with the real parsers); they are never executed. The live demo advances in
real time on a background thread and rebuilds the world every 26 seconds. The recorder draws
one frame per event time, held until the next one, plus a frame every second and every 1/8
second while a prompt is being typed, so every spawn and close is a frame and the typing animates.

With `--with-manager` (and in the README recording) the screen is split 50/50:
`demo/manager_pane.py` reads agentmanager's transcript back and draws it in the style of the
modern Claude Code CLI (its start-up banner, prompts on a grey band, runs of tool calls summed
up as "Read 2 files, ran 4 shell commands" with the running command under them, the input
between two rules, where each prompt is typed before it is sent, and the author's own status
line beneath it), beside
the normal readout. It is a simulation built from the transcript; nothing runs Claude Code.
The recording is 156 × 42 cells, which Rich draws at 1922 × 1075 px, pinned to 1920 × 1080.

## Spawn and close

**spawn** validates the name (`[a-z][a-z0-9-]{0,31}`, not `agentmanager` or a Windows device
name), the task (not empty, no NUL, not starting with `-`, at most 8 KiB), the optional `--model`
(at most 200 characters from `A-Za-z0-9._:/@[]-`, starting with a letter or digit, so never an
option or anything cmd.exe interprets) and `--effort` (one of Claude Code's levels), checks a Windows
batch-file `claude` for cmd.exe metacharacters, and checks that `claude --help` offers `--bg`.
The lifecycle lock lets one spawn or close run at a time per Claude home; a second one, such
as an agent's parallel tool call, waits up to two minutes for its turn rather than failing.
Under the lifecycle lock it refuses an existing record, a running background agent with the
same name, an existing `agentview/<name>` branch, or anything at `<repo>-<name>`, and requires
the main checkout to be on the base with no merge, rebase, cherry-pick or revert in progress
(close merges back there). It then saves
an id-less record, runs `git worktree add -b agentview/<name> <path> <base commit>`, and runs
`claude --bg -n <name> [--model <model>] [--effort <level>] [--dangerously-skip-permissions] <task>`
in the new worktree. The job id
comes only from the `backgrounded · <id> · <name>` line, and launch counts as confirmed only
when `claude agents --json --all` lists that id with the same name, worktree and a session id
starting with the job id. The record is then saved with both ids. If Claude Code rejects the
workspace as untrusted (nothing started) and the new worktree is still exactly as created (its
registration, branch and commit; no file of any kind added; nothing in progress) with nobody in
it, spawn removes it, its branch and the record, so the same spawn can be rerun after the trust
prompt. Any doubt keeps all of it, and a removal that fails half way is reported. Any other failure keeps them and says so; spawn never launches twice. The `claude`
path is made absolute first, so the program checked is the one run from the worktree.

**close** resolves an exact name or full session id among the records for the repository, and
reconciles the record with Claude Code's list (same session id, name and worktree; any other
running background job in the worktree, or in an unknown folder, refuses). Before stopping
anything it reads the registry and transcripts afresh and requires that:

- Claude Code and the registry agree: a live registry entry for a job Claude Code does not
  list as running refuses;
- everything needed to know who is in the worktree could be read: an unreadable registry entry
  or folder, live session's transcript or subagent folder, or an unfinished subagent of another
  session whose folder is unknown, refuses;
- the agent is idle by both accounts: the registry's, and Claude Code's own (status `idle` with
  state `done`; any other value, known or not, refuses);
- none of its subagents is unfinished (read from their metadata, with no display time limit,
  so a quiet subagent still counts, also once the agent itself has stopped; one untouched for
  24 hours is treated as a crash leftover);
- no other live session, or unfinished subagent of one (again with no display limit), is
  inside the worktree;
- the main checkout is on the recorded base, clean, with no merge, rebase, cherry-pick or
  revert in progress;
- the worktree is the registered linked worktree on `agentview/<name>`, not locked, prunable or
  a symlink; it has no staged, unstaged or untracked changes, no files marked assume-unchanged
  or skip-worktree (whose edits `git status` hides), no checked-out submodules, and no ignored
  files other than regenerable caches (`__pycache__`, `.pytest_cache`, `.mypy_cache`,
  `.ruff_cache`, `.tox`, `.nox`, `.venv` and `node_modules` folders, `*.pyc`), which `git worktree remove` deletes;
- its tip is an ancestor of the base (`git merge-base --is-ancestor`, with replacement refs
  ignored so only real history counts).

Then: the agent's state is read once more (it may have been given new work meanwhile);
`claude stop <job id>`, waiting until the job is listed without a pid and its registry entry
is gone (if it does not go, close stops there and reports the agent as stopped); every check
again (a change during shutdown keeps everything and is reported);
`claude rm <job id>`, waiting until it is gone; every check one last time; plain
`git worktree remove`; plain `git branch -d`; and finally the record is deleted. Every step is
reported in `completed` only once verified, so a refusal or failure part way says exactly what
is left. These checks narrow the window for a concurrent writer but cannot close it: a file
written between the last check and the removal is lost with the worktree, as with
`git worktree remove` itself.

Claude Code may end a finished, unattached job's process by itself. The job is then listed with
state `done` but no pid, and its registry entry is gone. Close skips `claude stop`, since there is
nothing to stop, and makes every other check. If the process ends just before `claude stop`,
which fails on an exited job, close reads the list again and carries on only if the job is no
longer running.

Nothing in the control path signals an agent's process, or uses `--force`, `-D`, `reset`,
`clean` or Claude Code's discard flags. (A `git` or `claude` command agentview started itself
that exceeds its timeout is ended by Python, and the step is reported as unconfirmed.) Each
command prints one JSON object with `--json`:

```text
schema_version, command, ok, agent{session_id, job_id, name, repo, worktree, branch, base},
completed[], remaining[], attach_command, error{code, message, hint}
```

A spawn given `--model` or `--effort` also has `model` or `effort`, as requested; without the
flag the key is absent. They are not kept in the agent's record.

Exit codes: 0 done, 1 failed or unconfirmed, 2 invalid input, 3 unavailable (no `claude`,
no background agents, untrusted workspace, unsafe batch file), 4 refused, 130 interrupted.
Records live in `~/.agentview/managed/<digest of the Claude home>/`, one JSON file per agent,
written atomically and validated on every read; a record is evidence of ownership, and every
location in it is re-derived and checked against Git before use.

## Terminal safety

Prompts, file names, branch names and tool names all come from other programs, so the renderer
passes every one of them through `sanitize_display`, which strips escape sequences, control
characters and bidi overrides. Rich `Text` objects are used throughout, so square brackets in a
prompt are never read as markup. `--json` output is escaped by the JSON encoder.

## Adding a tool phrase

Add the tool's name to `_TOOL_PHRASES` in `sources/transcripts.py`. If its target isn't a
`file_path`, `pattern`, `url`, `query` or `description`, add a branch to `activity_target`.
Then add a case to `tests/test_transcripts.py`.

## Opening an agent from the readout

In `--watch`, the highlighted row is an agent id. Enter (or a click, mapped to a row through
the layout's row map) builds `claude attach <job id>` from the job id in the agent's registry
entry, which is kept only when it is the prefix of that entry's session id and of no other
registered session's; an agent without one, or of any kind but `bg`, is not opened. Enter acts only on a row that is visible, and a
highlight whose agent leaves or no longer fits is dropped; presses that arrive with a resize are
ignored, since the rows they refer to have moved. The loop stops Rich's live display,
hands the terminal back (`KeyReader.suspend`), runs the command until it exits, then takes the
terminal again and refreshes, without starting a second collector if one is still running. A
launch error or a non-zero exit is shown briefly on TODAY's rule. When standard input is not a
terminal, no keys are read and the rule offers only Ctrl+C.
