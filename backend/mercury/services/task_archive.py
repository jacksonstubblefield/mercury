"""Archiving done tasks: once a task has been Done for a while, it drops off the board.

Nothing is stored or deleted for this. `Task.done_at` records when the task moved to Done, and a task
counts as archived once that is older than the `archive_done_tasks_after_days` setting. So changing the
setting archives or brings back tasks straight away, and moving a task out of Done unarchives it.

done_at is kept by a before_flush hook, so every way of changing a task's status sets it.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timedelta, timezone

from sqlalchemy import event, text
from sqlalchemy.orm import Session as OrmSession

from ..models import Task, TaskRead, TaskStatus, utcnow
from . import preferences


def is_archived(task: Task, after_days: int, now: datetime) -> bool:
    """Whether the task has been Done for `after_days` or more. 0 days means tasks are never archived."""
    if not after_days or task.status != TaskStatus.done or task.done_at is None:
        return False
    done_at = task.done_at
    if done_at.tzinfo is None:  # SQLite hands datetimes back without their zone; they're stored as UTC
        done_at = done_at.replace(tzinfo=timezone.utc)
    return now - done_at >= timedelta(days=after_days)


def read(tasks: Iterable[Task]) -> list[TaskRead]:
    """Tasks as the API returns them, each marked as archived or not."""
    after_days = preferences.load().archive_done_tasks_after_days
    now = utcnow()
    return [TaskRead(**t.model_dump(), archived=is_archived(t, after_days, now)) for t in tasks]


def backfill(conn) -> None:
    """Date done tasks that have no done_at: ones from before it existed, or finished in an older Mercury
    sharing this database. The last edit is the closest record of when that happened."""
    conn.execute(text("UPDATE task SET done_at = updated_at WHERE status = 'done' AND done_at IS NULL"))
    conn.execute(text("UPDATE task SET done_at = NULL WHERE status != 'done' AND done_at IS NOT NULL"))


@event.listens_for(OrmSession, "before_flush")
def _stamp_done_at(session: OrmSession, _ctx, _instances) -> None:
    for o in (*session.new, *session.dirty):
        if not isinstance(o, Task):
            continue
        if o.status != TaskStatus.done:
            if o.done_at is not None:
                o.done_at = None
        elif o.done_at is None:
            o.done_at = utcnow()
