"""Agent records: atomic, validated, scoped to a Claude home and a repository."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from agentview.managed import (
    Landing,
    LockError,
    ManagedAgent,
    ManagedStore,
    RecordError,
    managed_directory,
    valid_name,
    worker_path,
)


def record(tmp_path: Path, name: str = "api", **changes) -> ManagedAgent:
    repo = tmp_path / "harbor"
    values = dict(
        session_id="5e55a1d0-0000-4000-8000-000000000001",
        job_id="5e55a1d0",
        name=name,
        repo=repo,
        common_dir=repo / ".git",
        worktree=worker_path(repo, name),
        branch=f"agentview/{name}",
        base="main",
    )
    values.update(changes)
    return ManagedAgent(**values)  # type: ignore[arg-type]


def test_names() -> None:
    assert valid_name("api") and valid_name("docs-2") and valid_name("land-" + "a" * 32)
    for bad in (
        "API",
        "2fast",
        "agentmanager",
        "con",
        "lpt1",
        "a" * 33,
        "land-" + "a" * 33,
        "a_b",
        "",
    ):
        assert not valid_name(bad)


def test_round_trip_holds_identities_only(tmp_path: Path) -> None:
    store = ManagedStore(tmp_path / "managed")
    store.save(record(tmp_path))
    files = list(store.directory.glob("*.json"))
    assert len(files) == 1 and files[0].name.startswith("api--")
    data = json.loads(files[0].read_text())
    assert set(data) == {
        "schema_version", "session_id", "job_id", "name", "repo", "common_dir", "worktree",
        "branch", "base",
    }  # fmt: skip
    assert store.read_all() == (record(tmp_path),)


@pytest.mark.parametrize(
    "changes",
    [
        {"branch": "main"},
        {"worktree": Path("/somewhere/else")},
        {"job_id": None},
        {"job_id": "ffffffff"},  # must prefix the session id
        {"session_id": "not-a-uuid", "job_id": "not-a-u"},
    ],
)
def test_records_that_break_an_invariant_are_refused(tmp_path: Path, changes) -> None:
    store = ManagedStore(tmp_path / "managed")
    with pytest.raises(ValueError):
        store.save(record(tmp_path, **changes))


def test_tampered_files_are_refused(tmp_path: Path) -> None:
    store = ManagedStore(tmp_path / "managed")
    store.save(record(tmp_path))
    path = next(store.directory.glob("*.json"))
    data = json.loads(path.read_text())
    data["worktree"] = "/etc"
    path.write_text(json.dumps(data))
    with pytest.raises(RecordError):
        store.read_all()
    path.write_text("{not json")
    with pytest.raises(RecordError):
        store.read_all()


def test_a_land_agents_record_says_whose_work_it_is(tmp_path: Path) -> None:
    store = ManagedStore(tmp_path / "managed")
    lander = record(tmp_path, "land-api", landing=Landing("api", "risky"))
    store.save(lander)
    assert store.read_all() == (lander,)
    with pytest.raises(ValueError):
        store.save(record(tmp_path, "land-api", landing=Landing("docs", "risky")))
    path = next(store.directory.glob("*.json"))
    good = json.loads(path.read_text())
    for landing in ({"builder": "api", "weight": "big"}, {"builder": "api"}, "api", None):
        path.write_text(json.dumps({**good, "landing": landing}))
        with pytest.raises(RecordError):
            store.read_all()


def test_resolve_is_exact_and_per_repository(tmp_path: Path) -> None:
    store = ManagedStore(tmp_path / "managed")
    mine = record(tmp_path)
    other_repo = tmp_path / "orbit"
    theirs = record(
        tmp_path,
        repo=other_repo,
        common_dir=other_repo / ".git",
        worktree=worker_path(other_repo, "api"),
        session_id="aaaaaaaa-0000-4000-8000-000000000001",
        job_id="aaaaaaaa",
    )
    store.save(mine)
    store.save(theirs)
    assert store.resolve("api", common_dir=mine.common_dir) == mine
    assert store.resolve(mine.session_id or "", common_dir=mine.common_dir) == mine
    assert store.resolve("ap", common_dir=mine.common_dir) is None
    assert store.resolve(theirs.session_id or "", common_dir=mine.common_dir) is None


def test_lock_refuses_a_second_holder_after_its_wait_and_is_released(tmp_path: Path) -> None:
    store = ManagedStore(tmp_path / "managed", lock_wait=0.1)
    with store.lock():
        with pytest.raises(RecordError, match="another agentview"):
            with store.lock():
                pass
    with store.lock():
        pass


@pytest.mark.parametrize("replaced", [False, True], ids=["deleted", "replaced"])
def test_a_lock_on_a_file_that_is_gone_does_not_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, replaced: bool
) -> None:
    """An older agentview deletes the file as it ends, here just before the new one locks it."""
    fcntl = pytest.importorskip("fcntl")
    store = ManagedStore(tmp_path / "managed", lock_wait=0)
    path = store.directory / "lifecycle.lock"
    flock = fcntl.flock

    def late(handle: int, operation: int) -> None:
        monkeypatch.undo()
        path.unlink()
        if replaced:
            path.touch(mode=0o600)
        flock(handle, operation)

    monkeypatch.setattr(fcntl, "flock", late)
    with store.lock():
        with pytest.raises(LockError):
            with store.lock():
                pytest.fail("two holders")


def test_a_system_without_flock_uses_the_file_itself(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = ManagedStore(tmp_path / "managed", lock_wait=0)
    monkeypatch.setattr(sys, "platform", "win32")
    with store.lock():
        with pytest.raises(LockError, match="delete that file"):
            with store.lock():
                pytest.fail("two holders")
    assert not (store.directory / "lifecycle.lock").exists()


def test_reading_creates_nothing(tmp_path: Path) -> None:
    store = ManagedStore(tmp_path / "managed")
    assert store.read_all() == ()
    assert not store.directory.exists()


def test_namespace_per_claude_home(tmp_path: Path) -> None:
    a = managed_directory(tmp_path / "one", user_home=tmp_path)
    b = managed_directory(tmp_path / "two", user_home=tmp_path)
    assert a != b and a.parent == tmp_path / ".agentview" / "managed"
