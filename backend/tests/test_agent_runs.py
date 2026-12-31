"""Agent run lifecycle, using a fake Agent SDK client (no network, no cost)."""

from __future__ import annotations

import time

import pytest
from claude_agent_sdk import (
    AssistantMessage,
    PermissionResultAllow,
    PermissionResultDeny,
    ResultMessage,
    SystemMessage,
    TextBlock,
    ToolPermissionContext,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)


class FakeClient:
    """Mimics ClaudeSDKClient: replays a scripted conversation."""

    instances: list["FakeClient"] = []

    def __init__(self, options, ask_permission: bool = False, total_cost_usd: float = 0.0123):
        self.options = options
        self.ask_permission = ask_permission
        self.total_cost_usd = total_cost_usd
        self.prompt = None
        FakeClient.instances.append(self)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def query(self, prompt):
        self.prompt = prompt

    async def interrupt(self):
        pass

    async def receive_response(self):
        yield SystemMessage(subtype="init", data={"session_id": "sess-1", "model": "claude-opus-5-5"})
        tool = ToolUseBlock(id="tu1", name="Bash", input={"command": "ls"})
        yield AssistantMessage(content=[TextBlock(text="Looking around."), tool], model="claude-opus-5-5")
        if self.ask_permission:
            decision = await self.options.can_use_tool("Bash", {"command": "ls"}, ToolPermissionContext(tool_use_id="tu1"))
            content = "README.md" if isinstance(decision, PermissionResultAllow) else decision.message
            yield UserMessage(content=[ToolResultBlock(tool_use_id="tu1", content=content, is_error=False)])
        yield ResultMessage(
            subtype="success",
            duration_ms=10,
            duration_api_ms=8,
            is_error=False,
            num_turns=2,
            session_id="sess-1",
            total_cost_usd=self.total_cost_usd,
            result="Done: listed files.",
        )


