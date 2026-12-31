"""Moving work out of Scratch and into a project (services/move_out.py)."""

from __future__ import annotations

import asyncio
import json

import pytest
from claude_agent_sdk import PermissionResultDeny, ToolPermissionContext
from sqlmodel import Session, select

from mercury import config
from mercury.db import get_engine
from mercury.models import AgentEvent, AgentRun, Doc, Task
from mercury.services import doc_store, mercury_tools, move_out

from test_agent_runs import FakeClient, _wait_for
from test_scratch import _scratch


class Recorder:
    """Stands in for RunManager: remembers where the run's own conversation should go."""

    def __init__(self):
        self.later: list[int] = []


def _tools(scratch_id: int, run_id: int = 0, recorder: Recorder | None = None) -> dict:
    run = mercury_tools.MoveOutRun(run_id, (recorder or Recorder()).later.append)
    return {t.name: t.handler for t in mercury_tools.build_move_out_tools(scratch_id, run)}


def _call(handler, **args):
    result = asyncio.run(handler(args))
    text = result["content"][0]["text"]
    if result.get("is_error"):
        return text
    try:
        return json.loads(text)
    except ValueError:
        return text


def _task(client, project, title, **fields):
    return client.post(f"/api/projects/{project['id']}/tasks", json={"title": title, **fields}).json()


def _doc(client, project, title, **fields):
    return client.post(f"/api/projects/{project['id']}/docs", json={"title": title, **fields}).json()


def _add_run(project_id: int, **fields) -> int:
    with Session(get_engine()) as s:
        run = AgentRun(**{"project_id": project_id, "prompt": "hi", "status": "succeeded", "session_id": "sess-1", **fields})
        s.add(run)
        s.commit()
        return run.id


def _run(run_id: int) -> AgentRun:
    with Session(get_engine()) as s:
        return s.get(AgentRun, run_id)


@pytest.fixture
def scratch(client):
    return _scratch(client)


@pytest.fixture
def target(client, tmp_path):
    p = client.post("/api/projects", json={"name": "Trailmix", "key": "TRL", "repo_path": str(tmp_path)}).json()
    _task(client, p, "already here")
    return p


def test_tasks_move_with_subtasks_sessions_and_new_ids(client, scratch, target):
    parent = _task(client, scratch, "Parent")  # SCR-1
    top = _task(client, scratch, "Trail map", parent_id=parent["id"], description="After SCR-1, see SCR-D1.")  # SCR-2
    sub = _task(client, scratch, "Tiles", parent_id=top["id"])  # SCR-3
    stays = _task(client, scratch, "Other", description="Blocked by SCR-2, not SCR-22")  # SCR-4
    first = _add_run(scratch["id"], task_id=sub["id"])
    second = _add_run(scratch["id"], task_id=sub["id"], parent_run_id=first)
    unrelated = _add_run(scratch["id"])

    out = _call(_tools(scratch["id"])["move_to_project"], project="trl", tasks=["SCR-2"])
    assert out["new_ids"] == {"SCR-2": "TRL-2", "SCR-3": "TRL-3"}
    assert out["sessions"] == [first]

    moved = {t["title"]: t for t in client.get(f"/api/projects/{target['id']}/tasks").json()}
    assert moved["Trail map"]["parent_id"] is None  # its parent stayed behind
    assert moved["Tiles"]["parent_id"] == moved["Trail map"]["id"] == top["id"]
    assert moved["Trail map"]["position"] > moved["already here"]["position"]
    assert moved["Trail map"]["description"] == "After SCR-1, see SCR-D1."  # neither of those moved

    left = {t["id"]: t for t in client.get(f"/api/projects/{scratch['id']}/tasks").json()}
    assert set(left) == {parent["id"], stays["id"]}
    assert left[stays["id"]]["description"] == "Blocked by TRL-2, not SCR-22"

    for run_id in (first, second):
        run = _run(run_id)
        assert (run.project_id, run.task_id, run.cwd) == (target["id"], sub["id"], scratch["repo_path"])
    assert _run(unrelated).project_id == scratch["id"]
    with Session(get_engine()) as s:
        note = s.exec(select(AgentEvent).where(AgentEvent.run_id == second)).one()
    assert json.loads(note.payload)["message"] == "Moved from Scratch to Trailmix."

    # Numbers aren't reused in Scratch, and carry on in the project.
    assert _task(client, scratch, "next")["number"] == 5
    assert _task(client, target, "next")["number"] == 4


