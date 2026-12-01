"""Subtasks: a task can sit under another task of the same project, and subtasks can have subtasks.

The tree is just `Task.parent_id`. These helpers keep it sound: a parent must be in the same project and
can't be the task itself or one of its subtasks (no loops), and deleting a task lifts its subtasks up to
its own parent instead of deleting them. Status isn't rolled up: a parent is done when someone says so.
"""

from __future__ import annotations

from typing import Optional

from sqlmodel import Session, select

from ..models import Task


class TaskTreeError(ValueError):
    """A parent that would break the tree."""


def descendant_ids(session: Session, task_id: int) -> set[int]:
    """Ids of every task under this one, at any depth."""
    found: set[int] = set()
    frontier = [task_id]
    while frontier:
        children = session.exec(select(Task.id).where(Task.parent_id.in_(frontier))).all()
        frontier = [c for c in children if c not in found and c != task_id]
        found.update(frontier)
    return found


def check_parent(session: Session, task: Task, parent_id: Optional[int]) -> Optional[Task]:
    """The parent `task` may be moved under (None for top level). Raises TaskTreeError when it can't."""
    if parent_id is None:
        return None
    parent = session.get(Task, parent_id)
    if parent is None or parent.project_id != task.project_id:
        raise TaskTreeError("The parent task isn't in this project.")
    if task.id is not None:
        if parent.id == task.id:
            raise TaskTreeError("A task can't be its own subtask.")
        if parent.id in descendant_ids(session, task.id):
            raise TaskTreeError("A task can't go under one of its own subtasks.")
    return parent


def lift_children(session: Session, task: Task, exclude: frozenset[int] = frozenset()) -> list[Task]:
    """Before `task` is deleted: move its subtasks up to its parent (or the top level). Returns them.

    `exclude` holds other tasks being deleted alongside it; a subtask never ends up under one of those."""
    parent_id = _nearest_kept_ancestor(session, task, set(exclude))
    children = session.exec(select(Task).where(Task.parent_id == task.id)).all()
    for child in children:
        child.parent_id = parent_id
        session.add(child)
    return list(children)


def _nearest_kept_ancestor(session: Session, task: Task, gone: set[int]) -> Optional[int]:
    """`task`'s closest ancestor that isn't in `gone` (None: the top level)."""
    parent_id, seen = task.parent_id, {task.id}
    while parent_id is not None and parent_id in gone:
        if parent_id in seen:
            return None
        seen.add(parent_id)
        parent = session.get(Task, parent_id)
        parent_id = parent.parent_id if parent else None
    return parent_id


def ancestor_ids(session: Session, task: Task) -> list[int]:
    """The task's parent, its parent's parent, and so on up to the top."""
    found: list[int] = []
    parent_id = task.parent_id
    while parent_id is not None and parent_id not in found and parent_id != task.id:
        found.append(parent_id)
        parent = session.get(Task, parent_id)
        parent_id = parent.parent_id if parent else None
    return found


def fold_children(session: Session, keep: Task, merged: list[Task]) -> None:
    """Before `merged` are folded into `keep` and deleted: their subtasks become keep's subtasks.

    keep itself climbs out from under any merged task, and a subtask that is keep or one of keep's
    ancestors goes up to the merged task's parent instead, so the tree never loops."""
    gone = {t.id for t in merged}
    keep.parent_id = _nearest_kept_ancestor(session, keep, gone)
    session.add(keep)
    above_keep = {keep.id, *ancestor_ids(session, keep)}
    for m in merged:
        for child in session.exec(select(Task).where(Task.parent_id == m.id)).all():
            if child.id in gone:
                continue
            child.parent_id = _nearest_kept_ancestor(session, m, gone) if child.id in above_keep else keep.id
            session.add(child)