def _wait_for(client, run_id, statuses, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        run = client.get(f"/api/runs/{run_id}").json()
        if run["status"] in statuses:
            return run
        time.sleep(0.05)
    raise AssertionError(f"run {run_id} never reached {statuses}; last={run}")


def _setup(client, tmp_path):
    p = client.post("/api/projects", json={"name": "Demo", "repo_path": str(tmp_path)}).json()
    t = client.post(f"/api/projects/{p['id']}/tasks", json={"title": "List files", "description": "use ls"}).json()
    return p, t


def test_run_succeeds_and_records_events(make_client, tmp_path):
    client = make_client(lambda opts: FakeClient(opts))
    p, t = _setup(client, tmp_path)

    r = client.post(f"/api/projects/{p['id']}/runs", json={"prompt": "list files", "task_id": t["id"]})
    assert r.status_code == 201, r.text
    run = _wait_for(client, r.json()["id"], {"succeeded"})

    assert run["session_id"] == "sess-1"
    assert run["cost_usd"] == 0.0123
    assert run["result"] == "Done: listed files."

    kinds = [e["kind"] for e in client.get(f"/api/runs/{run['id']}/events").json()]
    assert kinds == ["system", "text", "tool_use", "result"]

    # Task moved todo -> in_progress -> review
    assert client.get(f"/api/tasks/{t['id']}").json()["status"] == "review"

    opts = FakeClient.instances[-1].options
    assert opts.cwd == str(tmp_path)
    assert "List files" in opts.system_prompt["append"]


def test_approval_flow(make_client, tmp_path):
    client = make_client(lambda opts: FakeClient(opts, ask_permission=True))
    p, _ = _setup(client, tmp_path)
    run_id = client.post(f"/api/projects/{p['id']}/runs", json={"prompt": "go", "permission_mode": "default"}).json()["id"]

    _wait_for(client, run_id, {"waiting_approval"})
    request = next(e for e in client.get(f"/api/runs/{run_id}/events").json() if e["kind"] == "approval_request")
    assert request["payload"]["tool_name"] == "Bash"

    r = client.post(f"/api/runs/{run_id}/approvals/{request['payload']['approval_id']}", json={"allow": True})
    assert r.status_code == 200
    _wait_for(client, run_id, {"succeeded"})

    events = client.get(f"/api/runs/{run_id}/events").json()
    result = next(e for e in events if e["kind"] == "tool_result")
    assert result["payload"]["content"] == "README.md"


def test_follow_up_resumes_session(make_client, tmp_path):
    client = make_client(lambda opts: FakeClient(opts))
    p, _ = _setup(client, tmp_path)
    first = client.post(f"/api/projects/{p['id']}/runs", json={"prompt": "one"}).json()
    _wait_for(client, first["id"], {"succeeded"})

    second = client.post(f"/api/runs/{first['id']}/follow-up", json={"prompt": "two"}).json()
    _wait_for(client, second["id"], {"succeeded"})
    assert second["parent_run_id"] == first["id"]
    assert FakeClient.instances[-1].options.resume == "sess-1"


def test_follow_up_cost_is_its_own_share(make_client, tmp_path):
    """The SDK reports a resumed session's running total; each run should store only what it added."""
    totals = iter([1.0, 1.25, 2.0])
    client = make_client(lambda opts: FakeClient(opts, total_cost_usd=next(totals)))
    p, _ = _setup(client, tmp_path)
    run = client.post(f"/api/projects/{p['id']}/runs", json={"prompt": "one"}).json()
    run = _wait_for(client, run["id"], {"succeeded"})
    costs = [(run["cost_usd"], run["session_cost_usd"])]
    for prompt in ("two", "three"):
        run = client.post(f"/api/runs/{run['id']}/follow-up", json={"prompt": prompt}).json()
        run = _wait_for(client, run["id"], {"succeeded"})
        costs.append((run["cost_usd"], run["session_cost_usd"]))

    assert costs == [(1.0, 1.0), (0.25, 1.25), (0.75, 2.0)]
    assert sum(c for c, _ in costs) == 2.0  # what the UI shows for the session
    result = next(e for e in client.get(f"/api/runs/{run['id']}/events").json() if e["kind"] == "result")
    assert result["payload"]["cost_usd"] == 0.75 and result["payload"]["total_cost_usd"] == 2.0


def test_run_requires_repo_path(client):
    p = client.post("/api/projects", json={"name": "No repo"}).json()
    r = client.post(f"/api/projects/{p['id']}/runs", json={"prompt": "hi"})
    assert r.status_code == 400


def test_stream_websocket_replays_history(make_client, tmp_path):
    client = make_client(lambda opts: FakeClient(opts))
    p, _ = _setup(client, tmp_path)
    run_id = client.post(f"/api/projects/{p['id']}/runs", json={"prompt": "x"}).json()["id"]
    _wait_for(client, run_id, {"succeeded"})

    with client.websocket_connect(f"/api/runs/{run_id}/stream") as ws:
        first = ws.receive_json()
        assert first["type"] == "run"
        kinds = [ws.receive_json()["kind"] for _ in range(4)]
    assert kinds == ["system", "text", "tool_use", "result"]


def test_switching_to_full_auto_resolves_pending_approval(make_client, tmp_path):
    fakes: list[FakeClient] = []

    def factory(opts):
        fake = FakeClient(opts, ask_permission=True)
        fake.modes = []

        async def set_permission_mode(mode):
            fake.modes.append(mode)

        fake.set_permission_mode = set_permission_mode
        fakes.append(fake)
        return fake

    client = make_client(factory)
    p, _ = _setup(client, tmp_path)
    run_id = client.post(f"/api/projects/{p['id']}/runs", json={"prompt": "go", "permission_mode": "acceptEdits"}).json()["id"]
    _wait_for(client, run_id, {"waiting_approval"})

    r = client.post(f"/api/runs/{run_id}/permission-mode", json={"permission_mode": "bypassPermissions"})
    assert r.status_code == 200
    run = _wait_for(client, run_id, {"succeeded"})
    assert run["permission_mode"] == "bypassPermissions"
    assert fakes[0].modes == ["bypassPermissions"]

    events = client.get(f"/api/runs/{run_id}/events").json()
    assert next(e for e in events if e["kind"] == "tool_result")["payload"]["content"] == "README.md"
    assert any(e["kind"] == "status" and "Full auto" in e["payload"]["message"] for e in events)

    # Finished runs can't be switched; the follow-up carries the mode instead.
    assert client.post(f"/api/runs/{run_id}/permission-mode", json={"permission_mode": "plan"}).status_code == 409


def test_full_auto_never_asks(make_client, tmp_path):
    client = make_client(lambda opts: FakeClient(opts, ask_permission=True))
    p, _ = _setup(client, tmp_path)
    first = client.post(f"/api/projects/{p['id']}/runs", json={"prompt": "go", "permission_mode": "bypassPermissions"}).json()
    _wait_for(client, first["id"], {"succeeded"})

    # A follow-up can raise the mode even if the parent asked for approvals.
    follow = client.post(f"/api/runs/{first['id']}/follow-up", json={"prompt": "more", "permission_mode": "bypassPermissions"}).json()
    _wait_for(client, follow["id"], {"succeeded"})
    for run_id in (first["id"], follow["id"]):
        kinds = [e["kind"] for e in client.get(f"/api/runs/{run_id}/events").json()]
        assert "approval_request" not in kinds


def test_task_runs_include_whole_sessions(make_client, tmp_path):
    """The task modal lists a task's sessions from ?task_id=, so follow-ups must carry the task too."""
    client = make_client(lambda opts: FakeClient(opts))
    p, t = _setup(client, tmp_path)
    first = client.post(f"/api/projects/{p['id']}/runs", json={"prompt": "go", "task_id": t["id"]}).json()
    _wait_for(client, first["id"], {"succeeded"})
    follow = client.post(f"/api/runs/{first['id']}/follow-up", json={"prompt": "more"}).json()
    _wait_for(client, follow["id"], {"succeeded"})
    unrelated = client.post(f"/api/projects/{p['id']}/runs", json={"prompt": "other"}).json()
    _wait_for(client, unrelated["id"], {"succeeded"})

    runs = client.get(f"/api/projects/{p['id']}/runs", params={"task_id": t["id"]}).json()
    assert [r["id"] for r in runs] == [follow["id"], first["id"]]
    assert runs[0]["parent_run_id"] == first["id"]
    assert all(r["result"] == "Done: listed files." for r in runs)  # the summary the modal shows


# --------------------------------------------------------------------------- task tools


def _call(tools, name, **args):
    import asyncio
    import json

    handler = next(t for t in tools if t.name == name).handler
    result = asyncio.run(handler(args))
    text = result["content"][0]["text"]
    return (text, True) if result.get("is_error") else (json.loads(text), False)


def test_runs_get_mercury_task_tools(make_client, tmp_path):
    client = make_client(lambda opts: FakeClient(opts))
    p, t = _setup(client, tmp_path)
    run = client.post(f"/api/projects/{p['id']}/runs", json={"prompt": "go", "task_id": t["id"], "permission_mode": "plan"}).json()
    _wait_for(client, run["id"], {"succeeded"})

    opts = FakeClient.instances[-1].options
    assert "mercury" in opts.mcp_servers
    assert set(opts.allowed_tools) == {
        "mcp__mercury__list_tasks",
        "mcp__mercury__create_task",
        "mcp__mercury__update_task",
        "mcp__mercury__view_task_images",
        "mcp__mercury__search_docs",
        "mcp__mercury__list_docs",
        "mcp__mercury__read_doc",
        "mcp__mercury__create_doc",
        "mcp__mercury__update_doc",
        "mcp__mercury__browse_docs",
        "mcp__mercury__move_docs",
        "mcp__mercury__create_collection",
        "mcp__mercury__update_collection",
        "mcp__mercury__delete_collection",
        "mcp__mercury__get_settings",
        "mcp__mercury__get_appearance",
        "mcp__mercury__search_sessions",
        "mcp__mercury__read_session",
        "mcp__mercury__list_rules",
        "mcp__mercury__add_rule",
        "mcp__mercury__update_rule",
        "mcp__mercury__offer_rule",
    }  # delete_doc, delete_rule, update_settings and the appearance changes are left to the approval rules
    assert "mcp__mercury__get_settings" in opts.system_prompt["append"]
    assert "get_appearance" in opts.system_prompt["append"]
    assert "mcp__mercury__list_tasks" in opts.system_prompt["append"]
    assert "mcp__mercury__browse_docs" in opts.system_prompt["append"]
    assert "mcp__mercury__search_sessions" in opts.system_prompt["append"]
    assert "PreToolUse" in opts.hooks  # Claude Code memory stays read-only


def test_browser_is_off_by_default(make_client, tmp_path):
    client = make_client(lambda opts: FakeClient(opts))
    p, _ = _setup(client, tmp_path)
    run = client.post(f"/api/projects/{p['id']}/runs", json={"prompt": "go"}).json()
    _wait_for(client, run["id"], {"succeeded"})

    opts = FakeClient.instances[-1].options
    assert set(opts.mcp_servers) == {"mercury"}
    assert "mcp__browser__" not in opts.system_prompt["append"]


def test_browser_setting_gives_runs_playwright_on_chrome(make_client, tmp_path, monkeypatch):
    from mercury.services import browser_tools

    monkeypatch.setattr(browser_tools, "available", lambda: True)
    client = make_client(lambda opts: FakeClient(opts))
    client.patch("/api/preferences", json={"agent_browser": True})
    p, _ = _setup(client, tmp_path)
    run = client.post(f"/api/projects/{p['id']}/runs", json={"prompt": "go"}).json()
    _wait_for(client, run["id"], {"succeeded"})

    opts = FakeClient.instances[-1].options
    server = opts.mcp_servers["browser"]
    args = server["args"]
    assert browser_tools.PACKAGE in args and args[args.index("--browser") + 1] == "chrome"
    assert "--isolated" in args  # never the user's own Chrome profile
    from mercury import config

    assert args[args.index("--output-dir") + 1] == str(config.data_dir() / "browser")  # not the repo
    assert "mcp__browser__" in opts.system_prompt["append"]
    assert not any(t.startswith("mcp__browser__") for t in opts.allowed_tools)  # they go through the run's mode


def test_browser_skipped_without_npx(make_client, tmp_path, monkeypatch):
    from mercury.services import browser_tools

    monkeypatch.setattr(browser_tools, "available", lambda: False)
    client = make_client(lambda opts: FakeClient(opts))
    client.patch("/api/preferences", json={"agent_browser": True})
    p, _ = _setup(client, tmp_path)
    run = client.post(f"/api/projects/{p['id']}/runs", json={"prompt": "go"}).json()
    _wait_for(client, run["id"], {"succeeded"})
    assert set(FakeClient.instances[-1].options.mcp_servers) == {"mercury"}


def test_browser_tools_follow_the_permission_mode():
    from mercury.models import PermissionMode
    from mercury.services.agent_runner import RunManager

    allowed = RunManager._auto_allowed
    for name in ("browser_navigate", "browser_snapshot", "browser_click"):
        assert allowed(PermissionMode.acceptEdits, f"mcp__browser__{name}")
        assert allowed(PermissionMode.bypassPermissions, f"mcp__browser__{name}")
        assert not allowed(PermissionMode.default, f"mcp__browser__{name}")
        assert not allowed(PermissionMode.plan, f"mcp__browser__{name}")
    for name in ("browser_evaluate", "browser_run_code_unsafe", "browser_file_upload"):
        assert not allowed(PermissionMode.acceptEdits, f"mcp__browser__{name}")
        assert allowed(PermissionMode.bypassPermissions, f"mcp__browser__{name}")


def test_delete_doc_needs_approval_unless_full_auto():
    from mercury.models import PermissionMode
    from mercury.services.agent_runner import RunManager

    allowed = RunManager._auto_allowed
    assert allowed(PermissionMode.default, "mcp__mercury__update_doc")
    for mode in (PermissionMode.default, PermissionMode.acceptEdits, PermissionMode.plan):
        assert not allowed(mode, "mcp__mercury__delete_doc")
    assert allowed(PermissionMode.bypassPermissions, "mcp__mercury__delete_doc")


def test_update_settings_needs_approval_unless_full_auto():
    from mercury.models import PermissionMode
    from mercury.services.agent_runner import RunManager

    allowed = RunManager._auto_allowed
    assert allowed(PermissionMode.plan, "mcp__mercury__get_settings")
    for mode in (PermissionMode.default, PermissionMode.acceptEdits, PermissionMode.plan):
        assert not allowed(mode, "mcp__mercury__update_settings")
    assert allowed(PermissionMode.bypassPermissions, "mcp__mercury__update_settings")


def test_appearance_changes_need_approval_unless_full_auto():
    from mercury.models import PermissionMode
    from mercury.services.agent_runner import RunManager

    allowed = RunManager._auto_allowed
    assert allowed(PermissionMode.plan, "mcp__mercury__get_appearance")
    for name in ("create_theme", "update_theme", "delete_theme", "set_appearance"):
        for mode in (PermissionMode.default, PermissionMode.acceptEdits, PermissionMode.plan):
            assert not allowed(mode, f"mcp__mercury__{name}")
        assert allowed(PermissionMode.bypassPermissions, f"mcp__mercury__{name}")


def test_appearance_precheck_refuses_system_themes_before_asking(client):
    from mercury.services.mercury_tools import precheck

    problem = precheck("mcp__mercury__delete_theme", {"theme_id": "mercury-dark"})
    assert problem and "system theme" in problem
    problem = precheck("mcp__mercury__update_theme", {"theme_id": "paper", "name": "Mine"})
    assert problem and "system theme" in problem
    assert precheck("mcp__mercury__set_appearance", {"theme": "nope"})
    assert precheck("mcp__mercury__set_appearance", {"theme": "paper"}) is None
    client.patch("/api/preferences", json={"agent_settings_access": "read"})
    problem = precheck("mcp__mercury__create_theme", {"name": "Mine"})
    assert problem and "Agent access" in problem


class SettingsClient(FakeClient):
    """Asks to change Mercury's settings instead of running Bash."""

    changes: dict = {}

    async def receive_response(self):
        yield SystemMessage(subtype="init", data={"session_id": "sess-1", "model": "claude-opus-5-5"})
        name, args = "mcp__mercury__update_settings", {"changes": self.changes}
        yield AssistantMessage(content=[ToolUseBlock(id="tu1", name=name, input=args)], model="claude-opus-5-5")
        decision = await self.options.can_use_tool(name, args, ToolPermissionContext(tool_use_id="tu1"))
        content = "allowed" if isinstance(decision, PermissionResultAllow) else decision.message
        yield UserMessage(content=[ToolResultBlock(tool_use_id="tu1", content=content, is_error=False)])
        yield ResultMessage(
            subtype="success", duration_ms=1, duration_api_ms=1, is_error=False, num_turns=1, session_id="sess-1", result="ok"
        )


def test_settings_change_asks_the_user(make_client, tmp_path):
    SettingsClient.changes = {"default_permission_mode": "plan"}
    client = make_client(lambda opts: SettingsClient(opts))
    p, _ = _setup(client, tmp_path)
    run_id = client.post(f"/api/projects/{p['id']}/runs", json={"prompt": "go", "permission_mode": "acceptEdits"}).json()["id"]
    _wait_for(client, run_id, {"waiting_approval"})
    request = next(e for e in client.get(f"/api/runs/{run_id}/events").json() if e["kind"] == "approval_request")
    assert request["payload"]["tool_name"] == "mcp__mercury__update_settings"
    client.post(f"/api/runs/{run_id}/approvals/{request['payload']['approval_id']}", json={"allow": True})
    _wait_for(client, run_id, {"succeeded"})


def test_disallowed_settings_change_is_denied_without_asking(make_client, tmp_path):
    SettingsClient.changes = {"agent_settings_access": "change"}  # only the user may change this
    client = make_client(lambda opts: SettingsClient(opts))
    p, _ = _setup(client, tmp_path)
    run_id = client.post(f"/api/projects/{p['id']}/runs", json={"prompt": "go", "permission_mode": "default"}).json()["id"]
    _wait_for(client, run_id, {"succeeded"})
    events = client.get(f"/api/runs/{run_id}/events").json()
    assert not any(e["kind"] == "approval_request" for e in events)
    assert "Only the user" in next(e for e in events if e["kind"] == "tool_result")["payload"]["content"]


def test_task_tools_create_list_update(make_client, tmp_path):
    from mercury.services.mercury_tools import build_task_tools

    client = make_client(lambda opts: FakeClient(opts))
    p, t = _setup(client, tmp_path)
    other = client.post("/api/projects", json={"name": "Other"}).json()
    foreign = client.post(f"/api/projects/{other['id']}/tasks", json={"title": "Not yours"}).json()
    tools = build_task_tools(p["id"])
    t_ref = f"{p['key']}-{t['number']}"

    created, err = _call(tools, "create_task", title="  Write docs ", priority="high")
    assert not err and created["title"] == "Write docs" and created["status"] == "todo" and created["priority"] == "high"
    assert created["id"] == f"{p['key']}-2"  # numbered within the project

    listed, _ = _call(tools, "list_tasks")
    assert {x["id"] for x in listed} == {t_ref, created["id"]}  # never other projects' tasks

    done, err = _call(tools, "update_task", task_id=t_ref, status="done", append_note="Listed files with ls.")
    assert not err and done["status"] == "done"
    stored = client.get(f"/api/tasks/{t['id']}").json()
    assert stored["status"] == "done" and stored["description"] == "use ls\n\nListed files with ls."

    assert [x["id"] for x in _call(tools, "list_tasks")[0]] == [created["id"]]  # done hidden by default
    assert [x["id"] for x in _call(tools, "list_tasks", status="done")[0]] == [t_ref]

    # Another project's task isn't reachable, by its own id or by its number.
    for ref in (f"{other['key']}-{foreign['number']}", f"{p['key']}-{foreign['number'] + 5}"):
        msg, err = _call(tools, "update_task", task_id=ref, status="done")
        assert err and "isn't in this project" in msg
    assert client.get(f"/api/tasks/{foreign['id']}").json()["status"] == "todo"

    _, err = _call(tools, "update_task", task_id=created["id"], title="  ")
    assert err
    # The bare number works too.
    renamed, err = _call(tools, "update_task", task_id=2, title="Write the docs")
    assert not err and renamed["id"] == created["id"] and renamed["title"] == "Write the docs"


def test_agent_completing_its_own_task_is_not_moved_to_review(make_client, tmp_path):
    from mercury.services.mercury_tools import build_task_tools

    class CompletingClient(FakeClient):
        project_id = task_id = None

        async def receive_response(self):
            async for message in super().receive_response():
                if isinstance(message, ResultMessage):
                    handler = next(t for t in build_task_tools(self.project_id) if t.name == "update_task").handler
                    await handler({"task_id": self.task_id, "status": "done"})
                yield message

    client = make_client(lambda opts: CompletingClient(opts))
    p, t = _setup(client, tmp_path)
    CompletingClient.project_id, CompletingClient.task_id = p["id"], f"{p['key']}-{t['number']}"
    run = client.post(f"/api/projects/{p['id']}/runs", json={"prompt": "go", "task_id": t["id"]}).json()
    _wait_for(client, run["id"], {"succeeded"})
    assert client.get(f"/api/tasks/{t['id']}").json()["status"] == "done"


def test_run_without_mode_uses_saved_default(make_client, tmp_path):
    client = make_client(lambda opts: FakeClient(opts))
    p, _ = _setup(client, tmp_path)

    first = client.post(f"/api/projects/{p['id']}/runs", json={"prompt": "go"}).json()
    assert first["permission_mode"] == "acceptEdits"
    _wait_for(client, first["id"], {"succeeded"})

    client.put("/api/preferences", json={"default_permission_mode": "bypassPermissions"})
    second = client.post(f"/api/projects/{p['id']}/runs", json={"prompt": "go"}).json()
    assert second["permission_mode"] == "bypassPermissions"
    _wait_for(client, second["id"], {"succeeded"})
    assert FakeClient.instances[-1].options.permission_mode == "bypassPermissions"


def test_project_default_overrides_app_default(make_client, tmp_path):
    client = make_client(lambda opts: FakeClient(opts))
    p, _ = _setup(client, tmp_path)
    client.put("/api/preferences", json={"default_permission_mode": "bypassPermissions"})
    r = client.patch(f"/api/projects/{p['id']}", json={"default_permission_mode": "plan"})
    assert r.json()["default_permission_mode"] == "plan"

    run = client.post(f"/api/projects/{p['id']}/runs", json={"prompt": "go"}).json()
    assert run["permission_mode"] == "plan"
    _wait_for(client, run["id"], {"succeeded"})

    # An explicit mode still wins, and clearing the project's default falls back to the app's.
    run = client.post(f"/api/projects/{p['id']}/runs", json={"prompt": "go", "permission_mode": "default"}).json()
    assert run["permission_mode"] == "default"
    _wait_for(client, run["id"], {"succeeded", "waiting_approval", "failed"})
    assert client.patch(f"/api/projects/{p['id']}", json={"default_permission_mode": None}).json()["default_permission_mode"] is None
    run = client.post(f"/api/projects/{p['id']}/runs", json={"prompt": "go"}).json()
    assert run["permission_mode"] == "bypassPermissions"
    _wait_for(client, run["id"], {"succeeded"})


def test_model_resolves_from_request_then_project_then_app(make_client, tmp_path):
    client = make_client(lambda opts: FakeClient(opts))
    p, _ = _setup(client, tmp_path)

    run = client.post(f"/api/projects/{p['id']}/runs", json={"prompt": "go"}).json()
    assert run["model"] == "claude-opus-5-5"  # the built-in app default
    _wait_for(client, run["id"], {"succeeded"})

    client.patch("/api/preferences", json={"default_model": "claude-sonnet-5-5"})
    run = client.post(f"/api/projects/{p['id']}/runs", json={"prompt": "go"}).json()
    assert run["model"] == "claude-sonnet-5-5"
    _wait_for(client, run["id"], {"succeeded"})
    assert FakeClient.instances[-1].options.model == "claude-sonnet-5-5"

    assert client.patch(f"/api/projects/{p['id']}", json={"default_model": "claude-haiku-5-5"}).json()["default_model"] == "claude-haiku-5-5"
    run = client.post(f"/api/projects/{p['id']}/runs", json={"prompt": "go"}).json()
    assert run["model"] == "claude-haiku-5-5"
    _wait_for(client, run["id"], {"succeeded"})

    # The session's own choice wins over both defaults.
    run = client.post(f"/api/projects/{p['id']}/runs", json={"prompt": "go", "model": "claude-fable-5-2"}).json()
    assert run["model"] == "claude-fable-5-2"
    _wait_for(client, run["id"], {"succeeded"})
    assert FakeClient.instances[-1].options.model == "claude-fable-5-2"

    # Clearing the project's default falls back to the app's.
    assert client.patch(f"/api/projects/{p['id']}", json={"default_model": None}).json()["default_model"] is None
    run = client.post(f"/api/projects/{p['id']}/runs", json={"prompt": "go"}).json()
    assert run["model"] == "claude-sonnet-5-5"
    _wait_for(client, run["id"], {"succeeded"})


def test_unknown_model_is_rejected(make_client, tmp_path):
    client = make_client(lambda opts: FakeClient(opts))
    p, _ = _setup(client, tmp_path)
    assert client.post(f"/api/projects/{p['id']}/runs", json={"prompt": "go", "model": "--help"}).status_code == 422
    assert client.patch(f"/api/projects/{p['id']}", json={"default_model": "gpt-5"}).status_code == 422
    assert client.patch("/api/preferences", json={"default_model": "gpt-5"}).status_code == 422


def test_follow_up_keeps_or_switches_the_model(make_client, tmp_path):
    client = make_client(lambda opts: FakeClient(opts))
    p, _ = _setup(client, tmp_path)
    run = client.post(f"/api/projects/{p['id']}/runs", json={"prompt": "go", "model": "claude-sonnet-5-5"}).json()
    _wait_for(client, run["id"], {"succeeded"})

    same = client.post(f"/api/runs/{run['id']}/follow-up", json={"prompt": "more"}).json()
    assert same["model"] == "claude-sonnet-5-5"
    _wait_for(client, same["id"], {"succeeded"})

    switched = client.post(f"/api/runs/{same['id']}/follow-up", json={"prompt": "harder", "model": "claude-opus-5-5"}).json()
    assert switched["model"] == "claude-opus-5-5"
    _wait_for(client, switched["id"], {"succeeded"})
    assert FakeClient.instances[-1].options.model == "claude-opus-5-5"
    assert FakeClient.instances[-1].options.resume == "sess-1"


def test_attention_lists_waiting_then_unseen_finished_sessions(make_client, tmp_path):
    client = make_client(lambda opts: FakeClient(opts, ask_permission=opts.permission_mode == "default"))
    p, _ = _setup(client, tmp_path)
    assert client.get("/api/sessions/attention").json() == []

    done = client.post(f"/api/projects/{p['id']}/runs", json={"prompt": "finish", "permission_mode": "acceptEdits"}).json()
    _wait_for(client, done["id"], {"succeeded"})
    waiting = client.post(f"/api/projects/{p['id']}/runs", json={"prompt": "ask", "permission_mode": "default"}).json()
    _wait_for(client, waiting["id"], {"waiting_approval"})

    items = client.get("/api/sessions/attention").json()
    assert [(a["run_id"], a["status"]) for a in items] == [(waiting["id"], "waiting_approval"), (done["id"], "succeeded")]
    assert items[0]["pending_tool"] == "Bash"
    assert items[1]["title"] == "finish"
    assert items[1]["result"] == "Done: listed files."

    # Seeing the finished run drops it; seeing a run that's still going does nothing.
    assert client.post(f"/api/runs/{done['id']}/seen").json()["seen"] is True
    assert client.post(f"/api/runs/{waiting['id']}/seen").json()["seen"] is False
    assert [a["run_id"] for a in client.get("/api/sessions/attention").json()] == [waiting["id"]]


def test_attention_shows_a_session_once_under_its_first_prompt(make_client, tmp_path):
    client = make_client(lambda opts: FakeClient(opts))
    p, _ = _setup(client, tmp_path)
    first = client.post(f"/api/projects/{p['id']}/runs", json={"prompt": "start here"}).json()
    _wait_for(client, first["id"], {"succeeded"})
    second = client.post(f"/api/runs/{first['id']}/follow-up", json={"prompt": "and then"}).json()
    _wait_for(client, second["id"], {"succeeded"})

    items = client.get("/api/sessions/attention").json()
    assert len(items) == 1
    assert (items[0]["root_run_id"], items[0]["run_id"], items[0]["title"]) == (first["id"], second["id"], "start here")


def test_recent_sessions_lists_the_latest_conversations_first(make_client, tmp_path):
    client = make_client(lambda opts: FakeClient(opts))
    p, _ = _setup(client, tmp_path)
    assert client.get("/api/sessions/recent").json() == []

    first = client.post(f"/api/projects/{p['id']}/runs", json={"prompt": "first chat"}).json()
    _wait_for(client, first["id"], {"succeeded"})
    second = client.post(f"/api/projects/{p['id']}/runs", json={"prompt": "second chat"}).json()
    _wait_for(client, second["id"], {"succeeded"})
    client.post(f"/api/runs/{first['id']}/seen")
    client.post(f"/api/runs/{second['id']}/seen")

    # Seen sessions stay in Recent (they leave the attention list), newest first.
    items = client.get("/api/sessions/recent").json()
    assert [(a["root_run_id"], a["title"], a["status"]) for a in items] == [
        (second["id"], "second chat", "succeeded"),
        (first["id"], "first chat", "succeeded"),
    ]
    assert items[0]["last_active_at"]

    # A follow-up moves its session to the top, once, under its first prompt.
    follow = client.post(f"/api/runs/{first['id']}/follow-up", json={"prompt": "and then"}).json()
    _wait_for(client, follow["id"], {"succeeded"})
    items = client.get("/api/sessions/recent").json()
    assert [(a["root_run_id"], a["run_id"]) for a in items] == [(first["id"], follow["id"]), (second["id"], second["id"])]
    assert items[0]["title"] == "first chat"
    assert [a["root_run_id"] for a in client.get("/api/sessions/recent?limit=1").json()] == [first["id"]]

    # Organizer runs aren't conversations.
    assert client.post(f"/api/projects/{p['id']}/organize", json={"target": "board"}).status_code == 201
    assert [a["root_run_id"] for a in client.get("/api/sessions/recent").json()] == [first["id"], second["id"]]


QUESTIONS = {"questions": [{"question": "Which colour?", "header": "Colour", "options": [{"label": "Red"}, {"label": "Blue"}]}]}


class QuestionClient(FakeClient):
    """Asks the user a question, and keeps the decision it got."""

    decision = None

    async def receive_response(self):
        yield SystemMessage(subtype="init", data={"session_id": "sess-1", "model": "claude-opus-5-5"})
        tool = ToolUseBlock(id="tu1", name="AskUserQuestion", input=QUESTIONS)
        yield AssistantMessage(content=[tool], model="claude-opus-5-5")
        QuestionClient.decision = await self.options.can_use_tool(
            "AskUserQuestion", QUESTIONS, ToolPermissionContext(tool_use_id="tu1")
        )
        yield ResultMessage(
            subtype="success", duration_ms=1, duration_api_ms=1, is_error=False, num_turns=1, session_id="sess-1", result="ok"
        )


def _ask(make_client, tmp_path, mode):
    client = make_client(lambda opts: QuestionClient(opts))
    p, _ = _setup(client, tmp_path)
    run_id = client.post(f"/api/projects/{p['id']}/runs", json={"prompt": "go", "permission_mode": mode}).json()["id"]
    _wait_for(client, run_id, {"waiting_approval"})
    request = next(e for e in client.get(f"/api/runs/{run_id}/events").json() if e["kind"] == "approval_request")
    return client, run_id, f"/api/runs/{run_id}/approvals/{request['payload']['approval_id']}"


@pytest.mark.parametrize("mode", ["plan", "default", "acceptEdits", "bypassPermissions"])
def test_questions_wait_for_the_users_answers_in_every_mode(make_client, tmp_path, mode):
    client, run_id, url = _ask(make_client, tmp_path, mode)
    assert client.post(url, json={"allow": True}).status_code == 400  # allowing without an answer means nothing
    assert client.post(url, json={"allow": True, "answers": {"Which colour?": "Blue"}}).status_code == 200
    _wait_for(client, run_id, {"succeeded"})
    assert QuestionClient.decision.updated_input == {**QUESTIONS, "answers": {"Which colour?": "Blue"}}
    events = client.get(f"/api/runs/{run_id}/events").json()
    decision = next(e for e in events if e["kind"] == "approval_decision")["payload"]
    assert decision["answers"] == {"Which colour?": "Blue"}


def test_switching_to_full_auto_leaves_a_question_open(make_client, tmp_path):
    client, run_id, url = _ask(make_client, tmp_path, "default")
    run = client.post(f"/api/runs/{run_id}/permission-mode", json={"permission_mode": "bypassPermissions"}).json()
    assert run["status"] == "waiting_approval"
    assert client.post(url, json={"allow": False}).status_code == 200
    _wait_for(client, run_id, {"succeeded"})
    assert isinstance(QuestionClient.decision, PermissionResultDeny)
    assert "without answering" in QuestionClient.decision.message


class EditClient(FakeClient):
    """Writes three files: one kept, one later deleted (as a shell `rm` would), one by relative path."""

    paths: list[str] = []

    async def receive_response(self):
        yield SystemMessage(subtype="init", data={"session_id": "sess-1", "model": "claude-opus-5-5"})
        tools = [ToolUseBlock(id=f"tu{i}", name="Write", input={"file_path": p, "content": "x"}) for i, p in enumerate(self.paths)]
        tools.append(ToolUseBlock(id="tuB", name="Bash", input={"command": "ls"}))
        yield AssistantMessage(content=tools, model="claude-opus-5-5")
        yield ResultMessage(
            subtype="success", duration_ms=1, duration_api_ms=1, is_error=False, num_turns=1, session_id="sess-1", result="ok"
        )


def test_edited_files_reports_which_still_exist(make_client, tmp_path):
    kept, gone, outside = tmp_path / "kept.py", tmp_path / "gone.py", tmp_path.parent / f"{tmp_path.name}-outside.py"
    kept.write_text("x")
    EditClient.paths = [str(kept), str(gone), "rel.py", str(outside)]
    (tmp_path / "rel.py").write_text("x")
    client = make_client(lambda opts: EditClient(opts))
    p, _ = _setup(client, tmp_path)
    run_id = client.post(f"/api/projects/{p['id']}/runs", json={"prompt": "go"}).json()["id"]
    _wait_for(client, run_id, {"succeeded"})

    r = client.get("/api/edited-files", params={"run_id": [run_id]})
    assert r.status_code == 200, r.text
    assert r.json() == {str(kept): True, str(gone): False, "rel.py": True, str(outside): False}
    assert client.get("/api/edited-files", params={"run_id": [run_id + 99]}).status_code == 404
    assert client.get("/api/edited-files").json() == {}


class LimitClient(FakeClient):
    """The CLI's reply when the plan's 5-hour limit is used up mid-run."""

    async def receive_response(self):
        yield SystemMessage(subtype="init", data={"session_id": "sess-1", "model": "claude-opus-5-5"})
        text = "You've hit your 5-hour limit · resets 3:20pm (America/Chicago)"
        yield AssistantMessage(content=[TextBlock(text=text)], model="<synthetic>", error="rate_limit")
        yield ResultMessage(
            subtype="success", duration_ms=10, duration_api_ms=8, is_error=True, num_turns=3,
            session_id="sess-1", total_cost_usd=0.5, result=text,
        )


def test_run_that_hits_a_usage_limit_gets_its_own_status(make_client, tmp_path):
    client = make_client(lambda opts: LimitClient(opts))
    p, t = _setup(client, tmp_path)
    run_id = client.post(f"/api/projects/{p['id']}/runs", json={"prompt": "go", "task_id": t["id"]}).json()["id"]

    run = _wait_for(client, run_id, {"limit_hit", "failed", "succeeded"})
    assert run["status"] == "limit_hit"
    assert run["error"].startswith("You've hit your 5-hour limit")
    assert run["cost_usd"] == 0.5
    result = next(e for e in client.get(f"/api/runs/{run_id}/events").json() if e["kind"] == "result")
    assert result["payload"]["limit_hit"] is True
    assert client.get(f"/api/tasks/{t['id']}").json()["status"] == "in_progress"  # not done, so not up for review

    [attention] = client.get("/api/sessions/attention").json()
    assert attention["status"] == "limit_hit" and attention["error"].startswith("You've hit")


def test_older_limit_failures_are_relabelled_on_start(make_client, tmp_path):
    from sqlalchemy import text

    from mercury import db

    client = make_client(lambda opts: LimitClient(opts))
    p, _ = _setup(client, tmp_path)
    limited = client.post(f"/api/projects/{p['id']}/runs", json={"prompt": "go"}).json()["id"]
    _wait_for(client, limited, {"limit_hit"})
    with db.get_engine().begin() as conn:  # as an older Mercury recorded it
        conn.execute(text("UPDATE agentrun SET status = 'failed'"))
        conn.execute(
            text("INSERT INTO agentrun (prompt, permission_mode, project_id, status, error, created_at, purpose, images, seen)"
                 " SELECT prompt, permission_mode, project_id, 'failed', 'Command failed', created_at, purpose, images, seen"
                 " FROM agentrun")
        )

    db.init_db()

    statuses = {r["id"]: r["status"] for r in client.get(f"/api/projects/{p['id']}/runs").json()}
    assert statuses[limited] == "limit_hit"
    assert sorted(statuses.values()) == ["failed", "limit_hit"]


def test_hit_limit_signals():
    from claude_agent_sdk import RateLimitEvent
    from claude_agent_sdk.types import RateLimitInfo

    from mercury.services.agent_runner import hit_limit

    def result(text, status=None):
        return ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1, is_error=True, num_turns=1,
                             session_id="s", result=text, api_error_status=status)

    assert hit_limit(AssistantMessage(content=[], model="m", error="rate_limit"))
    assert not hit_limit(AssistantMessage(content=[], model="m", error="server_error"))
    assert hit_limit(RateLimitEvent(rate_limit_info=RateLimitInfo(status="rejected"), uuid="u", session_id="s"))
    assert not hit_limit(RateLimitEvent(rate_limit_info=RateLimitInfo(status="allowed_warning"), uuid="u", session_id="s"))
    assert hit_limit(result("You've hit your weekly limit · resets Mon 9am"))
    assert hit_limit(result("API Error", status=429))
    assert not hit_limit(result("API Error: overloaded", status=529))


