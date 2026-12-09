"""Running shell commands from code blocks in docs and tasks (services/commands.py, MER-43)."""

from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

from mercury.services import commands

WINDOWS = sys.platform == "win32"
SHELL = "powershell" if WINDOWS else "bash"


def _project(client, repo_path=None) -> int:
    r = client.post("/api/projects", json={"name": "Cmds", "repo_path": str(repo_path) if repo_path else None})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _wait(client, command_id: int, timeout: float = 30) -> dict:
    """Poll like the UI does, gluing the output pieces together."""
    since, output = 0, ""
    deadline = time.monotonic() + timeout
    while True:
        data = client.get(f"/api/commands/{command_id}", params={"since": since}).json()
        output += data["output"]
        since = data["total"]
        if data["status"] != "running":
            return {**data, "output": output}
        assert time.monotonic() < deadline, "command didn't finish"
        time.sleep(0.1)


def test_runs_in_the_project_folder_and_streams_output(client, tmp_path):
    pid = _project(client, tmp_path)
    r = client.post(f"/api/projects/{pid}/commands", json={"command": "echo hello\necho world", "shell": SHELL})
    assert r.status_code == 201, r.text
    started = r.json()
    assert started["status"] == "running"
    assert Path(started["cwd"]) == tmp_path

    done = _wait(client, started["id"])
    assert done["status"] == "succeeded"
    assert done["exit_code"] == 0
    assert done["output"].split() == ["hello", "world"]
    assert done["ended_at"] is not None


def test_a_failing_command_reports_its_exit_code(client, tmp_path):
    pid = _project(client, tmp_path)
    r = client.post(f"/api/projects/{pid}/commands", json={"command": "exit 3", "shell": SHELL})
    done = _wait(client, r.json()["id"])
    assert done["status"] == "failed"
    assert done["exit_code"] == 3


@pytest.mark.skipif(not WINDOWS, reason="cmd is Windows-only")
def test_cmd_runs_each_line(client, tmp_path):
    pid = _project(client, tmp_path)
    r = client.post(f"/api/projects/{pid}/commands", json={"command": "echo one\necho two", "shell": "cmd"})
    done = _wait(client, r.json()["id"])
    assert done["shell"] == "cmd"
    assert done["output"].split() == ["one", "two"]


def test_stop_kills_a_running_command(client, tmp_path):
    pid = _project(client, tmp_path)
    command = "Start-Sleep 60" if WINDOWS else "sleep 60"
    run_id = client.post(f"/api/projects/{pid}/commands", json={"command": command, "shell": SHELL}).json()["id"]
    time.sleep(0.5)
    assert client.post(f"/api/commands/{run_id}/stop").status_code == 200
    done = _wait(client, run_id, timeout=15)
    assert done["status"] == "stopped"


def test_without_a_folder_it_runs_in_home(client):
    pid = _project(client)
    r = client.post(f"/api/projects/{pid}/commands", json={"command": "echo hi", "shell": SHELL})
    assert Path(r.json()["cwd"]) == Path.home()
    _wait(client, r.json()["id"])


def test_bad_requests(client, tmp_path):
    pid = _project(client, tmp_path)
    assert client.post(f"/api/projects/{pid}/commands", json={"command": "   ", "shell": SHELL}).status_code == 400
    assert client.post(f"/api/projects/{pid}/commands", json={"command": "echo", "shell": "fish"}).status_code == 422
    assert client.post("/api/projects/9999/commands", json={"command": "echo hi"}).status_code == 404
    assert client.get("/api/commands/9999").status_code == 404
    assert client.post("/api/commands/9999/stop").status_code == 404


def test_bash_falls_back_to_powershell_without_git_bash(monkeypatch):
    monkeypatch.setattr(commands, "find_bash", lambda: None)
    expected = "powershell" if WINDOWS else "bash"
    assert commands.resolve_shell("bash") == expected


def test_output_is_read_from_an_offset_and_old_output_is_dropped(monkeypatch):
    monkeypatch.setattr(commands, "MAX_OUTPUT", 10)
    run = commands.CommandRun(id=1, project_id=1, command="x", shell="bash", cwd=".")
    run.append("abcdef")
    assert run.read(0).output == "abcdef"
    assert run.read(4).output == "ef"
    run.append("ghijkl")  # 12 characters: the first two are dropped
    first = run.read(0)
    assert first.output == "cdefghijkl" and first.total == 12 and first.truncated
    later = run.read(6)
    assert later.output == "ghijkl" and not later.truncated
    assert run.read(12).output == ""


def test_ansi_codes_and_crlf_are_cleaned():
    assert commands._clean("\x1b[31mred\x1b[0m\r\nnext\x1b]0;title\x07") == "red\nnext"
