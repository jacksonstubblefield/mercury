import { useEffect, useMemo, useRef, useState } from "react";
import { api, openExternal } from "../api";
import { timeAgo, useLoader, usePolling } from "../hooks";
import {
  ACTIVE_STATUSES,
  groupSessions,
  plainExcerpt,
  runLabel,
  runNeedingSummary,
  sessionCost,
  sessionSummary,
  type Session,
} from "../sessions";
import { taskPrompt, taskRef } from "../refs";
import { ancestorsOf, descendantIds, subtasksOf } from "../taskTree";
import { TASK_COLUMNS, type AgentRun, type Task, type TaskPriority, type TaskStatus } from "../types";
import { Markdown, TaskLinkContext, taskLinks } from "./Markdown";
import { CommandsProvider, hasShellBlock } from "./RunnableCode";
import { ImageStrip, MAX_IMAGES, MessageImages, usePastedImages } from "./PastedImages";
import { appendPaths, AttachButton } from "./AttachButton";

const COLUMN_LABEL = new Map(TASK_COLUMNS.map((c) => [c.status, c.label]));

interface Props {
  task: Task;
  /** All of the project's tasks: for the parent picker, the breadcrumb and the subtask list. */
  tasks: Task[];
  projectKey: string;
  canRunAgent: boolean;
  /** The task is in Scratch, so it can be moved to a project. */
  scratch: boolean;
  /** A conversation about moving the task to a project was started. */
  onMoveStarted: (run: AgentRun) => void;
  onClose: () => void;
  onSaved: () => void;
  /** A subtask was added, or this task was saved before opening another one. */
  onTasksChanged: () => void;
  /** Show another task (a parent or subtask) in this modal's place. */
  onOpenTask: (task: Task) => void;
  /** "Set up run…": open the New session form for the task, to add context or pick a model first. */
  onRunAgent: (task: Task) => void;
  /** "Run now" started a session on the task with the default model and permissions. */
  onRunStarted: (run: AgentRun) => void;
  onOpenRun: (runId: number) => void;
}

