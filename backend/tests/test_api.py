from __future__ import annotations

import subprocess


def _project(client, **kw):
    body = {"name": "Demo", **kw}
    r = client.post("/api/projects", json=body)
    assert r.status_code == 201, r.text
    return r.json()


def test_health(client):
    r = client.get("/api/health")
    assert r.status_code == 200
    assert r.json()["ok"] is True


def test_project_crud_and_counts(client):
    p = _project(client, description="hello")
    assert p["open_tasks"] == 0

    client.post(f"/api/projects/{p['id']}/tasks", json={"title": "A"})
    client.post(f"/api/projects/{p['id']}/tasks", json={"title": "B", "status": "done"})
    p2 = client.get(f"/api/projects/{p['id']}").json()
    assert p2["open_tasks"] == 1

    r = client.patch(f"/api/projects/{p['id']}", json={"status": "paused"})
    assert r.json()["status"] == "paused"

    assert client.delete(f"/api/projects/{p['id']}").status_code == 204
    assert client.get(f"/api/projects/{p['id']}").status_code == 404


def test_projects_keep_the_order_the_user_drags_them_into(client):
    a, b, c = (_project(client, name=n)["id"] for n in ("Alpha", "Bravo", "Charlie"))

    def order():
        return [p["id"] for p in client.get("/api/projects").json() if not p["scratch"]]

    assert order() == [a, b, c]  # new projects go last

    r = client.put("/api/projects/order", json={"ids": [b, c, a]})
    assert r.status_code == 200, r.text
    assert [p["id"] for p in r.json() if not p["scratch"]] == [b, c, a]
    assert order() == [b, c, a]

    # Ones left out (and unknown ids) don't break it: they keep their place after the listed ones.
    client.put("/api/projects/order", json={"ids": [a, 9999]})
    assert order() == [a, b, c]

    d = _project(client, name="Aardvark")["id"]
    assert order() == [a, b, c, d]


def test_task_positions_and_update(client):
    p = _project(client)
    t1 = client.post(f"/api/projects/{p['id']}/tasks", json={"title": "one"}).json()
    t2 = client.post(f"/api/projects/{p['id']}/tasks", json={"title": "two"}).json()
    assert t2["position"] > t1["position"]

    r = client.patch(f"/api/tasks/{t1['id']}", json={"status": "in_progress", "priority": "high"})
    assert r.json()["status"] == "in_progress"
    assert r.json()["priority"] == "high"

    tasks = client.get(f"/api/projects/{p['id']}/tasks").json()
    assert {t["title"] for t in tasks} == {"one", "two"}


def test_task_moved_to_another_column_goes_to_its_end(client):
    p = _project(client)
    url = f"/api/projects/{p['id']}/tasks"
    first = client.post(url, json={"title": "first", "status": "review"}).json()
    done = [client.post(url, json={"title": t, "status": "done"}).json() for t in ("a", "b")]

    moved = client.patch(f"/api/tasks/{first['id']}", json={"status": "done"}).json()
    assert moved["position"] > max(t["position"] for t in done)

    # Saving without changing the column keeps the place; an explicit position wins.
    same = client.patch(f"/api/tasks/{done[0]['id']}", json={"status": "done", "title": "A"}).json()
    assert same["position"] == done[0]["position"]
    placed = client.patch(f"/api/tasks/{done[0]['id']}", json={"status": "todo", "position": 0.5}).json()
    assert placed["position"] == 0.5


def test_docs(client):
    p = _project(client)
    d = client.post(f"/api/projects/{p['id']}/docs", json={"title": "Spec", "body": "# Hi"}).json()
    client.patch(f"/api/docs/{d['id']}", json={"pinned": True})
    docs = client.get(f"/api/projects/{p['id']}/docs").json()
    assert docs[0]["pinned"] is True
    assert client.get(f"/api/docs/{d['id']}").json()["body"] == "# Hi"
    assert client.delete(f"/api/docs/{d['id']}").status_code == 204
    assert client.get(f"/api/docs/{d['id']}").status_code == 404


def test_old_run_costs_are_split_per_run(tmp_path, monkeypatch):
    """Older runs stored a resumed session's running total as cost_usd; the migration splits it per run."""
    import sqlite3

    from mercury import db

    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    con.executescript(
        """
        CREATE TABLE agentrun (
            id INTEGER PRIMARY KEY, project_id INTEGER NOT NULL, prompt VARCHAR NOT NULL,
            parent_run_id INTEGER, session_id VARCHAR, cost_usd FLOAT
        );
        INSERT INTO agentrun VALUES (1, 1, 'a', NULL, 's1', 1.0);
        INSERT INTO agentrun VALUES (2, 1, 'b', 1, 's1', 1.5);
        INSERT INTO agentrun VALUES (3, 1, 'c', 2, 's1', NULL);  -- cancelled: no total
        INSERT INTO agentrun VALUES (4, 1, 'd', 3, 's1', 2.25);
        INSERT INTO agentrun VALUES (5, 1, 'e', NULL, 's2', 0.5);
        INSERT INTO agentrun VALUES (6, 1, 'f', 5, 's3', 0.25);  -- parent had no session to resume
        """
    )
    con.commit()
    con.close()

    monkeypatch.setenv("MERCURY_DATABASE_URL", f"sqlite:///{path}")
    db.reset_engine()
    try:
        db.init_db()
        db.init_db()  # idempotent: doesn't split twice
    finally:
        db.reset_engine()

    con = sqlite3.connect(path)
    rows = con.execute("SELECT id, cost_usd, session_cost_usd FROM agentrun ORDER BY id").fetchall()
    con.close()
    assert rows == [(1, 1.0, 1.0), (2, 0.5, 1.5), (3, None, None), (4, 0.75, 2.25), (5, 0.5, 0.5), (6, 0.25, 0.25)]