def test_docs_move_and_stay_searchable(client, scratch, target):
    new = _doc(client, scratch, "Routes v2", body="Elevation gain. Replaces SCR-D2.", summary="See SCR-D2.")
    old = _doc(client, scratch, "Routes", body="Old elevation notes", superseded_by=new["id"], status="superseded")
    left = _doc(client, scratch, "Index", body="Points at SCR-D1", superseded_by=new["id"])
    col = client.post(f"/api/projects/{target['id']}/collections", json={"name": "Plans"}).json()

    out = _call(
        _tools(scratch["id"])["move_to_project"], project="Trailmix", docs=["SCR-D1", "SCR-D2"], collection_id=col["id"]
    )
    assert out["new_ids"] == {"SCR-D1": "TRL-D1", "SCR-D2": "TRL-D2"}
    got = client.get(f"/api/docs/{new['id']}").json()
    assert got["project_id"] == target["id"] and got["collection_id"] == col["id"]
    assert got["body"] == "Elevation gain. Replaces TRL-D2."
    assert got["summary"] == "See TRL-D2." and got["summary_stale"] is False
    assert client.get(f"/api/docs/{old['id']}").json()["superseded_by"] == new["id"]  # both moved
    stayed = client.get(f"/api/docs/{left['id']}").json()
    assert stayed["superseded_by"] is None and stayed["body"] == "Points at TRL-D1"

    with Session(get_engine()) as s:
        assert [h.doc.id for h in doc_store.search(s, target["id"], "elevation gain")][:1] == [new["id"]]
        assert doc_store.search(s, scratch["id"], "elevation gain") == []
        assert [h.doc.id for h in doc_store.search(s, target["id"], "Replaces TRL-D2")][:1] == [new["id"]]


def test_a_session_moves_whole_and_drops_a_task_left_behind(client, scratch, target):
    task = _task(client, scratch, "Stays")
    first = _add_run(scratch["id"], task_id=task["id"])
    second = _add_run(scratch["id"], task_id=task["id"], parent_run_id=first)

    out = _call(_tools(scratch["id"])["move_to_project"], project="TRL", sessions=[second])
    assert out["sessions"] == [first]
    assert {(_run(i).project_id, _run(i).task_id) for i in (first, second)} == {(target["id"], None)}


@pytest.mark.parametrize(
    "args, problem",
    [
        ({"project": "nope", "tasks": ["SCR-1"]}, "no project"),
        ({"project": "SCR", "tasks": ["SCR-1"]}, "no project"),  # Scratch isn't somewhere to move to
        ({"project": "TRL"}, "at least one"),
        ({"project": "TRL", "tasks": ["SCR-1", "SCR-9"]}, "Not in Scratch: SCR-9"),
        ({"project": "TRL", "tasks": ["TRL-1"]}, "Not in Scratch"),
        ({"project": "TRL", "sessions": [999]}, "isn't in Scratch"),
        ({"project": "TRL", "tasks": ["SCR-1"], "collection_id": 5}, "Collection 5"),
    ],
)
def test_a_move_that_cant_go_ahead_changes_nothing(client, scratch, target, args, problem):
    _task(client, scratch, "One")
    assert problem in _call(_tools(scratch["id"])["move_to_project"], **args)
    assert len(client.get(f"/api/projects/{scratch['id']}/tasks").json()) == 1
    # The user isn't asked to approve it either.
    assert problem in mercury_tools.precheck("mcp__mercury__move_to_project", args, 0)


def test_work_in_progress_isnt_moved(client, scratch, target):
    task = _task(client, scratch, "Busy")
    _add_run(scratch["id"], task_id=task["id"], status="running")
    assert "still working" in _call(_tools(scratch["id"])["move_to_project"], project="TRL", tasks=["SCR-1"])
    assert client.get(f"/api/tasks/{task['id']}").json()["project_id"] == scratch["id"]


