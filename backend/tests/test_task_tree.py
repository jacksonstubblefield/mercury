"""Subtasks (MER-22): Task.parent_id, kept sound by services/task_tree.py."""

from __future__ import annotations

import asyncio
import json


def _project(client, name="Demo"):
    r = client.post("/api/projects", json={"name": name})
    assert r.status_code == 201, r.text
    return r.json()


def _task(client, project_id, title="T", **body):
    r = client.post(f"/api/projects/{project_id}/tasks", json={"title": title, **body})
    assert r.status_code == 201, r.text
    return r.json()


def _get(client, task):
    return client.get(f"/api/tasks/{task['id']}").json()


def _call(tools, name, **args):
    handler = next(t for t in tools if t.name == name).handler
    result = asyncio.run(handler(args))
    text = result["content"][0]["text"]
    return (text, True) if result.get("is_error") else (json.loads(text), False)


def test_subtasks_nest_and_can_move(make_client):
    client = make_client()
    p = _project(client)
    top = _task(client, p["id"], "Top")
    sub = _task(client, p["id"], "Sub", parent_id=top["id"])
    subsub = _task(client, p["id"], "Sub-sub", parent_id=sub["id"])
    assert top["parent_id"] is None and sub["parent_id"] == top["id"] and subsub["parent_id"] == sub["id"]

    r = client.patch(f"/api/tasks/{subsub['id']}", json={"parent_id": top["id"]})
    assert r.status_code == 200 and r.json()["parent_id"] == top["id"]
    r = client.patch(f"/api/tasks/{subsub['id']}", json={"parent_id": None})
    assert r.status_code == 200 and r.json()["parent_id"] is None
    # Leaving parent_id out doesn't touch it.
    r = client.patch(f"/api/tasks/{sub['id']}", json={"title": "Renamed"})
    assert r.json()["parent_id"] == top["id"]


def test_parents_that_would_break_the_tree_are_refused(make_client):
    client = make_client()
    p, other = _project(client), _project(client, "Other")
    a = _task(client, p["id"], "A")
    b = _task(client, p["id"], "B", parent_id=a["id"])
    c = _task(client, p["id"], "C", parent_id=b["id"])
    elsewhere = _task(client, other["id"], "X")

    for task, parent in [(a, a), (a, b), (a, c), (b, elsewhere)]:
        r = client.patch(f"/api/tasks/{task['id']}", json={"parent_id": parent["id"]})
        assert r.status_code == 400, (task["title"], parent["title"], r.text)
    assert client.post(f"/api/projects/{p['id']}/tasks", json={"title": "Y", "parent_id": elsewhere["id"]}).status_code == 400
    assert client.post(f"/api/projects/{p['id']}/tasks", json={"title": "Y", "parent_id": 9999}).status_code == 400
    assert _get(client, a)["parent_id"] is None and _get(client, b)["parent_id"] == a["id"]


def test_deleting_a_task_lifts_its_subtasks_a_level(make_client):
    client = make_client()
    p = _project(client)
    a = _task(client, p["id"], "A")
    b = _task(client, p["id"], "B", parent_id=a["id"])
    c1 = _task(client, p["id"], "C1", parent_id=b["id"])
    c2 = _task(client, p["id"], "C2", parent_id=b["id"])
    d = _task(client, p["id"], "D", parent_id=c1["id"])

    assert client.delete(f"/api/tasks/{b['id']}").status_code == 204
    assert _get(client, c1)["parent_id"] == a["id"] and _get(client, c2)["parent_id"] == a["id"]
    assert _get(client, d)["parent_id"] == c1["id"]

    assert client.delete(f"/api/tasks/{a['id']}").status_code == 204
    assert _get(client, c1)["parent_id"] is None and _get(client, c2)["parent_id"] is None


def test_agent_tools_create_list_and_move_subtasks(make_client):
    from mercury.services.mercury_tools import build_task_tools

    client = make_client()
    p = _project(client)
    key = p["key"]
    tools = build_task_tools(p["id"])
    top, err = _call(tools, "create_task", title="Top")
    assert not err
    sub, err = _call(tools, "create_task", title="Sub", parent_id=top["id"])
    assert not err and sub["parent"] == top["id"]
    subsub, err = _call(tools, "create_task", title="Sub-sub", parent_id=sub["id"])
    assert not err and subsub["parent"] == sub["id"]

    listed = {t["id"]: t for t in _call(tools, "list_tasks")[0]}
    assert listed[top["id"]]["subtasks"] == 1 and "parent" not in listed[top["id"]]
    assert listed[sub["id"]] == {**listed[sub["id"]], "parent": top["id"], "subtasks": 1}

    text, err = _call(tools, "update_task", task_id=top["id"], parent_id=subsub["id"])
    assert err and "own subtasks" in text
    text, err = _call(tools, "create_task", title="Lost", parent_id=f"{key}-999")
    assert err and "isn't in this project" in text
    moved, err = _call(tools, "update_task", task_id=subsub["id"], parent_id="")
    assert not err and "parent" not in moved
    moved, err = _call(tools, "update_task", task_id=subsub["id"], parent_id=top["id"].split("-")[1])
    assert not err and moved["parent"] == top["id"]
    unchanged, _ = _call(tools, "update_task", task_id=sub["id"], title="Renamed")
    assert unchanged["parent"] == top["id"]


def test_merging_hands_subtasks_to_the_kept_task_without_loops(make_client):
    from mercury.services.mercury_tools import build_organizer_task_tools, build_task_tools

    client = make_client()
    p = _project(client)
    tools = build_task_tools(p["id"])
    organizer = build_organizer_task_tools(p["id"])

    def make(title, parent=None):
        task, err = _call(tools, "create_task", title=title, **({"parent_id": parent["id"]} if parent else {}))
        assert not err
        return task

    root = make("Root")
    m = make("Merged away", root)
    a = make("A", m)  # an ancestor of keep, under the merged task
    keep = make("Keep", a)
    other = make("Other child of M", m)
    m_child_of_keep = make("Merged too", keep)
    grandchild = make("Grandchild", m_child_of_keep)

    result, err = _call(organizer, "merge_tasks", keep_id=keep["id"], merge_ids=[m["id"], m_child_of_keep["id"]])
    assert not err, result
    listed = {t["id"]: t for t in _call(tools, "list_tasks")[0]}
    assert m["id"] not in listed and m_child_of_keep["id"] not in listed
    assert listed[a["id"]].get("parent") == root["id"]  # lifted past the merged task, not under keep
    assert listed[keep["id"]].get("parent") == a["id"]
    assert listed[other["id"]].get("parent") == keep["id"]
    assert listed[grandchild["id"]].get("parent") == keep["id"]


def test_agent_prompt_mentions_parent_and_subtasks(make_client):
    from mercury.models import Project, Task, TaskStatus
    from mercury.services.agent_runner import build_system_append

    project = Project(id=None, name="Demo", key="DEM")
    task = Task(project_id=1, number=7, title="Fix it")
    parent = Task(project_id=1, number=2, title="Big thing")
    subs = [Task(project_id=1, number=8, title="Part one", status=TaskStatus.done)]
    text = build_system_append(project, task, parent, subs)
    assert "It is a subtask of DEM-2: Big thing" in text
    assert "- DEM-8 [done]: Part one" in text
    plain = build_system_append(project, task)
    assert "It is a subtask of" not in plain and "It has subtasks" not in plain
    assert "create it as a subtask with parent_id" in plain  # agents are nudged to keep related work connected