EXPIRED_LOGIN = (
    "Failed to authenticate: this login reached its time limit and cannot be renewed. Run `claude auth login` to sign "
    "in again, or use `claude setup-token` and set CLAUDE_CODE_OAUTH_TOKEN for unattended jobs"
)


class SignedOutClient(FakeClient):
    """The CLI's reply when its sign-in has run out (what MER-36's screenshot showed)."""

    async def receive_response(self):
        yield SystemMessage(subtype="init", data={"session_id": "sess-1", "model": "claude-opus-5-5"})
        yield AssistantMessage(content=[TextBlock(text=EXPIRED_LOGIN)], model="<synthetic>", error="authentication_failed")
        yield ResultMessage(
            subtype="success", duration_ms=10, duration_api_ms=0, is_error=True, num_turns=1,
            session_id="sess-1", total_cost_usd=0, result=EXPIRED_LOGIN,
        )


def test_run_that_cant_sign_in_says_so_on_its_result(make_client, tmp_path):
    client = make_client(lambda opts: SignedOutClient(opts))
    p, t = _setup(client, tmp_path)
    run_id = client.post(f"/api/projects/{p['id']}/runs", json={"prompt": "go", "task_id": t["id"]}).json()["id"]

    run = _wait_for(client, run_id, {"failed", "succeeded", "limit_hit"})
    assert run["status"] == "failed" and run["session_id"] == "sess-1"  # so a retry can follow up on it
    result = next(e for e in client.get(f"/api/runs/{run_id}/events").json() if e["kind"] == "result")
    assert result["payload"]["auth_failed"] is True
    assert result["payload"]["limit_hit"] is False


