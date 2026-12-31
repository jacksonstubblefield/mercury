"""Rules Mercury noticed in sessions (services/rule_suggestions.py, MER-73): reading the summary's Rule lines,
matching them with known rules and suggestions, and the accept/dismiss API. Fake Claude clients only."""

from __future__ import annotations

import json

from sqlmodel import Session

from mercury.models import AgentEvent, AgentRun, Rule, RuleLevel, RuleSuggestion, RunStatus, SuggestionKind
from mercury.services import rule_suggestions as rs
from mercury.services import rules as rule_store
from mercury.services import session_summaries
from test_agent_runs import _setup, _wait_for
from test_session_summaries import FakeSummaryClient, _factory, _reset, _wait_for_summary


def _engine():
    from mercury.db import get_engine

    return get_engine()


def _project(client, name="Demo"):
    return client.post("/api/projects", json={"name": name}).json()["id"]


def _session(s: Session, project_id: int, n: int = 1) -> list[AgentRun]:
    """A finished session of n runs (a first run and its follow-ups), oldest first."""
    runs: list[AgentRun] = []
    for i in range(n):
        run = AgentRun(
            project_id=project_id,
            prompt=f"ask {i}",
            parent_run_id=runs[-1].id if runs else None,
            status=RunStatus.succeeded,
            result="Done.",
        )
        s.add(run)
        s.commit()
        s.refresh(run)
        runs.append(run)
    return runs


def _pending(s, project_id):
    return rs.pending(s, project_id)


# --------------------------------------------------------------------------- reading the reply


def test_parse_reads_level_scope_references_and_why():
    c = rs.parse("Rule (always, everywhere): Never kill processes by name. Why: it closed Mercury mid-run.")
    assert (c.text, c.why, c.level, c.everywhere) == (
        "Never kill processes by name.",
        "it closed Mercury mid-run.",
        RuleLevel.always,
        True,
    )
    c = rs.parse("- **Rule (leaning, this project, adds to rule 12)**: Keep README bullets to one line and casual.")
    assert (c.level, c.everywhere, c.rule_id, c.adds, c.why) == (RuleLevel.leaning, False, 12, True, "")
    c = rs.parse("Rule (leaning, all projects, same as suggestion 4): Ask before big refactors.")
    assert (c.suggestion_id, c.rule_id, c.everywhere) == (4, None, True)
    # Usually is never suggested straight away: only for a leaning that keeps coming up.
    assert rs.parse("Rule (usually, this project): Run the tests.").level == RuleLevel.leaning
    assert rs.parse("Rule (leaning, this project): None.") is None
    assert rs.parse("Did: something") is None


def test_summary_parse_keeps_rule_lines_out_of_the_card_and_entry():
    reply = (
        "Card: Fixed the README.\n"
        "Did: Shortened the README.\n"
        "Left: Not committed.\n"
        "Rule (leaning, this project): Keep the README short and casual,\n"
        "in the first person. Why: the user said \"I'm not that verbose\".\n"
        "Rule (always, everywhere): Never push without asking."
    )
    card, agent = session_summaries.parse(reply)
    assert card == "Fixed the README."
    assert agent == "Did: Shortened the README.\nLeft: Not committed."
    lines = session_summaries.rule_lines(reply)
    assert len(lines) == 2
    assert rs.parse(lines[0]).text == "Keep the README short and casual, in the first person."


def test_similar_catches_rewordings_not_different_rules():
    assert rs.similar("Run the tests before finishing.", "Always run tests before you finish")
    assert not rs.similar("Run the tests before finishing.", "Keep commit messages short.")


# --------------------------------------------------------------------------- recording


def test_a_new_rule_becomes_a_suggestion_not_a_rule(client):
    pid = _project(client)
    with Session(_engine()) as s:
        runs = _session(s, pid)
        made = rs.record(s, pid, runs, ["Rule (always, everywhere): Never push to main. Why: it broke CI."])
        assert len(made) == 1 and made[0].kind == SuggestionKind.add
        assert made[0].level == RuleLevel.always and made[0].everywhere
        assert rule_store.for_project(s, pid) == []
        assert "suggestion" in rs.known_section(s, pid) and "Never push to main." in rs.known_section(s, pid)


def test_a_known_rule_is_a_sighting_and_a_keeps_coming_up_leaning_is_suggested_for_usually(client):
    pid = _project(client)
    with Session(_engine()) as s:
        rule = rule_store.create(s, "Prefer short commit messages.", level="leaning", project_id=pid)
        for i in range(rs.RAISE_AFTER - 1):
            rs.record(s, pid, _session(s, pid), [f"Rule (leaning, this project, same as rule {rule.id}): Short commits."])
            if i == 0:
                assert _pending(s, pid) == []  # once isn't "keeps coming up"
        s.refresh(rule)
        assert len(rule.seen_in) == rs.RAISE_AFTER - 1
        # A third session, matched only by wording this time.
        rs.record(s, pid, _session(s, pid), ["Rule (leaning, this project): Prefer short commit messages"])
        (sug,) = _pending(s, pid)
        assert (sug.kind, sug.rule_id, sug.level) == (SuggestionKind.promote, rule.id, RuleLevel.usually)
        s.refresh(rule)
        assert rule.level == RuleLevel.leaning  # nothing moves up on its own


