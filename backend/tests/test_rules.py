"""The user's rules (services/rules.py): levels, scope, the length cut, the agent tools and the API."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone

from mercury.models import Rule, RuleLevel
from mercury.services import rules as rule_store

T0 = datetime(2026, 12, 1, tzinfo=timezone.utc)


def _rule(id, text, level, project_id=1, why="", age=0):
    """age: days after T0 it was made and last changed."""
    when = T0 + timedelta(days=age)
    return Rule(id=id, text=text, why=why, level=RuleLevel(level), project_id=project_id, created_at=when, updated_at=when)


def _call(tools, name, **args):
    handler = next(t for t in tools if t.name == name).handler
    result = asyncio.run(handler(args))
    text = result["content"][0]["text"]
    return (text, True) if result.get("is_error") else (json.loads(text), False)


def _project(client, name="Demo"):
    return client.post("/api/projects", json={"name": name}).json()


def _scratch_id(client):
    return next(p["id"] for p in client.get("/api/projects").json() if p.get("scratch"))


# --------------------------------------------------------------------------- grouping and wording


def test_render_groups_by_level_with_matching_wording():
    text = rule_store.render(
        [
            _rule(1, "Prefer short commit messages.", "leaning", age=1),
            _rule(2, "Run the tests before finishing.", "usually", why="CI is slow.", age=2),
            _rule(3, "Never kill processes by name.", "always", project_id=None, age=3),
            _rule(4, "Never push to main.", "always", age=4),
        ],
        tools="mcp__mercury__",
    )
    always, usually, leaning = (text.index(h) for h in ("### Always", "### Usually", "### Leaning"))
    assert always < usually < leaning
    assert "stop and ask" in text[always:usually]
    assert "say so and why" in text[usually:leaning]
    assert "otherwise equal" in text[leaning:] and "never as a reason to go against" in text[leaning:]
    # The project's own rules come before app-wide ones at the same level, and each says its scope and id.
    assert text.index("Never push to main. (rule 4, this project)") < text.index(
        "Never kill processes by name. (rule 3, all projects)"
    )
    assert "- Run the tests before finishing. Why: CI is slow. (rule 2, this project)" in text
    assert "the project rule wins" in text and "mcp__mercury__update_rule" in text
    assert "cut for length" not in text


def test_render_leaves_out_empty_levels_and_tools_it_does_not_have():
    text = rule_store.render([_rule(1, "Use tabs.", "usually")])
    assert "### Usually" in text and "### Always" not in text and "### Leaning" not in text
    assert "update_rule" not in text
    assert rule_store.render([]) == ""


# --------------------------------------------------------------------------- the length cut


def _ids(fitted):
    return [r.id for r in fitted.rules]


def test_always_rules_are_never_cut():
    rules = [_rule(i, f"Always rule {i} " + "x" * 300, "always", why="y" * 200) for i in range(1, 6)]
    fitted = rule_store.fit(rules, budget=10)
    assert _ids(fitted) == [1, 2, 3, 4, 5] and not fitted.no_why and not fitted.dropped


def test_cut_order_leaning_why_then_leaning_then_usually_why_then_usually():
    why = "w" * 100
    rules = [
        _rule(1, "Usually old", "usually", why=why, age=1),
        _rule(2, "Usually new", "usually", why=why, age=5),
        _rule(3, "Leaning old", "leaning", why=why, age=2),
        _rule(4, "Leaning new", "leaning", why=why, age=6),
        _rule(5, "Always", "always", why=why, age=0),
    ]
    flex = [r for r in rules if r.level != RuleLevel.always]
    full = sum(len(rule_store.line(r)) + 1 for r in flex)

    assert not rule_store.fit(rules, budget=full).no_why  # fits: nothing cut

    # Just over: the oldest leaning rule loses its why, nothing else.
    f = rule_store.fit(rules, budget=full - 1)
    assert f.no_why == {3} and _ids(f) == [5, 1, 2, 3, 4]

    # Both leaning whys go, then the oldest leaning rule.
    no_leaning_why = full - 2 * len(" Why: " + why)
    f = rule_store.fit(rules, budget=no_leaning_why - 1)
    assert 3 not in _ids(f) and 4 in _ids(f) and f.dropped == {RuleLevel.leaning: 1} and f.no_why == {4}

    # Every leaning rule goes before a usually rule loses its why.
    usually_only = sum(len(rule_store.line(r)) + 1 for r in flex if r.level == RuleLevel.usually)
    f = rule_store.fit(rules, budget=usually_only)
    assert _ids(f) == [5, 1, 2] and not f.no_why and f.dropped == {RuleLevel.leaning: 2}
    f = rule_store.fit(rules, budget=usually_only - 1)
    assert _ids(f) == [5, 1, 2] and f.no_why == {1}

    # Then usually rules, oldest first. The always rule stays whatever happens.
    f = rule_store.fit(rules, budget=0)
    assert _ids(f) == [5] and f.dropped == {RuleLevel.leaning: 2, RuleLevel.usually: 2}

    text = rule_store.render(rules, tools="mcp__mercury__", budget=no_leaning_why - 1)
    assert "Leaning old" not in text and "Leaning new (rule 4" in text
    assert "1 leaning rule(s) left out; 1 shown without their why" in text and "list_rules shows them all" in text


# --------------------------------------------------------------------------- scope: what each run is told


def test_rules_reach_runs_by_scope_including_scratch_and_organizers(client):
    from mercury.models import Project, RunPurpose
    from mercury.services import organizer
    from mercury.services.agent_memory import docs_instructions, scratch_docs_instructions
    from mercury.db import get_engine
    from sqlmodel import Session

    a, b = _project(client, "Alpha"), _project(client, "Beta")
    scratch = _scratch_id(client)
    for body in (
        {"text": "Answer in English.", "level": "always", "project_id": None},
        {"text": "Alpha uses tabs.", "level": "usually", "project_id": a["id"]},
        {"text": "Scratch is throwaway.", "level": "leaning", "project_id": scratch},
    ):
        assert client.post("/api/rules", json=body).status_code == 201
    client.post(f"/api/projects/{a['id']}/docs", json={"title": "Old rules", "body": "Use pnpm.", "kind": "rules"})

    alpha = docs_instructions(a["id"])
    assert "Answer in English." in alpha and "Alpha uses tabs." in alpha and "Scratch is throwaway." not in alpha
    assert "Use pnpm." in alpha  # rules docs keep working next to rule items
    assert alpha.index("Alpha uses tabs.") < alpha.index("Use pnpm.")
    assert "mcp__mercury__add_rule" in alpha  # corrections are recorded as rule items

    beta = docs_instructions(b["id"])
    assert "Answer in English." in beta and "Alpha uses tabs." not in beta and "Use pnpm." not in beta

    sc = scratch_docs_instructions(scratch)
    assert "Answer in English." in sc and "Scratch is throwaway." in sc and "Alpha uses tabs." not in sc
    assert "add_rule" in sc

    with Session(get_engine()) as s:
        prompt = organizer.system_prompt(s.get(Project, a["id"]), RunPurpose.organize_docs)
    assert "Answer in English." in prompt and "Alpha uses tabs." in prompt and "update_rule" not in prompt


# --------------------------------------------------------------------------- agent tools


def test_rule_tools_add_list_update_delete(client):
    from mercury.services.mercury_tools import build_rule_tools

    p, other = _project(client), _project(client, "Other")
    foreign = client.post("/api/rules", json={"text": "Not yours.", "project_id": other["id"]}).json()
    tools = build_rule_tools(p["id"], run_id=None)

    assert _call(tools, "add_rule", text="  ", level="usually")[1]
    msg, err = _call(tools, "add_rule", text="Use tabs.", level="sometimes")
    assert err and "level must be one of" in msg
    msg, err = _call(tools, "add_rule", text="x" * 501, level="usually")
    assert err and "under 500" in msg

    tabs, err = _call(tools, "add_rule", text=" Use   tabs. ", why="House style.", level="usually")
    assert not err and tabs["text"] == "Use tabs." and tabs["scope"] == "project" and tabs["level"] == "usually"
    msg, err = _call(tools, "add_rule", text="use tabs.", level="always")
    assert err and f"Rule {tabs['id']} already" in msg
    wide, _ = _call(tools, "add_rule", text="Write dates as YYYY-MM-DD.", level="leaning", scope="everywhere")
    assert wide["scope"] == "everywhere"
    assert client.get("/api/rules").json()[0]["project_id"] is None  # app-wide

    listed, _ = _call(tools, "list_rules")
    assert [r["id"] for r in listed["rules"]] == [tabs["id"], wide["id"]]  # usually before leaning; never Other's
    assert [r["id"] for r in _call(tools, "list_rules", scope="everywhere")[0]["rules"]] == [wide["id"]]
    assert _call(tools, "list_rules", level="always")[0]["rules"] == []

    for name in ("update_rule", "delete_rule"):
        msg, err = _call(tools, name, rule_id=foreign["id"])
        assert err and "isn't one of this project's rules" in msg

    changed, err = _call(tools, "update_rule", rule_id=f"#{wide['id']}", level="usually", scope="project")
    assert not err and changed["level"] == "usually" and changed["scope"] == "project"
    assert _call(tools, "update_rule", rule_id=tabs["id"], text="")[1]
    assert _call(tools, "update_rule", rule_id=tabs["id"], scope="galaxy")[1]

    assert _call(tools, "delete_rule", rule_id=tabs["id"])[0] == {"deleted": tabs["id"], "text": "Use tabs."}
    assert [r["id"] for r in _call(tools, "list_rules")[0]["rules"]] == [wide["id"]]


def test_add_rule_records_the_session_it_came_from(client):
    from mercury.db import get_engine
    from mercury.models import AgentRun
    from mercury.services.mercury_tools import build_rule_tools
    from sqlmodel import Session

    p = _project(client)
    with Session(get_engine()) as s:
        run = AgentRun(project_id=p["id"], prompt="go")
        s.add(run)
        s.commit()
        run_id = run.id
    added, _ = _call(build_rule_tools(p["id"], run_id=run_id), "add_rule", text="Ask first.", level="always")
    assert added["session"] == run_id
    listed = client.get("/api/rules", params={"project_id": p["id"]}).json()[0]
    assert listed["source_run_id"] == run_id
    # The Settings' rules list links to the session: its project and title (the session's first prompt, from a follow-up too).
    assert listed["source_project_id"] == p["id"] and listed["source_title"] == "go"
    with Session(get_engine()) as s:
        follow = AgentRun(project_id=p["id"], prompt="more", parent_run_id=run_id)
        s.add(follow)
        s.commit()
        follow_id = follow.id
    _call(build_rule_tools(p["id"], run_id=follow_id), "add_rule", text="Keep it short.", level="usually")
    later = client.get("/api/rules", params={"project_id": p["id"]}).json()[1]
    assert later["source_run_id"] == follow_id and later["source_title"] == "go"


def test_work_runs_get_rule_tools_and_deleting_asks():
    from mercury.services.mercury_tools import PREAPPROVED_TOOL_NAMES, RULE_TOOLS

    assert RULE_TOOLS == {f"mcp__mercury__{n}" for n in ("list_rules", "add_rule", "update_rule", "delete_rule", "offer_rule")}
    assert "mcp__mercury__add_rule" in PREAPPROVED_TOOL_NAMES and "mcp__mercury__offer_rule" in PREAPPROVED_TOOL_NAMES
    assert "mcp__mercury__delete_rule" not in PREAPPROVED_TOOL_NAMES


# --------------------------------------------------------------------------- the API


def test_rules_api(client):
    p = _project(client)
    assert client.post("/api/rules", json={"text": "", "level": "usually"}).status_code == 422
    assert client.post("/api/rules", json={"text": "x", "level": "maybe"}).status_code == 422
    assert client.post("/api/rules", json={"text": "x", "project_id": 9999}).status_code == 422
    assert client.get("/api/rules", params={"project_id": 9999}).status_code == 404

    mine = client.post("/api/rules", json={"text": "Mine.", "why": "Because.", "project_id": p["id"]}).json()
    assert mine["level"] == "usually" and mine["why"] == "Because." and mine["source_run_id"] is None
    wide = client.post("/api/rules", json={"text": "Everyone's.", "level": "always"}).json()

    assert [r["id"] for r in client.get("/api/rules", params={"project_id": p["id"]}).json()] == [wide["id"], mine["id"]]
    assert [r["id"] for r in client.get("/api/rules").json()] == [wide["id"]]
    other = _project(client, "Other")
    theirs = client.post("/api/rules", json={"text": "Theirs.", "project_id": other["id"]}).json()
    everything = [r["id"] for r in client.get("/api/rules", params={"all": True}).json()]
    assert everything == [wide["id"], mine["id"], theirs["id"]]  # by level, then oldest first
    assert client.get(f"/api/rules/{mine['id']}").json()["text"] == "Mine."
    assert client.get("/api/rules/9999").status_code == 404
    assert client.get("/api/rules/length").status_code == 200  # not taken for a rule id

    r = client.patch(f"/api/rules/{mine['id']}", json={"level": "leaning"}).json()
    assert r["level"] == "leaning" and r["project_id"] == p["id"]  # scope kept when left out
    r = client.patch(f"/api/rules/{mine['id']}", json={"project_id": None}).json()
    assert r["project_id"] is None and r["updated_at"] >= mine["updated_at"]
    assert client.patch("/api/rules/9999", json={"text": "x"}).status_code == 404

    assert client.delete(f"/api/rules/{wide['id']}").status_code == 204
    assert client.delete(f"/api/rules/{wide['id']}").status_code == 404


def test_rules_length_warns_when_long_and_when_cut(client, monkeypatch):
    p = _project(client)
    empty = client.get("/api/rules/length", params={"project_id": p["id"]}).json()
    assert empty["rules"] == 0 and empty["total_chars"] == 0 and empty["status"] == "ok"
    assert client.get("/api/rules/length", params={"project_id": 9999}).status_code == 404

    client.post("/api/rules", json={"text": "Mine.", "project_id": p["id"]})
    client.post("/api/rules", json={"text": "Everyone's.", "level": "always"})
    client.post(f"/api/projects/{p['id']}/docs", json={"title": "Old rules", "body": "Use pnpm.", "kind": "rules"})
    got = client.get("/api/rules/length", params={"project_id": p["id"]}).json()
    assert got["rules"] == 2 and got["docs"] == 1 and got["docs_chars"] > 0
    assert got["always_chars"] > 0 and got["flex_chars"] > 0
    assert got["total_chars"] == got["chars"] + got["docs_chars"] and got["status"] == "ok"
    # Without a project: the app-wide rules alone.
    wide = client.get("/api/rules/length").json()
    assert wide["rules"] == 1 and wide["docs"] == 0 and wide["flex_chars"] == 0

    monkeypatch.setattr(rule_store, "LONG_CHARS", 10)
    assert client.get("/api/rules/length", params={"project_id": p["id"]}).json()["status"] == "long"
    monkeypatch.setattr(rule_store, "BUDGET_CHARS", 5)
    cut = client.get("/api/rules/length", params={"project_id": p["id"]}).json()
    assert cut["status"] == "cut" and cut["cut_rules"] == 1


def test_deleting_a_project_deletes_its_rules(client):
    p = _project(client)
    client.post("/api/rules", json={"text": "Mine.", "project_id": p["id"]})
    wide = client.post("/api/rules", json={"text": "Everyone's."}).json()
    assert client.delete(f"/api/projects/{p['id']}").status_code in (200, 204)
    assert [r["id"] for r in client.get("/api/rules").json()] == [wide["id"]]
    from mercury.db import get_engine
    from sqlmodel import Session, select

    with Session(get_engine()) as s:
        assert len(s.exec(select(Rule)).all()) == 1
