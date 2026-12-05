from __future__ import annotations

import logging
from typing import Optional

from fastapi import APIRouter, HTTPException
from sqlmodel import select

from ..models import Task, TaskCreate, TaskRead, TaskSuggestion, TaskSuggestionRequest, TaskUpdate, utcnow
from ..services import attachments, task_archive, task_suggestions, task_tree
from ..services.mercury_tools import next_position
from .deps import RunsDep, SessionDep, get_project_or_404

router = APIRouter(prefix="/api", tags=["tasks"])
log = logging.getLogger(__name__)

# Pictures one task can hold. A run on the task sends them all with its first message.
MAX_TASK_IMAGES = attachments.MAX_IMAGES


def _check_parent(session, task: Task, parent_id: int | None) -> None:
    try:
        task_tree.check_parent(session, task, parent_id)
    except task_tree.TaskTreeError as exc:
        raise HTTPException(400, str(exc)) from exc


def _save_images(images: list[str], room: int) -> list[str]:
    if not images:
        return []
    try:
        return attachments.save_images(images, limit=max(room, 0), where="one task")
    except attachments.AttachmentError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get("/projects/{project_id}/tasks", response_model=list[TaskRead])
def list_tasks(project_id: int, session: SessionDep):
    get_project_or_404(session, project_id)
    query = select(Task).where(Task.project_id == project_id).order_by(Task.position, Task.id)
    return task_archive.read(session.exec(query).all())


@router.post("/projects/{project_id}/tasks", response_model=TaskRead, status_code=201)
def create_task(project_id: int, body: TaskCreate, session: SessionDep):
    get_project_or_404(session, project_id)
    task = Task.model_validate(body.model_dump(exclude={"add_images"}), update={"project_id": project_id})
    _check_parent(session, task, task.parent_id)
    if "position" not in body.model_fields_set:
        task.position = next_position(session, project_id, task.status)
    task.images = _save_images(body.add_images, MAX_TASK_IMAGES)
    session.add(task)
    try:
        session.commit()
    except Exception:
        attachments.delete(task.images)
        raise
    session.refresh(task)
    return task_archive.read([task])[0]


@router.post("/projects/{project_id}/suggest-task", response_model=Optional[TaskSuggestion])
async def suggest_task(project_id: int, body: TaskSuggestionRequest, session: SessionDep, runs: RunsDep):
    """One task to do in the time the user has; null when there's nothing (left) to pick from."""
    project = get_project_or_404(session, project_id)
    tasks = task_suggestions.candidates(session, project, body.exclude)
    try:
        return await task_suggestions.suggest(project, tasks, body.minutes, runs.client_factory)
    except Exception as exc:
        log.warning("Couldn't suggest a task for project %s", project_id, exc_info=True)
        raise HTTPException(502, f"Couldn't pick a task: {exc}") from exc


def _get_task(session, task_id: int) -> Task:
    task = session.get(Task, task_id)
    if task is None:
        raise HTTPException(404, "Task not found")
    return task


@router.get("/tasks/{task_id}", response_model=TaskRead)
def get_task(task_id: int, session: SessionDep):
    return task_archive.read([_get_task(session, task_id)])[0]


@router.patch("/tasks/{task_id}", response_model=TaskRead)
def update_task(task_id: int, body: TaskUpdate, session: SessionDep):
    task = _get_task(session, task_id)
    changes = body.model_dump(exclude_unset=True, exclude={"images", "add_images"})
    if "parent_id" in changes:
        _check_parent(session, task, changes["parent_id"])
    current = list(task.images or [])
    kept = current
    if body.images is not None:
        unknown = [n for n in body.images if n not in current]
        if unknown:
            raise HTTPException(400, "Some of those pictures aren't attached to this task. Reload it and try again.")
        kept = list(dict.fromkeys(body.images))
    removed = [n for n in current if n not in kept]
    added = _save_images(body.add_images, MAX_TASK_IMAGES - len(kept))
    # A task moved to another column without saying where goes to the end of it.
    if body.status is not None and body.status != task.status and "position" not in changes:
        changes["position"] = next_position(session, task.project_id, body.status)
    task.sqlmodel_update(changes)
    task.images = kept + added  # a new list, so the JSON column is saved
    task.updated_at = utcnow()
    session.add(task)
    try:
        session.commit()
    except Exception:
        attachments.delete(added)
        raise
    attachments.delete(removed)
    session.refresh(task)
    return task_archive.read([task])[0]


@router.delete("/tasks/{task_id}", status_code=204)
def delete_task(task_id: int, session: SessionDep):
    task = _get_task(session, task_id)
    images = list(task.images or [])
    task_tree.lift_children(session, task)  # its subtasks move up a level rather than going with it
    session.delete(task)
    session.commit()
    attachments.delete(images)
