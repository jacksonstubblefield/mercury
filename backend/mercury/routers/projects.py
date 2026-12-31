from __future__ import annotations

import json

from fastapi import APIRouter, HTTPException
from sqlmodel import func, select

from ..models import (
    ACTIVE_RUN_STATUSES,
    AgentEvent,
    AgentRun,
    Project,
    ProjectCreate,
    ProjectOrder,
    ProjectRead,
    ProjectUpdate,
    Task,
    TaskStatus,
    utcnow,
)
from ..services import attachments, gitinfo, personal, projects, refs, scratch, source_control, workspaces, worktree_cleanup
from .deps import SessionDep, get_project_or_404

router = APIRouter(prefix="/api/projects", tags=["projects"])


def _to_read(session, project: Project) -> ProjectRead:
    open_tasks = session.exec(
        select(func.count()).select_from(Task).where(Task.project_id == project.id, Task.status != TaskStatus.done)
    ).one()
    active_runs = session.exec(
        select(func.count())
        .select_from(AgentRun)
        .where(AgentRun.project_id == project.id, AgentRun.status.in_(list(ACTIVE_RUN_STATUSES)))
    ).one()
    return ProjectRead(**project.model_dump(), open_tasks=open_tasks, active_runs=active_runs)


def _check_key(session, raw, project_id: int | None = None) -> str:
    try:
        key = refs.normalize_key(raw)
    except refs.ProjectKeyError as e:
        raise HTTPException(422, str(e)) from e
    if key in refs.taken_keys(session, exclude_project_id=project_id):
        raise HTTPException(409, f"Another project already uses the key {key}.")
    return key


@router.get("/suggest-key")
def suggest_key(name: str, session: SessionDep):
    """The key a new project called `name` would get if none is given."""
    return {"key": refs.suggest_key(name, refs.taken_keys(session))}


@router.get("", response_model=list[ProjectRead])
def list_projects(session: SessionDep):
    return [_to_read(session, p) for p in _ordered(session)]


def _ordered(session) -> list[Project]:
    return list(session.exec(select(Project).order_by(Project.position, Project.name, Project.id)).all())


@router.put("/order", response_model=list[ProjectRead])
def reorder_projects(body: ProjectOrder, session: SessionDep):
    """Put the projects in `ids` first, in that order; the rest follow in their current order."""
    current = _ordered(session)
    by_id = {p.id: p for p in current}
    first = [by_id[i] for i in dict.fromkeys(body.ids) if i in by_id]
    seen = {p.id for p in first}
    for pos, project in enumerate(first + [p for p in current if p.id not in seen]):
        if project.position != pos:
            project.position = pos
            session.add(project)
    session.commit()
    return [_to_read(session, p) for p in _ordered(session)]


def _setup_command(command: str | None) -> str | None:
    try:
        return workspaces.clean_setup_command(command)
    except workspaces.WorkspaceError as e:
        raise HTTPException(400, str(e)) from e


@router.post("", response_model=ProjectRead, status_code=201)
def create_project(body: ProjectCreate, session: SessionDep):
    key = _check_key(session, body.key) if body.key else None  # None: refs generates one
    setup = _setup_command(body.worktree_setup)
    return _to_read(session, projects.create(session, body.model_copy(update={"key": key, "worktree_setup": setup})))


@router.get("/{project_id}", response_model=ProjectRead)
def get_project(project_id: int, session: SessionDep):
    return _to_read(session, get_project_or_404(session, project_id))


@router.patch("/{project_id}", response_model=ProjectRead)
def update_project(project_id: int, body: ProjectUpdate, session: SessionDep):
    project = get_project_or_404(session, project_id)
    changes = body.model_dump(exclude_unset=True)
    if "default_workspace" in changes and changes["default_workspace"] is None:
        del changes["default_workspace"]  # it always has a value; null leaves it as it is
    if "worktree_setup" in changes:
        changes["worktree_setup"] = _setup_command(changes["worktree_setup"])
    if "key" in changes:
        changes["key"] = _check_key(session, changes["key"], project_id)
    if project.scratch:
        # Settings forms send every field, so only an actual change is refused.
        if any(f in changes and changes[f] != getattr(project, f) for f in ("name", "status")):
            raise HTTPException(400, "Scratch is built in: it can't be renamed, paused or archived.")
        if "repo_path" in changes and not (changes["repo_path"] or "").strip():
            changes["repo_path"] = str(scratch.default_folder())  # blank means back to Mercury's own folder
    if project.scratch and changes.get("kind", project.kind) != project.kind:
        raise HTTPException(400, "Scratch is built in: it can't become a coding or personal project.")
    project.sqlmodel_update(changes)
    scratch.prepare_folder(project)
    if not project.scratch:
        personal.assign_folder(project)  # blank means Mercury's own folder, as for Scratch
        personal.prepare_folder(project)
    if not project.scratch:  # its folder may sit inside some unrelated checkout (e.g. a home-folder repo)
        projects.detect_github_repo(project)
    project.updated_at = utcnow()
    session.add(project)
    session.commit()
    session.refresh(project)
    return _to_read(session, project)


@router.delete("/{project_id}", status_code=204)
def delete_project(project_id: int, session: SessionDep):
    project = get_project_or_404(session, project_id)
    if project.scratch:
        raise HTTPException(400, "Scratch is built in and can't be deleted.")
    runs = session.exec(select(AgentRun).where(AgentRun.project_id == project_id)).all()
    tasks = session.exec(select(Task).where(Task.project_id == project_id)).all()
    images = [name for run in runs for name in run.images] + [name for task in tasks for name in task.images]
    # Messages sent while a run was working keep their pictures in the run's events.
    queued = session.exec(
        select(AgentEvent.payload)
        .join(AgentRun)
        .where(AgentRun.project_id == project_id, AgentEvent.kind == "queued_message")
    ).all()
    images += [name for payload in queued for name in json.loads(payload)["images"]]
    # Its worktree folders go with it; their branches stay in the repo with any committed work (MER-87).
    if any(run.branch for run in runs) or worktree_cleanup.has_folder(project):
        if worktree_cleanup.busy_sessions(session, project):
            raise HTTPException(409, "Claude is still working in one of this project's worktrees. Stop it first.")
        worktree_cleanup.remove_for_project(session, project)
    session.delete(project)
    session.commit()
    attachments.delete(images)


@router.get("/{project_id}/git")
def project_git(project_id: int, session: SessionDep):
    project = get_project_or_404(session, project_id)
    if not project.repo_path:
        raise HTTPException(400, "This project has no local repository folder.")
    try:
        return {"is_repo": True, **gitinfo.repo_summary(project.repo_path)}
    except gitinfo.NotARepoError:
        return {"is_repo": False}  # a normal state for a new project, not an error
    except gitinfo.GitError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get("/{project_id}/worktree-support")
def worktree_support(project_id: int, session: SessionDep):
    """Whether this project's sessions can run in their own git worktree. The UI hides the choice when not."""
    project = get_project_or_404(session, project_id)
    reason = workspaces.worktree_unavailable_reason(project)
    uncommitted = 0
    if reason is None:  # so New session can say what won't come along
        try:
            root = source_control.repo_root(project.repo_path)
            uncommitted = workspaces.uncommitted_count(root) if root else 0
        except gitinfo.GitError:
            pass
    return {"available": reason is None, "reason": reason, "uncommitted": uncommitted}
