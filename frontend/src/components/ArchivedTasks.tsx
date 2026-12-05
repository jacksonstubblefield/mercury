import { useState } from "react";
import { timeAgo } from "../hooks";
import { taskRef } from "../refs";
import type { Project, Task } from "../types";

interface Props {
  project: Project;
  /** Archived tasks, newest first. */
  archived: Task[];
  byId: Map<number, Task>;
  onOpen: (task: Task) => void;
}

function doneDate(iso: string | null): string {
  if (!iso) return "";
  // Backend timestamps are UTC; older SQLite rows may lack the offset.
  const d = new Date(/[zZ]|[+-]\d\d:\d\d$/.test(iso) ? iso : iso + "Z");
  const sameYear = d.getFullYear() === new Date().getFullYear();
  return d.toLocaleDateString(undefined, { month: "short", day: "numeric", year: sameYear ? undefined : "numeric" });
}

/** The project's archived tasks as a plain list (MER-29). Clicking one opens it; move it out of Done to bring it back. */
export function ArchivedTasks({ project, archived, byId, onOpen }: Props) {
  const [query, setQuery] = useState("");
  const q = query.trim().toLowerCase();
  const shown = q
    ? archived.filter((t) => t.title.toLowerCase().includes(q) || taskRef(project.key, t).toLowerCase().includes(q))
    : archived;

  if (archived.length === 0) return <p className="empty">No archived tasks yet.</p>;

  return (
    <div className="archived-tasks">
      <div className="row">
        <input
          className="archived-filter"
          placeholder={`Filter ${archived.length} archived task${archived.length === 1 ? "" : "s"}`}
          value={query}
          onChange={(e) => setQuery(e.target.value)}
        />
        <span className="faint archived-hint">Move a task out of Done to bring it back to the board.</span>
      </div>
      {shown.length === 0 ? (
        <p className="empty">Nothing matches.</p>
      ) : (
        <ul className="list archived-list">
          {shown.map((t) => {
            const parent = t.parent_id === null ? undefined : byId.get(t.parent_id);
            return (
              <li key={t.id} onClick={() => onOpen(t)}>
                <span className="faint archived-ref">{taskRef(project.key, t)}</span>
                <span className="archived-title">
                  {t.title}
                  {parent && (
                    <span className="faint" title={`Subtask of ${taskRef(project.key, parent)}: ${parent.title}`}>
                      {" "}
                      ↳ {taskRef(project.key, parent)}
                    </span>
                  )}
                </span>
                <span className={`prio ${t.priority}`}>{t.priority}</span>
                <span className="faint archived-date" title={timeAgo(t.done_at)}>
                  {doneDate(t.done_at)}
                </span>
              </li>
            );
          })}
        </ul>
      )}
    </div>
  );
}
