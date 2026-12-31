"""A project's leftover worktrees: listing them with their sessions, removing, pruning, project delete (MER-87)."""

from __future__ import annotations

import shutil
from pathlib import Path

from tests.test_agent_runs import FakeClient, _git, _wait_for
from mercury.services.workspaces import _on_rm_error
from tests.test_worktree_finish import _repo, _worktree_session


def _entries(client, project_id):
    r = client.get(f"/api/projects/{project_id}/worktrees")
    assert r.status_code == 200, r.text
    return r.json()


def test_lists_worktrees_with_their_sessions_and_removes_one(make_client, tmp_path):
    client = make_client(lambda opts: FakeClient(opts))
    repo = _repo(tmp_path)
    p, run = _worktree_session(client, repo)
    wt = Path(run["cwd"])
    # The user's own worktree is listed, but isn't Mercury's to remove.
    mine = tmp_path / "mine"
    _git(repo, "worktree", "add", "-q", "-b", "feature", str(mine))

    data = _entries(client, p["id"])
    assert data["is_repo"] and data["main_branch"] == "main" and data["missing"] == 0
    by_branch = {e["branch"]: e for e in data["entries"]}
    e = by_branch[run["branch"]]
    assert e["kind"] == "worktree" and e["mercury"] and e["exists"] and not e["busy"]
    assert (e["uncommitted"], e["ahead"], e["base"]) == (0, 0, "main")
    assert [s["root_run_id"] for s in e["sessions"]] == [run["id"]]
    assert e["sessions"][0]["task_ref"] and e["sessions"][0]["title"] == "List files"
    assert not by_branch["feature"]["mercury"] and by_branch["feature"]["sessions"] == []

    r = client.post(f"/api/projects/{p['id']}/worktrees/remove", json={"path": str(mine)})
    assert r.status_code == 409 and "didn't make" in r.json()["detail"]

    # Work in it shows up, so the UI can say what removing it loses.
    (wt / "a.txt").write_text("a\n")
    _git(wt, "add", ".")
    _git(wt, "commit", "-q", "-m", "a")
    (wt / "b.txt").write_text("b\n")
    e = {x["branch"]: x for x in _entries(client, p["id"])["entries"]}[run["branch"]]
    assert (e["uncommitted"], e["ahead"]) == (1, 1) and e["last_commit_at"]

    r = client.post(f"/api/projects/{p['id']}/worktrees/remove", json={"path": e["path"]})
    assert r.status_code == 200, r.text
    assert [x["branch"] for x in r.json()["entries"]] == ["feature"]
    assert not wt.exists() and _git(repo, "branch", "--list", run["branch"]).strip() == ""
    assert mine.exists()


def test_missing_folders_are_pruned_and_leftover_branches_removed(make_client, tmp_path):
    client = make_client(lambda opts: FakeClient(opts))
    repo = _repo(tmp_path)
    p, run = _worktree_session(client, repo)
    shutil.rmtree(run["cwd"])  # deleted by hand

    data = _entries(client, p["id"])
    assert data["missing"] == 1
    (e,) = data["entries"]
    assert e["kind"] == "worktree" and e["missing"] and not e["exists"] and e["uncommitted"] is None

    r = client.post(f"/api/projects/{p['id']}/worktrees/prune")
    assert r.status_code == 200, r.text
    assert r.json()["missing"] == 0
    # git forgot the worktree, but the session's branch is still there.
    (e,) = r.json()["entries"]
    assert e["kind"] == "branch" and e["branch"] == run["branch"] and e["path"] is None
    assert [s["root_run_id"] for s in e["sessions"]] == [run["id"]]

    r = client.post(f"/api/projects/{p['id']}/worktrees/remove", json={"branch": run["branch"]})
    assert r.status_code == 200, r.text
    assert r.json()["entries"] == []
    assert _git(repo, "branch", "--list", run["branch"]).strip() == ""


def test_stray_folders_are_listed_and_removable(make_client, tmp_path):
    client = make_client(lambda opts: FakeClient(opts))
    repo = _repo(tmp_path)
    p, run = _worktree_session(client, repo)
    stray = Path(run["cwd"]).parent / "999"
    (stray / "node_modules").mkdir(parents=True)
    (stray / "node_modules" / "x.js").write_text("x")

    entries = _entries(client, p["id"])["entries"]
    (folder,) = [e for e in entries if e["kind"] == "folder"]
    assert Path(folder["path"]) == stray and folder["mercury"]

    r = client.post(f"/api/projects/{p['id']}/worktrees/remove", json={"path": folder["path"]})
    assert r.status_code == 200, r.text
    assert not stray.exists() and [e["kind"] for e in r.json()["entries"]] == ["worktree"]

    r = client.post(f"/api/projects/{p['id']}/worktrees/remove", json={"path": folder["path"]})
    assert r.status_code == 404