def test_follow_ups_of_one_session_count_once(client):
    pid = _project(client)
    with Session(_engine()) as s:
        rule = rule_store.create(s, "Prefer short commit messages.", level="leaning", project_id=pid)
        runs = _session(s, pid, 3)
        for n in range(1, 4):  # each follow-up's summary covers the whole session again
            rs.record(s, pid, runs[:n], [f"Rule (leaning, this project, same as rule {rule.id}): Short commits."])
        s.refresh(rule)
        assert rule.seen_in == [runs[0].id]
        assert _pending(s, pid) == []


def test_a_rule_an_agent_recorded_in_the_same_session_is_not_a_sighting(client):
    pid = _project(client)
    with Session(_engine()) as s:
        runs = _session(s, pid)
        rule = rule_store.create(s, "Never kill processes by name.", level="usually", project_id=pid, source_run_id=runs[0].id)
        rs.record(s, pid, runs, ["Rule (always, everywhere): Never kill processes by name."])
        s.refresh(rule)
        assert rule.seen_in == [] and _pending(s, pid) == []


def test_an_always_correction_of_a_softer_rule_suggests_always(client):
    pid = _project(client)
    with Session(_engine()) as s:
        rule = rule_store.create(s, "Ask before deleting files.", level="usually", project_id=pid)
        rs.record(s, pid, _session(s, pid), [f"Rule (always, this project, same as rule {rule.id}): Never delete files without asking."])
        (sug,) = _pending(s, pid)
        assert (sug.kind, sug.level) == (SuggestionKind.promote, RuleLevel.always)


def test_adds_to_a_rule_suggests_a_merge_not_a_near_duplicate(client):
    pid = _project(client)
    with Session(_engine()) as s:
        rule = rule_store.create(s, "Keep the README short.", level="usually", project_id=pid)
        rs.record(
            s, pid, _session(s, pid), [f"Rule (leaning, this project, adds to rule {rule.id}): Keep the README short, with one line per feature."]
        )
        (sug,) = _pending(s, pid)
        assert (sug.kind, sug.rule_id, sug.level) == (SuggestionKind.merge, rule.id, RuleLevel.usually)
        assert sug.text == "Keep the README short, with one line per feature."
        r = rs.accept(s, sug, rs.RuleSuggestionAccept())
        assert r.id == rule.id and r.text == "Keep the README short, with one line per feature."
        assert len(rule_store.for_project(s, pid)) == 1


def test_a_pending_suggestion_seen_again_counts_and_dismissed_ones_never_come_back(client):
    pid = _project(client)
    with Session(_engine()) as s:
        (sug,) = rs.record(s, pid, _session(s, pid), ["Rule (leaning, this project): Use plain words in task titles."])
        for _ in range(rs.RAISE_AFTER - 1):
            rs.record(s, pid, _session(s, pid), [f"Rule (leaning, this project, same as suggestion {sug.id}): Plain task titles."])
        s.refresh(sug)
        assert len(sug.seen_in) == rs.RAISE_AFTER and sug.level == RuleLevel.usually
        assert sug.text == "Use plain words in task titles."  # the first wording stays
        assert len(_pending(s, pid)) == 1

        rs.dismiss(s, sug)
        assert rs.record(s, pid, _session(s, pid), ["Rule (leaning, this project): Use plain words in task titles!"]) == []
        assert rs.record(s, pid, _session(s, pid), [f"Rule (leaning, this project, same as suggestion {sug.id}): x"]) == []
        assert _pending(s, pid) == []
        assert "dismissed, never suggest again" in rs.known_section(s, pid)


def test_deleting_a_rule_keeps_it_from_being_suggested_again(client):
    pid = _project(client)
    with Session(_engine()) as s:
        (sug,) = rs.record(s, pid, _session(s, pid), ["Rule (leaning, this project): Use tabs for indentation."])
        rule = rs.accept(s, sug, rs.RuleSuggestionAccept())
        rule_store.delete(s, s.get(Rule, rule.id))
        assert rs.record(s, pid, _session(s, pid), ["Rule (leaning, this project): Use tabs for indentation."]) == []


