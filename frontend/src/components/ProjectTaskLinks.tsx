import { useMemo, useState, type ReactElement } from "react";
import { api } from "../api";
import { useLoader, usePolling } from "../hooks";
import type { AgentRun, Project, Task } from "../types";
import { taskLinks, type TaskLinks } from "./Markdown";
import { TaskModal } from "./TaskModal";

/**
 * Project-wide task links (MER-39): task refs (MER-12) in Markdown that no view links itself,
 * such as docs in the Docs tab and the doc pop-up, open the task in a TaskModal over the current tab.
 * The board, Agents transcripts and TaskModal still provide their own, closer TaskLinkContext.
 *
 * It's a hook rather than a provider so ProjectView can put the context outside DocLinksProvider
 * (the doc pop-up needs it) and the modal inside it (task descriptions link docs).
 */
export function useProjectTaskLinks(
  project: Project,
  handlers: {
    onRunAgent: (task: Task) => void;
    onRunStarted: (run: AgentRun) => void;
    onMoveStarted: (run: AgentRun) => void;
    onOpenRun: (runId: number) => void;
  },
): { links: TaskLinks; modal: ReactElement | null } {
  const tasks = useLoader(() => api.tasks(project.id), [project.id]);
  // Agents create tasks mid-run; pick them up so their refs link before long.
  usePolling(tasks.reload, 15000);
  const [openId, setOpenId] = useState<number | null>(null);

  const links = useMemo(() => taskLinks(project.key, tasks.data, (t) => setOpenId(t.id)), [project.key, tasks.data]);
  const all = tasks.data ?? [];
  const open = openId === null ? undefined : all.find((t) => t.id === openId);

  const modal = open ? (
    <TaskModal
      key={open.id}
      task={open}
      tasks={all}
      projectKey={project.key}
      canRunAgent={!!project.repo_path}
      scratch={project.scratch}
      onMoveStarted={(run) => {
        setOpenId(null);
        handlers.onMoveStarted(run);
      }}
      onClose={() => setOpenId(null)}
      onSaved={() => {
        setOpenId(null);
        void tasks.reload();
      }}
      onTasksChanged={() => void tasks.reload()}
      onOpenTask={(t) => setOpenId(t.id)}
      onRunAgent={(t) => {
        setOpenId(null);
        handlers.onRunAgent(t);
      }}
      onRunStarted={(run) => {
        setOpenId(null);
        void tasks.reload();
        handlers.onRunStarted(run);
      }}
      onOpenRun={(id) => {
        setOpenId(null);
        handlers.onOpenRun(id);
      }}
    />
  ) : null;

  return { links, modal };
}
