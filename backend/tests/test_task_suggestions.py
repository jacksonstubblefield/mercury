"""The board's "I have some time" button (services/task_suggestions.py), with a fake Claude client."""

from __future__ import annotations

from claude_agent_sdk import ResultMessage
from sqlmodel import Session

from mercury.db import get_engine
from mercury.models import AgentRun, RunStatus
from mercury.services import task_suggestions


class FakePicker:
    calls: list["FakePicker"] = []
    reply = ""
    fail = False

    def __init__(self, options):
        self.options = options
        FakePicker.calls.append(self)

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
            session_id="pick",
            result="nope" if self.fail else self.reply,
        )


def _board(make_client, monkeypatch):
    monkeypatch.setattr(FakePicker, "calls", [])
    monkeypatch.setattr(FakePicker, "fail", False)
    monkeypatch.setattr(FakePicker, "reply", "")
    client = make_client(FakePicker)
    p = client.post("/api/projects", json={"name": "Garden", "key": "GAR"}).json()
    add = lambda **t: client.post(f"/api/projects/{p['id']}/tasks", json=t).json()  # noqa: E731
    tasks = {
        "low": add(title="Paint the shed", priority="low"),
        "urgent": add(title="Fix the gate", priority="urgent", status="backlog", description="It won't latch."),
        "doing": add(title="Weed the beds", status="in_progress"),
        "done": add(title="Buy seeds", status="done", priority="urgent"),
    }
    return client, p, tasks


def _ask(client, p, **body):
    return client.post(f"/api/projects/{p['id']}/suggest-task", json={"minutes": 30, **body})


def test_suggests_one_open_task(make_client, monkeypatch):
    client, p, t = _board(make_client, monkeypatch)
    FakePicker.reply = '```json\n{"task": "GAR-2", "why": "Small  and useful.", "first_step": "Try the latch."}\n```'
    r = _ask(client, p)
    assert r.status_code == 200
    assert r.json() == {
        "task_id": t["urgent"]["id"],
        "ref": "GAR-2",
        "title": "Fix the gate",
        "why": "Small and useful.",
        "first_step": "Try the latch.",
    }
    call = FakePicker.calls[-1]
    assert call.options.tools == [] and call.options.max_turns == 1
    assert "30 minutes" in call.prompt and "It won't latch." in call.prompt
    assert "Buy seeds" not in call.prompt  # done
    order = [call.prompt.index(x) for x in ("Fix the gate", "Weed the beds", "Paint the shed")]
    assert order == sorted(order)  # most important first


def test_leaves_out_passed_over_and_agent_tasks(make_client, monkeypatch):
    client, p, t = _board(make_client, monkeypatch)
    with Session(get_engine()) as s:
        s.add(AgentRun(project_id=p["id"], task_id=t["doing"]["id"], prompt="x", status=RunStatus.running))
        s.commit()
    FakePicker.reply = '{"task": "GAR-1", "why": "w", "first_step": "f"}'
    assert _ask(client, p, exclude=[t["urgent"]["id"]]).json()["ref"] == "GAR-1"
    assert "Fix the gate" not in FakePicker.calls[-1].prompt
    assert "Weed the beds" not in FakePicker.calls[-1].prompt

    # Nothing left: no Claude call.
    n = len(FakePicker.calls)
    r = _ask(client, p, exclude=[t["urgent"]["id"], t["low"]["id"]])
    assert r.status_code == 200 and r.json() is None
    assert len(FakePicker.calls) == n
    # Passed-over tasks aren't remembered.
    FakePicker.reply = '{"task": "GAR-2"}'
    assert _ask(client, p).json()["ref"] == "GAR-2"


def test_bad_answers_are_errors(make_client, monkeypatch):
    client, p, _ = _board(make_client, monkeypatch)
    for reply in ("no idea", "{broken}", '{"task": "GAR-4"}', '{"task": "ZZZ-1"}', '{"task": null}'):
        FakePicker.reply = reply
        assert _ask(client, p).status_code == 502, reply
    FakePicker.fail = True
    assert _ask(client, p).status_code == 502


def test_checks_its_input(make_client, monkeypatch):
    client, p, _ = _board(make_client, monkeypatch)
    assert _ask(client, p, minutes=0).status_code == 422
    assert _ask(client, p, minutes=10_000).status_code == 422
    assert client.post("/api/projects/9999/suggest-task", json={"minutes": 30}).status_code == 404
    assert FakePicker.calls == []


def test_long_boards_keep_the_most_important(make_client, monkeypatch):
    client, p, _ = _board(make_client, monkeypatch)
    for i in range(90):
        client.post(f"/api/projects/{p['id']}/tasks", json={"title": f"Chore {i}", "description": "x" * 900, "priority": "low"})
    FakePicker.reply = '{"task": "GAR-2"}'
    assert _ask(client, p).status_code == 200
    prompt = FakePicker.calls[-1].prompt
    assert len(prompt) < task_suggestions.MAX_INPUT_CHARS + 2_000
    assert "Fix the gate" in prompt and "[cut short]" in prompt