def test_notes_table_is_migrated_to_docs(tmp_path, monkeypatch):
    import sqlite3

    from mercury import db

    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    con.executescript(
        """
        CREATE TABLE project (
            id INTEGER PRIMARY KEY, name VARCHAR NOT NULL,
            description VARCHAR NOT NULL DEFAULT '', repo_path VARCHAR, github_repo VARCHAR,
            status VARCHAR(8) NOT NULL DEFAULT 'active', color VARCHAR NOT NULL DEFAULT '#7c8cff',
            created_at DATETIME NOT NULL DEFAULT '2026-01-01 00:00:00',
            updated_at DATETIME NOT NULL DEFAULT '2026-01-01 00:00:00'
        );
        CREATE TABLE note (
            title VARCHAR NOT NULL, body VARCHAR NOT NULL, pinned BOOLEAN NOT NULL,
            id INTEGER PRIMARY KEY, project_id INTEGER NOT NULL REFERENCES project (id) ON DELETE CASCADE,
            created_at DATETIME NOT NULL, updated_at DATETIME NOT NULL
        );
        CREATE INDEX ix_note_project_id ON note (project_id);
        INSERT INTO project (id, name) VALUES (1, 'Old');
        INSERT INTO note VALUES ('Kept', 'body', 1, 7, 1, '2026-01-01 00:00:00', '2026-01-01 00:00:00');
        """
    )
    con.commit()
    con.close()

    monkeypatch.setenv("MERCURY_DATABASE_URL", f"sqlite:///{path}")
    db.reset_engine()
    try:
        db.init_db()
        db.init_db()  # idempotent
    finally:
        db.reset_engine()

    con = sqlite3.connect(path)
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type IN ('table', 'index')")}
    rows = con.execute("SELECT id, title, project_id FROM doc").fetchall()
    con.close()
    assert "note" not in tables and "ix_note_project_id" not in tables and "ix_doc_project_id" in tables
    assert rows == [(7, "Kept", 1)]

    # The doc gained the new columns, was indexed, and is searchable.
    monkeypatch.setenv("MERCURY_DATABASE_URL", f"sqlite:///{path}")
    from sqlmodel import Session

    from mercury.models import Doc
    from mercury.services import doc_store

    try:
        with Session(db.get_engine()) as s:
            doc = s.get(Doc, 7)
            assert doc.status.value == "current" and doc.origin.value == "user" and doc.content_hash
            assert doc_store.summary_stale(doc)  # the worker will write one
            assert [h.doc.id for h in doc_store.search(s, 1, "body")] == [7]
    finally:
        db.reset_engine()


def test_git_summary_and_github_detection(client, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git = ["git", "-C", str(repo)]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "remote", "add", "origin", "git@github.com:octo/widgets.git"], check=True)
    (repo / "a.txt").write_text("x")
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run(
        [*git, "-c", "user.name=T", "-c", "user.email=t@example.com", "commit", "-qm", "first"], check=True
    )
    (repo / "b.txt").write_text("y")

    p = _project(client, repo_path=str(repo))
    assert p["github_repo"] == "octo/widgets"

    info = client.get(f"/api/projects/{p['id']}/git").json()
    assert info["commits"][0]["subject"] == "first"
    assert any(f["path"] == "b.txt" for f in info["changed_files"])


def test_git_summary_for_a_folder_that_isnt_a_repo(client, tmp_path, monkeypatch):
    # A new coding project often has no git (or GitHub) yet: that's a state to show, not an error (MER-41).
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))  # don't find a repo above tmp_path
    folder = tmp_path / "plain"
    folder.mkdir()
    p = _project(client, repo_path=str(folder))
    assert p["github_repo"] is None

    r = client.get(f"/api/projects/{p['id']}/git")
    assert r.status_code == 200
    assert r.json() == {"is_repo": False}

    r = client.get(f"/api/projects/{p['id']}/github/issues")
    assert r.status_code == 400 and "isn't linked" in r.json()["detail"]


def test_git_and_gh_errors_read_like_advice():
    from mercury.services import github, gitinfo

    assert gitinfo.friendly_error("fatal: not a git repository (or any of the parent directories): .git", "C:/x") == (
        "Not a git repository: C:/x"
    )
    assert "safe.directory" in gitinfo.friendly_error("fatal: detected dubious ownership in repository at 'C:/x'", "C:/x")
    assert "gh auth login" in github.friendly_error("To get started with GitHub CLI, please run:  gh auth login", "o/r")
    msg = github.friendly_error("GraphQL: Could not resolve to a Repository with the name 'o/r'. (repository)", "o/r")
    assert msg.startswith("GitHub can't find o/r.")


def test_cross_origin_requests_rejected(client):
    r = client.post("/api/projects", json={"name": "x"}, headers={"Origin": "https://evil.example"})
    assert r.status_code == 403
    r = client.get("/api/health", headers={"Host": "evil.example"})
    assert r.status_code == 403
    r = client.post("/api/projects", json={"name": "ok"}, headers={"Origin": "http://localhost:5173"})
    assert r.status_code == 201
