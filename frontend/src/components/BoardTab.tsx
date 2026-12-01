import { useState } from "react";
import { api } from "../api";
import { useLoader } from "../hooks";
import { taskRef } from "../refs";
import { TASK_COLUMNS, type Project, type Task, type TaskStatus } from "../types";
import { Organizer } from "./Organizer";
import { TaskModal } from "./TaskModal";

interface Props {
  project: Project;
  onRunAgent: (task: Task) => void;
  /** "open" (from a task's session list) opens the session per the session_open_scroll setting. */
  onOpenRun: (runId: number, scroll?: "run" | "open") => void;
  onChanged: () => void;
}

export function BoardTab({ project, onRunAgent, onOpenRun, onChanged }: Props) {
  const tasks = useLoader(() => api.tasks(project.id), [project.id]);
  const [dragId, setDragId] = useState<number | null>(null);
  const [dropCol, setDropCol] = useState<TaskStatus | null>(null);
  const [openId, setOpenId] = useState<number | null>(null);
  const [drafts, setDrafts] = useState<Partial<Record<TaskStatus, string>>>({});
  const [showArchived, setShowArchived] = useState(false);

  const all = tasks.data ?? [];
  const byId = new Map(all.map((t) => [t.id, t]));
  const openTask = openId === null ? undefined : byId.get(openId);
  // Each parent's subtasks: how many, and how many are done.
  const subtaskCounts = new Map<number, { done: number; total: number }>();
  for (const t of all) {
    if (t.parent_id === null) continue;
    const c = subtaskCounts.get(t.parent_id) ?? { done: 0, total: 0 };
    c.total += 1;
    if (t.status === "done") c.done += 1;
    subtaskCounts.set(t.parent_id, c);
  }
  // Newest first: the one just archived is the one most likely wanted back.
  const archived = all.filter((t) => t.archived).sort((a, b) => (b.done_at ?? "").localeCompare(a.done_at ?? ""));

  async function moveTask(taskId: number, status: TaskStatus, beforeId: number | null) {
    const column = all.filter((t) => t.status === status && t.id !== taskId).sort((a, b) => a.position - b.position);
    const idx = beforeId === null ? column.length : column.findIndex((t) => t.id === beforeId);
    const prev = column[idx - 1]?.position;
    const next = column[idx]?.position;
    const position =
      prev === undefined && next === undefined ? 1 : prev === undefined ? next! - 1 : next === undefined ? prev + 1 : (prev + next) / 2;

    // Optimistic update, then persist.
    tasks.setData(
      all.map((t) => (t.id === taskId ? { ...t, status, position, archived: t.archived && status === "done" } : t)),
    );
    try {
      await api.updateTask(taskId, { status, position });
    } finally {
      void tasks.reload();
      onChanged();
    }
  }

  async function addTask(status: TaskStatus) {
    const title = drafts[status]?.trim();
    if (!title) return;
    setDrafts((d) => ({ ...d, [status]: "" }));
    await api.createTask(project.id, { title, status });
    void tasks.reload();
    onChanged();
  }

  function reload() {
    void tasks.reload();
    onChanged();
  }

  function card(t: Task) {
    const parent = t.parent_id === null ? undefined : byId.get(t.parent_id);
    const subs = subtaskCounts.get(t.id);
    return (
      <div
        key={t.id}
        className={`task-card ${t.archived ? "archived" : ""}`}
        draggable
        onDragStart={() => setDragId(t.id)}
        onDragEnd={() => setDragId(null)}
        // Nothing is placed among archived cards (they're ordered by date), so a drop there goes to the column.
        onDrop={
          t.archived
            ? undefined
            : (e) => {
                e.preventDefault();
                e.stopPropagation();
                setDropCol(null);
                if (dragId !== null && dragId !== t.id) void moveTask(dragId, t.status, t.id);
              }
        }
        onClick={() => setOpenId(t.id)}
      >
        {parent && (
          <button
            className="task-parent"
            title={`Subtask of ${taskRef(project.key, parent)}: ${parent.title}`}
            onClick={(e) => {
              e.stopPropagation();
              setOpenId(parent.id);
            }}
          >
            ↳ {taskRef(project.key, parent)} {parent.title}
          </button>
        )}
        <div>{t.title}</div>
        <div className="t-meta">
          <span className={`prio ${t.priority}`}>{t.priority}</span>
          {subs && (
            <span className={`task-subs ${subs.done === subs.total ? "all-done" : ""}`} title={`${subs.done} of ${subs.total} subtasks done`}>
              <svg width="12" height="12" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.5" aria-hidden>
                <path d="M2 4l1.5 1.5L6 3M2 11l1.5 1.5L6 10M8.5 4.5H14M8.5 11.5H14" />
              </svg>
              {subs.done}/{subs.total}
            </span>
          )}
          {t.github_issue_number && <span>#{t.github_issue_number}</span>}
          {t.images?.length > 0 && (
            <span className="task-pics" title={`${t.images.length} picture${t.images.length > 1 ? "s" : ""}`}>
              <svg width="12" height="12" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.5" aria-hidden>
                <rect x="1.75" y="2.75" width="12.5" height="10.5" rx="1.5" />
                <circle cx="5.5" cy="6.5" r="1.25" />
                <path d="M2.5 12.5l4-4 3 3 2-2 2.5 2.5" />
              </svg>
              {t.images.length}
            </span>
          )}
          <span className="spacer" />
          <span>{taskRef(project.key, t)}</span>
        </div>
      </div>
    );
  }

  if (tasks.error) return <p className="error-text">{tasks.error}</p>;

  return (
    <div className="board-wrap">
      <Organizer
        project={project}
        target="board"
        onChanged={reload}
        onOpenRun={onOpenRun}
      />
      <div className="board">
        {TASK_COLUMNS.map((col) => {
          const items = all
            .filter((t) => t.status === col.status && !t.archived)
            .sort((a, b) => a.position - b.position);
          return (
            <div
              key={col.status}
              className={`column ${dropCol === col.status ? "drop" : ""}`}
              onDragOver={(e) => {
                e.preventDefault();
                setDropCol(col.status);
              }}
              onDragLeave={() => setDropCol(null)}
              onDrop={(e) => {
                e.preventDefault();
                setDropCol(null);
                if (dragId !== null) void moveTask(dragId, col.status, null);
              }}
            >
              <div className="column-head">
                {col.label} <span className="badge">{items.length}</span>
              </div>
              <div className="column-body">
                {items.map(card)}
                <div className="add-task">
                  <input
                    placeholder="+ Add task"
                    value={drafts[col.status] ?? ""}
                    onChange={(e) => setDrafts((d) => ({ ...d, [col.status]: e.target.value }))}
                    onKeyDown={(e) => e.key === "Enter" && void addTask(col.status)}
                  />
                </div>
                {col.status === "done" && archived.length > 0 && (
                  <>
                    <button
                      className="btn small ghost archive-toggle"
                      aria-expanded={showArchived}
                      onClick={() => setShowArchived(!showArchived)}
                    >
                      {showArchived ? "Hide" : "Show"} {archived.length} archived
                    </button>
                    {showArchived && archived.map(card)}
                  </>
                )}
              </div>
            </div>
          );
        })}
      </div>

      {openTask && (
        <TaskModal
          key={openTask.id}
          task={openTask}
          tasks={all}
          projectKey={project.key}
          canRunAgent={!!project.repo_path}
          onClose={() => setOpenId(null)}
          onSaved={() => {
            setOpenId(null);
            reload();
          }}
          onTasksChanged={reload}
          onOpenTask={(t) => setOpenId(t.id)}
          onRunAgent={(t) => {
            setOpenId(null);
            onRunAgent(t);
          }}
          onOpenRun={(runId) => {
            setOpenId(null);
            onChanged();
            onOpenRun(runId, "open");
          }}
        />
      )}
    </div>
  );
}