def test_own_conversation_is_left_for_the_end_of_the_run(client, scratch, target):
    task = _task(client, scratch, "Mine")
    own = _add_run(scratch["id"], task_id=task["id"], status="running")
    recorder = Recorder()
    out = _call(_tools(scratch["id"], own, recorder)["move_to_project"], project="TRL", include_this_session=True)
    assert "when this run ends" in out["this_session"]
    assert recorder.later == [target["id"]] and _run(own).project_id == scratch["id"]


def test_create_project(client, scratch, tmp_path):
    create = _tools(scratch["id"])["create_project"]
    made = _call(create, name="Garden", kind="personal", description="Beds and seeds", key="gdn")
    assert made["key"] == "GDN" and made["folder"].startswith(str(config.data_dir()))
    code = _call(create, name="Mapper", folder=str(tmp_path))
    assert code["folder"] == str(tmp_path) and code["kind"] == "code"
    projects = {p["name"]: p for p in client.get("/api/projects").json()}
    assert projects["Mapper"]["position"] > projects["Garden"]["position"]

    for args, problem in [
        ({"name": " "}, "needs a name"),
        ({"name": "garden"}, "already a project"),
        ({"name": "Scratch"}, "already a project"),
        ({"name": "X", "key": "GDN"}, "already uses"),
        ({"name": "X", "key": "toolong"}, "project key"),
        ({"name": "X", "folder": str(tmp_path / "missing")}, "existing folder"),
        ({"name": "X", "folder": "relative"}, "existing folder"),
        ({"name": "X", "folder": scratch["repo_path"]}, "Scratch folder"),
    ]:
        assert problem in _call(create, **args)
        assert problem in mercury_tools.precheck("mcp__mercury__create_project", args)


def test_listing_and_reading(client, scratch, target):
    task = _task(client, scratch, "Linked")
    first = _add_run(scratch["id"], prompt="Sketch a map app", task_id=task["id"], result="Sketched it.")
    _add_run(scratch["id"], prompt="Add tiles", parent_run_id=first)
    with Session(get_engine()) as s:
        for seq, (kind, payload) in enumerate(
            [
                ("text", {"text": "Here's a sketch.", "parent_tool_use_id": None}),
                ("text", {"text": "subagent chatter", "parent_tool_use_id": "t1"}),
                ("tool_use", {"id": "w", "name": "Write", "input": {"file_path": "map.py"}}),
                ("tool_use", {"id": "r", "name": "Read", "input": {"file_path": "other.py"}}),
                ("user_message", {"message_id": "m", "prompt": "In blue", "images": []}),
            ]
        ):
            s.add(AgentEvent(run_id=first, seq=seq, kind=kind, payload=json.dumps(payload)))
        s.commit()
    tools = _tools(scratch["id"])

    (item,) = _call(tools["list_sessions"])
    assert (item["session"], item["task"], item["messages"]) == (first, "SCR-1", 2)
    read = {t.name: t.handler for t in mercury_tools.build_session_tools(scratch["id"])}["read_session"]
    text = _call(read, session=first)
    for part in ("Sketch a map app", "Here's a sketch.", "In blue", "Add tiles", "- map.py"):
        assert part in text
    assert "subagent chatter" not in text and "other.py" not in text
    elsewhere = _add_run(target["id"])
    assert "isn't one of this project's sessions" in _call(read, session=elsewhere)

    (project,) = _call(tools["list_projects"])  # not Scratch itself
    assert (project["key"], project["tasks"]) == ("TRL", 1)


def test_only_scratch_sessions_get_the_tools(make_client, tmp_path):
    client = make_client(lambda opts: FakeClient(opts))
    scratch = _scratch(client)
    mine = client.post("/api/projects", json={"name": "Mine", "repo_path": str(tmp_path)}).json()
    allowed = {}
    for p in (scratch, mine):
        run = client.post(f"/api/projects/{p['id']}/runs", json={"prompt": "go"}).json()
        _wait_for(client, run["id"], {"succeeded"})
        options = FakeClient.instances[-1].options
        allowed[p["id"]] = set(options.allowed_tools)
        assert ("Moving work out of Scratch" in options.system_prompt["append"]) == p["scratch"]
    assert "mcp__mercury__list_projects" in allowed[scratch["id"]]
    assert "mcp__mercury__move_to_project" not in allowed[scratch["id"]]  # it asks
    assert not allowed[mine["id"]] & mercury_tools.MOVE_OUT_TOOLS