export function TaskModal({
  task,
  tasks,
  projectKey,
  canRunAgent,
  scratch,
  onMoveStarted,
  onClose,
  onSaved,
  onTasksChanged,
  onOpenTask,
  onRunAgent,
  onRunStarted,
  onOpenRun,
}: Props) {
  const [title, setTitle] = useState(task.title);
  const [description, setDescription] = useState(task.description);
  const [status, setStatus] = useState<TaskStatus>(task.status);
  const [priority, setPriority] = useState<TaskPriority>(task.priority);
  const [parentId, setParentId] = useState<number | null>(task.parent_id);
  const [subtaskDraft, setSubtaskDraft] = useState("");
  // Shown rendered when it has a command to run (MER-43), so its Run button is right there.
  const [preview, setPreview] = useState(() => hasShellBlock(task.description));
  // Pictures already saved on the task that are still kept, and new ones waiting for Save.
  const [kept, setKept] = useState<string[]>(task.images ?? []);
  const pasted = usePastedImages(MAX_IMAGES - kept.length, "one task");
  const fileInput = useRef<HTMLInputElement>(null);
  const [error, setError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [starting, setStarting] = useState(false);
  const [runError, setRunError] = useState<string | null>(null);
  const imagesChanged = kept.join() !== (task.images ?? []).join();
  const dirty =
    title !== task.title ||
    description !== task.description ||
    status !== task.status ||
    priority !== task.priority ||
    parentId !== task.parent_id ||
    imagesChanged ||
    pasted.images.length > 0;

  const ancestors = useMemo(() => ancestorsOf(tasks, task), [tasks, task]);
  const subtasks = useMemo(() => subtasksOf(tasks, task.id), [tasks, task.id]);
  // A task can go under any other task of the project except itself and its own subtasks.
  const parentOptions = useMemo(() => {
    const below = descendantIds(tasks, task.id);
    return tasks.filter((t) => t.id !== task.id && !below.has(t.id)).sort((a, b) => a.number - b.number);
  }, [tasks, task.id]);

  const runs = useLoader(() => api.runs(task.project_id, task.id), [task.project_id, task.id]);
  const sessions = useMemo(() => groupSessions(runs.data ?? []), [runs.data]);
  usePolling(runs.reload, 3000, sessions.some((s) => ACTIVE_STATUSES.has(s.latest.status)));

  // Finished sessions get a plain-language summary in the background. Ask for any still missing (older
  // sessions, or one that just finished), once per run while the task is open; the wrap-up shows meanwhile.
  const askedSummary = useRef(new Set<number>());
  useEffect(() => {
    const missing = sessions.map(runNeedingSummary).filter((r) => r != null && !askedSummary.current.has(r.id));
    if (!missing.length) return;
    for (const r of missing) askedSummary.current.add(r!.id);
    void Promise.allSettled(missing.map((r) => api.summarizeRun(r!.id))).then((results) => {
      if (results.some((r) => r.status === "fulfilled")) runs.reload();
    });
  }, [sessions, runs.reload]);

  /** Saves the task; null (with the error shown) if that failed. */
  async function save(): Promise<Task | null> {
    setSaving(true);
    setError(null);
    try {
      const saved = await api.updateTask(task.id, {
        title,
        description,
        status,
        priority,
        parent_id: parentId,
        // Only send the list when it changed, so pictures added elsewhere meanwhile aren't dropped.
        ...(imagesChanged ? { images: kept } : {}),
        ...(pasted.images.length ? { add_images: pasted.payload } : {}),
      });
      pasted.clear();
      setKept(saved.images);
      return saved;
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
      return null;
    } finally {
      setSaving(false);
    }
  }

  /** One press: save, then start a session on the task with the project's (else the app's) defaults. */
  async function runNow() {
    const saved = await save();
    if (!saved) return;
    setStarting(true);
    setRunError(null);
    try {
      onRunStarted(await api.startRun(saved.project_id, { prompt: taskPrompt(projectKey, saved), task_id: saved.id }));
    } catch (e) {
      setRunError(e instanceof Error ? e.message : String(e));
      setStarting(false);
    }
  }

  /** Scratch only: save, then start a conversation about moving the task to a project. */
  async function moveOut() {
    const saved = await save();
    if (!saved) return;
    setStarting(true);
    setRunError(null);
    try {
      onMoveStarted(await api.moveOut(saved.project_id, { task_id: saved.id }));
    } catch (e) {
      setRunError(e instanceof Error ? e.message : String(e));
      setStarting(false);
    }
  }

  /** Open a session in the Agents tab, keeping any edits made here. */
  async function openSession(session: Session) {
    if (dirty && title.trim() && !(await save())) return;
    onOpenRun(session.latest.id);
  }

  /** Show a parent or subtask instead, keeping any edits made here. */
  async function openTask(other: Task) {
    if (dirty && title.trim()) {
      if (!(await save())) return;
      onTasksChanged();
    }
    onOpenTask(other);
  }

  async function addSubtask() {
    const subtaskTitle = subtaskDraft.trim();
    if (!subtaskTitle) return;
    setError(null);
    try {
      await api.createTask(task.project_id, { title: subtaskTitle, parent_id: task.id });
      setSubtaskDraft("");
      onTasksChanged();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
  }

  async function remove() {
    const n = subtasks.length;
    const lifted = n ? ` Its ${n} subtask${n > 1 ? "s" : ""} will move up a level.` : "";
    if (!confirm(`Delete task "${task.title}"?${lifted}`)) return;
    await api.deleteTask(task.id);
    onSaved();
  }

  // Other tasks' refs (MER-12) in the description and session summaries open them here.
  const links = taskLinks(
    projectKey,
    tasks.filter((t) => t.id !== task.id),
    (t) => void openTask(t),
  );

  /**
   * Files are attached by path (MER-42): Mercury runs on the same machine, so the agent opens them itself.
   * The paths go at the end of the description, one per line.
   */
  function addPaths(paths: string[]) {
    setDescription((d) => appendPaths(d, paths));
  }

  /** Paths of dropped or pasted files that aren't pictures (pictures are attached as before). */
  function pathsOf(files: FileList): string[] {
    const pathFor = window.mercury?.pathForFile;
    if (!pathFor) return []; // a plain browser, or a desktop shell from before this change
    return [...files].filter((f) => !f.type.startsWith("image/")).map((f) => pathFor(f)).filter(Boolean);
  }

  // Screenshots can be pasted or dropped anywhere in the modal; other files add their paths.
  const dropHandlers = {
    ...pasted.handlers,
    onPaste: (e: React.ClipboardEvent) => {
      const paths = e.clipboardData.types.includes("text/plain") ? [] : pathsOf(e.clipboardData.files);
      if (paths.length) {
        e.preventDefault();
        addPaths(paths);
      }
      pasted.handlers.onPaste(e);
    },
    onDrop: (e: React.DragEvent) => {
      const paths = pathsOf(e.dataTransfer.files);
      if (paths.length) {
        e.preventDefault();
        addPaths(paths);
      }
      pasted.handlers.onDrop(e);
    },
  };

  return (
    <TaskLinkContext.Provider value={links}>
    <div className="modal-backdrop" onMouseDown={(e) => e.target === e.currentTarget && onClose()}>
      <div className="modal" {...dropHandlers}>
        <div className="row">
          <span className="task-crumbs faint">
            {ancestors.map((a) => (
              <span key={a.id}>
                <a href="#" title={a.title} onClick={(e) => (e.preventDefault(), void openTask(a))}>
                  {taskRef(projectKey, a)}
                </a>
                {" › "}
              </span>
            ))}
            {taskRef(projectKey, task)}
          </span>
          {task.github_url && (
            <a href="#" onClick={(e) => (e.preventDefault(), openExternal(task.github_url!))}>
              GitHub #{task.github_issue_number}
            </a>
          )}
        </div>
        <label>Title</label>
        <input className="task-title" value={title} onChange={(e) => setTitle(e.target.value)} />

        <div className="row">
          <div style={{ flex: 1 }}>
            <label>Status</label>
            <select value={status} onChange={(e) => setStatus(e.target.value as TaskStatus)}>
              {TASK_COLUMNS.map((c) => (
                <option key={c.status} value={c.status}>
                  {c.label}
                </option>
              ))}
            </select>
          </div>
          <div style={{ flex: 1 }}>
            <label>Priority</label>
            <select value={priority} onChange={(e) => setPriority(e.target.value as TaskPriority)}>
              {(["low", "medium", "high", "urgent"] as const).map((p) => (
                <option key={p} value={p}>
                  {p}
                </option>
              ))}
            </select>
          </div>
          <div style={{ flex: 2, minWidth: 0 }}>
            <label>Subtask of</label>
            <select value={parentId ?? ""} onChange={(e) => setParentId(e.target.value ? Number(e.target.value) : null)}>
              <option value="">Nothing (top level)</option>
              {parentOptions.map((t) => (
                <option key={t.id} value={t.id}>
                  {taskRef(projectKey, t)} · {t.title}
                </option>
              ))}
            </select>
          </div>
        </div>

        <div className="row" style={{ marginTop: 10 }}>
          <label style={{ margin: 0 }}>Description (Markdown) — the agent sees this</label>
          <span className="spacer" />
          <AttachButton
            onPaths={addPaths}
            className="small ghost"
            title="Add files' paths to the description, for the agent to open (or drop files anywhere here)"
          />
          <button className="btn small ghost" onClick={() => setPreview(!preview)}>
            {preview ? "Edit" : "Preview"}
          </button>
        </div>
        {preview ? (
          <div className="card" style={{ marginTop: 4, minHeight: 80 }} onDoubleClick={() => setPreview(false)}>
            {description ? (
              // Shell code blocks get a Run button (MER-43).
              <CommandsProvider projectId={task.project_id}>
                <Markdown>{description}</Markdown>
              </CommandsProvider>
            ) : (
              <span className="faint">Nothing yet.</span>
            )}
          </div>
        ) : (
          <textarea style={{ minHeight: 220 }} value={description} onChange={(e) => setDescription(e.target.value)} />
        )}

        <div className="row" style={{ marginTop: 10 }}>
          <label style={{ margin: 0 }}>
            Pictures{kept.length + pasted.images.length > 0 && <span className="faint"> ({kept.length + pasted.images.length})</span>}{" "}
            — sent to the agent with the task
          </label>
          <span className="spacer" />
          <button
            className="btn small ghost"
            disabled={kept.length + pasted.images.length >= MAX_IMAGES}
            onClick={() => fileInput.current?.click()}
          >
            Add…
          </button>
          <input
            ref={fileInput}
            type="file"
            accept="image/*"
            multiple
            hidden
            onChange={(e) => {
              void pasted.add([...(e.target.files ?? [])]);
              e.target.value = ""; // so picking the same file again still fires
            }}
          />
        </div>
        {kept.length + pasted.images.length > 0 ? (
          <div className="task-images">
            <MessageImages names={kept} onRemove={(name) => setKept(kept.filter((n) => n !== name))} />
            <ImageStrip images={pasted.images} onRemove={pasted.remove} />
          </div>
        ) : (
          <p className="faint task-images-hint">
            Paste or drop screenshots anywhere here, or use Add…. Dropped files that aren't pictures go into the
            description as paths.
          </p>
        )}
        {pasted.error && <p className="error-text">{pasted.error}</p>}

        <label>
          Subtasks
          {subtasks.length > 0 && (
            <span className="faint">
              {" "}
              ({subtasks.filter((t) => t.status === "done").length}/{subtasks.length} done)
            </span>
          )}
        </label>
        <div className="task-subtasks">
          {subtasks.map((t) => (
            <div
              key={t.id}
              className="task-subtask"
              role="button"
              tabIndex={0}
              title="Open this subtask"
              onClick={() => void openTask(t)}
              onKeyDown={(e) => (e.key === "Enter" || e.key === " ") && (e.preventDefault(), void openTask(t))}
            >
              <span className={`task-status ${t.status}`}>{COLUMN_LABEL.get(t.status)}</span>
              <span className="faint">{taskRef(projectKey, t)}</span>
              <span className="task-subtask-title">{t.title}</span>
              <SubtaskCount n={subtasksOf(tasks, t.id).length} />
            </div>
          ))}
          <input
            className="add-subtask"
            placeholder="+ Add subtask"
            value={subtaskDraft}
            onChange={(e) => setSubtaskDraft(e.target.value)}
            onKeyDown={(e) => e.key === "Enter" && void addSubtask()}
          />
        </div>

        {sessions.length > 0 && (
          <>
            <label>
              Agent sessions on this task <span className="faint">({sessions.length})</span>
            </label>
            <div className="task-sessions">
              {sessions.map((s) => (
                <TaskSession key={s.rootId} session={s} task={task} projectKey={projectKey} onOpen={() => void openSession(s)} />
              ))}
            </div>
          </>
        )}
        {runs.error && <p className="error-text">Couldn't load this task's agent sessions: {runs.error}</p>}
        {error && <p className="error-text">Couldn't save: {error}</p>}
        {runError && <p className="error-text">Couldn't start a session: {runError}</p>}

        <div className="modal-actions">
          <button className="btn danger" onClick={remove}>
            Delete
          </button>
          {scratch && (
            <button
              className="btn"
              disabled={!title.trim() || saving || starting}
              title="Start a conversation that helps move this task, and what goes with it, out of Scratch"
              onClick={() => void moveOut()}
            >
              Move to a project
            </button>
          )}
          <span className="spacer" />
          <div className="btn-pair" role="group" aria-label="Hand this task to a Claude agent">
            <button
              className="btn"
              disabled={!canRunAgent || saving || starting}
              title={
                canRunAgent
                  ? "Start a session on this task now, with your default model and permissions"
                  : "Set a local repo folder in project settings first"
              }
              onClick={() => void runNow()}
            >
              {starting ? "Starting…" : "▶ Run now"}
            </button>
            <button
              className="btn"
              disabled={!canRunAgent || saving || starting}
              title={
                canRunAgent
                  ? "Open the New session form first: add context, files or pictures, or pick a model"
                  : "Set a local repo folder in project settings first"
              }
              onClick={async () => {
                const saved = await save();
                if (saved) onRunAgent(saved);
              }}
            >
              Set up run…
            </button>
          </div>
          <button className="btn" onClick={onClose}>
            Cancel
          </button>
          <button
            className="btn primary"
            disabled={!title.trim() || saving}
            onClick={async () => {
              if (await save()) onSaved();
            }}
          >
            Save
          </button>
        </div>
      </div>
    </div>
    </TaskLinkContext.Provider>
  );
}

/** How many subtasks a subtask has of its own, if any. */
function SubtaskCount({ n }: { n: number }) {
  return n ? <span className="faint">{n} subtask{n > 1 ? "s" : ""}</span> : null;
}

const STATUS_NOTE: Partial<Record<string, string>> = {
  queued: "Starting…",
  running: "Claude is working on this now.",
  waiting_approval: "Waiting for you.",
  cancelled: "Stopped before Claude wrapped up.",
};

function TaskSession({
  session,
  task,
  projectKey,
  onOpen,
}: {
  session: Session;
  task: Task;
  projectKey: string;
  onOpen: () => void;
}) {
  const [expanded, setExpanded] = useState(false);
  const { runs, latest } = session;
  const cost = sessionCost(session);
  const summary = sessionSummary(session);
  const active = ACTIVE_STATUSES.has(latest.status);
  // Run now and Set up run… seed every session with the same prompt; only show prompts the user actually wrote.
  // (Sessions from before per-project ids were seeded with "Complete task T-<global id>:".)
  const seeded = [`Complete task ${taskRef(projectKey, task)}:`, `Complete task T-${task.id}:`];
  const opener = seeded.some((p) => runs[0].prompt.startsWith(p)) ? null : runLabel(runs[0]) || null;
  const followUps = runs.length - 1;
  // Mercury's plain-language summary when it has one, else the start of the agent's own wrap-up.
  const excerpt = summary.kind === "none" ? "" : (summary.headline ?? plainExcerpt(summary.text));
  const truncated =
    summary.kind !== "none" && (summary.headline != null || excerpt !== summary.text.replace(/\s+/g, " ").trim());

  return (
    <div
      className="task-session"
      role="button"
      tabIndex={0}
      title="Open this session in the Agents tab"
      onClick={onOpen}
      onKeyDown={(e) => (e.key === "Enter" || e.key === " ") && (e.preventDefault(), onOpen())}
    >
      <div className="row" style={{ fontSize: 12 }}>
        <span className={`status ${latest.status}`}>{latest.status.replace("_", " ")}</span>
        <span className="task-session-title" title={runLabel(runs[0])}>
          {opener ?? <span className="faint">Agent run</span>}
        </span>
        <span className="spacer" />
        {followUps > 0 && <span className="faint">+{followUps} follow-up{followUps > 1 ? "s" : ""}</span>}
        {cost > 0 && <span className="faint">${cost.toFixed(2)}</span>}
        <span className="faint">{timeAgo(latest.finished_at ?? latest.created_at)}</span>
        <span className="task-session-open">Open →</span>
      </div>

      {(active || summary.kind === "none") && (
        <div className="task-session-summary faint">{STATUS_NOTE[latest.status] ?? "No summary was recorded."}</div>
      )}
      {!active && summary.kind !== "none" && (
        <div className={`task-session-summary ${summary.kind === "error" ? "error-text" : summary.kind === "limit" ? "limit-text" : ""}`}>
          {expanded ? (
            <>
              {summary.headline && (
                <>
                  <p className="task-session-headline">{summary.headline}</p>
                  <div className="faint task-session-wrapup">Claude's wrap-up</div>
                </>
              )}
              <Markdown>{summary.text}</Markdown>
            </>
          ) : (
            excerpt
          )}
          {truncated && (
            <button
              className="btn small ghost task-session-more"
              onClick={(e) => {
                e.stopPropagation();
                setExpanded(!expanded);
              }}
            >
              {expanded ? "Less" : "More"}
            </button>
          )}
        </div>
      )}
    </div>
  );
}
