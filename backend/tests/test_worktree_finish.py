"""Finishing a worktree session: branch status, commit, merge (stopping on conflicts), push + PR, discard (MER-85)."""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlmodel import Session

from tests.test_agent_runs import FakeClient, _git, _git_init, _setup, _wait_for


def _repo(tmp_path):
    repo = tmp_path / "repo"
    _git_init(repo)
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")
    return repo


def _worktree_session(client, repo, name=None):
    if name:  # a second project needs its own name (and so its own key)
        p = client.post("/api/projects", json={"name": name, "repo_path": str(repo)}).json()
        t = client.post(f"/api/projects/{p['id']}/tasks", json={"title": "List files"}).json()
    else:
        p, t = _setup(client, repo)
    run = client.post(
        f"/api/projects/{p['id']}/runs", json={"prompt": "go", "task_id": t["id"], "workspace": "worktree"}
    ).json()
    run = _wait_for(client, run["id"], {"succeeded", "failed"})
    assert run["status"] == "succeeded", run
    return p, run


def test_commit_merge_and_discard(make_client, tmp_path):
    client = make_client(lambda opts: FakeClient(opts))
    repo = _repo(tmp_path)
    p, run = _worktree_session(client, repo)
    wt = Path(run["cwd"])
    base = f"/api/runs/{run['id']}/worktree"

    st = client.get(base).json()
    assert st["exists"] and st["branch"] == run["branch"] and st["base"] == "main" and st["main_branch"] == "main"
    assert (st["ahead"], st["files"], st["uncommitted"], st["busy"]) == (0, [], [], False)

    # The agent's work, uncommitted: it shows on the branch, and merging waits for a commit.
    (wt / "new.py").write_text("print('hi')\n")
    (wt / "README.md").write_text("hello\nmore\n")
    st = client.get(base).json()
    assert [(f["path"], f["status"]) for f in st["files"]] == [("README.md", "M"), ("new.py", "U")]
    assert [f["path"] for f in st["uncommitted"]] == ["README.md", "new.py"]
    r = client.post(f"{base}/merge")
    assert r.status_code == 409 and "Commit them first" in r.json()["detail"]

    r = client.post(f"{base}/commit", json={"message": "add new.py"})
    assert r.status_code == 200, r.text
    st = r.json()["status"]
    assert st["ahead"] == 1 and st["uncommitted"] == [] and st["commits"][0]["subject"] == "add new.py"
    assert [f["path"] for f in st["files"]] == ["README.md", "new.py"]  # still the branch's changes, now committed

    # A file's diff is against where the branch started, so committed work still shows.
    ch = client.get(f"{base}/file-changes", params={"path": str(wt / "README.md")}).json()
    assert "+more" in ch["diff"] and ch["tracked"]
    assert client.get(f"{base}/file", params={"path": "new.py"}).json()["content"].strip() == "print('hi')"

    # Any run of the session works: a follow-up has the same branch.
    follow = client.post(f"/api/runs/{run['id']}/follow-up", json={"prompt": "more"}).json()
    follow = _wait_for(client, follow["id"], {"succeeded"})
    assert client.get(f"/api/runs/{follow['id']}/worktree").json()["ahead"] == 1

    r = client.post(f"{base}/merge")
    assert r.status_code == 200, r.text
    assert r.json()["merged"] is True
    assert (repo / "new.py").read_text() == "print('hi')\n"
    assert r.json()["status"]["ahead"] == 0
    assert client.post(f"{base}/merge").json()["detail"].startswith("Nothing to merge")

    r = client.post(f"{base}/discard")
    assert r.status_code == 200, r.text
    st = r.json()
    assert not st["exists"] and not st["branch_exists"] and not wt.exists()
    assert _git(repo, "branch", "--list", run["branch"]).strip() == ""
    assert (repo / "new.py").exists()  # merged work stays
    follow = client.post(f"/api/runs/{run['id']}/follow-up", json={"prompt": "more"}).json()
    follow = _wait_for(client, follow["id"], {"succeeded", "failed"})
    assert follow["status"] == "failed" and "worktree is gone" in follow["error"]


@pytest.mark.parametrize("old_git", [False, True])
def test_merge_conflict_stops_and_changes_nothing(make_client, tmp_path, monkeypatch, old_git):
    if old_git:  # git before 2.38 can't check with merge-tree: the merge is tried, then aborted
        from mercury.services import worktree_finish

        monkeypatch.setattr(worktree_finish, "conflicts", lambda *a: None)
    client = make_client(lambda opts: FakeClient(opts))
    repo = _repo(tmp_path)
    _, run = _worktree_session(client, repo)
    wt = Path(run["cwd"])
    (wt / "README.md").write_text("from the branch\n")
    (wt / "other.txt").write_text("fine\n")
    _git(wt, "add", ".")
    _git(wt, "commit", "-q", "-m", "branch side")
    (repo / "README.md").write_text("from main\n")
    _git(repo, "commit", "-q", "-am", "main side")
    head = _git(repo, "rev-parse", "HEAD")

    r = client.post(f"/api/runs/{run['id']}/worktree/merge")
    assert r.status_code == 200, r.text
    assert r.json()["merged"] is False and r.json()["conflicts"] == ["README.md"]
    assert r.json()["status"]["behind"] == 1
    # Nothing happened in the main folder: same commit, same files, no merge in progress.
    assert _git(repo, "rev-parse", "HEAD") == head
    assert (repo / "README.md").read_text() == "from main\n" and not (repo / "other.txt").exists()
    assert _git(repo, "status", "--porcelain").strip() == ""


