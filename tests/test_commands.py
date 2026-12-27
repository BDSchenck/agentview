"""The command lines of spawn and close, and the history they leave."""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from agentview import commands, history, lifecycle
from agentview.errors import EXIT_INVALID, EXIT_REFUSED
from conftest import commit_file, git
from rig import Rig


def test_parser_errors_are_one_json_object(capsys: pytest.CaptureFixture[str]) -> None:
    code = commands.main("spawn", ["api", "--json"])
    assert code == EXIT_INVALID
    out = capsys.readouterr().out
    assert out.count("\n") == 1
    payload = json.loads(out)
    assert payload["ok"] is False and payload["error"]["code"] == "invalid_arguments"


def test_json_result_shape_and_safety(rig: Rig) -> None:
    out = rig.spawn()
    payload = out.to_json()
    assert set(payload) == {
        "schema_version", "command", "ok", "agent", "completed", "remaining",
        "attach_command", "error",
    }  # fmt: skip
    assert payload["agent"]["branch"] == "agentview/api"
    out.error = lifecycle.LifecycleError(1, "x", "bad \x1b[31mred\x1b[0m", "hint\x07")
    text = json.dumps(out.to_json())
    assert "\\u001b" not in text and "\\u0007" not in text


def test_the_command_line_passes_model_and_effort_on(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[str | None, str | None]] = []

    def spawn(name: str, *, model: str | None, effort: str | None, **kwargs: object):
        seen.append((model, effort))
        return lifecycle.Outcome("spawn", error=lifecycle.LifecycleError(1, "x", "x"))

    monkeypatch.setattr(commands, "spawn", spawn)
    monkeypatch.setattr(lifecycle.shutil, "which", lambda name: f"/usr/bin/{name}")
    argv = ["api", "--repo", ".", "--base", "main", "--task", "t"]
    commands.main("spawn", argv)
    commands.main("spawn", [*argv, "--model", "sonnet", "--effort", "low"])
    assert seen == [(None, None), ("sonnet", "low")]


def test_close_only_takes_ask_permissions_on_spawn() -> None:
    assert (
        commands.build_parser("spawn")
        .parse_args(["a", "--repo", ".", "--base", "main", "--task", "t", "--ask-permissions"])
        .ask_permissions
    )
    with pytest.raises(lifecycle.LifecycleError):
        commands.build_parser("close").parse_args(
            ["a", "--repo", ".", "--merged-into", "main", "--ask-permissions"]
        )


@pytest.fixture
def cli_rig(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> Rig:
    """The command line wired to the rig's fake claude."""
    monkeypatch.setattr(lifecycle.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(commands, "claude_home", lambda: rig.home)
    monkeypatch.setattr(commands, "ManagedStore", lambda directory: rig.store)
    monkeypatch.setattr(lifecycle, "ClaudeClient", lambda executable: rig.claude)
    monkeypatch.delenv("AGENTVIEW_ASK_PERMISSIONS", raising=False)
    return rig


def spawn_args(rig: Rig, *task: str, name: str = "api") -> list[str]:
    return [name, "--repo", str(rig.repo), "--base", "main", *task]


def stdin(monkeypatch: pytest.MonkeyPatch, data: bytes) -> None:
    monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(data), encoding="ascii"))