def test_auth_failed_signals():
    from mercury.services.agent_runner import auth_failed

    def result(text, status=None, is_error=True):
        return ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1, is_error=is_error, num_turns=1,
                             session_id="s", result=text, api_error_status=status)

    assert auth_failed(AssistantMessage(content=[], model="m", error="authentication_failed"))
    assert not auth_failed(AssistantMessage(content=[], model="m", error="rate_limit"))
    assert auth_failed(result(EXPIRED_LOGIN))
    assert auth_failed(result("Not logged in · Please run /login"))
    assert auth_failed(result("API Error", status=401))
    assert not auth_failed(result("API Error: overloaded", status=529))
    assert not auth_failed(result("Fixed the login page", is_error=False))


def _git(path, *args):
    import subprocess

    return subprocess.run(
        ["git", "-C", str(path), "-c", "user.name=Test", "-c", "user.email=test@example.com", *args],
        check=True, capture_output=True, text=True,
    ).stdout


def _git_init(path, commit=True):
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q", "-b", "main")
    if commit:
        (path / "README.md").write_text("hello\n")
        _git(path, "add", "README.md")
        _git(path, "commit", "-q", "-m", "first")


def test_workspace_defaults_to_shared_and_follows_the_project(make_client, tmp_path):
    client = make_client(lambda opts: FakeClient(opts))
    repo = tmp_path / "repo"
    _git_init(repo)
    p, _ = _setup(client, repo)
    assert p["default_workspace"] == "shared"
    assert client.get(f"/api/projects/{p['id']}/worktree-support").json() == {
        "available": True, "reason": None, "uncommitted": 0
    }

    run = client.post(f"/api/projects/{p['id']}/runs", json={"prompt": "go"}).json()
    assert run["workspace"] == "shared"
    _wait_for(client, run["id"], {"succeeded"})

    assert client.patch(f"/api/projects/{p['id']}", json={"default_workspace": "worktree"}).json()["default_workspace"] == "worktree"
    run = client.post(f"/api/projects/{p['id']}/runs", json={"prompt": "go"}).json()
    assert run["workspace"] == "worktree"
    _wait_for(client, run["id"], {"succeeded"})
    follow = client.post(f"/api/runs/{run['id']}/follow-up", json={"prompt": "more"}).json()
    assert follow["workspace"] == "worktree"  # a session stays where it started
    _wait_for(client, follow["id"], {"succeeded"})

    # Set up run's choice wins over the project's default.
    run = client.post(f"/api/projects/{p['id']}/runs", json={"prompt": "go", "workspace": "shared"}).json()
    assert run["workspace"] == "shared"
    _wait_for(client, run["id"], {"succeeded"})

    # Settings forms may send null: it leaves the default alone.
    assert client.patch(f"/api/projects/{p['id']}", json={"default_workspace": None}).json()["default_workspace"] == "worktree"
    assert client.patch(f"/api/projects/{p['id']}", json={"default_workspace": "elsewhere"}).status_code == 422