def test_merge_needs_the_main_folder_on_the_base_branch(make_client, tmp_path):
    client = make_client(lambda opts: FakeClient(opts))
    repo = _repo(tmp_path)
    _, run = _worktree_session(client, repo)
    wt = Path(run["cwd"])
    (wt / "a.txt").write_text("a\n")
    _git(wt, "add", ".")
    _git(wt, "commit", "-q", "-m", "a")
    _git(repo, "switch", "-q", "-c", "elsewhere")

    r = client.post(f"/api/runs/{run['id']}/worktree/merge")
    assert r.status_code == 409 and "on elsewhere, not main" in r.json()["detail"]
    assert _git(repo, "rev-parse", "main") != _git(wt, "rev-parse", "HEAD")


def test_actions_wait_while_claude_works(make_client, tmp_path):
    from mercury.db import get_engine
    from mercury.models import AgentRun, RunStatus

    client = make_client(lambda opts: FakeClient(opts))
    repo = _repo(tmp_path)
    p, run = _worktree_session(client, repo)
    with Session(get_engine()) as s:  # a follow-up still going
        s.add(AgentRun(project_id=p["id"], prompt="x", parent_run_id=run["id"], branch=run["branch"],
                       base_branch="main", cwd=run["cwd"], status=RunStatus.running))
        s.commit()
    base = f"/api/runs/{run['id']}/worktree"
    assert client.get(base).json()["busy"] is True
    for action in ("merge", "discard"):
        r = client.post(f"{base}/{action}")
        assert r.status_code == 409 and "still working" in r.json()["detail"]
    assert Path(run["cwd"]).is_dir()


def test_shared_folder_sessions_have_no_worktree(make_client, tmp_path):
    client = make_client(lambda opts: FakeClient(opts))
    repo = _repo(tmp_path)
    p, _ = _setup(client, repo)
    run = _wait_for(client, client.post(f"/api/projects/{p['id']}/runs", json={"prompt": "go"}).json()["id"], {"succeeded"})
    r = client.get(f"/api/runs/{run['id']}/worktree")
    assert r.status_code == 400 and "doesn't run in a worktree" in r.json()["detail"]


def test_push_and_open_a_pr(make_client, tmp_path, monkeypatch):
    from mercury.services import github

    client = make_client(lambda opts: FakeClient(opts))
    remote = tmp_path / "remote.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(remote))
    repo = _repo(tmp_path)
    _git(repo, "remote", "add", "origin", str(remote))
    _git(repo, "push", "-q", "-u", "origin", "main")
    _, run = _worktree_session(client, repo)
    wt = Path(run["cwd"])
    base = f"/api/runs/{run['id']}/worktree"

    calls = []

    def fake_gh(*args, repo=None, cwd=None, timeout=30):
        calls.append((args, cwd))
        if len(calls) > 1:
            raise github.GitHubError(
                'a pull request for branch "x" into branch "main" already exists:\nhttps://github.com/o/r/pull/7'
            )
        return "https://github.com/o/r/pull/7\n"

    monkeypatch.setattr(github, "run_text", fake_gh)

    r = client.post(f"{base}/pull-request", json={"title": "Do it"})
    assert r.status_code == 409 and "nothing to open a PR for" in r.json()["detail"]

    (wt / "a.txt").write_text("a\n")
    _git(wt, "add", ".")
    _git(wt, "commit", "-q", "-m", "a")
    r = client.post(f"{base}/pull-request", json={"title": "Do it", "body": "Because"})
    assert r.status_code == 200, r.text
    assert r.json()["url"] == "https://github.com/o/r/pull/7" and r.json()["created"] is True
    args, cwd = calls[0]
    assert args[:6] == ("pr", "create", "--base", "main", "--head", run["branch"])
    assert ("--title", "Do it") == args[6:8] and Path(cwd) == wt
    assert _git(remote, "rev-parse", run["branch"]) == _git(wt, "rev-parse", "HEAD")  # pushed
    assert r.json()["status"]["upstream"] == f"origin/{run['branch']}"

    again = client.post(f"{base}/pull-request", json={})
    assert again.status_code == 200 and again.json()["created"] is False
    assert "--fill" in calls[1][0]


def test_discard_removes_unmerged_work(make_client, tmp_path):
    client = make_client(lambda opts: FakeClient(opts))
    repo = _repo(tmp_path)
    _, run = _worktree_session(client, repo)
    wt = Path(run["cwd"])
    (wt / "a.txt").write_text("a\n")
    _git(wt, "add", ".")
    _git(wt, "commit", "-q", "-m", "a")
    (wt / "b.txt").write_text("uncommitted\n")
    r = client.post(f"/api/runs/{run['id']}/worktree/discard")
    assert r.status_code == 200, r.text
    assert not wt.exists() and _git(repo, "branch", "--list", run["branch"]).strip() == ""
    assert not (repo / "a.txt").exists()
    # Discarding again (or after the folder was deleted by hand) is harmless.
    assert client.post(f"/api/runs/{run['id']}/worktree/discard").status_code == 200