def test_a_new_session_never_reuses_a_discarded_sessions_branch(make_client, tmp_path):
    client = make_client(lambda opts: FakeClient(opts))
    repo = _repo(tmp_path)
    p, run = _worktree_session(client, repo)
    assert client.post(f"/api/runs/{run['id']}/worktree/discard").status_code == 200
    again = client.post(
        f"/api/projects/{p['id']}/runs", json={"prompt": "go", "task_id": run["task_id"], "workspace": "worktree"}
    ).json()
    again = _wait_for(client, again["id"], {"succeeded"})
    assert again["branch"] == f"{run['branch']}-{again['id']}"
    # The old session still sees its own branch as gone, not the new one.
    st = client.get(f"/api/runs/{run['id']}/worktree").json()
    assert not st["exists"] and not st["branch_exists"]


def test_deleting_a_project_removes_its_worktrees_but_keeps_branches(make_client, tmp_path):
    client = make_client(lambda opts: FakeClient(opts))
    repo = _repo(tmp_path)
    p, run = _worktree_session(client, repo)
    wt = Path(run["cwd"])
    (wt / "a.txt").write_text("a\n")
    _git(wt, "add", ".")
    _git(wt, "commit", "-q", "-m", "a")
    project_folder = wt.parent

    r = client.delete(f"/api/projects/{p['id']}")
    assert r.status_code == 204, r.text
    assert not wt.exists() and not project_folder.exists()
    assert _git(repo, "worktree", "list", "--porcelain").count("worktree ") == 1
    assert _git(repo, "branch", "--list", run["branch"]).strip() != ""  # committed work stays


def test_deleting_a_project_whose_folder_is_gone_still_removes_its_worktree_folders(make_client, tmp_path):
    client = make_client(lambda opts: FakeClient(opts))
    repo = _repo(tmp_path)
    p, run = _worktree_session(client, repo)
    wt = Path(run["cwd"])
    shutil.rmtree(repo, onerror=_on_rm_error)  # git's object files are read-only on Windows

    r = client.delete(f"/api/projects/{p['id']}")
    assert r.status_code == 204, r.text
    assert not wt.exists()


def test_projects_sharing_a_repo_only_see_and_remove_their_own_worktrees(make_client, tmp_path):
    client = make_client(lambda opts: FakeClient(opts))
    repo = _repo(tmp_path)
    for sub in ("front", "back"):
        (repo / sub).mkdir()
        (repo / sub / "x.txt").write_text(sub)
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "subfolders")
    pa, run_a = _worktree_session(client, repo / "front", name="Front")
    pb, run_b = _worktree_session(client, repo / "back", name="Back")
    wt_b = Path(run_b["cwd"]).parent  # the worktree's top folder; the session runs in back/ inside it
    (wt_b / "back" / "wip.txt").write_text("not committed\n")

    entries = _entries(client, pa["id"])["entries"]
    assert [e["branch"] for e in entries] == [run_a["branch"]]
    r = client.post(f"/api/projects/{pa['id']}/worktrees/remove", json={"path": str(wt_b)})
    assert r.status_code == 404

    assert client.delete(f"/api/projects/{pa['id']}").status_code == 204
    assert (wt_b / "back" / "wip.txt").exists()  # the other project's uncommitted work is untouched
    assert [e["branch"] for e in _entries(client, pb["id"])["entries"]] == [run_b["branch"]]


def test_discard_deletes_the_folder_itself_when_git_cant(make_client, tmp_path, monkeypatch):
    from mercury.services import workspaces

    client = make_client(lambda opts: FakeClient(opts))
    repo = _repo(tmp_path)
    p, run = _worktree_session(client, repo)
    real_run = workspaces._run

    def failing_remove(root, *args, **kwargs):
        if args[:2] == ("worktree", "remove"):
            return real_run(root, "rev-parse", "--verify", "--quiet", "no-such-ref", ok=(0, 1, 128))
        return real_run(root, *args, **kwargs)

    monkeypatch.setattr(workspaces, "_run", failing_remove)
    r = client.post(f"/api/runs/{run['id']}/worktree/discard")
    assert r.status_code == 200, r.text
    assert not Path(run["cwd"]).exists()
    assert _git(repo, "worktree", "list", "--porcelain").count("worktree ") == 1
    assert _git(repo, "branch", "--list", run["branch"]).strip() == ""