def test_run_signals_include_mid_run_messages_denials_and_answers(client):
    pid = _project(client)
    with Session(_engine()) as s:
        (run,) = _session(s, pid)
        events = [
            ("queued_message", {"message_id": "m1", "prompt": "no, don't touch the installer", "images": []}),
            ("approval_request", {"approval_id": "a1", "tool_name": "Bash", "input": {"command": "taskkill /IM python.exe"}}),
            ("approval_decision", {"approval_id": "a1", "tool_name": "Bash", "allow": False, "message": "never by name"}),
            ("approval_decision", {"approval_id": "a2", "tool_name": "AskUserQuestion", "allow": True, "answers": {"Commit?": "No, leave it"}}),
        ]
        for seq, (kind, payload) in enumerate(events):
            s.add(AgentEvent(run_id=run.id, seq=seq, kind=kind, payload=json.dumps(payload)))
        s.commit()
        signals = session_summaries.run_signals(s, [run])[run.id]
        prompt = session_summaries.build_prompt(None, [run], {run.id: signals}, known="Known rules: ...")
    assert "While it worked, the person wrote: no, don't touch the installer" in prompt
    assert "denied the agent's Bash call (taskkill /IM python.exe), saying: never by name" in prompt
    assert "answered the agent's question: Commit? -> No, leave it" in prompt
    assert prompt.index("Done.") > prompt.index("never by name") and "Known rules: ..." in prompt


# --------------------------------------------------------------------------- end to end, and the API


def test_a_finished_session_suggests_a_rule_and_the_card_accepts_it(make_client, tmp_path, monkeypatch):
    _reset(monkeypatch)
    monkeypatch.setattr(
        FakeSummaryClient,
        "reply",
        FakeSummaryClient.reply + "\nRule (leaning, this project): Say what you'll do before a big change. Why: asked twice.",
    )
    client = make_client(_factory)
    p, t = _setup(client, tmp_path)
    run_id = client.post(f"/api/projects/{p['id']}/runs", json={"prompt": "list files", "task_id": t["id"]}).json()["id"]
    _wait_for(client, run_id, {"succeeded"})
    run = _wait_for_summary(client, run_id)
    assert "Rule" not in run["agent_summary"]
    call = FakeSummaryClient.calls[-1]
    assert call.options.system_prompt.startswith(session_summaries.SYSTEM_PROMPT)
    assert "Rule (<level>, <scope>)" in call.options.system_prompt and "Known rules" in call.prompt

    (sug,) = client.get(f"/api/rules/suggestions?project_id={p['id']}").json()
    assert sug["kind"] == "add" and sug["level"] == "leaning" and sug["sessions"] == 1
    assert sug["source_run_id"] == run_id and sug["source_title"] == "list files"
    assert client.get("/api/rules/suggestions").json() == []  # not an all-projects one
    assert [g["id"] for g in client.get("/api/rules/suggestions?all=true").json()] == [sug["id"]]  # Settings: all

    r = client.post(
        f"/api/rules/suggestions/{sug['id']}/accept",
        json={"text": "Say what you'll do before big changes.", "level": "usually", "everywhere": True},
    )
    assert r.status_code == 200, r.text
    rule = r.json()
    assert (rule["text"], rule["level"], rule["project_id"], rule["source_run_id"]) == (
        "Say what you'll do before big changes.",
        "usually",
        None,
        run_id,
    )
    assert client.get(f"/api/rules/suggestions?project_id={p['id']}").json() == []
    assert client.post(f"/api/rules/suggestions/{sug['id']}/dismiss").status_code == 422  # already answered


def test_dismiss_endpoint_and_the_backfill_suggests_nothing(make_client, tmp_path, monkeypatch):
    _reset(monkeypatch)
    client = make_client(_factory)
    pid = _project(client)
    with Session(_engine()) as s:
        (sug,) = rs.record(s, pid, _session(s, pid), ["Rule (leaning, everywhere): Keep replies short."])
        sid = sug.id
    assert [g["id"] for g in client.get("/api/rules/suggestions").json()] == [sid]  # an all-projects one
    assert client.post(f"/api/rules/suggestions/{sid}/dismiss").status_code == 204
    assert client.get(f"/api/rules/suggestions?project_id={pid}").json() == []
    assert client.post("/api/rules/suggestions/999/dismiss").status_code == 404

    # Older sessions summarized on request don't suggest rules (their lessons are stale).
    p, _ = _setup(client, tmp_path)
    with Session(_engine()) as s:
        (old,) = _session(s, p["id"])
        old_id = old.id
    monkeypatch.setattr(FakeSummaryClient, "reply", FakeSummaryClient.reply + "\nRule (leaning, this project): Old lesson.")
    client.post(f"/api/projects/{p['id']}/session-summaries/backfill")
    import time

    for _ in range(100):
        if client.get(f"/api/runs/{old_id}").json()["agent_summary"] is not None:
            break
        time.sleep(0.05)
    assert FakeSummaryClient.calls[-1].options.system_prompt == session_summaries.SYSTEM_PROMPT
    assert client.get(f"/api/rules/suggestions?project_id={p['id']}").json() == []