def test_worktrees_need_a_git_repo_in_a_coding_project(make_client, tmp_path):
    client = make_client(lambda opts: FakeClient(opts))
    plain = tmp_path / "plain"
    plain.mkdir()
    p = client.post("/api/projects", json={"name": "Plain", "repo_path": str(plain), "default_workspace": "worktree"}).json()
    support = client.get(f"/api/projects/{p['id']}/worktree-support").json()
    assert support["available"] is False and "git repository" in support["reason"]

    # An explicit request is refused; the project's default quietly falls back to the shared folder.
    r = client.post(f"/api/projects/{p['id']}/runs", json={"prompt": "go", "workspace": "worktree"})
    assert r.status_code == 400 and "can't use worktrees" in r.json()["detail"]
    run = client.post(f"/api/projects/{p['id']}/runs", json={"prompt": "go"}).json()
    assert run["workspace"] == "shared"
    _wait_for(client, run["id"], {"succeeded"})

    empty = tmp_path / "empty"
    _git_init(empty, commit=False)
    p = client.post("/api/projects", json={"name": "Empty", "repo_path": str(empty)}).json()
    support = client.get(f"/api/projects/{p['id']}/worktree-support").json()
    assert support["available"] is False and "no commits" in support["reason"]

    personal_dir = tmp_path / "personal"
    _git_init(personal_dir)
    personal = client.post(
        "/api/projects", json={"name": "Home", "kind": "personal", "repo_path": str(personal_dir)}
    ).json()
    assert client.get(f"/api/projects/{personal['id']}/worktree-support").json()["available"] is False

    scratch = next(x for x in client.get("/api/projects").json() if x["scratch"])
    assert client.get(f"/api/projects/{scratch['id']}/worktree-support").json()["available"] is False


