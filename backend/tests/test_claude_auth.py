"""Signing Claude Code in from Mercury (services/claude_auth.py), against a fake `claude` CLI."""

from __future__ import annotations

import json
import sys
import textwrap
import time
from datetime import datetime, timedelta, timezone

import pytest

from mercury.services import claude_auth

# Behaves like `claude auth status --json` and `claude auth login` (as seen on CLI 2.1.331).
FAKE_CLI = textwrap.dedent(
    """
    import json, os, sys
    args = sys.argv[1:]
    state = os.environ["FAKE_CLAUDE_STATE"]
    if args[:2] == ["auth", "status"]:
        data = json.load(open(state)) if os.path.exists(state) else {"loggedIn": False, "authMethod": "none"}
        print(json.dumps(data))
        sys.exit(0 if data.get("loggedIn") else 1)
    if args[:2] == ["auth", "login"]:
        print("Opening browser to sign in…")
        print("If the browser didn't open, visit:")
        print("https://claude.ai/oauth/authorize?abc123")
        sys.stdout.write("Paste code here if prompted > ")
        sys.stdout.flush()
        code = sys.stdin.readline().strip()
        if code != "good-code":
            print("Couldn't log in: That code wasn't accepted.")
            sys.exit(1)
        json.dump({"loggedIn": True, "authMethod": "claude.ai", "email": "me@example.com",
                   "subscriptionType": "max", "loginExpiresAt": "2099-01-01T00:00:00.000Z"}, open(state, "w"))
        print("Login successful.")
        sys.exit(0)
    sys.exit(2)
    """
)


@pytest.fixture
def fake_cli(tmp_path, monkeypatch):
    script = tmp_path / "fake_claude.py"
    script.write_text(FAKE_CLI, encoding="utf-8")
    state = tmp_path / "auth.json"
    monkeypatch.setenv("FAKE_CLAUDE_STATE", str(state))
    monkeypatch.setenv("PYTHONIOENCODING", "utf-8")
    monkeypatch.setattr(claude_auth, "cli_command", lambda: [sys.executable, str(script)])
    monkeypatch.setattr(claude_auth, "flow", claude_auth.LoginFlow())
    yield state
    claude_auth.flow.cancel()


def _wait_login(client, states: set[str], timeout: float = 15) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        login = client.get("/api/claude-auth/login").json()
        if login["state"] in states:
            return login
        time.sleep(0.05)
    raise AssertionError(f"sign-in never reached {states}: {login}")


def _wait_url(client) -> dict:
    deadline = time.time() + 15
    while time.time() < deadline:
        login = client.get("/api/claude-auth/login").json()
        if login["url"]:
            return login
        time.sleep(0.05)
    raise AssertionError("the sign-in URL never showed up")


def test_status_reads_the_cli(client, fake_cli):
    assert client.get("/api/claude-auth").json() | {"login": None} == {
        "signed_in": False, "expired": False, "method": None, "email": None, "plan": None,
        "expires_at": None, "error": None, "login": None,
    }

    past = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    fake_cli.write_text(json.dumps({"loggedIn": True, "authMethod": "claude.ai", "loginExpiresAt": past}))
    status = client.get("/api/claude-auth").json()
    assert status["signed_in"] is False and status["expired"] is True  # the sign-in ran out


def test_sign_in_with_a_pasted_code(client, fake_cli):
    assert client.post("/api/claude-auth/login").json()["state"] == "running"
    assert client.post("/api/claude-auth/login").json()["state"] == "running"  # one at a time
    login = _wait_url(client)
    assert login["url"] == "https://claude.ai/oauth/authorize?abc123"

    assert client.post("/api/claude-auth/login/code", json={"code": " good-code "}).json()["code_sent"] is True
    assert _wait_login(client, {"succeeded", "failed"})["state"] == "succeeded"

    status = client.get("/api/claude-auth").json()
    assert status["signed_in"] is True and status["email"] == "me@example.com" and status["plan"] == "max"
    assert status["login"]["state"] == "succeeded"


def test_a_rejected_code_says_why(client, fake_cli):
    client.post("/api/claude-auth/login")
    _wait_url(client)
    client.post("/api/claude-auth/login/code", json={"code": "bad"})
    login = _wait_login(client, {"succeeded", "failed"})
    assert login["state"] == "failed"
    assert login["message"] == "Couldn't log in: That code wasn't accepted."

    # and it can be started again
    assert client.post("/api/claude-auth/login").json()["state"] == "running"


def test_cancel_stops_the_sign_in(client, fake_cli):
    client.post("/api/claude-auth/login")
    _wait_url(client)
    assert client.post("/api/claude-auth/login/cancel").json()["state"] == "idle"
    assert client.post("/api/claude-auth/login/code", json={"code": "good-code"}).status_code == 409
    time.sleep(0.2)
    assert client.get("/api/claude-auth/login").json()["state"] == "idle"
    assert not fake_cli.exists()


def test_missing_cli_is_reported(client, monkeypatch):
    def missing():
        raise RuntimeError("Couldn't find the Claude Code CLI.")

    monkeypatch.setattr(claude_auth, "cli_command", missing)
    monkeypatch.setattr(claude_auth, "flow", claude_auth.LoginFlow())
    status = client.get("/api/claude-auth").json()
    assert status["signed_in"] is False and "Couldn't find" in status["error"]
    login = client.post("/api/claude-auth/login").json()
    assert login["state"] == "failed" and "Couldn't find" in login["message"]
