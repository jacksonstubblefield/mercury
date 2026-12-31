"""Finishing a worktree session: its branch's changes, commit, merge, push + PR, discard (MER-85, MER-D41).

Any run of the session works as `run_id`: follow-ups carry the session's branch and base.

`project_router` lists a project's worktrees and cleans up old ones (MER-87).
"""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, HTTPException
from sqlmodel import select

from ..models import ACTIVE_RUN_STATUSES, AgentRun, Project, ProjectKind, WorktreeCommit, WorktreePullRequest, WorktreeRemove
from ..services import commit_message, github
from ..services import source_control as scm
from ..services import worktree_cleanup as cleanup
from ..services import worktree_finish as finish
from ..services.gitinfo import GitError
from .deps import RunsDep, SessionDep, get_project_or_404

router = APIRouter(prefix="/api/runs/{run_id}/worktree", tags=["worktrees"])
project_router = APIRouter(prefix="/api/projects/{project_id}/worktrees", tags=["worktrees"])


def _git_call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except GitError as exc:
        raise HTTPException(409, str(exc)) from exc


def _session_branch(session, run_id: int) -> tuple[Project, AgentRun, finish.SessionBranch]:
    run = session.get(AgentRun, run_id)
    if run is None:
        raise HTTPException(404, "Run not found")
    if not run.branch or not run.base_branch:
        raise HTTPException(400, "This session doesn't run in a worktree.")
    project = session.get(Project, run.project_id)
    if project is None or not project.repo_path:
        raise HTTPException(400, "This project has no folder.")
    try:
        root = scm.require_root(project.repo_path)
        return project, run, finish.locate(root, run.branch, run.base_branch)
    except GitError as exc:
        raise HTTPException(400, str(exc)) from exc


def _busy(session, run: AgentRun) -> bool:
    """Whether Claude is still working in this session (any of its runs, found by the session's branch)."""
    return (
        session.exec(
            select(AgentRun.id).where(
                AgentRun.project_id == run.project_id,
                AgentRun.branch == run.branch,
                AgentRun.status.in_(ACTIVE_RUN_STATUSES),
            )
        ).first()
        is not None
    )


def _not_busy(session, run: AgentRun) -> None:
    if _busy(session, run):
        raise HTTPException(409, "Claude is still working in this session. Wait for it to finish, or stop it first.")


def _status(session, run: AgentRun, sb: finish.SessionBranch) -> dict:
    return {**_git_call(finish.status, sb), "busy": _busy(session, run)}


def _fresh(session, run_id: int) -> dict:
    _, run, sb = _session_branch(session, run_id)
    return _status(session, run, sb)


@router.get("")
def get_status(run_id: int, session: SessionDep):
    return _fresh(session, run_id)


@router.get("/file-changes")
def file_changes(run_id: int, session: SessionDep, path: str):
    """One file's changes on this branch since it left its base, uncommitted ones included."""
    _, _, sb = _session_branch(session, run_id)
    path_root = _git_call(finish.require_worktree, sb)
    since = _git_call(finish.merge_base, sb)
    return _git_call(scm.changes_since_commit, path_root, path, since=since)


@router.get("/file")
def file(run_id: int, session: SessionDep, path: str):
    _, _, sb = _session_branch(session, run_id)
    return _git_call(scm.read_file, _git_call(finish.require_worktree, sb), path)


@router.post("/commit")
def commit(run_id: int, body: WorktreeCommit, session: SessionDep):
    _, run, sb = _session_branch(session, run_id)
    _not_busy(session, run)
    result = _git_call(scm.commit, _git_call(finish.require_worktree, sb), body.message, stage_all=True)
    return {**result, "status": _status(session, run, sb)}


@router.post("/generate-message")
async def generate_message(run_id: int, session: SessionDep, runs: RunsDep):
    _, _, sb = _session_branch(session, run_id)
    path = _git_call(finish.require_worktree, sb)
    ctx = await asyncio.to_thread(_git_call, scm.changes_for_message, path)
    if not ctx["diff"].strip() and not ctx["stat"]:
        raise HTTPException(409, "There are no uncommitted changes to describe.")
    try:
        message = await commit_message.generate(path, ctx, runs.client_factory)
    except Exception as exc:  # SDK/CLI failures (not logged in, network, ...) become a readable error
        raise HTTPException(502, f"Couldn't generate a commit message: {exc}") from exc
    return {"message": message}


@router.post("/merge")
def merge(run_id: int, session: SessionDep):
    """Merge into the base branch in the main checkout. A conflict changes nothing and lists the files."""
    _, run, sb = _session_branch(session, run_id)
    _not_busy(session, run)
    result = _git_call(finish.merge, sb)
    return {**result, "status": _status(session, run, sb)}


@router.get("/pull-request")
def get_pull_request(run_id: int, session: SessionDep):
    project, _, sb = _session_branch(session, run_id)
    try:
        return {"pr": finish.find_pr(sb, project.github_repo)}
    except github.GitHubError as exc:
        raise HTTPException(502, str(exc)) from exc


@router.post("/pull-request")
def open_pull_request(run_id: int, body: WorktreePullRequest, session: SessionDep):
    project, run, sb = _session_branch(session, run_id)
    _not_busy(session, run)
    try:
        result = _git_call(finish.push_and_open_pr, sb, body.title, body.body, project.github_repo)
    except github.GitHubError as exc:
        # The push may have happened; say so, and show the branch as it is now.
        raise HTTPException(502, f"Couldn't open the PR: {exc}") from exc
    return {**result, "status": _status(session, run, sb)}


@router.post("/discard")
def discard(run_id: int, session: SessionDep):
    """Remove the worktree and delete the local branch."""
    _, run, sb = _session_branch(session, run_id)
    _not_busy(session, run)
    _git_call(finish.discard, sb)
    return _fresh(session, run_id)


# --------------------------------------------------------------------------- a project's worktrees (MER-87)


def _project(session, project_id: int) -> Project:
    project = get_project_or_404(session, project_id)
    if project.scratch or project.kind != ProjectKind.code or not project.repo_path:
        raise HTTPException(400, "This project doesn't use worktrees.")
    return project


@project_router.get("")
def list_worktrees(project_id: int, session: SessionDep):
    """The project's worktrees and the sessions in them, its sessions' leftover branches, and stray folders."""
    project = _project(session, project_id)
    return _git_call(cleanup.listing, session, project)


@project_router.post("/remove")
def remove_worktree(project_id: int, body: WorktreeRemove, session: SessionDep):
    """Remove a worktree Mercury made, with its folder and local branch. Returns the fresh list."""
    project = _project(session, project_id)
    if not body.path and not body.branch:
        raise HTTPException(400, "Say which worktree to remove.")
    try:
        _git_call(cleanup.remove, session, project, body.path, body.branch)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    return _git_call(cleanup.listing, session, project)


@project_router.post("/prune")
def prune_worktrees(project_id: int, session: SessionDep):
    """`git worktree prune`: forget worktrees whose folders were deleted. Returns the fresh list."""
    project = _project(session, project_id)
    _git_call(cleanup.prune, project)
    return _git_call(cleanup.listing, session, project)
