from __future__ import annotations

import asyncio

from mercury.services.skills import SkillCatalog, parse_commands

SERVER_INFO = {
    "commands": [
        {"name": "tdd", "description": "Test-driven development. (user)", "argumentHint": ""},
        {"name": "probe", "description": "Says hi. (project)", "argumentHint": "<word>"},
        {"name": "docx", "description": "Word files. (claude.ai sync)", "argumentHint": "", "aliases": ["anthropic-skills:docx"]},
        {"name": "simplify", "description": "Clean up the changed code.", "argumentHint": ""},
        {"name": "clear", "description": "Start a new session", "argumentHint": "[name]", "builtin": True},
        {"name": "__remote-workflow", "description": "internal", "argumentHint": ""},
    ]
}


class FakeInfoClient:
    """Stands in for ClaudeSDKClient when only the initialize response is wanted."""

    started: list[str] = []

    def __init__(self, options):
        self.options = options

    async def __aenter__(self):
        FakeInfoClient.started.append(str(self.options.cwd))
        return self

    async def __aexit__(self, *exc):
        return False

    async def get_server_info(self):
        await asyncio.sleep(0.01)
        return SERVER_INFO


def test_parse_commands_keeps_skills_and_reads_their_source():
    skills = {s.name: s for s in parse_commands(SERVER_INFO)}
    assert sorted(skills) == ["docx", "probe", "simplify", "tdd"]  # no CLI built-ins or internal commands
    assert skills["tdd"].description == "Test-driven development."
    assert skills["tdd"].source == "user"
    assert skills["probe"].source == "project"
    assert skills["probe"].argument_hint == "<word>"
    assert skills["tdd"].argument_hint is None
    assert skills["docx"].source == "claude.ai sync"
    assert skills["simplify"].source is None
    assert parse_commands(None) == []


def test_catalog_shares_one_cli_start_and_caches(tmp_path):
    FakeInfoClient.started = []
    catalog = SkillCatalog(FakeInfoClient)

    async def go():
        first, second = await asyncio.gather(catalog.list(str(tmp_path)), catalog.list(str(tmp_path)))
        assert first == second
        await catalog.list(str(tmp_path))
        assert len(FakeInfoClient.started) == 1
        await catalog.list(str(tmp_path), refresh=True)
        assert len(FakeInfoClient.started) == 2

    asyncio.run(go())


def test_skills_endpoint(make_client, tmp_path):
    FakeInfoClient.started = []
    client = make_client(FakeInfoClient)
    p = client.post("/api/projects", json={"name": "Demo", "repo_path": str(tmp_path)}).json()
    res = client.get(f"/api/projects/{p['id']}/skills")
    assert res.status_code == 200
    names = [s["name"] for s in res.json()]
    assert names == ["docx", "probe", "simplify", "tdd"]
    assert FakeInfoClient.started == [str(tmp_path.resolve())]  # the CLI starts in the project's folder

    missing = client.post("/api/projects", json={"name": "Gone", "repo_path": str(tmp_path / "nope")}).json()
    assert client.get(f"/api/projects/{missing['id']}/skills").json() == []
    assert client.get("/api/projects/9999/skills").status_code == 404


def test_skills_endpoint_reports_cli_failure(make_client, tmp_path):
    class Broken(FakeInfoClient):
        async def get_server_info(self):
            raise RuntimeError("CLI not found")

    client = make_client(Broken)
    p = client.post("/api/projects", json={"name": "Demo", "repo_path": str(tmp_path)}).json()
    res = client.get(f"/api/projects/{p['id']}/skills")
    assert res.status_code == 502
    assert "CLI not found" in res.json()["detail"]
