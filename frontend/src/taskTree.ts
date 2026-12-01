// Subtasks (backend: services/task_tree.py): a task's parent_id points at the task it sits under.
import { TASK_COLUMNS, type Task } from "./types";

const COLUMN_ORDER = new Map(TASK_COLUMNS.map((c, i) => [c.status, i]));

/** The task's direct subtasks, in board order (column, then position). */
export function subtasksOf(tasks: Task[], id: number): Task[] {
  return tasks
    .filter((t) => t.parent_id === id)
    .sort((a, b) => COLUMN_ORDER.get(a.status)! - COLUMN_ORDER.get(b.status)! || a.position - b.position);
}

/** Ids of every task under this one, at any depth. */
export function descendantIds(tasks: Task[], id: number): Set<number> {
  const found = new Set<number>();
  let frontier = [id];
  while (frontier.length) {
    const next = tasks.filter((t) => t.parent_id !== null && frontier.includes(t.parent_id) && !found.has(t.id) && t.id !== id);
    next.forEach((t) => found.add(t.id));
    frontier = next.map((t) => t.id);
  }
  return found;
}

/** The task's parent, grandparent and so on, top-most first. */
export function ancestorsOf(tasks: Task[], task: Task): Task[] {
  const byId = new Map(tasks.map((t) => [t.id, t]));
  const chain: Task[] = [];
  let parent = task.parent_id === null ? undefined : byId.get(task.parent_id);
  while (parent && parent.id !== task.id && !chain.includes(parent)) {
    chain.unshift(parent);
    parent = parent.parent_id === null ? undefined : byId.get(parent.parent_id);
  }
  return chain;
}
