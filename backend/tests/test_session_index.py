"""Finding past sessions (services/session_index.py) and the search_sessions / read_session tools."""

from __future__ import annotations

import asyncio
import json

import pytest
from sqlmodel import Session

from mercury.db import get_engine
from mercury.models import AgentEvent, AgentRun
from mercury.services import embeddings, mercury_tools, session_index

from test_docs import FakeEmbedder


def _project(client, name="Trailmix", key="TRL", **fields):
    return client.post("/api/projects", json={"name": name, "key": key if name == "Trailmix" else None, **fields}).json()


def _run(project_id: int, **fields) -> int:
    with Session(get_engine()) as s:
        run = AgentRun(**{"project_id": project_id, "prompt": "hi", "status": "succeeded", "result": "Done.", **fields})
        s.add(run)
        s.commit()
        return run.id


def _say(run_id: int, *texts: str) -> None:
    with Session(get_engine()) as s:
        for seq, text in enumerate(texts):
            s.add(AgentEvent(run_id=run_id, seq=seq, kind="text", payload=json.dumps({"text": text, "parent_tool_use_id": None})))
        s.commit()


def _tools(project_id: int, run_id: int | None = None) -> dict:
    return {t.name: t.handler for t in mercury_tools.build_session_tools(project_id, run_id)}


def _call(handler, **args):
    result = asyncio.run(handler(args))
    text = result["content"][0]["text"]
    if result.get("is_error"):
        return text
    try:
        return json.loads(text)
    except ValueError:
        return text


@pytest.fixture
def project(client):
    return _project(client)


def test_search_matches_summaries_and_returns_no_transcript(client, project):
    pid = project["id"]
    task = client.post(f"/api/projects/{pid}/tasks", json={"title": "Attach files to tasks"}).json()
    attach = _run(
        pid,
        prompt="Complete task TRL-1",
        task_id=task["id"],
        summary="Files attach by path now.",
        agent_summary="Did: Added path-only attachments.\nDidn't work: Copying files into storage; the user rejected it.",
    )
    _say(attach, "SECRET transcript text about storage")
    _run(pid, prompt="Make the gauge a ring", agent_summary="Did: Turned the usage gauge into a ring.")
    _run(pid, prompt="Fix the crash on login")  # no summary yet

    found = _call(_tools(pid)["search_sessions"], query="copying attachments into storage")["sessions"]
    assert found[0]["session"] == attach
    assert found[0]["task"] == "TRL-1"
    assert found[0]["summary"].startswith("Did: Added path-only attachments.")
    assert set(found[0]) <= {"session", "date", "task", "opening", "summary", "status", "messages"}
    assert "SECRET" not in json.dumps(found)

    # Sessions without a summary still match on their opening message.
    (crash,) = _call(_tools(pid)["search_sessions"], query="login crashes")["sessions"]
    assert crash["opening"] == "Fix the crash on login" and crash["summary"] is None

    nothing = _call(_tools(pid)["search_sessions"], query="kangaroo")
    assert nothing["sessions"] == [] and "search_docs" in nothing["note"]


def test_search_lists_latest_filters_by_task_and_skips_its_own_session(client, project):
    pid = project["id"]
    task = client.post(f"/api/projects/{pid}/tasks", json={"title": "Ring"}).json()
    first = _run(pid, prompt="one", task_id=task["id"], summary="First.")
    follow = _run(pid, prompt="two", parent_run_id=first, summary="First and second.")
    other = _run(pid, prompt="three")
    mine = _run(pid, prompt="this one", status="running", result=None)
    _run(_project(client, "Elsewhere")["id"], prompt="not this project")
    _run(pid, prompt="organizing", purpose="organize_board")

    listed = _call(_tools(pid, mine)["search_sessions"])["sessions"]
    assert [s["session"] for s in listed] == [other, first]  # newest activity first; a conversation is one entry
    assert listed[1]["summary"] == "First and second." and listed[1]["messages"] == 2

    (on_task,) = _call(_tools(pid, mine)["search_sessions"], task="TRL-1")["sessions"]
    assert on_task["session"] == first
    assert "isn't in this project" in _call(_tools(pid)["search_sessions"], task="TRL-99")

    # Searching from a follow-up leaves out the whole conversation it belongs to.
    assert first not in [s["session"] for s in _call(_tools(pid, follow)["search_sessions"])["sessions"]]


def test_search_matches_meaning_with_the_embedder(client, project):
    pid = project["id"]
    auto = _run(pid, prompt="automobile")
    _run(pid, prompt="kitten")
    fake = FakeEmbedder()
    embeddings.set_embedder(fake)
    try:
        found = session_index.search(Session(get_engine()), pid, "car")
        assert [f["session"] for f in found] == [auto]  # no shared word, same meaning
        before = fake.passages
        session_index.search(Session(get_engine()), pid, "truck")
        assert fake.passages == before  # summaries are embedded once
    finally:
        embeddings.set_embedder(None)
        session_index._vectors.clear()


def test_read_session_is_capped_and_jumps_to_the_match(client, project, monkeypatch):
    pid = project["id"]
    run = _run(pid, prompt="Start the trail map")
    filler = ["x " * 800 + f"step {i}" for i in range(12)]  # ~1.6k each, ~20k in all
    _say(run, *filler[:6], "We tried the tile server first but it needed an API key.", *filler[6:])
    read = _tools(pid)["read_session"]

    text = _call(read, session=run, query="tile server API key")
    assert "tried the tile server" in text
    assert "best matches" in text and len(text) < session_index.READ_CHARS + 500
    assert "earlier message(s) cut" in text and "later message(s) cut" in text

    end = _call(read, session=run)
    assert "step 11" in end and "Start the trail map" not in end and "pass query" in end
    start = _call(read, session=run, start=True)
    assert "Start the trail map" in start and "step 11" not in start
    missed = _call(read, session=run, query="kangaroo")
    assert 'Nothing matched "kangaroo"' in missed

    organizer = _run(pid, purpose="organize_docs")
    assert "isn't one of this project's sessions" in _call(read, session=organizer)
    elsewhere = _run(_project(client, "Elsewhere")["id"])
    assert "isn't one of this project's sessions" in _call(read, session=elsewhere)


def test_short_sessions_are_read_whole(client, project):
    pid = project["id"]
    task = client.post(f"/api/projects/{pid}/tasks", json={"title": "Ring"}).json()
    run = _run(pid, prompt="Make it a ring", task_id=task["id"])
    _say(run, "Made it a ring.")
    text = _call(_tools(pid)["read_session"], session=run, query="ring")
    assert text.startswith(f"Session {run} on TRL-1, ")
    assert "Make it a ring" in text and "Made it a ring." in text and "cut" not in text
