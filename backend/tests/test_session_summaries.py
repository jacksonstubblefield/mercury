"""Session summaries (services/session_summaries.py): the card line and the agent entry, with fake Claude clients."""

from __future__ import annotations

from claude_agent_sdk import ResultMessage

from mercury.services import session_summaries
from test_agent_runs import FakeClient, _setup, _wait_for


class FakeSummaryClient:
    """Stands in for the one-shot summary call: records the prompt and replies with a fixed line."""

    calls: list["FakeSummaryClient"] = []
    reply = (
        "Card: Added the file list to the board. Nothing left for you to do.\n"
        "Did: Listed the repo's files with ls and added them to the board.\n"
        "Didn't work: None.\n"
        "Left: Not committed."
    )
    fail = False
    delay = 0.0  # seconds before replying, to catch a backfill mid-way

    def __init__(self, options):
        self.options = options
        self.prompt = None
        FakeSummaryClient.calls.append(self)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def query(self, prompt):
        self.prompt = prompt

    async def receive_response(self):
        if self.delay:
            import asyncio

            await asyncio.sleep(self.delay)
        yield ResultMessage(
            subtype="error" if self.fail else "success",
            duration_ms=1,
            duration_api_ms=1,
            is_error=self.fail,
            num_turns=1,
            session_id="summary",
            result="nope" if self.fail else f"  {self.reply}\n",
        )


def _factory(opts):
    """Agent runs get the scripted agent; the summary call gets the fake summarizer."""
    prompt = opts.system_prompt
    if isinstance(prompt, str) and prompt.startswith(session_summaries.SYSTEM_PROMPT):  # with rule suggestions or not
        return FakeSummaryClient(opts)
    return FakeClient(opts)


def _wait_for_summary(client, run_id, timeout=5.0):
    import time

    deadline = time.time() + timeout
    while time.time() < deadline:
        run = client.get(f"/api/runs/{run_id}").json()
        if run["summary"]:
            return run
        time.sleep(0.05)
    raise AssertionError(f"run {run_id} never got a summary")


def _reset(monkeypatch):
    FakeSummaryClient.calls = []
    FakeSummaryClient.fail = False
    FakeSummaryClient.delay = 0.0
    monkeypatch.setenv("MERCURY_SESSION_SUMMARIES", "1")


def test_finished_task_session_gets_a_summary(make_client, tmp_path, monkeypatch):
    _reset(monkeypatch)
    client = make_client(_factory)
    p, t = _setup(client, tmp_path)

    run_id = client.post(f"/api/projects/{p['id']}/runs", json={"prompt": "list files", "task_id": t["id"]}).json()["id"]
    _wait_for(client, run_id, {"succeeded"})
    run = _wait_for_summary(client, run_id)

    assert run["summary"] == "Added the file list to the board. Nothing left for you to do."
    assert run["agent_summary"] == "Did: Listed the repo's files with ls and added them to the board.\nLeft: Not committed."
    assert run["result"] == "Done: listed files."  # the wrap-up itself is kept for "More"
    call = FakeSummaryClient.calls[-1]
    assert "Task: List files" in call.prompt
    assert "list files" in call.prompt and "Done: listed files." in call.prompt
    assert call.options.tools == [] and call.options.max_turns == 1

    # Asking again doesn't call Claude again.
    n = len(FakeSummaryClient.calls)
    r = client.post(f"/api/runs/{run_id}/summary")
    assert r.status_code == 200 and r.json()["summary"] == run["summary"]
    assert len(FakeSummaryClient.calls) == n


def test_follow_up_summary_covers_the_whole_session(make_client, tmp_path, monkeypatch):
    _reset(monkeypatch)
    client = make_client(_factory)
    p, t = _setup(client, tmp_path)
    first = client.post(f"/api/projects/{p['id']}/runs", json={"prompt": "first ask", "task_id": t["id"]}).json()["id"]
    _wait_for(client, first, {"succeeded"})
    _wait_for_summary(client, first)

    second = client.post(f"/api/runs/{first}/follow-up", json={"prompt": "now the second ask"}).json()["id"]
    _wait_for(client, second, {"succeeded"})
    _wait_for_summary(client, second)

    prompt = FakeSummaryClient.calls[-1].prompt
    assert prompt.index("first ask") < prompt.index("now the second ask")
    assert "Message 2 from the person" in prompt


def test_sessions_without_a_task_get_one_too(make_client, tmp_path, monkeypatch):
    _reset(monkeypatch)
    client = make_client(_factory)
    p, _ = _setup(client, tmp_path)
    run_id = client.post(f"/api/projects/{p['id']}/runs", json={"prompt": "just chatting"}).json()["id"]
    _wait_for(client, run_id, {"succeeded"})
    run = _wait_for_summary(client, run_id)

    assert run["agent_summary"].startswith("Did: ")
    prompt = FakeSummaryClient.calls[-1].prompt
    assert "Task:" not in prompt and "just chatting" in prompt


