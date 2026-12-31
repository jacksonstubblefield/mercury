"""Asking a little (MER-74): the optional questions when a project is created, and an agent's "Remember this?"."""

from __future__ import annotations

import asyncio
import json

from sqlmodel import Session

from mercury.db import get_engine
from mercury.models import AgentRun


def _call(tools, name, **args):
    handler = next(t for t in tools if t.name == name).handler
    result = asyncio.run(handler(args))
    text = result["content"][0]["text"]
    return (text, True) if result.get("is_error") else (json.loads(text), False)


def _run(project_id, prompt="go"):
    with Session(get_engine()) as s:
        run = AgentRun(project_id=project_id, prompt=prompt)
        s.add(run)
        s.commit()
        return run.id


# --------------------------------------------------------------------------- setup questions


def test_code_and_personal_projects_get_different_questions(client):
    code = client.post("/api/projects", json={"name": "Code"}).json()
    life = client.post("/api/projects", json={"name": "Life", "kind": "personal"}).json()
    code_qs = client.get(f"/api/rules/setup/{code['id']}").json()
    life_qs = client.get(f"/api/rules/setup/{life['id']}").json()
    assert [q["id"] for q in code_qs] == ["tests", "commit", "ask"]
    assert [q["id"] for q in life_qs] == ["ask", "length", "board"]
    assert all(2 <= len(q["choices"]) <= 3 and all(c["rule"] for c in q["choices"]) for q in code_qs + life_qs)
    scratch = next(p for p in client.get("/api/projects").json() if p.get("scratch"))
    assert client.get(f"/api/rules/setup/{scratch['id']}").json() == []
    assert client.get("/api/rules/setup/9999").status_code == 404


def test_answers_become_usually_rules_and_skipped_ones_do_not(client):
    p = client.post("/api/projects", json={"name": "Code"}).json()
    made = client.post(
        f"/api/rules/setup/{p['id']}",
        json={"answers": {"tests": "always", "commit": None, "ask": "nonsense", "bogus": "x"}},
    ).json()
    assert [r["text"] for r in made] == ["Run the tests before saying the work is done."]
    assert made[0]["level"] == "usually" and made[0]["project_id"] == p["id"]
    # Answered questions aren't asked again; the rest still are.
    assert [q["id"] for q in client.get(f"/api/rules/setup/{p['id']}").json()] == ["commit", "ask"]
    # Answering the same again doesn't make a duplicate.
    assert client.post(f"/api/rules/setup/{p['id']}", json={"answers": {"tests": "always"}}).json() == []


def test_answers_kept_for_every_project_skip_those_questions_next_time(client):
    first = client.post("/api/projects", json={"name": "One"}).json()
    made = client.post(
        f"/api/rules/setup/{first['id']}", json={"answers": {"ask": "big", "commit": "leave"}, "everywhere": True}
    ).json()
    assert len(made) == 2 and all(r["project_id"] is None for r in made)
    # A later project, of either kind, isn't asked those again.
    code = client.post("/api/projects", json={"name": "Two"}).json()
    life = client.post("/api/projects", json={"name": "Three", "kind": "personal"}).json()
    assert [q["id"] for q in client.get(f"/api/rules/setup/{code['id']}").json()] == ["tests"]
    assert [q["id"] for q in client.get(f"/api/rules/setup/{life['id']}").json()] == ["length", "board"]


# --------------------------------------------------------------------------- "Remember this?"


def test_offer_rule_makes_a_suggestion_not_a_rule_and_only_once_per_run(client):
    from mercury.services.mercury_tools import build_rule_tools

    p = client.post("/api/projects", json={"name": "Code"}).json()
    run_id = _run(p["id"])
    tools = build_rule_tools(p["id"], run_id=run_id)
    offered, err = _call(tools, "offer_rule", text="Leave changes uncommitted.", why="They said so.", scope="project")
    assert not err and offered["level"] == "usually" and offered["scope"] == "project"
    assert client.get("/api/rules", params={"project_id": p["id"]}).json() == []  # not a rule yet

    sug = client.get(f"/api/rules/suggestions/{offered['suggestion']}").json()
    assert sug["status"] == "pending" and sug["text"] == "Leave changes uncommitted." and sug["source_run_id"] == run_id
    # It waits on the project's Overview too, like the suggestions from summaries.
    assert [g["id"] for g in client.get("/api/rules/suggestions", params={"project_id": p["id"]}).json()] == [sug["id"]]

    again, err = _call(tools, "offer_rule", text="Use pnpm, not npm.")
    assert err and "once per run" in again

    # Accepting from the card makes it a rule, and the card can show that.
    rule = client.post(f"/api/rules/suggestions/{sug['id']}/accept", json={"level": "always"}).json()
    assert rule["level"] == "always" and rule["source_run_id"] == run_id
    after = client.get(f"/api/rules/suggestions/{sug['id']}").json()
    assert after["status"] == "accepted" and after["rule"]["id"] == rule["id"]


def test_offer_rule_refuses_what_is_known_or_was_turned_down(client):
    from mercury.services.mercury_tools import build_rule_tools

    p = client.post("/api/projects", json={"name": "Code"}).json()
    client.post("/api/rules", json={"text": "Run the tests before finishing.", "project_id": p["id"]})
    msg, err = _call(build_rule_tools(p["id"], run_id=_run(p["id"])), "offer_rule", text="Run the tests before finishing")
    assert err and "already covers" in msg

    offered, _ = _call(build_rule_tools(p["id"], run_id=_run(p["id"])), "offer_rule", text="Commit with short messages.")
    msg, err = _call(build_rule_tools(p["id"], run_id=_run(p["id"])), "offer_rule", text="Commit with short messages")
    assert err and "already waiting" in msg
    client.post(f"/api/rules/suggestions/{offered['suggestion']}/dismiss")
    msg, err = _call(build_rule_tools(p["id"], run_id=_run(p["id"])), "offer_rule", text="Commit with short messages.")
    assert err and "said no" in msg

    msg, err = _call(build_rule_tools(p["id"], run_id=_run(p["id"])), "offer_rule", text="  ")
    assert err


def test_run_instructions_tell_agents_when_to_offer(client):
    from mercury.services.agent_memory import docs_instructions, scratch_docs_instructions

    p = client.post("/api/projects", json={"name": "Code"}).json()
    scratch = next(x for x in client.get("/api/projects").json() if x.get("scratch"))
    for text in (docs_instructions(p["id"]), scratch_docs_instructions(scratch["id"])):
        assert "mcp__mercury__offer_rule" in text and "At most once per run" in text
