from __future__ import annotations

import asyncio
import json
from datetime import timedelta

from sqlalchemy import text
from sqlmodel import Session

from mercury import db
from mercury.models import Task, utcnow


def _project(client):
    r = client.post("/api/projects", json={"name": "Demo"})
    assert r.status_code == 201, r.text
    return r.json()


def _task(client, project_id, **body):
    r = client.post(f"/api/projects/{project_id}/tasks", json={"title": "T", **body})
    assert r.status_code == 201, r.text
    return r.json()


def _get(client, task):
    return client.get(f"/api/tasks/{task['id']}").json()


def _patch(client, task, **changes):
    r = client.patch(f"/api/tasks/{task['id']}", json=changes)
    assert r.status_code == 200, r.text
    return r.json()


def _finished_days_ago(task, days):
    with Session(db.get_engine()) as s:
        row = s.get(Task, task["id"])
        row.done_at = utcnow() - timedelta(days=days)
        s.add(row)
        s.commit()


def test_done_at_follows_the_status(client):
    p = _project(client)
    t = _task(client, p["id"])
    assert t["done_at"] is None and t["archived"] is False

    done = _patch(client, t, status="done")
    assert done["done_at"] and done["archived"] is False
    # Editing or reordering a done task doesn't restart its clock.
    edited = _patch(client, t, title="Renamed", status="done", position=9)
    assert edited["done_at"][:19] == done["done_at"][:19]

    reopened = _patch(client, t, status="todo")
    assert reopened["done_at"] is None
    assert _task(client, p["id"], status="done")["done_at"]


def test_old_done_tasks_are_archived(client):
    p = _project(client)
    old, recent, open_ = (_task(client, p["id"], status=s) for s in ("done", "done", "review"))
    _finished_days_ago(old, 8)
    _finished_days_ago(recent, 6)

    listed = client.get(f"/api/projects/{p['id']}/tasks").json()
    assert {t["id"]: t["archived"] for t in listed} == {old["id"]: True, recent["id"]: False, open_["id"]: False}
    assert _get(client, old)["archived"] is True
    # Renaming it leaves it archived; reopening brings it back, and finishing again starts over.
    assert _patch(client, old, title="Still old")["archived"] is True
    assert _patch(client, old, status="todo")["archived"] is False
    assert _patch(client, old, status="done")["archived"] is False


def test_threshold_is_a_setting(client):
    p = _project(client)
    t = _task(client, p["id"], status="done")
    _finished_days_ago(t, 20)

    for days, archived in ((30, False), (14, True), (0, False), (1, True)):
        r = client.patch("/api/preferences", json={"archive_done_tasks_after_days": days})
        assert r.status_code == 200, r.text
        assert _get(client, t)["archived"] is archived, days
    assert client.patch("/api/preferences", json={"archive_done_tasks_after_days": -1}).status_code == 422


def test_agents_finishing_a_task_start_its_clock(client):
    from mercury.services.mercury_tools import build_task_tools

    p = _project(client)
    t = _task(client, p["id"])
    tools = {tool.name: tool.handler for tool in build_task_tools(p["id"])}
    asyncio.run(tools["update_task"]({"task_id": t["number"], "status": "done"}))
    assert _get(client, t)["done_at"]

    created = asyncio.run(tools["create_task"]({"title": "Already finished", "status": "done"}))
    assert not created.get("is_error")
    listed = client.get(f"/api/projects/{p['id']}/tasks").json()
    assert all(x["done_at"] for x in listed)

    # Archived tasks are still there for an agent that asks for done ones.
    _finished_days_ago(t, 100)
    result = asyncio.run(tools["list_tasks"]({"include_done": True}))
    assert len(json.loads(result["content"][0]["text"])) == 2


def test_existing_done_tasks_are_dated_from_their_last_edit(client):
    p = _project(client)
    done = _task(client, p["id"], status="done")
    open_ = _task(client, p["id"])
    engine = db.get_engine()
    with engine.begin() as conn:  # back to a database from before done_at
        conn.execute(text("ALTER TABLE task DROP COLUMN done_at"))
        conn.execute(text("UPDATE task SET updated_at = '2020-01-02 03:04:05.000000'"))

    db.init_db()

    migrated = _get(client, done)
    assert migrated["done_at"].startswith("2020-01-02T03:04:05") and migrated["archived"] is True
    assert _get(client, open_)["done_at"] is None

    # An older Mercury on the same database moves tasks without touching done_at; the next start fixes them.
    with engine.begin() as conn:
        conn.execute(text("UPDATE task SET status = 'todo' WHERE id = :id"), {"id": done["id"]})
        conn.execute(text("UPDATE task SET status = 'done' WHERE id = :id"), {"id": open_["id"]})
    db.init_db()
    assert _get(client, done)["done_at"] is None
    assert _get(client, open_)["done_at"].startswith("2020-01-02T03:04:05")