def test_worktree_session_gets_its_own_worktree_and_branch(make_client, tmp_path):
    from pathlib import Path

    client = make_client(lambda opts: FakeClient(opts))
    repo = tmp_path / "repo"
    _git_init(repo)
    (repo / "README.md").write_text("changed, not committed\n")
    p, t = _setup(client, repo)
    key = p["key"]
    assert client.get(f"/api/projects/{p['id']}/worktree-support").json()["uncommitted"] == 1

    run = client.post(
        f"/api/projects/{p['id']}/runs", json={"prompt": "go", "task_id": t["id"], "workspace": "worktree"}
    ).json()
    run = _wait_for(client, run["id"], {"succeeded", "failed"})
    assert run["status"] == "succeeded", run
    folder = Path(tmp_path / "data" / "worktrees" / key / str(run["id"]))
    assert Path(run["cwd"]) == folder and folder.is_dir()
    assert run["branch"] == f"mercury/{key}-{t['number']}" and run["base_branch"] == "main"
    assert (folder / "README.md").read_text() == "hello\n"  # the last commit, not the main folder's edit
    assert _git(folder, "branch", "--show-current").strip() == run["branch"]
    assert _git(repo, "branch", "--show-current").strip() == "main"  # the main checkout didn't move

    opts = FakeClient.instances[-1].options
    assert Path(opts.cwd) == folder
    assert not getattr(opts, "add_dirs", None)  # the main checkout isn't handed to the agent
    append = opts.system_prompt["append"]
    assert "own git worktree" in append and run["branch"] in append and "leave it alone" in append
    assert "started in Mercury's Scratch space" not in append
    events = client.get(f"/api/runs/{run['id']}/events").json()
    messages = [e["payload"].get("message", "") for e in events if e["kind"] == "status"]
    assert any(run["branch"] in m for m in messages)
    assert any("1 uncommitted change." in m for m in messages)

    # A follow-up continues in the same worktree, on the same branch.
    follow = client.post(f"/api/runs/{run['id']}/follow-up", json={"prompt": "more"}).json()
    follow = _wait_for(client, follow["id"], {"succeeded", "failed"})
    assert follow["status"] == "succeeded", follow
    assert (follow["cwd"], follow["branch"]) == (run["cwd"], run["branch"])
    assert Path(FakeClient.instances[-1].options.cwd) == folder
    assert not (tmp_path / "data" / "worktrees" / key / str(follow["id"])).exists()

    # A second session on the same task gets a branch of its own; one without a task is named after the run.
    again = client.post(
        f"/api/projects/{p['id']}/runs", json={"prompt": "go", "task_id": t["id"], "workspace": "worktree"}
    ).json()
    again = _wait_for(client, again["id"], {"succeeded", "failed"})
    assert again["branch"] == f"mercury/{key}-{t['number']}-{again['id']}"
    loose = client.post(f"/api/projects/{p['id']}/runs", json={"prompt": "go", "workspace": "worktree"}).json()
    loose = _wait_for(client, loose["id"], {"succeeded", "failed"})
    assert loose["branch"] == f"mercury/run-{loose['id']}"

    # Shared-folder sessions are unchanged.
    shared = client.post(f"/api/projects/{p['id']}/runs", json={"prompt": "go"}).json()
    shared = _wait_for(client, shared["id"], {"succeeded"})
    assert shared["cwd"] is None and shared["branch"] is None


