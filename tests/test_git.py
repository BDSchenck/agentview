from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from agentview.git_control import GitControl, GitError
from agentview.paths import normalize_path
from agentview.sources.git import (
    GitReader,
    git_environment,
    parse_shortstat,
    parse_status_porcelain,
    parse_worktree_porcelain,
)
from conftest import commit_file, git, init_repo


def test_parse_worktree_porcelain() -> None:
    data = (
        b"worktree /r\0HEAD " + b"a" * 40 + b"\0branch refs/heads/main\0\0"
        b"worktree /r-x\0HEAD " + b"b" * 40 + b"\0detached\0\0"
        b"worktree /bare\0bare\0\0"
        b"worktree /new\0HEAD " + b"0" * 40 + b"\0branch refs/heads/new\0prunable gone\0\0"
    )
    main, detached, bare, new = parse_worktree_porcelain(data)
    assert (main.branch, main.head) == ("main", "a" * 40)
    assert detached.is_detached and detached.branch is None
    assert bare.is_bare
    assert new.head is None and new.is_prunable and new.branch == "new"


def test_parse_status_porcelain() -> None:
    data = (
        b"# branch.oid " + b"a" * 40 + b"\0# branch.head feat/x\0"
        b"1 .M N... 100644 100644 100644 1 2 a.py\0"
        b"1 A. N... 000000 100644 100644 0 3 b.py\0"
        b"2 R. N... 100644 100644 100644 4 4 R100 new.py\0old.py\0"
        b"u UU N... 100644 100644 100644 100644 5 6 7 e.py\0"
        b"? c.txt\0? d.txt\0! ignored\0"
    )
    info = parse_status_porcelain(data)
    assert (info.changed, info.untracked) == (4, 2)
    assert (info.head, info.branch, info.detached) == ("a" * 40, "feat/x", False)
    unborn = parse_status_porcelain(b"# branch.oid (initial)\0# branch.head main\0")
    assert (unborn.head, unborn.branch) == (None, "main")
    detached = parse_status_porcelain(
        b"# branch.oid " + b"b" * 40 + b"\0# branch.head (detached)\0"
    )
    assert detached.detached and detached.branch is None


def test_parse_shortstat() -> None:
    assert parse_shortstat(" 3 files changed, 10 insertions(+), 2 deletions(-)") == (10, 2)
    assert parse_shortstat(" 1 file changed, 1 deletion(-)") == (0, 1)
    assert parse_shortstat("") == (0, 0)


@pytest.fixture
def repo(tmp_path: Path, git_env: None) -> Path:
    return init_repo(tmp_path / "harbor")


def collect(roots=(), cwds=()):
    reader = GitReader()
    repos, notices = reader.collect(list(cwds), list(roots), refresh_all=True)
    return reader, repos, notices


def by_branch(repo_state):
    return {wt.entry.branch: wt for wt in repo_state.worktrees}


def test_worktrees_ahead_behind_and_dirty(repo: Path, tmp_path: Path) -> None:
    feature = tmp_path / "harbor-feature"
    git(repo, "worktree", "add", "-q", "-b", "feat/x", str(feature))
    commit_file(feature, "x.py", "x = 1\n", "feature 1")
    commit_file(feature, "y.py", "y = 1\n", "feature 2")
    commit_file(repo, "main.txt", "m\n", "main moves on")
    (feature / "x.py").write_text("x = 2\nz = 3\n")
    (feature / "untracked1.txt").write_text("u")
    (feature / "sub").mkdir()
    (feature / "sub" / "untracked2.txt").write_text("u")

    _, (state,), notices = collect(cwds=[feature])
    assert notices == ()
    assert state.trunk == "main"
    assert normalize_path(state.path) == normalize_path(repo)
    wts = by_branch(state)
    assert wts["main"].is_main
    f = wts["feat/x"].facts
    assert (f.ahead, f.behind) == (2, 1)
    assert (f.added, f.deleted) == (2, 1)
    assert (f.changed, f.untracked) == (1, 2)
    assert f.last_commit_at is not None
    clean = wts["main"].facts
    assert (clean.ahead, clean.behind, clean.changed, clean.untracked) == (0, 0, 0, 0)


def test_discovery_from_roots_and_dedupe(repo: Path, tmp_path: Path) -> None:
    other = init_repo(tmp_path / "orbit")
    (tmp_path / "not-a-repo").mkdir()
    git(repo, "worktree", "add", "-q", "-b", "b1", str(tmp_path / "harbor-b1"))
    _, repos, _ = collect(roots=[tmp_path], cwds=[repo / ".", tmp_path / "harbor-b1"])
    paths = sorted(normalize_path(r.path) for r in repos)
    assert paths == sorted([normalize_path(repo), normalize_path(other)])
    harbor = next(r for r in repos if normalize_path(r.path) == normalize_path(repo))
    assert len(harbor.worktrees) == 2


