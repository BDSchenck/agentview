"""The Claude Code adapter, against canned output shaped like Claude Code 2.1.332's."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from agentview.claude import (
    ClaudeClient,
    ClaudeError,
    claude_environment,
    effort_problem,
    model_problem,
    parse_inventory,
    parse_launch,
    task_problem,
)

LAUNCH = (
    "Starting background service…\n"
    "backgrounded · 5e55a1d0 · api\n"
    "  claude agents             list sessions\n"
    "  claude attach 5e55a1d0    open in this terminal\n"
    "  claude stop 5e55a1d0      stop this session\n"
)


def done(stdout: str = "", code: int = 0, stderr: str = "") -> subprocess.CompletedProcess[bytes]:
    return subprocess.CompletedProcess([], code, stdout.encode(), stderr.encode())


def test_launch_output_names_exactly_one_job() -> None:
    assert parse_launch(LAUNCH, "api") == "5e55a1d0"
    assert parse_launch(LAUNCH, "ui") is None  # a different agent's line
    assert parse_launch(LAUNCH + "backgrounded · 1234abcd · api\n", "api") is None
    assert parse_launch("claude attach 5e55a1d0\n", "api") is None  # only the status line counts


def test_inventory_keeps_background_jobs_only() -> None:
    api = "C:/w-api" if os.name == "nt" else "/w-api"
    rows = [
        {"pid": 1, "cwd": "C:\\w", "kind": "interactive", "sessionId": "x", "name": "me"},
        {"pid": 2, "id": "5e55a1d0", "cwd": api, "kind": "background",
         "sessionId": "5e55a1d0-0000-4000-8000-000000000001", "name": "api", "status": "idle",
         "state": "done"},
        {"id": "aaaaaaaa", "cwd": "C:\\w-ui", "kind": "background", "name": "ui", "state": "done"},
    ]  # fmt: skip
    running, stopped = parse_inventory(json.dumps(rows).encode())
    assert running.job_id == "5e55a1d0" and running.running and running.cwd == Path(api)
    assert stopped.job_id == "aaaaaaaa" and not stopped.running  # stopped jobs lose their pid


@pytest.mark.parametrize(
    "data",
    [
        b"not json",
        b'{"a": 1}',
        json.dumps([{"id": "aaaaaaaa", "kind": "background"}] * 2).encode(),
        # A malformed row must never pass for "stopped" or "absent".
        json.dumps([{"id": "aaaaaaaa", "kind": "background", "pid": "12"}]).encode(),
        json.dumps([{"id": "not-hex", "kind": "background"}]).encode(),
    ],
)
def test_bad_inventory_refuses(data: bytes) -> None:
    with pytest.raises(ClaudeError):
        parse_inventory(data)


def test_task_rules() -> None:
    assert task_problem("Fix the tests & commit.") is None
    for bad in ("", "   ", "-p x", "a\0b", "x" * 9000):
        assert task_problem(bad) is not None


def test_command_bypasses_permissions_unless_asked() -> None:
    client = ClaudeClient("claude")
    assert client.background_command("api", "t", ask_permissions=False) == [
        "claude", "--bg", "-n", "api", "--dangerously-skip-permissions", "t",
    ]  # fmt: skip
    assert "--dangerously-skip-permissions" not in client.background_command(
        "api", "t", ask_permissions=True
    )


def test_model_and_effort_are_passed_before_the_task() -> None:
    assert ClaudeClient("claude").background_command(
        "api", "t", ask_permissions=True, model="opus", effort="high"
    ) == ["claude", "--bg", "-n", "api", "--model", "opus", "--effort", "high", "t"]


@pytest.mark.parametrize(
    "model",
    [
        "opus",
        "opus[1m]",
        "claude-opus-5-6",
        "claude-opus-4-1@20250805",
        "us.anthropic.claude-sonnet-4-5-20250929-v1:0",
        "arn:aws:bedrock:us-east-1:123456789012:inference-profile/abc",
    ],
)
def test_model_names_that_are_accepted(model: str) -> None:
    assert model_problem(model) is None
    # Nothing accepted may be refused later, or interpreted, by a Windows batch-file claude.
    client = ClaudeClient("C:/npm/claude.cmd")
    client.check_command(client.background_command("a", "t", ask_permissions=False, model=model))


@pytest.mark.parametrize(
    "model",
    ["", " ", "-p", "--bg", "[x]", "a b", "opus\n", "a\0", "opüs", "a" * 201]
    + [f"a{c}b" for c in "\"%!^&|<>'`$;,=()*?~\\\r\n\t"],
)
def test_model_names_that_are_refused(model: str) -> None:
    assert model_problem(model) is not None


def test_effort_levels() -> None:
    assert all(effort_problem(e) is None for e in ("low", "medium", "high", "xhigh", "max"))
    assert all(effort_problem(e) for e in ("", "High", "-low", "low ", "low\n", "ultra"))


def test_runs_argv_without_a_shell_in_the_worktree(tmp_path: Path) -> None:
    seen: list[tuple[list[str], dict]] = []

    def runner(command, **kwargs):
        seen.append((command, kwargs))
        return done(LAUNCH)

    client = ClaudeClient("claude", env={"GIT_DIR": "/elsewhere", "PATH": "p"}, runner=runner)
    job = client.start_background(
        cwd=tmp_path, name="api", task="a; b && c", ask_permissions=False, trust_dir=tmp_path
    )
    assert job == "5e55a1d0"
    command, kwargs = seen[0]
    assert command[-1] == "a; b && c" and kwargs["cwd"] == tmp_path
    assert "shell" not in kwargs and "GIT_DIR" not in kwargs["env"]


def test_trust_and_other_launch_failures(tmp_path: Path) -> None:
    untrusted = (
        "Workspace not trusted. Run `claude` in X once and accept the trust prompt, then retry."
    )
    client = ClaudeClient("claude", runner=lambda c, **k: done(code=1, stderr=untrusted))
    with pytest.raises(ClaudeError) as caught:
        client.start_background(
            cwd=tmp_path, name="a", task="t", ask_permissions=False, trust_dir=tmp_path
        )
    assert caught.value.code == "workspace_untrusted" and caught.value.exit_code == 3

    client = ClaudeClient("claude", runner=lambda c, **k: done(code=1, stderr="boom"))
    with pytest.raises(ClaudeError) as caught:
        client.start_background(
            cwd=tmp_path, name="a", task="t", ask_permissions=False, trust_dir=tmp_path
        )
    assert caught.value.code == "launch_failed"

    def timeout(command, **kwargs):
        raise subprocess.TimeoutExpired(command, 1)

    client = ClaudeClient("claude", runner=timeout)
    with pytest.raises(ClaudeError) as caught:
        client.start_background(
            cwd=tmp_path, name="a", task="t", ask_permissions=False, trust_dir=tmp_path
        )
    assert caught.value.code == "launch_unconfirmed"


def test_batch_wrapper_refuses_before_running() -> None:
    def runner(command, **kwargs):
        raise AssertionError("must not run")

    client = ClaudeClient("C:/npm/claude.cmd", runner=runner)
    for task in ('say "hi"', "100%", "a | b", "line\nbreak"):
        with pytest.raises(ClaudeError) as caught:
            client.check_command(client.background_command("a", task, ask_permissions=False))
        assert caught.value.code == "unsafe_batch_command"


def test_stop_waits_until_the_job_has_no_pid() -> None:
    answers = iter(
        [
            done(
                json.dumps([{"id": "5e55a1d0", "kind": "background", "pid": 5, "status": "idle"}])
            ),
            done(json.dumps([{"id": "5e55a1d0", "kind": "background", "state": "done"}])),
        ]
    )
    client = ClaudeClient("claude", runner=lambda c, **k: next(answers), sleep=lambda s: None)
    client.wait_stopped("5e55a1d0")


def test_stop_that_never_lands_is_reported() -> None:
    still = done(json.dumps([{"id": "5e55a1d0", "kind": "background", "pid": 5, "status": "idle"}]))
    clock = iter(range(100))
    client = ClaudeClient(
        "claude", runner=lambda c, **k: still, sleep=lambda s: None, monotonic=lambda: next(clock)
    )
    with pytest.raises(ClaudeError) as caught:
        client.wait_stopped("5e55a1d0")
    assert caught.value.code == "stop_unconfirmed"


def test_environment_drops_git_variables() -> None:
    env = claude_environment({"GIT_DIR": "x", "git_trace": "1", "PATH": "p", "CLAUDECODE": "1"})
    assert env == {"PATH": "p", "CLAUDECODE": "1"}


def test_a_jobs_relative_folder_is_unknown() -> None:
    from agentview.claude import parse_inventory

    row = {"id": "0000000a", "kind": "background", "cwd": "somewhere", "pid": 1}
    assert parse_inventory(json.dumps([row]).encode())[0].cwd is None
