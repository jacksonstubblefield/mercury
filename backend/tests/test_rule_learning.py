"""The rule learning setting (MER-75): Off / Learn quietly / Learn and ask. Fake Claude clients only."""

from __future__ import annotations

import pytest
from sqlmodel import Session

from mercury.db import get_engine
from mercury.services import preferences
from mercury.services import rule_suggestions as rs
from mercury.services import session_summaries
from test_agent_runs import _setup, _wait_for
from test_asking import _call, _run
from test_rule_suggestions import _session
from test_session_summaries import FakeSummaryClient, _factory, _reset, _wait_for_summary


def _learning(client, value):
    r = client.patch("/api/preferences", json={"rule_learning": value})
    assert r.status_code == 200, r.text


def test_learning_is_on_by_default_and_only_the_user_can_change_it(client):
    assert client.get("/api/preferences").json()["rule_learning"] == "ask"
    with pytest.raises(preferences.SettingsError, match="Only the user"):
        preferences.apply_changes({"rule_learning": "ask"}, by_agent=True)
    _learning(client, "off")
    assert preferences.rule_learning() == "off"
    assert client.patch("/api/preferences", json={"rule_learning": "sometimes"}).status_code == 422
    (entry,) = [e for e in preferences.describe() if e["key"] == "rule_learning"]
    assert entry["allowed_values"] == ["off", "quiet", "ask"] and entry["agent_can_change"] is False


def test_turned_off_a_finished_session_suggests_nothing(make_client, tmp_path, monkeypatch):
    _reset(monkeypatch)
    monkeypatch.setattr(FakeSummaryClient, "reply", FakeSummaryClient.reply + "\nRule (leaning, this project): Be brief.")
    client = make_client(_factory)
    _learning(client, "off")
    p, t = _setup(client, tmp_path)
    run_id = client.post(f"/api/projects/{p['id']}/runs", json={"prompt": "list files", "task_id": t["id"]}).json()["id"]
    _wait_for(client, run_id, {"succeeded"})
    _wait_for_summary(client, run_id)  # the summary itself is still written
    call = FakeSummaryClient.calls[-1]
    assert "Rule (<level>, <scope>)" not in call.options.system_prompt and "Known rules" not in call.prompt
    assert client.get("/api/rules/suggestions?all=true").json() == []


def test_learning_quietly_still_suggests(make_client, tmp_path, monkeypatch):
    _reset(monkeypatch)
    monkeypatch.setattr(FakeSummaryClient, "reply", FakeSummaryClient.reply + "\nRule (leaning, this project): Be brief.")
    client = make_client(_factory)
    _learning(client, "quiet")
    p, t = _setup(client, tmp_path)
    run_id = client.post(f"/api/projects/{p['id']}/runs", json={"prompt": "list files", "task_id": t["id"]}).json()["id"]
    _wait_for(client, run_id, {"succeeded"})
    _wait_for_summary(client, run_id)
    (sug,) = client.get(f"/api/rules/suggestions?project_id={p['id']}").json()
    assert sug["text"] == "Be brief."


def test_turned_off_waiting_suggestions_leave_the_overview_but_stay_in_settings(client):
    pid = client.post("/api/projects", json={"name": "Demo"}).json()["id"]
    with Session(get_engine()) as s:
        (sug,) = rs.record(s, pid, _session(s, pid), ["Rule (leaning, this project): Keep replies short."])
        sid = sug.id
    _learning(client, "off")
    assert client.get(f"/api/rules/suggestions?project_id={pid}").json() == []
    assert [g["id"] for g in client.get("/api/rules/suggestions?all=true").json()] == [sid]
    _learning(client, "quiet")
    assert [g["id"] for g in client.get(f"/api/rules/suggestions?project_id={pid}").json()] == [sid]


@pytest.mark.parametrize("learning", ["off", "quiet"])
def test_no_setup_questions_or_offers_unless_mercury_may_ask(client, learning):
    from mercury.services.mercury_tools import build_rule_tools

    p = client.post("/api/projects", json={"name": "Code"}).json()
    assert client.get(f"/api/rules/setup/{p['id']}").json() != []
    _learning(client, learning)
    assert client.get(f"/api/rules/setup/{p['id']}").json() == []
    assert client.get("/api/rules/setup/9999").status_code == 404

    msg, err = _call(build_rule_tools(p["id"], run_id=_run(p["id"])), "offer_rule", text="Leave changes uncommitted.")
    assert err and "don't offer" in msg
    assert client.get("/api/rules/suggestions?all=true").json() == []
    # Rules the user already has still apply, and agents can still add one when asked.
    added, err = _call(build_rule_tools(p["id"], run_id=_run(p["id"])), "add_rule", text="Use pnpm.", level="usually", scope="project")
    assert not err


def test_run_instructions_follow_the_setting(client):
    from mercury.services.agent_memory import docs_instructions, scratch_docs_instructions

    p = client.post("/api/projects", json={"name": "Code"}).json()
    scratch = next(x for x in client.get("/api/projects").json() if x.get("scratch"))

    def texts():
        return docs_instructions(p["id"]), scratch_docs_instructions(scratch["id"])

    for text in texts():  # ask
        assert "offer_rule" in text and "mcp__mercury__add_rule" in text
    _learning(client, "quiet")
    for text in texts():
        assert "offer_rule" not in text and "mcp__mercury__add_rule" in text and "turned off" not in text
    _learning(client, "off")
    for text in texts():
        assert "offer_rule" not in text and "turned off rule learning" in text and "mcp__mercury__add_rule" in text