def test_organizer_runs_get_none(make_client, monkeypatch):
    _reset(monkeypatch)
    client = make_client(_factory)
    p = client.post("/api/projects", json={"name": "No repo"}).json()
    run_id = client.post(f"/api/projects/{p['id']}/organize", json={"target": "board"}).json()["id"]
    _wait_for(client, run_id, {"succeeded"})

    assert client.post(f"/api/runs/{run_id}/summary").status_code == 409
    assert FakeSummaryClient.calls == []


def test_parse_splits_the_card_from_the_agent_lines():
    card, agent = session_summaries.parse(
        "**Card:** Fixed the crash.\n\n"
        "- Did: Found the crash came from an expired login in sync.py,\n"
        "  not the sync code.\n"
        "Decided: No new DB columns, since there's no migration tool.\n"
        "Didn’t work: Nothing recorded as dropped.\n"
        "Left: Nothing committed."
    )
    assert card == "Fixed the crash."
    assert agent == (
        "Did: Found the crash came from an expired login in sync.py, not the sync code.\n"
        "Decided: No new DB columns, since there's no migration tool.\n"
        "Left: Nothing committed."  # only lines that say nothing at all are dropped
    )
    # An unlabelled reply is just the card line.
    assert session_summaries.parse("Added a ring to the top bar.\nRestart to see it.") == (
        "Added a ring to the top bar. Restart to see it.",
        "",
    )


def test_older_sessions_are_summarized_on_request(make_client, tmp_path, monkeypatch):
    client = make_client(_factory)  # summaries off while the run finishes: like a session from before them
    p, t = _setup(client, tmp_path)
    run_id = client.post(f"/api/projects/{p['id']}/runs", json={"prompt": "go", "task_id": t["id"]}).json()["id"]
    _wait_for(client, run_id, {"succeeded"})
    assert client.get(f"/api/runs/{run_id}").json()["summary"] is None
    assert client.post(f"/api/runs/{run_id}/summary").status_code == 409  # still off

    _reset(monkeypatch)
    r = client.post(f"/api/runs/{run_id}/summary")
    assert r.status_code == 200, r.text
    assert r.json()["summary"].startswith("Added the file list")


def test_failed_summary_is_not_retried_straight_away(make_client, tmp_path, monkeypatch):
    client = make_client(_factory)
    p, t = _setup(client, tmp_path)
    run_id = client.post(f"/api/projects/{p['id']}/runs", json={"prompt": "go", "task_id": t["id"]}).json()["id"]
    _wait_for(client, run_id, {"succeeded"})

    _reset(monkeypatch)
    FakeSummaryClient.fail = True
    assert client.post(f"/api/runs/{run_id}/summary").status_code == 502
    assert client.post(f"/api/runs/{run_id}/summary").status_code == 502
    assert len(FakeSummaryClient.calls) == 1
    assert client.get(f"/api/runs/{run_id}").json()["summary"] is None


# --------------------------------------------------------------------------- backfill (MER-57)


def _old_sessions(client, tmp_path):
    """Sessions finished while summaries were off, like ones from before them: a task session with a follow-up,
    one without a task, and one that already has a card line but no agent entry. Returns (project, run ids)."""
    from sqlmodel import Session

    from mercury.db import get_engine
    from mercury.models import AgentRun

    p, t = _setup(client, tmp_path)
    first = client.post(f"/api/projects/{p['id']}/runs", json={"prompt": "first ask", "task_id": t["id"]}).json()["id"]
    _wait_for(client, first, {"succeeded"})
    follow = client.post(f"/api/runs/{first}/follow-up", json={"prompt": "second ask"}).json()["id"]
    _wait_for(client, follow, {"succeeded"})
    chat = client.post(f"/api/projects/{p['id']}/runs", json={"prompt": "just chatting"}).json()["id"]
    _wait_for(client, chat, {"succeeded"})
    carded = client.post(f"/api/projects/{p['id']}/runs", json={"prompt": "older one"}).json()["id"]
    _wait_for(client, carded, {"succeeded"})
    with Session(get_engine()) as s:
        run = s.get(AgentRun, carded)
        run.summary = "A card line from before agent entries."
        s.add(run)
        s.commit()
    return p, {"first": first, "follow": follow, "chat": chat, "carded": carded}