def test_worktree_of_a_project_inside_a_bigger_repo(make_client, tmp_path):
    from pathlib import Path

    client = make_client(lambda opts: FakeClient(opts))
    repo = tmp_path / "repo"
    _git_init(repo)
    (repo / "app").mkdir()
    (repo / "app" / "main.py").write_text("print(1)\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "app")
    p = client.post("/api/projects", json={"name": "App", "repo_path": str(repo / "app")}).json()
    run = client.post(f"/api/projects/{p['id']}/runs", json={"prompt": "go", "workspace": "worktree"}).json()
    run = _wait_for(client, run["id"], {"succeeded", "failed"})
    assert run["status"] == "succeeded", run
    assert Path(run["cwd"]) == tmp_path / "data" / "worktrees" / p["key"] / str(run["id"]) / "app"
    assert (Path(run["cwd"]) / "main.py").is_file()


def test_a_gone_worktree_fails_the_follow_up_clearly(make_client, tmp_path):
    import shutil

    client = make_client(lambda opts: FakeClient(opts))
    repo = tmp_path / "repo"
    _git_init(repo)
    p, _ = _setup(client, repo)
    run = client.post(f"/api/projects/{p['id']}/runs", json={"prompt": "go", "workspace": "worktree"}).json()
    run = _wait_for(client, run["id"], {"succeeded", "failed"})
    shutil.rmtree(run["cwd"])
    follow = client.post(f"/api/runs/{run['id']}/follow-up", json={"prompt": "more"}).json()
    follow = _wait_for(client, follow["id"], {"succeeded", "failed"})
    assert follow["status"] == "failed" and "worktree is gone" in follow["error"]


# --------------------------------------------------------------------------- worktree setup (MER-86)


def _py(code: str) -> str:
    """A shell command running `code` with this Python (works in cmd and bash)."""
    import sys

    return f'"{sys.executable}" -c "{code}"'


def _status_events(client, run_id):
    return [e["payload"] for e in client.get(f"/api/runs/{run_id}/events").json() if e["kind"] == "status"]


def test_worktree_setup_command_runs_before_the_agent(make_client, tmp_path):
    from pathlib import Path

    client = make_client(lambda opts: FakeClient(opts))
    repo = tmp_path / "repo"
    _git_init(repo)
    p, _ = _setup(client, repo)
    assert p["worktree_setup"] is None
    command = _py("open('setup-done.txt', 'w').write('ok')")
    p = client.patch(f"/api/projects/{p['id']}", json={"worktree_setup": f"  {command}  "}).json()
    assert p["worktree_setup"] == command  # trimmed

    run = client.post(f"/api/projects/{p['id']}/runs", json={"prompt": "go", "workspace": "worktree"}).json()
    run = _wait_for(client, run["id"], {"succeeded", "failed"}, timeout=30)
    assert run["status"] == "succeeded", run
    assert (Path(run["cwd"]) / "setup-done.txt").read_text() == "ok"  # it ran in the worktree
    statuses = _status_events(client, run["id"])
    assert any(s["message"] == f"Setting up the worktree: {command}" for s in statuses)
    done = next(s for s in statuses if s["message"].startswith("Set up the worktree with"))
    assert not done.get("warning")
    append = FakeClient.instances[-1].options.system_prompt["append"]
    assert "dependencies should be installed" in append and command in append
    assert "dev servers" in append and "stop the ones you start" in append

    # A follow-up doesn't run it again, but is told it ran.
    (Path(run["cwd"]) / "setup-done.txt").unlink()
    follow = client.post(f"/api/runs/{run['id']}/follow-up", json={"prompt": "more"}).json()
    follow = _wait_for(client, follow["id"], {"succeeded", "failed"}, timeout=30)
    assert not (Path(run["cwd"]) / "setup-done.txt").exists()
    assert "When the worktree was made, Mercury ran" in FakeClient.instances[-1].options.system_prompt["append"]

    # Shared-folder sessions don't run it.
    shared = client.post(f"/api/projects/{p['id']}/runs", json={"prompt": "go"}).json()
    _wait_for(client, shared["id"], {"succeeded"})
    assert not (repo / "setup-done.txt").exists()
    assert "own git worktree" not in FakeClient.instances[-1].options.system_prompt["append"]

    # Blank clears it; a huge one is refused.
    assert client.patch(f"/api/projects/{p['id']}", json={"worktree_setup": "   "}).json()["worktree_setup"] is None
    assert client.patch(f"/api/projects/{p['id']}", json={"worktree_setup": "x" * 5000}).status_code == 400


def test_a_failed_worktree_setup_warns_but_the_session_goes_on(make_client, tmp_path):
    client = make_client(lambda opts: FakeClient(opts))
    repo = tmp_path / "repo"
    _git_init(repo)
    command = _py("import sys; print('npm ERR! broken'); sys.exit(3)")
    p = client.post(
        "/api/projects", json={"name": "Demo", "repo_path": str(repo), "worktree_setup": command}
    ).json()
    assert p["worktree_setup"] == command

    run = client.post(f"/api/projects/{p['id']}/runs", json={"prompt": "go", "workspace": "worktree"}).json()
    run = _wait_for(client, run["id"], {"succeeded", "failed"}, timeout=30)
    assert run["status"] == "succeeded", run
    failed = next(s for s in _status_events(client, run["id"]) if "failed with exit code 3" in s["message"])
    assert failed["warning"] is True and "npm ERR! broken" in failed["output"]
    append = FakeClient.instances[-1].options.system_prompt["append"]
    assert "failed with exit code 3" in append and "npm ERR! broken" in append


def test_no_worktree_setup_tells_the_agent_to_install_only_when_needed(make_client, tmp_path):
    client = make_client(lambda opts: FakeClient(opts))
    repo = tmp_path / "repo"
    _git_init(repo)
    p, _ = _setup(client, repo)
    run = client.post(f"/api/projects/{p['id']}/runs", json={"prompt": "go", "workspace": "worktree"}).json()
    run = _wait_for(client, run["id"], {"succeeded", "failed"})
    assert not any("Setting up" in s["message"] for s in _status_events(client, run["id"]))
    append = FakeClient.instances[-1].options.system_prompt["append"]
    assert "Installed dependencies (like node_modules or a .venv) aren't here" in append


def test_cancelling_during_worktree_setup_stops_the_command(make_client, tmp_path):
    import os
    import subprocess
    import sys
    from pathlib import Path

    client = make_client(lambda opts: FakeClient(opts))
    repo = tmp_path / "repo"
    _git_init(repo)
    command = _py("import os, time; open('pid.txt', 'w').write(str(os.getpid())); time.sleep(60)")
    p = client.post("/api/projects", json={"name": "Demo", "repo_path": str(repo), "worktree_setup": command}).json()
    run = client.post(f"/api/projects/{p['id']}/runs", json={"prompt": "go", "workspace": "worktree"}).json()

    deadline = time.time() + 20
    pid_file = None
    while time.time() < deadline:
        cwd = client.get(f"/api/runs/{run['id']}").json()["cwd"]
        if cwd and (Path(cwd) / "pid.txt").is_file() and (Path(cwd) / "pid.txt").read_text():
            pid_file = Path(cwd) / "pid.txt"
            break
        time.sleep(0.05)
    assert pid_file, "the setup command never started"
    pid = int(pid_file.read_text())

    assert client.post(f"/api/runs/{run['id']}/cancel").status_code == 200
    run = _wait_for(client, run["id"], {"cancelled", "failed", "succeeded"}, timeout=10)
    assert run["status"] == "cancelled"

    def alive() -> bool:
        if sys.platform == "win32":
            out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True).stdout
            return str(pid) in out
        try:
            os.kill(pid, 0)
        except OSError:
            return False
        return True

    deadline = time.time() + 10
    while alive() and time.time() < deadline:
        time.sleep(0.1)
    assert not alive()


def test_wait_setup_stops_a_command_that_runs_too_long(tmp_path):
    import os

    from mercury.services import workspaces

    command = _py("import time; print('working'); time.sleep(60)")
    proc, script = workspaces.start_setup(command, str(tmp_path))
    result = workspaces.wait_setup(proc, command, script, timeout=1.5)
    assert not result.ok and result.exit_code is None
    assert "stopped after" in result.tail
    assert "didn't finish" in result.describe()
    assert script is None or not os.path.exists(script)