def test_move_button_starts_a_conversation(make_client, tmp_path):
    client = make_client(lambda opts: FakeClient(opts))
    scratch = _scratch(client)
    url = f"/api/projects/{scratch['id']}/move-out"
    task, doc = _task(client, scratch, "Trail map"), _doc(client, scratch, "Routes")
    chat = _add_run(scratch["id"], prompt="Sketch\na map app")
    follow = _add_run(scratch["id"], prompt="more", parent_run_id=chat)
    client.patch(f"/api/projects/{scratch['id']}", json={"default_permission_mode": "plan"})

    for body, named in [
        ({"task_id": task["id"]}, "SCR-1 (Trail map)"),
        ({"doc_id": doc["id"]}, "SCR-D1 (Routes)"),
        ({"run_id": follow}, f'"Sketch a map app" (session {chat})'),
        ({}, "suggest what has become more than scratch work"),
    ]:
        r = client.post(url, json=body)
        assert r.status_code == 201, r.text
        assert named in r.json()["prompt"]
        assert r.json()["permission_mode"] == "default"  # plan mode couldn't move anything
        _wait_for(client, r.json()["id"], {"succeeded"})
    assert client.get(f"/api/tasks/{task['id']}").json()["status"] == "todo"  # not being worked on

    mine = client.post("/api/projects", json={"name": "Mine", "repo_path": str(tmp_path)}).json()
    other = _task(client, mine, "Elsewhere")
    assert client.post(f"/api/projects/{mine['id']}/move-out", json={}).status_code == 400
    assert client.post(url, json={"task_id": other["id"]}).status_code == 404
    assert client.post(url, json={"task_id": task["id"], "doc_id": doc["id"]}).status_code == 400
    busy = _add_run(scratch["id"], status="running")
    assert client.post(url, json={"run_id": busy}).status_code == 409
    tidy = _add_run(scratch["id"], purpose="organize_board")
    assert client.post(url, json={"run_id": tidy}).status_code == 400


def test_moved_session_carries_on_from_its_folder(make_client, tmp_path):
    """The whole way: a scratch conversation moves itself to a project when its run ends, then is followed up."""
    target = {}

    class Mover(FakeClient):
        async def query(self, prompt):
            await super().query(prompt)
            if target and not self.options.resume:
                args = {"project": "TRL", "include_this_session": True}
                ctx = ToolPermissionContext(tool_use_id="t")
                denied = await self.options.can_use_tool("mcp__mercury__move_to_project", {**args, "project": "X"}, ctx)
                assert isinstance(denied, PermissionResultDeny) and "no project" in denied.message
                manager._move_later[self.run_id] = target["id"]

    client = make_client(Mover)
    manager = client.app.state.runs
    scratch = _scratch(client)
    target.update(client.post("/api/projects", json={"name": "Trailmix", "key": "TRL", "repo_path": str(tmp_path)}).json())
    Mover.run_id = 1

    run = client.post(f"/api/projects/{scratch['id']}/runs", json={"prompt": "sketch"}).json()
    assert run["id"] == Mover.run_id
    _wait_for(client, run["id"], {"succeeded"})
    asyncio.run(asyncio.sleep(0.1))
    moved = client.get(f"/api/runs/{run['id']}").json()
    assert (moved["project_id"], moved["cwd"]) == (target["id"], scratch["repo_path"])
    assert manager._move_later == {}

    follow = client.post(f"/api/runs/{run['id']}/follow-up", json={"prompt": "more"}).json()
    _wait_for(client, follow["id"], {"succeeded"})
    assert (follow["project_id"], follow["cwd"]) == (target["id"], scratch["repo_path"])
    options = FakeClient.instances[-1].options
    assert (options.cwd, options.add_dirs, options.resume) == (scratch["repo_path"], [str(tmp_path)], "sess-1")
    prompt = options.system_prompt["append"]
    assert "Project: Trailmix" in prompt and "started in Mercury's Scratch space" in prompt
    assert "Moving work out of Scratch" not in prompt

    # New sessions in the project work in its own folder, as ever.
    new = client.post(f"/api/projects/{target['id']}/runs", json={"prompt": "new"}).json()
    _wait_for(client, new["id"], {"succeeded"})
    options = FakeClient.instances[-1].options
    assert options.cwd == str(tmp_path) and options.add_dirs == []
