"""Personal projects: a board, docs and agent sessions, without a codebase."""

from __future__ import annotations

import shutil

from sqlalchemy import text

from mercury import config, db

from test_agent_runs import FakeClient, _wait_for


def _folder(project_id: int) -> str:
    return str(config.data_dir() / "projects" / str(project_id))


def test_projects_are_coding_projects_by_default(client):
    p = client.post("/api/projects", json={"name": "Shop"}).json()
    assert p["kind"] == "code" and p["repo_path"] is None


def test_personal_project_gets_its_own_folder(client, tmp_path):
    p = client.post("/api/projects", json={"name": "House", "kind": "personal"}).json()
    assert p["kind"] == "personal" and p["repo_path"] == _folder(p["id"])
    assert (config.data_dir() / "projects" / str(p["id"])).is_dir()

    # The user may pick a folder of their own, and blank goes back to Mercury's.
    url = f"/api/projects/{p['id']}"
    assert client.patch(url, json={"repo_path": str(tmp_path)}).json()["repo_path"] == str(tmp_path)
    for blank in (None, "  "):
        assert client.patch(url, json={"repo_path": blank}).json()["repo_path"] == _folder(p["id"])


def test_personal_project_has_no_github_detection(client, tmp_path):
    p = client.post(
        "/api/projects", json={"name": "Trip", "kind": "personal", "repo_path": str(tmp_path)}
    ).json()
    assert p["github_repo"] is None


def test_switching_kinds(client):
    p = client.post("/api/projects", json={"name": "Garden"}).json()
    url = f"/api/projects/{p['id']}"
    assert client.patch(url, json={"kind": "personal"}).json()["repo_path"] == _folder(p["id"])
    # Back to coding: Mercury's folder isn't a repo, so it asks for one again.
    assert client.patch(url, json={"kind": "code"}).json()["repo_path"] is None


def test_scratch_kind_is_fixed(client):
    scratch = next(p for p in client.get("/api/projects").json() if p["scratch"])
    url = f"/api/projects/{scratch['id']}"
    assert client.patch(url, json={"kind": "personal"}).status_code == 400
    assert client.patch(url, json={"kind": "code", "color": "#4fd18b"}).status_code == 200


def test_older_databases_get_the_kind_column(make_client):
    client = make_client()
    mine = client.post("/api/projects", json={"name": "Old"}).json()
    with db.get_engine().begin() as conn:
        conn.execute(text("ALTER TABLE project DROP COLUMN kind"))
    db.init_db()
    assert client.get(f"/api/projects/{mine['id']}").json()["kind"] == "code"


def test_personal_session_runs_in_its_folder(make_client):
    client = make_client(lambda opts: FakeClient(opts))
    p = client.post("/api/projects", json={"name": "Wedding", "kind": "personal"}).json()
    shutil.rmtree(_folder(p["id"]))  # cleared out by the user: the next run makes it again

    run = client.post(f"/api/projects/{p['id']}/runs", json={"prompt": "plan the guest list"}).json()
    _wait_for(client, run["id"], {"succeeded"})

    opts = FakeClient.instances[-1].options
    assert opts.cwd == _folder(p["id"])
    assert (config.data_dir() / "projects" / str(p["id"])).is_dir()
    assert "personal project" in opts.system_prompt["append"]
