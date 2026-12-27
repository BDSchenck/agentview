from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from agentview import cli


def run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    code = cli.main(list(argv))
    out, err = capsys.readouterr()
    return code, out, err


@pytest.fixture
def empty_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.delenv("AGENTVIEW_ROOTS", raising=False)
    monkeypatch.chdir(tmp_path)
    return tmp_path


def test_default_one_shot_with_nothing_running(capsys, empty_home) -> None:
    code, out, _ = run(capsys, "--no-color")
    assert code == 0
    assert "no agents running" in out


def test_json_output_is_clean(capsys, empty_home) -> None:
    code, out, _ = run(capsys, "--json")
    assert code == 0
    data = json.loads(out)
    assert data["schema_version"] == 1 and data["agents"] == []


@pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
def test_brief_json_only_leaves_out_the_activity(capsys) -> None:
    whole = json.loads(run(capsys, "--demo", "--json")[1])
    brief = json.loads(run(capsys, "--demo", "--json", "--brief")[1])
    assert whole["activity"] and set(whole) - set(brief) == {"activity"}
    assert [a["name"] for a in brief["agents"]] == [a["name"] for a in whole["agents"]]


def test_watch_needs_a_terminal(capsys, empty_home) -> None:
    code, out, _ = run(capsys, "--watch")
    assert code == 2
    assert "interactive terminal" in out


@pytest.mark.parametrize(
    "argv",
    [
        ["--once", "--json"],
        ["--interval", "0.1"],
        ["--interval", "nan"],
        ["--interval", "inf"],
        ["--demo", "--root", "x"],
        ["--brief"],
        ["log", "--since", "yesterday"],
    ],
)
def test_usage_errors(capsys, empty_home, argv) -> None:
    with pytest.raises(SystemExit) as excinfo:
        cli.main(argv)
    assert excinfo.value.code == 2


def test_version(capsys) -> None:
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["--version"])
    assert excinfo.value.code == 0
    assert capsys.readouterr().out.startswith("agentview ")


@pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
def test_demo_json_non_interactive(capsys) -> None:
    code, out, _ = run(capsys, "--demo", "--json")
    assert code == 0
    data = json.loads(out)
    assert data["demo"] is True
    agents = data["agents"]
    assert len(agents) == 5
    assert (agents[0]["name"], agents[0]["kind"]) == ("agentmanager", "interactive")
    docs = next(a for a in agents if a["name"] == "docs")
    assert (docs["kind"], docs["status_text"]) == ("bg", "needs you")


def test_spawn_and_close_dispatch(monkeypatch: pytest.MonkeyPatch) -> None:
    from agentview import lifecycle

    seen: list[tuple[str, list[str]]] = []
    monkeypatch.setattr(lifecycle, "main", lambda command, argv: seen.append((command, argv)) or 0)
    assert cli.main(["spawn", "api", "--json"]) == 0
    assert cli.main(["close", "api"]) == 0
    assert seen == [("spawn", ["api", "--json"]), ("close", ["api"])]