def _wait_for_backfill(client, project_id, timeout=5.0):
    import time

    deadline = time.time() + timeout
    while time.time() < deadline:
        status = client.get(f"/api/projects/{project_id}/session-summaries").json()
        if not status["running"]:
            return status
        time.sleep(0.05)
    raise AssertionError("the backfill never finished")


def test_backfill_writes_the_missing_agent_entries(make_client, tmp_path, monkeypatch):
    client = make_client(_factory)
    p, ids = _old_sessions(client, tmp_path)
    _reset(monkeypatch)

    status = client.get(f"/api/projects/{p['id']}/session-summaries").json()
    assert status == {"missing": 3, "running": False, "total": 0, "done": 0, "failed": 0, "error": None}
    assert FakeSummaryClient.calls == []  # counting costs nothing

    r = client.post(f"/api/projects/{p['id']}/session-summaries/backfill")
    assert r.status_code == 200, r.text
    status = _wait_for_backfill(client, p["id"])
    assert status == {"missing": 0, "running": False, "total": 3, "done": 3, "failed": 0, "error": None}
    assert len(FakeSummaryClient.calls) == 3

    runs = {name: client.get(f"/api/runs/{run_id}").json() for name, run_id in ids.items()}
    # Only a conversation's newest run is summarized; it covers the whole conversation.
    assert runs["first"]["summary"] is None and runs["first"]["agent_summary"] is None
    assert runs["follow"]["agent_summary"].startswith("Did: ")
    assert runs["chat"]["agent_summary"].startswith("Did: ")
    # A card line the user has already seen stays; only the agent entry is added.
    assert runs["carded"]["summary"] == "A card line from before agent entries."
    assert runs["carded"]["agent_summary"].startswith("Did: ")
    prompts = [c.prompt for c in FakeSummaryClient.calls]
    assert any("first ask" in pr and "second ask" in pr for pr in prompts)

    # Nothing left, so another click calls Claude for nothing.
    client.post(f"/api/projects/{p['id']}/session-summaries/backfill")
    assert _wait_for_backfill(client, p["id"])["total"] == 0
    assert len(FakeSummaryClient.calls) == 3


def test_an_empty_agent_entry_is_not_asked_for_again(make_client, tmp_path, monkeypatch):
    client = make_client(_factory)
    p, _ = _setup(client, tmp_path)
    run_id = client.post(f"/api/projects/{p['id']}/runs", json={"prompt": "hi"}).json()["id"]
    _wait_for(client, run_id, {"succeeded"})
    _reset(monkeypatch)
    monkeypatch.setattr(FakeSummaryClient, "reply", "Card: Said hello.")

    client.post(f"/api/projects/{p['id']}/session-summaries/backfill")
    assert _wait_for_backfill(client, p["id"])["missing"] == 0
    run = client.get(f"/api/runs/{run_id}").json()
    assert run["summary"] == "Said hello." and run["agent_summary"] == ""


def test_backfill_gives_up_after_failures_in_a_row(make_client, tmp_path, monkeypatch):
    from mercury.services import agent_runner

    client = make_client(_factory)
    p, _ = _old_sessions(client, tmp_path)
    _reset(monkeypatch)
    monkeypatch.setattr(agent_runner, "BACKFILL_MAX_FAILURES_IN_A_ROW", 2)
    FakeSummaryClient.fail = True

    client.post(f"/api/projects/{p['id']}/session-summaries/backfill")
    status = _wait_for_backfill(client, p["id"])
    assert status["failed"] == 2 and status["done"] == 0 and status["missing"] == 3
    assert status["error"].startswith("Stopped after 2 failures in a row")
    assert len(FakeSummaryClient.calls) == 2


def test_backfill_needs_summaries_turned_on(make_client, tmp_path):
    client = make_client(_factory)
    p, _ = _setup(client, tmp_path)
    assert client.post(f"/api/projects/{p['id']}/session-summaries/backfill").status_code == 409
    assert client.get("/api/projects/999/session-summaries").status_code == 404


def test_backfill_can_be_stopped(make_client, tmp_path, monkeypatch):
    import time

    client = make_client(_factory)
    p, _ = _old_sessions(client, tmp_path)
    _reset(monkeypatch)
    FakeSummaryClient.delay = 0.3

    assert client.post(f"/api/projects/{p['id']}/session-summaries/backfill").json()["running"] is True
    time.sleep(0.1)
    client.post(f"/api/projects/{p['id']}/session-summaries/stop")
    status = _wait_for_backfill(client, p["id"])
    time.sleep(0.5)  # the summary already being written finishes and is kept
    assert len(FakeSummaryClient.calls) == 1
    assert client.get(f"/api/projects/{p['id']}/session-summaries").json()["missing"] == 2
    assert status["done"] == 0 and status["total"] == 3
