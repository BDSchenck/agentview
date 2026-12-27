# Architecture

The readout is a read-only observer. It never writes to Claude Code's or Codex's files or to any
repository, and it has no daemon. Every frame is one pass of *read → join → render*.

`agentview spawn`, `land`, `send` and `close` form a separate control path (see
[Spawn, land and close](#spawn-land-and-close)). They change things only through Claude Code's own
background-agent commands, `codex exec` and plain, unforced Git operations, and the readout never
calls them.

Nothing here uses the network until `agentview land` is used. Then the agent it starts does, and the
readout asks GitHub about [that agent's pull request](#pull-requests).

```mermaid
flowchart LR
  Registry[sessions/*.json] --> Builder[SnapshotBuilder]
  Transcripts[transcript tails] --> Builder
  Usage[incremental usage ledger] --> Builder
  Jobs[claude agents --json --all] --> Builder
  Codex[Codex rollouts and locks] --> Builder
  Git[read-only git queries] --> Builder
  GitHub[gh pr list, only while landing] --> Builder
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
| **Reading** | |
| `sources/sessions.py` | The session registry: validation, PID liveness, duplicate session ids. |
| `sources/transcripts.py` | A session's transcript: its prompts, activity, closing report, tool calls and subagents. |
| `sources/jobs.py` | `claude agents --json --all`, with a TTL, a timeout and a fallback. |
| `sources/codex.py` | Codex CLI sessions and which of them are running. |
| `sources/usage.py` | TODAY's totals. |
| `sources/git.py` | Repositories and worktrees and their state, with TTL caches. |
| `sources/github.py` | Where the pull requests of changes being landed stand, by `gh`. |
| `sources/programs.py` | Asking `claude` or `gh` for a list: time limit, bounded output. |
| **Showing** | |
| `model.py` | The frozen dataclasses of a snapshot, and its JSON. |
| `snapshot.py` | Joins everything the readers found into one snapshot. |
| `render.py`, `colors.py` | Draws a snapshot: wide, narrow and tiny layouts, fitted to the height. |
| `keys.py` | Keys and mouse clicks, and the terminal mode they need. |
| `cli.py` | The options, the watch loop and the live demo. |
| `demo/` | The synthetic world, its 26-second timeline and agentmanager's pane. |
| **Doing** | |
| `commands.py` | The command lines of `spawn`, `land`, `send`, `wait` and `close`: arguments, output and history. |
| `spawn.py`, `land.py`, `close.py`, `followup.py` | Their steps, in order (`followup.py`: `send` and `wait`). |
| `lifecycle.py` | What these commands share: their result and its JSON, refusals, finding a record or a CLI. |
| `occupancy.py` | Who is in a worktree, by every account there is. |
| `claude.py`, `codex.py` | The adapters for `claude --bg`, `agents`, `stop` and `rm`, and for `codex exec`. |
| `git_control.py` | Fresh, uncached Git checks and the only Git changes. |
| `managed.py` | One small record per spawned agent, and the lifecycle lock. |
| `history.py` | The history of spawn, land, send and close, and `agentview log`. |
| `manager.py` | The `agentview manager` launcher. |
| `notes.py` | agentmanager's notes, and [the two hooks](#agentmanagers-hooks) that show them. |
| `AGENTMANAGER.md`, `GITMANAGER.md` | The instructions of agentmanager, and of the agents that `land` starts. |
| `errors.py`, `paths.py` | Exit codes; paths and making other programs' text safe. |

## Sessions

Claude Code rewrites `sessions/<pid>.json` on every status change. Entries are validated: they
need a session id that is a plain file name (letters, digits, `.`, `_` and `-`; it names the
transcript file), a positive 32-bit PID and an absolute cwd, and files over 64 KiB are refused. Each
entry then gets a liveness check: `os.kill(pid, 0)` on POSIX, or `OpenProcess` +
`GetExitCodeProcess` on Windows. On Linux an entry is also dead when its PID now belongs to a process
with another start time. By default agentview shows live sessions of kind
`interactive` and `bg` (Claude Code background agents, which also carry an 8-character
`jobId`); `--all` adds other kinds and dead ones. A session whose registry name is
`agentmanager` is listed first; that is presentation only and grants nothing.

AGENTS is ordered by what wants the user: agentmanager, needs you, failed, ready to review, to check
(ended with uncommitted work, stopped, or nothing to merge), working, to close (merged), then the rest.
The header starts with the same counts (`attention()` in `model.py` decides both), except that
agentmanager is not counted as working. An agent whose pull request `needs your OK` is under needs
you; one with any other pull request is not under ready to review, because its land agent has it.

Status mapping: `waiting` → **needs you**; `idle` → *idle Nm*; `busy` → the phrase inferred
from the transcript (or *working*).

**Times.** *needs you 6h* counts from the registry's `statusUpdatedAt`, never from `updatedAt`, or, for
an agent whose process has ended, from its last transcript record; without either no time is shown.
*quiet 25m* counts from `quiet_since`: the newest of a busy session's last transcript record, its
last status change and the last write to any of its subagents' transcripts. Without a dated
transcript record it is `null`, because silence cannot be told from a file that cannot be read.

## Background agents

The registry says whether a background agent is busy, but not how it ended, and its entry goes when
Claude Code ends the process of an agent that has been finished for a while. Both answers come from
[`claude agents --json --all`](https://code.claude.com/docs/en/agent-view.md), the documented
interface. It starts a program, so it runs on the collection thread at most every 4 seconds (1 second
when the registry shows that a background agent came, went or changed status), with a 3-second
timeout. After a failure it is left alone for 20 seconds, the last good list stands in for up to 30,
and then the readout carries on from the registry alone, with a notice. Without a `claude` on `PATH`
there is no notice. Rows that cannot be used are skipped, and a state agentview does not know is
`null`. `JobReader` takes the function that fetches the list, so the demo and the tests supply their
own.

**Outcome.** The registry's `busy` and `waiting` are fresher than the polled state and win. `blocked`
is *needs you*, `working` without a busy process is *between steps*, and `failed` and `stopped` are
shown as such. `done` only means that the last turn ended, so what it left is read from Git:

| `outcome` | When a `done` agent's linked worktree… |
|---|---|
| `uncommitted_work` | has changed or untracked files |
| `ready_to_review` | is clean, with commits that no trunk has |
| `merged` | is clean, and commits made in it are now in a trunk |
| `no_changes` | is clean, with nothing unmerged, and its log shows no commit made in it |
| `nothing_to_merge` | is clean, with nothing unmerged, and it cannot be told which of those two it is |
| `finished` | is not a linked worktree, or could not be measured |

None of these says that the work is correct. A squashed or rebased merge leaves the branch's own
commits outside trunk, so it still reads as ready to review.

**Which ended agents are listed.** A job that has no live registry entry is still shown if it is
`working` or `blocked`, or if its folder is in a linked worktree that still exists (read from the
`.git` file, before any Git command runs). Finished jobs that ran in a main checkout, or whose
worktree is gone, are left out, so they neither pile up nor pull their repositories in; `--all` shows
them. Such an agent has status `dead` and is drawn with `○`. It does not count as being in its
worktree or towards TODAY.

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
- **Task**: a background agent's first human prompt, from the first 512 KB of the file. It is kept in
  memory once found and never stored. The latest prompt is shown too when it differs.
- **Result**: the first line of the last assistant text that says something (headings, rules, code
  blocks and a bare "Done." are passed over), if no tool call or prompt followed it. It is shown as
  `reported:`, because it is the agent's claim.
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

## Codex sessions

`sources/codex.py` reads OpenAI Codex CLI sessions from
`$CODEX_HOME/sessions/YYYY/MM/DD/rollout-<time>-<id>.jsonl` (`~/.codex` by default). The first record
says what the session is, and a bounded tail says what it is doing; after that only appended lines are
read. The format is undocumented (this follows Codex 0.180): unknown records are skipped, a file whose
first record is not understood is left out with a notice, and one that does not say where its last
turn stands has status `unknown`.

| Last turn | Process | State | `job_state` of a `codex exec` run |
|---|---|---|---|
| not ended | running | working | `working` |
| not ended | gone | died | `failed` |
| not ended | cannot be told | unknown | `null` |
| ended | any | finished, failed or stopped | `done`, `failed` or `stopped` |

A process is running when it holds the lock on `thread-writer-locks/<id>.lock`. A killed one leaves the
file behind, so its existence proves nothing, and taking the lock to test it could make Codex fail;
agentview looks for it in Linux's `/proc/locks` instead. Elsewhere it cannot be told. Codex does not
record that it waits for an approval, so such a conversation reads as working.

Listed are all running sessions, and `codex exec` runs written to in the last 7 days whose folder is in
a linked worktree that still exists and is no newer than they are. Where running cannot be told,
conversations written to in the last hour are listed too. Subagents have files of their own and are
shown under the session that started them. Codex's tokens and tool calls are not part of TODAY.

`codex.py` runs `codex exec` detached, with its output in a private folder under
`~/.agentview/codex/`. Its default permission profile lets commands write the worktree, the temporary
folders and the parts of the repository's Git folder that a commit needs, with network access. It is a
guard against accidents, not a wall: commands can still read the user's files and reach local services.
`agentview spawn` and `send` use it (see [Codex agents](#codex-agents)).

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
`log -1 --format=%ct`, `rev-list --left-right --count <compared>...HEAD` and `diff --shortstat HEAD`.

The main checkout is compared with trunk. A linked worktree is compared with the main checkout's
branch, which it starts from and is merged into: against `origin/HEAD`, a brand-new one would seem to
be ahead by every commit that is not pushed yet. If the main checkout has no branch to compare with
(bare, detached or unborn), trunk is used.

Linked worktrees are also measured against everywhere their work may have been merged: trunk, its
local branch (local `main` is often ahead of `origin/main`) and the main checkout's branch.
`rev-list --count HEAD --not …` gives `unmerged`. When that is 0, a branch whose work was merged and
one that never had any look the same in the commit graph, so the worktree's own HEAD log
(`log -g HEAD`) decides: `merged` is true only if it records a commit made there that is still part
of HEAD, false if the log goes back to the worktree's creation without one, and `null` otherwise.

One-shot and `--json` re-list worktrees and measure everything. In watch mode the worktree
list is cached for 10 s, and measurements older than 3 s are refreshed for at most three
worktrees per frame, oldest first. Collection runs on a worker thread, so the screen stays
responsive even when Git is slow; each command is bounded by its own timeout, not by a budget
for the whole frame.

## Pull requests

`sources/github.py` looks only at changes that have a land agent, which the records say (see
[Land](#land)): the builder's branch, base and weight. For each it runs

```text
gh pr list --repo <host/owner/name of origin> --state open --head <branch> --base <base>
  --json number,url,headRefOid,isCrossRepository,mergeStateStatus,statusCheckRollup
```

The repository is named because gh would choose the original in a clone of a fork; an SSH alias for
GitHub's host is not resolved. It is one small question per branch, because a busy repository's whole list
with its checks takes GitHub ten seconds or fails. A repository is asked at most once a minute, in a
thread of its own with a 10-second limit per question, so the watch loop never waits. One-shot and
`--json` wait up to 3 seconds. A gh that is still running when agentview ends is ended with it; only
SIGKILL, or a SIGTERM to a single snapshot, can leave one behind. A pull request from a fork is ignored:
anybody can give its branch the same name.

| `state` | The first that applies |
|---|---|
| `in_review` | the pull request's head is not the tip of the builder's branch with nothing but merges on top, or Git here cannot tell |
| `changes_requested` | the commit status `review` failed |
| `checks_failed` | any other status or check run failed, was cancelled or timed out |
| `checks_running` | any has not ended, or ended in a way this version does not know |
| `ready_to_merge` | `review` succeeded, a check has passed, `mergeStateStatus` is `CLEAN` or `HAS_HOOKS`, and the builder is neither at work nor has uncommitted work |
| `needs_your_ok` | the same, but `review` is pending: the land agent has judged the change and waits for the user's yes. `BLOCKED` and `UNSTABLE` count too, since the pending review causes them |
| `in_review` | anything else |

Of several runs of a check, by workflow and name, only the newest counts, and a skipped one does not. GitHub lists the statuses of
the pull request's head commit only, so a verdict on an earlier commit is gone after a push. When `review`
is the only status, the checks may not have begun: that is ready only if the head commit has nothing in
`.github/workflows`. A repository whose workflows never run on pull requests therefore stays `in_review`.

When a question fails, or has no answer yet, `pull_request_error` says so in `--json`. The last answer
stays for an hour, with a notice, and from five minutes on the row shows its age. Without an earlier answer
the readout shows nothing. Once the builder's work is in the base here (`merged`), what GitHub said before
is dropped.

## Joining

An agent belongs to the worktree with the longest path that contains its cwd. Paths are
compared as normalised components, which handles case and separators on Windows, resolves
short names, and keeps `app-old` from matching `app`. File targets in tool calls are placed the
same way and shown relative to their worktree. A worktree is **shared** when two or more of its
agents are `busy` or `waiting`.

When the set of visible sessions or their working directories changes, the builder drops Git's
discovery cache (measurements are kept), so a worktree created or removed along with an agent
appears or disappears on the next frame instead of after the 10-second discovery interval.

## Fitting the height

In watch mode, when everything does not fit, WORKTREES goes to one line each first, and ACTIVITY
shrinks, down to one line, so that each agent keeps the line that matters most: its question, its
report or its latest prompt. After that the most urgent agents keep theirs. ACTIVITY's rule says how
many calls are left out when there is no line for it. WORKTREES gives up its lines, down to one, before
any agent is hidden. If they still do not all fit, AGENTS shows the most urgent, or scrolls to the
selected one, moving as little as possible from the frame before (`top`).

## JSON schema (v1)

`agentview --json` prints one object. Every dataclass field appears under the same name. Times
are UTC RFC 3339 with milliseconds (`2026-01-15T12:00:32.000Z`), path fields (`cwd`, `path`)
use `/`, and values that couldn't be measured are `null` (never `0`). For file tools,
`activity[].target` is the path exactly as the tool received it (a Windows path keeps its `\`);
other targets are sanitised and shortened for display, and a shell command's leading `cd PATH` is
left out. `relative_target` uses `/`.

```text
Snapshot  schema_version, generated_at, demo, agents[], activity[], repos[], today, notices[]
Agent     id, pid (null once its process has ended), name, color, kind, liveness, status,
          status_text, status_since, waiting_for, cwd, repo_id, worktree_id, latest_prompt, latest_prompt_at, last_activity_at,
          started_at, subagents[], context_tokens, provider, job_id, job_state, outcome,
          outcome_text, task, result, quiet_since,
          pull_request{number, url, state, checks, review, commit, read_at}, pull_request_error
Subagent  id, parent_session_id, name, description, agent_type, spawn_depth, cwd, worktree_id,
          status_text, last_activity_at
Activity  id, session_id, subagent_id, timestamp, agent_name, agent_color, tool, target,
          target_kind, repo_id, worktree_id, relative_target
Repo      id, path, label, color, trunk, worktrees[]
Worktree  id, repo_id, path, label, branch, head_sha, is_main, is_bare, is_detached,
          is_prunable, ahead, behind, added, deleted, changed, untracked, last_commit_at,
          agent_ids[], shared, stale, unmerged, merged
Today     local_date, agents, tool_calls, tokens_in, tokens_out
```

`provider` is `claude` or `codex`. `status` is one of `busy`, `idle`, `waiting`, `unknown` or `dead`.
For background agents, `job_state` is Claude Code's own `working`, `blocked`, `done`, `failed` or `stopped`; `outcome` is
`working`, `needs_you`, `failed`, `stopped` or one of those [above](#background-agents), and
`outcome_text` says it in words. `result` is set only when the agent is not working. An ended agent
that is still listed has `status` and `liveness` `dead`; read `outcome` to see how it ended.
`pull_request` is set on the builder of a change that is being landed: `state` is one of those
[above](#pull-requests), `checks` is `running`, `failed` or `passed`, `review` is `failed`, `passed` or `waiting`,
`commit` is the head they are about and `read_at` when GitHub was asked. `pull_request_error` says why the
last question has no answer; when both are `null`, there is no open pull request. All of these, and a worktree's
`unmerged` and `merged`, are `null` when they do not apply or are not known. `color` is one of the
eight Claude Code colour names. `activity` holds at most the newest 100 calls; with `--brief` the key is
absent and everything else is the same.

`repos[].trunk` names what the main checkout's `ahead` and `behind` count against. A linked
worktree's count against the main checkout's branch: the `branch` of the entry with `is_main`, or
`trunk` if that is bare or detached. `unmerged` is not the same as `ahead`: it leaves out commits
that any of trunk, its local branch and the main checkout's branch has.

## The demo

`DemoWorld` creates `agentview-demo-*` in the system temp directory, containing:

- `claude/`: a Claude home whose registry entries (PID = the demo process, so they are alive)
  and transcripts come and go during the script: agentmanager is `interactive`, the four
  workers are `bg` with a `jobId`, as real background agents are. The demo answers for
  `claude agents` itself, from the same entries, and never runs the real one;
- `repos/harbor` and `repos/orbit`: two small real repositories. Worker worktrees are created
  beside them (`repos/harbor-api` and so on), exactly where `agentview spawn` would put them.

The normal readers do the rest. `demo/timeline.py` is a list of `(seconds, action)` pairs, whose
story its docstring tells. `advance_to(t)` applies everything up to `t`: writing transcript records,
adding and removing registry entries, and running the matching Git commands with fixed author dates.
Commands shown in transcripts are display text, written exactly as the real CLI takes them (a test
parses them with the real parsers); they are never executed, and their output is prepared text,
except the list of commits before the merge. The toy projects' final state is real: the tests run
their tests and their quick start.

The live demo advances in real time on a background thread and rebuilds the world every 26 seconds.
The recorder (`scripts/record_demo.py`) draws one frame per event time, held until the next one, plus
a frame every second and every 1/8 second while a prompt is being typed. The recording is 156 × 42
cells, which Rich draws at 1922 × 1075 px, pinned to 1920 × 1080.

With `--with-manager` the screen is split 50/50: `demo/manager_pane.py` reads agentmanager's
transcript back and draws it in the style of the Claude Code CLI, beside the normal readout. Nothing
runs Claude Code.

## Spawn, land and close

The control path never signals an agent that is at work (a Codex launch that fails or is interrupted
before spawn has reported it is ended), and never uses `--force`, `-D`, `reset`, `clean` or Claude
Code's discard flags. A `git` or `claude` command agentview started itself that exceeds its timeout is
ended by Python, and the step is reported as unconfirmed. The lifecycle lock lets one spawn, land, send
or close run at a time per Claude home; another one, such as an agent's parallel tool call, waits up to
two minutes for its turn. It is an operating-system lock (`flock`) on `lifecycle.lock` beside the
records, so it ends with the process that holds it, and the agents that process starts do not inherit
it. The file stays and means nothing by itself. On Windows the file is the lock: a command that is
killed leaves it behind.

### Spawn

Before it makes anything, spawn checks

- the arguments: the name (`[a-z][a-z0-9-]{0,31}`, which may follow `land-`; not `agentmanager` or a
  Windows device name), the
  task (not empty, no NUL, not starting with `-`, at most 8 KiB), `--model` (at most 200 characters from
  `A-Za-z0-9._:/@[]-`, starting with a letter or digit, so never an option or anything cmd.exe
  interprets) and `--effort` (one of the CLI's levels);
- that a Windows batch-file `claude` gets nothing cmd.exe would interpret, and that `claude --help`
  offers `--bg`. The `claude` path is made absolute first, so the program checked is the one run;
- under the lifecycle lock, that the main checkout is on the base with no merge, rebase, cherry-pick
  or revert in progress (close merges back there), and that there is no record, running background
  agent, `agentview/<name>` branch or `<repo>-<name>` of that name.

It then saves a record without ids, runs `git worktree add -b agentview/<name> <path> <base commit>`
and, in the new worktree, `claude --bg -n <name> [--model <model>] [--effort <level>]
[--dangerously-skip-permissions] <task>`. The job id comes only from the `backgrounded · <id> · <name>`
line. The launch counts as confirmed only when `claude agents --json --all` lists that id with the
same name, worktree and a session id starting with the job id; the record is then saved with both.

**A failed launch is undone** if Claude Code rejected the workspace as untrusted, or `claude --bg`
failed in any other way without announcing a job (`launch_failed`; the message carries the first 300
characters of its stderr, sanitised), so that the same spawn can be run again. The worktree must still
be exactly as created (its registration, branch and commit; no file of any kind added; nothing in
progress) with nobody in it, and Claude Code must list no job that is new since before the launch and
has the agent's name, a folder in the worktree or no known folder. Any doubt keeps all of it, and a
removal that fails half way is reported. A launch that timed out, was ended by a signal, or announced
a job in any form is unconfirmed: it is never undone. Spawn never launches twice.

### Land

`land NAME` starts the Claude Code agent `land-NAME` through spawn, from the tip of the builder's base, so
everything above applies. First it requires that

- the brief is not empty (and like a task at most 8 KiB of UTF-8);
- the builder has a record, is not a land agent, and there is no agent `land-NAME` yet;
- it has stopped working and does not need the user, by the same reading as `wait`, and has no
  unfinished subagents, nor any other Codex session in its worktree. One that failed or was stopped can be landed: the review judges what is there;
- its worktree is on its branch and holds nothing uncommitted, including files whose changes
  `git status` hides, and the branch has a commit that the base does not have.

The task is one line: read `GITMANAGER.md`, and the weight, brief, builder and its kind, branch, commit,
base and main checkout. The instructions are a file to read because `claude --help` does not say that
`--bg` passes `--append-system-prompt-file` on. The brief is saved with mode 0600 beside the record and
deleted with it. The record has one more key, `landing{builder, weight}`.

agentview does no more than that. It records no verdict and merges nothing: the review is a commit status
on GitHub, set by the agent, and GitHub merges (auto-merge) when its rules are met. A main checkout only
moves by `--ff-only --no-overwrite-ignore`: a real merge would replace ignored files in its way without a
word, whatever that option says. The instructions fit what close checks: it works on a detached checkout in
its own worktree, so the builder can be closed meanwhile, and returns to its own branch before it stops,
since close refuses a worktree that is on anything else. `tests/test_land.py` runs those commands, as
they stand in `GITMANAGER.md`, against real repositories.

A land agent also stops when a risky change waits for the user. Its work is done once it has closed the
builder, so until then `agentview wait land-NAME` adds that the builder is not closed.

### Close

Close resolves an exact name or full session id among the records for the repository, and reconciles
the record with Claude Code's list (same session id, name and worktree; any other running background
job in the worktree, or in an unknown folder, refuses). Before stopping anything it reads the registry
and transcripts afresh and requires that:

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
  inside the worktree, and no other Codex session that holds its lock was started or last worked
  there, or works in a folder that cannot be told;
- the main checkout is on the recorded base, clean, with no merge, rebase, cherry-pick or
  revert in progress;
- the worktree is the registered linked worktree on `agentview/<name>`, not locked, prunable or
  a symlink; it has no staged, unstaged or untracked changes, no files marked assume-unchanged
  or skip-worktree (whose edits `git status` hides), no checked-out submodules, and no ignored
  files other than regenerable caches (`DISPOSABLE` in `close.py`), which `git worktree remove` deletes;
- its tip is an ancestor of the base (`git merge-base --is-ancestor`, with replacement refs
  ignored so only real history counts).

Then, in this order:

1. the agent's state is read once more: it may have been given new work meanwhile;
2. `claude stop <job id>`, waiting until the job is listed without a pid and its registry entry
   is gone (if it does not go, close stops there and reports the agent as stopped);
3. every check again: a change during shutdown keeps everything and is reported;
4. `claude rm <job id>`, waiting until it is gone;
5. every check one last time;
6. plain `git worktree remove`, plain `git branch -d`, and finally the record is deleted.

Every step is reported in `completed` only once verified, so a refusal or failure part way says
exactly what is left. These checks narrow the window for a concurrent writer but cannot close it: a
file written between the last check and the removal is lost with the worktree, as with
`git worktree remove` itself.

Claude Code may end a finished, unattached job's process by itself. The job is then listed with
state `done` but no pid, and its registry entry is gone. Close skips step 2 and makes every other
check. If the process ends just before `claude stop`, which fails on an exited job, the list is read
again and close carries on only if the job is no longer running.

### Codex agents

`spawn --agent codex` makes the same checks and takes the same steps, except that the launch is
`CodexClient.launch`, which returns once `codex exec` has named its session and its turn is under way.
It needs `/proc/locks`, and `claude` to see who else is in a worktree. The record gets one more key,
`codex{sandbox, pid, process_start, run_directory}`; the session id is Codex's and `job_id` is null.
A launch that failed is undone as above.

`send` takes the lifecycle lock, requires that the recorded process has ended and that nobody holds
the session's lock, runs `codex exec … resume <id>` with the recorded sandbox choice, saves the new
process and deletes the output of the run before.

`close` requires that the recorded process has ended, that the session's lock is not held, and that
its last turn is over: finished, failed, interrupted, or cut short because the process was killed. A
session whose file is missing or not understood refuses. There is nothing to stop or remove from a
list, so it goes on with the Git steps, repeating every check before the removal, and then deletes
the run's three output files if their folder is directly inside `~/.agentview/codex/`.

`wait` reads only: every 3 seconds the record and then the registry and `claude agents` (Claude Code), or
the process, the lock and the session file (Codex). It takes no lock and leaves no history.

### Results

With `--json`, spawn, land, send and close print one object:

```text
schema_version, command, ok,
agent{provider, session_id, job_id, name, repo, worktree, branch, base},
completed[], remaining[], attach_command, error{code, message, hint}
```

For a Codex agent, `agent` also has `sandbox`, `pid` and `run_directory`, and for a land agent `landing`.
A spawn or land given `--model` or
`--effort` also has `model` or `effort`, as requested; without the option the key is absent. They are
not kept in the agent's record.

Exit codes: 0 done, 1 failed or unconfirmed, 2 invalid input, 3 unavailable (no `claude`,
no background agents, untrusted workspace, unsafe batch file), 4 refused, 130 interrupted; `wait` adds
5 needs you and 6 still working.

Records live in `~/.agentview/managed/<digest of the Claude home>/`, one JSON file per agent,
written atomically and validated on every read; a record is evidence of ownership, and every
location in it is re-derived and checked against Git before use.

### History

Every spawn, land, send and close whose arguments could be parsed appends one JSON line to
`~/.agentview/history/<digest of the Claude home>.jsonl` when it ends:

```text
schema_version, time, command, result (done, refused or failed), code, name, repo, branch, base,
session_id, job_id, commit, completed[]
```

`commit` is what a spawned branch started from, the commit to land, or the tip of the branch that close
checked. Fields are `null` when not known by then. Error messages are left out, and a name or repository is kept only
if it is a valid name or an existing path, because a misquoted command can put its task anywhere.
The folder has mode 0700 and the files 0600. At 512 KiB the file becomes `.jsonl.1`, replacing the
one before. Writers take an operating-system lock for up to a second; without it they still append,
with a single write, but do not rotate. Any failure is ignored: the history is never evidence for
close. `agentview log` skips lines that are not valid entries and counts them; with `--json` it prints
`{schema_version, since, events[], skipped_lines}`.

## agentmanager's hooks

`agentview manager` starts Claude Code with `--settings` and inline JSON, so its hooks last as long as the
session and no settings file changes. A `claude --bg` or `codex exec` that agentmanager causes is a command
of its own, without that option, and nothing about the hooks is in the environment.

| Event | Prints |
|---|---|
| `SessionStart` (`startup`, `resume`, `clear`, `compact`) | "Reconcile before acting; these notes may be stale." and `~/.agentview/now.md`, which Claude Code adds to the context. Nothing if the file is missing or blank. |
| `PreCompact` | What the summary has to keep, which Claude Code adds to its instructions for the compaction. |

Both run `python -I notes.py`, in Claude Code's exec form: no shell, and in isolated mode, so that no module
in agentmanager's working directory or `PYTHONPATH` is loaded. The file therefore imports only the standard
library, and takes some 30 ms. Claude Code gives it 5 seconds, and goes on without a hook that fails.

The notes are opened like a transcript: a regular file, never through a link, never waiting for a pipe. If they
are over 6 KiB, not UTF-8 or cannot be opened, one line names the reason, the briefs, the snapshot, `agentview
log` and the pull requests, and none of the content is shown: half a list of promises would look like all of
it. The hook exits with 0 whatever happens. A mode other than 0600 is corrected; agentview never writes the
content.

Claude Code takes one opening prompt. Without open work, or without `--continue`, it is `/color red`. With open
work, `--continue` uses it to make agentmanager go on. A resumed conversation then has the last colour that
its transcript records (`agent-color`; seen in v2.1.358). A new one has none, and neither has one that began
with `/clear`, so `agentview manager` says so whenever that colour is not red.

There is one `now.md`, so `--continue` leaves the open work alone while any running session in the registry
is named agentmanager, whatever its directory. The name is what counts, because `/clear` gives a session a new
id. If that session belongs to the current directory, by its cwd or its transcript, `--continue` also starts a new
conversation instead of reopening the one from before the `/clear`. A Windows batch file cannot be given
JSON safely, so there agentmanager starts without the hooks, and `agentview manager` says that too.

## Terminal safety

Prompts, file names, branch names and tool names all come from other programs, so the renderer
passes every one of them through `sanitize_display`, which strips escape sequences, control
characters and bidi overrides. Rich `Text` objects are used throughout, so square brackets in a
prompt are never read as markup. `--json` output is escaped by the JSON encoder.

## Adding a tool phrase

Add the tool's name to `_TOOL_PHRASES` in `sources/transcripts.py`. If one of its inputs
says what it acts on, add that to `_TARGETS`.
Then add a case to `tests/test_transcripts.py`.

## Opening an agent from the readout

In `--watch`, the highlighted row is an agent id. Enter (or a click, mapped to a row through
the layout's row map) builds `claude attach <job id>` from the job id in the agent's registry
entry, which is kept only when it is the prefix of that entry's session id and of no other
registered session's; an agent without one, or of any kind but `bg`, is not opened. An agent
whose process has ended opens too while Claude Code lists it: `claude attach` restarts it. A Codex
agent opens with `codex resume` once its process is known to have ended.

Enter acts only on a row that is visible, and a highlight whose agent leaves or no longer fits is
dropped; presses that arrive with a resize are ignored, since the rows they refer to have moved. The
loop stops Rich's live display, hands the terminal back (`KeyReader.suspend`), runs the command until
it exits, then takes the terminal again and refreshes, without starting a second collector if one is
still running. A launch error or a non-zero exit is shown briefly on TODAY's rule. When standard input
is not a terminal, no keys are read and the rule offers only Ctrl+C.
