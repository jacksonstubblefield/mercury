"""Plain-language summaries of task sessions (services/session_summaries.py), with fake Claude clients."""

from __future__ import annotations

from claude_agent_sdk import ResultMessage

from mercury.services import session_summaries
from test_agent_runs import FakeClient, _setup, _wait_for


class FakeSummaryClient:
    """Stands in for the one-shot summary call: records the prompt and replies with a fixed line."""

    calls: list["FakeSummaryClient"] = []
    reply = "Added the file list to the board. Nothing left for you to do."
    fail = False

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
    if opts.system_prompt == session_summaries.SYSTEM_PROMPT:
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
    monkeypatch.setenv("MERCURY_SESSION_SUMMARIES", "1")


def test_finished_task_session_gets_a_summary(make_client, tmp_path, monkeypatch):
    _reset(monkeypatch)
    client = make_client(_factory)
    p, t = _setup(client, tmp_path)

    run_id = client.post(f"/api/projects/{p['id']}/runs", json={"prompt": "list files", "task_id": t["id"]}).json()["id"]
    _wait_for(client, run_id, {"succeeded"})
    run = _wait_for_summary(client, run_id)

    assert run["summary"] == "Added the file list to the board. Nothing left for you to do."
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


def test_sessions_without_a_task_get_none(make_client, tmp_path, monkeypatch):
    _reset(monkeypatch)
    client = make_client(_factory)
    p, _ = _setup(client, tmp_path)
    run_id = client.post(f"/api/projects/{p['id']}/runs", json={"prompt": "just chatting"}).json()["id"]
    _wait_for(client, run_id, {"succeeded"})

    r = client.post(f"/api/runs/{run_id}/summary")
    assert r.status_code == 409
    assert FakeSummaryClient.calls == []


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