def test_detached_and_unborn(tmp_path: Path, git_env: None) -> None:
    repo = init_repo(tmp_path / "r")
    git(repo, "worktree", "add", "-q", "--detach", str(tmp_path / "r-detached"))
    unborn = tmp_path / "empty"
    unborn.mkdir()
    git(unborn, "init", "-q", "-b", "main")
    (unborn / "file.txt").write_text("x")
    _, repos, _ = collect(cwds=[tmp_path / "r-detached", unborn])
    states = {normalize_path(r.path): r for r in repos}
    detached = next(wt for wt in states[normalize_path(repo)].worktrees if wt.entry.is_detached)
    assert detached.facts.ahead == 0
    empty = states[normalize_path(unborn)].worktrees[0]
    assert empty.entry.head is None
    assert empty.facts.untracked == 1 and empty.facts.ahead is None


def test_origin_head_preferred(repo: Path, tmp_path: Path) -> None:
    git(repo, "branch", "develop")
    git(repo, "update-ref", "refs/remotes/origin/develop", "develop")
    git(repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/develop")
    _, (state,), _ = collect(cwds=[repo])
    assert state.trunk == "origin/develop"


def test_linked_worktrees_compare_with_the_main_checkouts_branch(
    repo: Path, tmp_path: Path
) -> None:
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    commit_file(repo, "local.txt", "x\n", "not pushed yet")
    tree = tmp_path / "harbor-api"
    git(repo, "worktree", "add", "-q", "-b", "agentview/api", str(tree))

    def counts() -> dict[str | None, tuple[int | None, int | None]]:
        _, (state,), _ = collect(cwds=[repo])
        assert state.trunk == "origin/main"
        return {b: (wt.facts.ahead, wt.facts.behind) for b, wt in by_branch(state).items()}

    assert counts() == {"main": (1, 0), "agentview/api": (0, 0)}
    commit_file(tree, "api.txt", "x\n", "work")
    git(repo, "switch", "-q", "-c", "release")
    commit_file(repo, "release.txt", "x\n", "release moves on")
    assert counts() == {"release": (2, 0), "agentview/api": (1, 1)}
    git(repo, "checkout", "-q", "--detach")  # no branch to compare with: origin again
    assert counts()["agentview/api"] == (2, 0)


def test_reads_do_not_touch_the_index(repo: Path) -> None:
    (repo / "README.md").write_text("changed\n")
    index = repo / ".git" / "index"
    before = index.read_bytes()
    collect(cwds=[repo])
    assert index.read_bytes() == before
    assert not (repo / ".git" / "index.lock").exists()


def test_non_git_directory(tmp_path: Path, git_env: None) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    _, repos, notices = collect(cwds=[plain])
    assert repos == () and notices == ()


@pytest.mark.parametrize("error", [FileNotFoundError, PermissionError])
def test_missing_git_is_reported_whatever_the_path_search_raised(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, error: type[OSError]
) -> None:
    # An unreadable folder on PATH (common in WSL) turns "not found" into PermissionError.
    def run(*args: object, **kwargs: object) -> None:
        raise error("git")

    monkeypatch.setattr("agentview.sources.git.subprocess.run", run)
    repos, notices = GitReader().collect([tmp_path], [], refresh_all=True)
    assert repos == ()
    assert notices == ("git was not found; worktrees are unavailable",)
    with pytest.raises(GitError) as caught:
        GitControl(runner=run).repository(tmp_path)
    assert caught.value.code == "git_unavailable"


def test_missing_git_executable(tmp_path: Path) -> None:
    reader = GitReader(executable="definitely-not-git-xyz")
    repos, notices = reader.collect([tmp_path], [], refresh_all=True)
    assert repos == ()
    assert notices == ("git was not found; worktrees are unavailable",)


def test_commands_are_read_only_and_bounded(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls = []

    def fake_run(command, **kwargs):
        calls.append((command, kwargs))
        return subprocess.CompletedProcess(command, 1, b"", b"")

    monkeypatch.setattr(subprocess, "run", fake_run)
    GitReader(timeout=1.5).run(tmp_path, "status")
    command, kwargs = calls[0]
    assert command[1] == "--no-optional-locks"
    assert kwargs["timeout"] == 1.5
    assert "shell" not in kwargs
    assert kwargs["env"]["GIT_TERMINAL_PROMPT"] == "0"


def test_watch_mode_refreshes_a_bounded_number(repo: Path, tmp_path: Path) -> None:
    for i in range(4):
        git(repo, "worktree", "add", "-q", "-b", f"b{i}", str(tmp_path / f"wt{i}"))
    clock = [0.0]
    reader = GitReader(monotonic=lambda: clock[0], max_refresh=2)
    calls = []
    original = reader._measure
    reader._measure = lambda entry, *refs: calls.append(entry) or original(entry, *refs)
    reader.collect([repo], [], refresh_all=False)
    assert len(calls) == 2
    reader.collect([repo], [], refresh_all=False)
    assert len(calls) == 4
    clock[0] = 100.0
    calls.clear()
    reader.collect([repo], [], refresh_all=True)
    assert len(calls) == 5


def test_git_environment_drops_inherited_git_variables() -> None:
    env = git_environment(
        {
            "PATH": "/bin",
            "GIT_TRACE": "/tmp/trace",
            "GIT_OBJECT_DIRECTORY": "/tmp/objects",
            "GIT_CONFIG_PARAMETERS": "'core.pager'='evil'",
            "GIT_DIR": "/elsewhere",
        }
    )
    assert env["PATH"] == "/bin"
    assert not {"GIT_TRACE", "GIT_OBJECT_DIRECTORY", "GIT_CONFIG_PARAMETERS", "GIT_DIR"} & set(env)
    assert env["GIT_NO_LAZY_FETCH"] == "1" and env["GIT_TERMINAL_PROMPT"] == "0"


def test_inherited_trace_file_is_not_written(
    tmp_path: Path, git_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = init_repo(tmp_path / "r")
    trace = tmp_path / "trace.log"
    monkeypatch.setenv("GIT_TRACE", str(trace))
    GitReader().collect([repo], [], refresh_all=True)
    assert not trace.exists()


def test_head_is_fresh_after_a_commit(tmp_path: Path, git_env: None) -> None:
    repo = init_repo(tmp_path / "r")
    reader = GitReader(monotonic=lambda: 0.0)  # a frozen clock: every cache is still "fresh"
    (state,), _ = reader.collect([repo], [], refresh_all=True)
    first = state.worktrees[0].facts.head
    new_head = commit_file(repo, "a.txt", "a\n", "second")
    (state,), _ = reader.collect([repo], [], refresh_all=True)
    assert first and state.worktrees[0].facts.head == new_head != first


def test_unborn_branch_gets_measured_after_its_first_commit(tmp_path: Path, git_env: None) -> None:
    repo = tmp_path / "empty"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    reader = GitReader(monotonic=lambda: 0.0)
    (state,), _ = reader.collect([repo], [], refresh_all=True)
    assert state.worktrees[0].facts.head is None
    commit_file(repo, "a.txt", "a\n", "first")
    (state,), _ = reader.collect([repo], [], refresh_all=True)
    facts = state.worktrees[0].facts
    assert facts.head is not None and (facts.ahead, facts.behind) == (0, 0)


def test_branch_switch_shows_up_before_the_listing_expires(tmp_path: Path, git_env: None) -> None:
    from agentview.sources.git import DISCOVERY_TTL, FACTS_TTL

    repo = init_repo(tmp_path / "r")
    clock = [0.0]
    reader = GitReader(monotonic=lambda: clock[0])
    (state,), _ = reader.collect([repo], [], refresh_all=False)
    assert state.worktrees[0].facts.branch == "main"
    git(repo, "switch", "-q", "-c", "feature")
    commit_file(repo, "f.txt", "f\n", "feature work")
    clock[0] = (FACTS_TTL + DISCOVERY_TTL) / 2  # facts expired, worktree listing still cached
    (state,), _ = reader.collect([repo], [], refresh_all=False)
    facts = state.worktrees[0].facts
    assert state.worktrees[0].entry.branch == "main"  # the cached listing is stale...
    assert facts.identity and facts.branch == "feature"  # ...but the measurement is not
    git(repo, "switch", "-q", "--orphan", "fresh")
    clock[0] += FACTS_TTL
    (state,), _ = reader.collect([repo], [], refresh_all=False)
    facts = state.worktrees[0].facts
    assert (facts.identity, facts.head, facts.branch) == (True, None, "fresh")


def test_unreadable_discovery_candidate_is_skipped(
    tmp_path: Path, git_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = init_repo(tmp_path / "good")
    (tmp_path / "locked").mkdir()
    original = Path.is_dir

    def is_dir(self: Path) -> bool:
        if self.name == "locked":
            raise PermissionError("denied")
        return original(self)

    monkeypatch.setattr(Path, "is_dir", is_dir)
    repos, notices = GitReader().collect([tmp_path / "locked"], [tmp_path], refresh_all=True)
    assert [r.path.name for r in repos] == [repo.name] and notices == ()