@pytest.mark.parametrize("source", ["file", "stdin"])
def test_a_task_file_arrives_byte_for_byte(
    cli_rig: Rig, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    data = 'Fix `run` and $HOME \\ "it\'s"\r\n\r\n\tcafé ☕\n  end \n\n'.encode()
    path = cli_rig.repo.parent / "task.md"
    path.write_bytes(data)
    stdin(monkeypatch, data)
    given = str(path) if source == "file" else "-"
    assert commands.main("spawn", spawn_args(cli_rig, "--task-file", given)) == 0
    launch = next(c for c in cli_rig.fake.calls if c[1] == "--bg")
    assert launch[-1].encode() == data


@pytest.mark.parametrize(
    ("data", "said"),
    [(None, "Could not read"), (b"\xff\xfe", "not valid UTF-8"), (b"", "is empty"),
     ("é".encode() * 5000, "longer than 8192"), (b"x\0y", "NUL"), (b"- a list", "start with")],
)  # fmt: skip
def test_a_bad_task_file_is_refused_before_anything(
    cli_rig: Rig, capsys: pytest.CaptureFixture[str], data: bytes | None, said: str
) -> None:
    path = cli_rig.repo.parent / "task.md"
    if data is not None:
        path.write_bytes(data)
    code = commands.main("spawn", spawn_args(cli_rig, "--task-file", str(path), "--json"))
    error = json.loads(capsys.readouterr().out)["error"]
    assert code == EXIT_INVALID and error["code"] == "invalid_task" and said in error["message"]
    assert cli_rig.fake.calls == [] and cli_rig.branches() == ["main"]


@pytest.mark.parametrize("task", [[], ["--task", "x", "--task-file", "y"]])
def test_spawn_takes_exactly_one_kind_of_task(cli_rig: Rig, task: list[str]) -> None:
    assert commands.main("spawn", spawn_args(cli_rig, *task)) == EXIT_INVALID
    assert cli_rig.fake.calls == []


def test_spawn_and_close_are_remembered_without_the_task(cli_rig: Rig, history_path: Path) -> None:
    rig = cli_rig
    close = ["api", "--repo", str(rig.repo), "--merged-into", "main"]
    start = git(rig.repo, "rev-parse", "main")
    commands.main("spawn", spawn_args(rig, "--task", "SECRET plan"))
    commit_file(rig.worker, "health.py", "OK = 200\n", "Add health")
    tip = git(rig.worker, "rev-parse", "HEAD")
    assert commands.main("close", close) == EXIT_REFUSED
    git(rig.repo, "merge", "-q", "--no-ff", "--no-edit", "agentview/api")
    assert commands.main("close", close) == 0
    rig.fake.launch_error = "SECRET plan failed"
    commands.main("spawn", spawn_args(rig, "--task", "SECRET plan"))
    commands.main("spawn", spawn_args(rig, "--task", "x", name="SECRET plan"))
    commands.main("spawn", ["api", "--repo", "SECRET plan", "--base", "SECRET", "--task", "x"])

    assert "SECRET" not in history_path.read_text()
    events, skipped = history.read(history_path)
    assert skipped == 0
    assert [(e.command, e.result, e.code, e.name) for e in events] == [
        ("spawn", "done", None, "api"),
        ("close", "refused", "unmerged", "api"),
        ("close", "done", None, "api"),
        ("spawn", "failed", "launch_failed", "api"),
        ("spawn", "failed", "invalid_name", None),
        ("spawn", "failed", "invalid_repo", "api"),
    ]
    spawned, _, closed, failed, _, lost = events
    assert spawned.job_id == closed.job_id == "00000001" and spawned.session_id is not None
    assert (spawned.commit, closed.commit) == (start, tip)
    assert spawned.branch == "agentview/api" and spawned.base == "main"
    assert failed.repo is not None and Path(failed.repo) == rig.repo and failed.completed == ()
    assert lost.repo is None


@pytest.mark.parametrize("error", [OSError("full"), RuntimeError("bug"), KeyboardInterrupt()])
def test_a_history_that_cannot_be_written_changes_nothing(
    cli_rig: Rig, monkeypatch: pytest.MonkeyPatch, capsys, error: BaseException
) -> None:
    def fail(*args: object) -> None:
        raise error

    monkeypatch.setattr(history, "append", fail)
    assert commands.main("spawn", spawn_args(cli_rig, "--task", "x", "--json")) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True
    cli_rig.finish_work()
    argv = ["api", "--repo", str(cli_rig.repo), "--merged-into", "main"]
    assert commands.main("close", argv) == 0 and not cli_rig.worker.exists()
