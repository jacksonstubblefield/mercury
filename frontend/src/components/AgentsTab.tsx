import { createContext, useCallback, useContext, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { api, ApiError } from "../api";
import { timeAgo, useLoader, useMarkSeen, usePolling } from "../hooks";
import { ACTIVE_STATUSES as ACTIVE, groupSessions, resultAuthFailed, resultHitLimit, runLabel, type Session } from "../sessions";
import { taskPrompt, taskRef } from "../refs";
import type {
  AgentEvent,
  AgentModel,
  AgentRun,
  PermissionMode,
  Preferences,
  Project,
  RunWorkspace,
  SessionOpenScroll,
  StreamMessage,
  Task,
} from "../types";
import { TASK_COLUMNS } from "../types";
import { BUILT_IN_DEFAULT_MODE, MODES, modeInfo } from "../permissions";
import { AGENT_MODELS, BUILT_IN_DEFAULT_MODEL, modelInfo, modelLabel } from "../agentModels";
import { AttachButton } from "./AttachButton";
import { ClaudeSignIn } from "./ClaudeSignIn";
import { useSkillPicker } from "./SkillPicker";
import { Markdown, TaskLinkContext, taskLinks } from "./Markdown";
import { MoveOutButton } from "./MoveOutButton";
import { ImageStrip, MessageImages, usePastedImages } from "./PastedImages";
import { QUESTION_TOOL, QuestionCard } from "./QuestionCard";
import { RememberedCard, RememberOffer } from "./Remembered";
import { ChangesPanel, EditCard, FilesContext, type FileEdit, fileEditsFrom, isEditTool, pathKey } from "./SessionChanges";
import { TaskModal } from "./TaskModal";
import { useFocusMode, useFocusShortcut } from "../focusMode";
import { WORKSPACES, useWorktreeSupport, workspaceInfo } from "../workspaces";

function ModeSelect({
  value,
  onChange,
  title,
  className,
}: {
  value: PermissionMode;
  onChange: (mode: PermissionMode) => void;
  title?: string;
  className?: string;
}) {
  return (
    <select className={className} value={value} onChange={(e) => onChange(e.target.value as PermissionMode)} title={title}>
      {MODES.map((m) => (
        <option key={m.value} value={m.value}>
          {m.label}
        </option>
      ))}
    </select>
  );
}

function ModelSelect({
  value,
  onChange,
  title,
  className,
  disabled,
}: {
  value: string;
  onChange: (model: AgentModel) => void;
  title?: string;
  className?: string;
  disabled?: boolean;
}) {
  return (
    <select
      className={className}
      value={value}
      onChange={(e) => onChange(e.target.value as AgentModel)}
      title={title}
      disabled={disabled}
    >
      {/* A session started on a model that's no longer offered still shows what it ran on. */}
      {!modelInfo(value) && <option value={value}>{modelLabel(value)}</option>}
      {AGENT_MODELS.map((m) => (
        <option key={m.value} value={m.value}>
          {m.label}
        </option>
      ))}
    </select>
  );
}

/** Next to a field label: "Default" when the choice is the default, else a link that makes it the default. */
function DefaultLink({
  isDefault,
  projectHasOwn,
  what,
  onMakeDefault,
}: {
  isDefault: boolean;
  projectHasOwn: boolean;
  what: string;
  onMakeDefault: () => void;
}) {
  if (isDefault) return <span className="faint">{projectHasOwn ? "Project default" : "Default"}</span>;
  return (
    <button
      className="link-btn"
      onClick={onMakeDefault}
      title={
        projectHasOwn
          ? `Preselect this ${what} for new sessions in this project`
          : `Preselect this ${what} for new sessions (projects can override it in Settings)`
      }
    >
      {projectHasOwn ? "Make project default" : "Make default"}
    </button>
  );
}

/** Enter sends, Shift+Enter adds a line (as in Claude Code). */
function isSendKey(e: React.KeyboardEvent) {
  return e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing;
}

function errorText(e: unknown) {
  return e instanceof Error ? e.message : String(e);
}

// ------------------------------------------------------------------------- sessions

/** `fresh`: a session just started here, which follows its output rather than opening per the setting. */
type View = { kind: "new" } | { kind: "session"; rootId: number; fresh?: boolean };
type Jump = { runId: number; smooth: boolean; nonce: number };

/**
 * Show the session containing `runId`. "run" scrolls to that run's message (links from the board and
 * docs); "open" opens it like a click in the session list, where the `session_open_scroll` setting says.
 * A new `nonce` reopens it even if it's the same run.
 */
export type FocusRequest = { runId: number; nonce: number; scroll: "run" | "open" };

/** Used until the saved preferences load, or if they can't. Mirrors `Preferences` in models.py. */
const BUILT_IN_OPEN_SCROLL: SessionOpenScroll = "last_message";

interface Props {
  project: Project;
  initialTask: Task | null;
  onConsumeInitialTask: () => void;
  focus: FocusRequest | null;
  /** Open the New session form for a task (as "Set up run…" on the board does). */
  onRunAgent: (task: Task) => void;
  /** Open the session containing a run. */
  onOpenRun: (runId: number) => void;
  /** The session on screen moved to another project (out of Scratch). */
  onMoved: (run: AgentRun) => void;
  onChanged: () => void;
}

export function AgentsTab({
  project,
  initialTask,
  onConsumeInitialTask,
  focus,
  onRunAgent,
  onOpenRun,
  onMoved,
  onChanged,
}: Props) {
  const runs = useLoader(() => api.runs(project.id), [project.id]);
  const tasks = useLoader(() => api.tasks(project.id), [project.id]);
  // Where a session opens. Sessions wait for it (it's a local read), so they don't open in one place and jump.
  const prefs = useLoader(() => api.preferences(), []);
  const prefsSettled = !!prefs.data || !!prefs.error;
  const openScroll = prefs.data?.session_open_scroll ?? BUILT_IN_OPEN_SCROLL;
  const sessions =useMemo(() => groupSessions(runs.data ?? []), [runs.data]);
  const [view, setView] = useState<View | null>(initialTask ? { kind: "new" } : null);
  const [jump, setJump] = useState<Jump | null>(
    focus?.scroll === "run" ? { runId: focus.runId, smooth: false, nonce: 0 } : null,
  );

  const anyActive = (runs.data ?? []).some((r) => ACTIVE.has(r.status));
  usePolling(runs.reload, 3000, anyActive);

  // Runs move their task along the board, including ones that finish while another session is open.
  const runStates = (runs.data ?? []).map((r) => `${r.id}:${r.status}`).join();
  const reloadTasks = tasks.reload;
  useEffect(() => {
    if (runStates) void reloadTasks();
  }, [runStates, reloadTasks]);

  // A later focus request (e.g. a sidebar click while this tab is open) switches sessions. The run may be
  // newer than our list, so reload once if it's missing.
  const handledFocus = useRef(focus?.nonce ?? null);
  const reloadedFor = useRef<number | null>(null);
  useEffect(() => {
    if (!focus || focus.nonce === handledFocus.current || !runs.data) return;
    const target = sessions.find((s) => s.runs.some((r) => r.id === focus.runId));
    if (!target) {
      if (reloadedFor.current !== focus.nonce) {
        reloadedFor.current = focus.nonce;
        void runs.reload();
      }
      return;
    }
    handledFocus.current = focus.nonce;
    setView({ kind: "session", rootId: target.rootId });
    setJump(focus.scroll === "run" ? { runId: focus.runId, smooth: false, nonce: focus.nonce } : null);
  }, [focus, sessions, runs.data, runs.reload]);

  // Pick what to show once runs have loaded: the focused run's session, else the latest session.
  const focusRunId = focus?.runId ?? null;
  useEffect(() => {
    if (view !== null || !runs.data) return;
    const focused = focusRunId ? sessions.find((s) => s.runs.some((r) => r.id === focusRunId)) : undefined;
    const pick = focused ?? sessions[0];
    setView(pick ? { kind: "session", rootId: pick.rootId } : { kind: "new" });
  }, [view, runs.data, sessions, focusRunId]);

  // "Set up run…" from the board opens the New session form for that task.
  useEffect(() => {
    if (initialTask) setView({ kind: "new" });
  }, [initialTask]);

  const current = view?.kind === "session" ? sessions.find((s) => s.rootId === view.rootId) : undefined;

  // The session on screen is gone from the list: it was moved to a project, so follow it there.
  const goneId = view?.kind === "session" && runs.data && !current ? view.rootId : null;
  const moved = useRef(onMoved);
  moved.current = onMoved;
  const reloadRuns = runs.reload;
  useEffect(() => {
    if (goneId === null) return;
    let live = true;
    api
      .run(goneId)
      .then((run) => {
        if (!live) return;
        if (run.project_id !== project.id) moved.current(run);
        else void reloadRuns(); // the list was loaded before this session started
      })
      .catch(() => live && setView(null));
    return () => {
      live = false;
    };
  }, [goneId, project.id, reloadRuns]);

  // Opening a finished session counts as seeing it, which takes it off the sidebar's Sessions list.
  const unseenId = current && !ACTIVE.has(current.latest.status) && !current.latest.seen ? current.latest.id : null;
  const { setData: setRuns } = runs;
  useMarkSeen(unseenId, (run) => {
    setRuns((prev) => prev?.map((r) => (r.id === run.id ? run : r)));
    onChanged();
  });

  const addRun = (run: AgentRun) => {
    runs.setData((prev) => [run, ...(prev ?? []).filter((r) => r.id !== run.id)]);
    void runs.reload();
    onChanged();
  };

  const refresh = useCallback(() => {
    void runs.reload();
    void tasks.reload();
    onChanged();
  }, [runs.reload, tasks.reload, onChanged]);

  function jumpTo(session: Session, runId: number) {
    const already = current?.rootId === session.rootId;
    if (!already) setView({ kind: "session", rootId: session.rootId });
    setJump({ runId, smooth: already, nonce: Date.now() });
  }

  /** A conversation about moving something out of Scratch was started here: show it. */
  function startedMove(run: AgentRun) {
    setOpenTaskId(null);
    setView({ kind: "session", rootId: run.id, fresh: true });
    setJump(null);
    addRun(run);
  }

  const taskRefs = useMemo(
    () => new Map((tasks.data ?? []).map((t) => [t.id, taskRef(project.key, t)])),
    [tasks.data, project.key],
  );

  // ---- tasks the agent created ("spun off"), shown as cards in the transcript
  const [openTaskId, setOpenTaskId] = useState<number | null>(null);
  const openTask = openTaskId === null ? undefined : tasks.data?.find((t) => t.id === openTaskId);
  const openTaskModal = (task: Task) => setOpenTaskId(task.id);
  // Task refs (MER-12) in the transcript open the task too.
  const links = taskLinks(project.key, tasks.data, openTaskModal);
  const spunOff: SpunOffTasks = {
    projectKey: project.key,
    byRef: links.byRef,
    canRun: !!project.repo_path,
    // Runs come newest first, so this is the newest session on the task.
    sessionFor: (taskId) => runs.data?.find((r) => r.task_id === taskId && r.purpose === "work"),
    open: openTaskModal,
    // One press: the project's (else the app's) default model and permissions, and the user stays put.
    run: async (task) => addRun(await api.startRun(project.id, { prompt: taskPrompt(project.key, task), task_id: task.id })),
    openSession: onOpenRun,
  };

  return (
    <div className="agents">
      <div className="agents-side">
        <button className="btn primary" disabled={view?.kind === "new"} onClick={() => setView({ kind: "new" })}>
          + New session
        </button>
        <div className="card run-list">
          {sessions.map((s) => (
            <SessionItem
              key={s.rootId}
              session={s}
              taskLabel={s.latest.task_id != null ? taskRefs.get(s.latest.task_id) : undefined}
              selected={s.rootId === current?.rootId}
              onSelect={() => {
                setView({ kind: "session", rootId: s.rootId });
                setJump(null);
              }}
              onJump={(runId) => jumpTo(s, runId)}
            />
          ))}
          {runs.data?.length === 0 && <p className="faint" style={{ padding: 8 }}>No sessions yet.</p>}
        </div>
      </div>

      {view?.kind === "new" ? (
        <NewSession
          project={project}
          tasks={tasks.data ?? []}
          initialTask={initialTask}
          onConsumeInitialTask={onConsumeInitialTask}
          onProjectChanged={onChanged}
          onCancel={sessions.length ? () => setView({ kind: "session", rootId: sessions[0].rootId }) : undefined}
          onStarted={(run) => {
            setView({ kind: "session", rootId: run.id, fresh: true });
            setJump(null);
            addRun(run);
          }}
        />
      ) : current && prefsSettled ? (
        <SpunOffContext.Provider value={spunOff}>
        <TaskLinkContext.Provider value={links}>
        <SessionView
          key={current.rootId}
          project={project}
          session={current}
          task={tasks.data?.find((t) => t.id === current.latest.task_id)}
          openAt={view?.kind === "session" && view.fresh ? "bottom" : openScroll}
          jump={jump}
          onSent={(run) => {
            setJump(null);
            addRun(run);
          }}
          onTaskSaved={(task) => {
            tasks.setData((prev) => prev?.map((t) => (t.id === task.id ? task : t)));
            void tasks.reload();
            onChanged();
          }}
          onMoveStarted={startedMove}
          onChanged={refresh}
        />
        </TaskLinkContext.Provider>
        </SpunOffContext.Provider>
      ) : (
        <div className="run-view empty">Loading…</div>
      )}

      {openTask && (
        <TaskModal
          key={openTask.id}
          task={openTask}
          tasks={tasks.data ?? []}
          projectKey={project.key}
          canRunAgent={!!project.repo_path}
          scratch={project.scratch}
          onMoveStarted={startedMove}
          onClose={() => setOpenTaskId(null)}
          onSaved={() => {
            setOpenTaskId(null);
            refresh();
          }}
          onTasksChanged={refresh}
          onOpenTask={(t) => setOpenTaskId(t.id)}
          onRunAgent={(t) => {
            setOpenTaskId(null);
            onRunAgent(t);
          }}
          onRunStarted={(run) => {
            setOpenTaskId(null);
            setView({ kind: "session", rootId: run.id, fresh: true });
            setJump(null);
            addRun(run);
            void tasks.reload();
          }}
          onOpenRun={(runId) => {
            setOpenTaskId(null);
            onOpenRun(runId);
          }}
        />
      )}
    </div>
  );
}

function SessionItem({
  session,
  taskLabel,
  selected,
  onSelect,
  onJump,
}: {
  session: Session;
  /** The linked task's id (e.g. MER-12), if it still exists. */
  taskLabel?: string;
  selected: boolean;
  onSelect: () => void;
  onJump: (runId: number) => void;
}) {
  const { runs, latest } = session;
  const cost = runs.reduce((sum, r) => sum + (r.cost_usd ?? 0), 0);
  return (
    <div className={`run-item ${selected ? "active" : ""}`} onClick={onSelect}>
      <div className="prompt">{runLabel(runs[0])}</div>
      <div className="row run-item-meta">
        <span className={`status ${latest.status}`}>{latest.status.replace("_", " ")}</span>
        {taskLabel && <span className="faint">{taskLabel}</span>}
        {runs.length > 1 && <span className="faint">{runs.length} messages</span>}
        <span className="spacer" />
        {cost > 0 && <span className="faint">${cost.toFixed(2)}</span>}
        <span className="faint">{timeAgo(latest.created_at)}</span>
      </div>
      {selected && runs.length > 1 && (
        <div className="bookmarks">
          {runs.map((r) => (
            <div
              key={r.id}
              className="bookmark"
              title={runLabel(r)}
              onClick={(e) => {
                e.stopPropagation();
                onJump(r.id);
              }}
            >
              {runLabel(r)}
            </div>
          ))}
        </div>
      )}
    </div>
  );
}

// ------------------------------------------------------------------------- new session

function NewSession({
  project,
  tasks,
  initialTask,
  onConsumeInitialTask,
  onCancel,
  onStarted,
  onProjectChanged,
}: {
  project: Project;
  tasks: Task[];
  initialTask: Task | null;
  onConsumeInitialTask: () => void;
  onCancel?: () => void;
  onStarted: (run: AgentRun) => void;
  onProjectChanged: () => void;
}) {
  const [prompt, setPrompt] = useState("");
  const [taskId, setTaskId] = useState<number | null>(null);
  // The project's own defaults, where it has them, else the app-wide ones (loaded below).
  const [prefs, setPrefs] = useState<Preferences | null>(null);
  const projectDefault = project.default_permission_mode;
  const defaultMode = projectDefault ?? prefs?.default_permission_mode ?? null;
  const [mode, setMode] = useState<PermissionMode>(projectDefault ?? BUILT_IN_DEFAULT_MODE);
  const modeTouched = useRef(false);
  const projectModel = project.default_model;
  const defaultModel = projectModel ?? prefs?.default_model ?? null;
  const [model, setModel] = useState<AgentModel>(projectModel ?? BUILT_IN_DEFAULT_MODEL);
  const modelTouched = useRef(false);
  // Shared folder or worktree: only offered where worktrees work (a coding project in a git repo).
  const worktreeSupport = useWorktreeSupport(project);
  const worktreeOk = !!worktreeSupport?.available;
  const defaultWorkspace = project.default_workspace;
  const [workspace, setWorkspace] = useState<RunWorkspace>(defaultWorkspace);
  const workspaceTouched = useRef(false);
  const [budget, setBudget] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const pasted = usePastedImages();
  const promptBox = useRef<HTMLTextAreaElement>(null);
  const skills = useSkillPicker({
    projectId: project.id,
    textarea: promptBox,
    text: prompt,
    onChange: setPrompt,
    disabled: !project.repo_path,
    placement: "below",
  });

  useEffect(() => {
    if (initialTask) {
      setTaskId(initialTask.id);
      setPrompt(taskPrompt(project.key, initialTask));
      onConsumeInitialTask();
    }
  }, [initialTask, onConsumeInitialTask, project.key]);

  useEffect(() => {
    let live = true;
    api
      .preferences()
      .then((p) => live && setPrefs(p))
      .catch(() => {}); // keep the built-in defaults
    return () => {
      live = false;
    };
  }, []);

  // Preselect the default once it's known (or when it changes), unless the user has already picked a mode.
  useEffect(() => {
    if (defaultMode && !modeTouched.current) setMode(defaultMode);
  }, [defaultMode]);

  useEffect(() => {
    if (defaultModel && !modelTouched.current) setModel(defaultModel);
  }, [defaultModel]);

  useEffect(() => {
    if (!workspaceTouched.current) setWorkspace(defaultWorkspace);
  }, [defaultWorkspace]);

  function pickMode(next: PermissionMode) {
    modeTouched.current = true;
    setMode(next);
  }

  function pickModel(next: AgentModel) {
    modelTouched.current = true;
    setModel(next);
  }

  /** Saves a choice as this project's default if the project has its own, else as the app-wide default. */
  async function makeDefault(
    changes: { default_permission_mode: PermissionMode } | { default_model: AgentModel },
    projectHasOwn: boolean,
  ) {
    try {
      if (projectHasOwn) {
        await api.updateProject(project.id, changes);
        onProjectChanged(); // reloads the project, so its defaults catch up
      } else {
        setPrefs(await api.updatePreferences(changes));
      }
    } catch (e) {
      setError(errorText(e));
    }
  }

  /** Where sessions run is only a project setting (there's no app-wide one). */
  async function makeWorkspaceDefault() {
    try {
      await api.updateProject(project.id, { default_workspace: workspace });
      onProjectChanged();
    } catch (e) {
      setError(errorText(e));
    }
  }

  const canStart = (!!prompt.trim() || pasted.images.length > 0) && !busy && !!project.repo_path;

  async function start() {
    if (!canStart) return;
    setBusy(true);
    setError(null);
    try {
      const run = await api.startRun(project.id, {
        prompt,
        task_id: taskId,
        permission_mode: mode,
        model,
        // Hidden choice: let the project's default decide (the backend falls back to the shared folder).
        workspace: worktreeOk ? workspace : null,
        max_budget_usd: budget ? Number(budget) : null,
        images: pasted.payload,
      });
      onStarted(run);
    } catch (e) {
      setError(errorText(e));
      setBusy(false);
    }
  }

  const openTasks = tasks.filter((t) => t.status !== "done");
  const linkedImages = tasks.find((t) => t.id === taskId)?.images ?? [];

  return (
    <div className="run-view new-session">
      <div className="new-session-inner">
        <h2>New session</h2>
        <p className="faint">
          {project.scratch
            ? `No project needed. Claude works in the scratch folder, ${project.repo_path}, which all scratch sessions share.`
            : project.kind === "personal"
              ? `A personal project. Claude can plan, research and keep the board and docs up to date, and keeps any files in ${project.repo_path}.`
              : worktreeOk && workspace === "worktree"
                ? `Claude works in its own worktree of ${project.repo_path}, on a new branch.`
                : `Claude works directly in ${project.repo_path ?? "the project's repo"}.`}
        </p>
        {!project.repo_path && <p className="error-text">Set a local repo folder in project Settings first.</p>}
        <div className="skill-anchor">
          <textarea
            ref={promptBox}
            autoFocus
            rows={5}
            value={prompt}
            onChange={(e) => setPrompt(e.target.value)}
            placeholder={`What should Claude do? e.g. “${
              project.scratch
                ? "Write a script that renames my photos by date."
                : project.kind === "personal"
                  ? "Break this down into tasks for the next few weeks."
                  : "Add a /health endpoint and a test for it."
            }” Paste or drop screenshots here too. Type / for skills.`}
            onKeyDown={(e) => {
              if (skills.onKeyDown(e)) return;
              if (isSendKey(e)) {
                e.preventDefault();
                void start();
              }
            }}
            {...pasted.handlers}
          />
          {skills.menu}
        </div>
        <ImageStrip images={pasted.images} onRemove={pasted.remove} />
        {pasted.error && <p className="error-text">{pasted.error}</p>}
        <label>Linked task (its description and pictures are shared with the agent)</label>
        <select value={taskId ?? ""} onChange={(e) => setTaskId(e.target.value ? Number(e.target.value) : null)}>
          <option value="">None</option>
          {openTasks.map((t) => (
            <option key={t.id} value={t.id}>
              {taskRef(project.key, t)}: {t.title}
            </option>
          ))}
        </select>
        {linkedImages.length > 0 && (
          <div className="linked-task-images faint">
            The task's {linkedImages.length > 1 ? `${linkedImages.length} pictures go` : "picture goes"} with your prompt:
            <MessageImages names={linkedImages} />
          </div>
        )}
        <div className="row">
          <div style={{ flex: 2 }}>
            <div className="mode-label">
              <label>Model</label>
              {defaultModel !== null && (
                <DefaultLink
                  isDefault={model === defaultModel}
                  projectHasOwn={!!projectModel}
                  what="model"
                  onMakeDefault={() => void makeDefault({ default_model: model }, !!projectModel)}
                />
              )}
            </div>
            <ModelSelect value={model} onChange={pickModel} title={modelInfo(model)?.hint} />
          </div>
          <div style={{ flex: 2 }}>
            <div className="mode-label">
              <label>Permissions</label>
              {defaultMode !== null && (
                <DefaultLink
                  isDefault={mode === defaultMode}
                  projectHasOwn={!!projectDefault}
                  what="mode"
                  onMakeDefault={() => void makeDefault({ default_permission_mode: mode }, !!projectDefault)}
                />
              )}
            </div>
            <ModeSelect value={mode} onChange={pickMode} title={modeInfo(mode)?.hint} />
          </div>
          {worktreeOk && (
            <div style={{ flex: 2 }}>
              <div className="mode-label">
                <label>Runs in</label>
                <DefaultLink
                  isDefault={workspace === defaultWorkspace}
                  projectHasOwn
                  what="choice"
                  onMakeDefault={() => void makeWorkspaceDefault()}
                />
              </div>
              <select
                value={workspace}
                onChange={(e) => {
                  workspaceTouched.current = true;
                  setWorkspace(e.target.value as RunWorkspace);
                }}
                title={workspaceInfo(workspace)?.hint}
              >
                {WORKSPACES.map((w) => (
                  <option key={w.value} value={w.value}>
                    {w.label}
                  </option>
                ))}
              </select>
            </div>
          )}
          <div style={{ flex: 1 }}>
            <label>Budget ($)</label>
            <input type="number" min="0" step="0.5" value={budget} onChange={(e) => setBudget(e.target.value)} placeholder="none" />
          </div>
        </div>
        <p className="faint" style={{ fontSize: 12, margin: "6px 0 12px" }}>
          {modelInfo(model)?.hint} {modeInfo(mode)?.hint}
        </p>
        {worktreeOk && workspace === "worktree" && !!worktreeSupport?.uncommitted && (
          <p className="warning-text">
            The main folder has {worktreeSupport.uncommitted} uncommitted{" "}
            {worktreeSupport.uncommitted === 1 ? "change" : "changes"}. The worktree starts from the last commit, so{" "}
            {worktreeSupport.uncommitted === 1 ? "it won't" : "they won't"} go with it. Commit first if the session
            needs them.
          </p>
        )}
        {error && <p className="error-text">{error}</p>}
        <div className="row">
          <AttachButton textarea={promptBox} onChange={setPrompt} />
          {skills.button}
          <span className="faint" style={{ fontSize: 12 }}>
            Enter to start · Shift+Enter for a new line · Paste screenshots
          </span>
          <span className="spacer" />
          {onCancel && (
            <button className="btn" onClick={onCancel}>
              Cancel
            </button>
          )}
          <button className="btn primary" disabled={!canStart} onClick={start}>
            ▶ Start
          </button>
        </div>
      </div>
    </div>
  );
}

// ------------------------------------------------------------------------- session view

/** `newest`: anchor to the turn's latest message from the user, not the one that started it. */
type Follow = { mode: "bottom" } | { mode: "free" } | { mode: "anchor"; runId: number; newest?: boolean };
const NEAR_BOTTOM_PX = 40;

const PANEL_KEY = "mercury.changesPanel";

function readPanelOpen(): boolean {
  try {
    return localStorage.getItem(PANEL_KEY) === "1";
  } catch {
    return false;
  }
}

function SessionView({
  project,
  session,
  task,
  openAt,
  jump,
  onSent,
  onTaskSaved,
  onMoveStarted,
  onChanged,
}: {
  project: Project;
  session: Session;
  /** The linked task, if it still exists. */
  task?: Task;
  /** Where the conversation starts when it opens; a `jump` overrides it. Read once, on mount. */
  openAt: SessionOpenScroll;
  jump: Jump | null;
  onSent: (run: AgentRun) => void;
  onTaskSaved: (task: Task) => void;
  /** Scratch only: a conversation about moving this one to a project was started. */
  onMoveStarted: (run: AgentRun) => void;
  onChanged: () => void;
}) {
  // Live run state from each turn's stream; fresher than the polled list.
  const [live, setLive] = useState<Record<number, AgentRun>>({});
  const runs = session.runs.map((r) => live[r.id] ?? r);
  const latest = runs[runs.length - 1];
  const active = ACTIVE.has(latest.status);
  const resumeFrom = [...runs].reverse().find((r) => r.session_id);
  const cost = runs.reduce((sum, r) => sum + (r.cost_usd ?? 0), 0);
  const turns = runs.reduce((sum, r) => sum + (r.num_turns ?? 0), 0);

  const onRun = useCallback((run: AgentRun) => setLive((prev) => ({ ...prev, [run.id]: run })), []);

  /** After Claude's sign-in ran out and the user signed in again: carry on where the session stopped. */
  const retry = useCallback(async () => onSent(await api.followUp(latest.id, RETRY_AFTER_SIGN_IN)), [latest.id, onSent]);
  const canRetry = !active && !!latest.session_id;

  // ---- files Claude changed, gathered from each turn's edit tool calls
  const [editsByRun, setEditsByRun] = useState<Record<number, FileEdit[]>>({});
  const onEdits = useCallback((runId: number, edits: FileEdit[]) => setEditsByRun((prev) => ({ ...prev, [runId]: edits })), []);
  const edits = useMemo(() => runs.flatMap((r) => editsByRun[r.id] ?? []), [runs, editsByRun]);
  const fileCount = useMemo(() => new Set(edits.map((e) => pathKey(e.path))).size, [edits]);
  const [panelOpen, setPanelOpenState] = useState(readPanelOpen);
  const [selectedFile, setSelectedFile] = useState<string | null>(null);
  const setPanelOpen = (open: boolean) => {
    setPanelOpenState(open);
    try {
      localStorage.setItem(PANEL_KEY, open ? "1" : "0");
    } catch {
      /* storage unavailable: the panel just won't remember */
    }
  };
  // ---- focus mode: only this conversation on screen (MER-67). The changes panel stays shut while it's on.
  const { on: focused, setOn: setFocused, register: registerFocus } = useFocusMode();
  useEffect(registerFocus, [registerFocus]);
  useFocusShortcut();
  const showPanel = panelOpen && !focused;

  const folder = latest.cwd ?? project.repo_path;
  const files = useMemo(
    () => ({
      repoPath: folder,
      // Opening a file asks for the panel, so it leaves focus mode.
      openFile: (path: string) => {
        setFocused(false);
        setSelectedFile(path);
        setPanelOpen(true);
      },
    }),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [folder, setFocused],
  );

  // Refresh the sidebar, board counts, etc. when the session changes state.
  const prevStatus = useRef<string | null>(null);
  useEffect(() => {
    if (prevStatus.current !== null && prevStatus.current !== latest.status) onChanged();
    prevStatus.current = latest.status;
  }, [latest.status, onChanged]);

  // A scratch session that moved itself to a project leaves this list: reload it, to follow the session there.
  const movedAway = latest.project_id !== project.id;
  useEffect(() => {
    if (movedAway) onChanged();
  }, [movedAway, onChanged]);

  // ---- scrolling: follow new output only while the user is at the bottom
  const scroller = useRef<HTMLDivElement>(null);
  const content = useRef<HTMLDivElement>(null);
  // Opening at the last message anchors it (re-applied while the transcript loads) until the user scrolls.
  const follow = useRef<Follow>(
    openAt === "top"
      ? { mode: "free" }
      : openAt === "last_message"
        ? { mode: "anchor", runId: session.runs[session.runs.length - 1].id, newest: true }
        : { mode: "bottom" },
  );
  const [atBottom, setAtBottom] = useState(openAt === "bottom");
  const [flash, setFlash] = useState<number | null>(null);

  const messageTop = (runId: number, newest = false) => {
    let target = document.getElementById(`msg-${runId}`);
    if (newest) {
      const sent = target?.parentElement?.querySelectorAll<HTMLElement>(".msg-user");
      if (sent?.length) target = sent[sent.length - 1];
    }
    return target ? target.offsetTop - 12 : null;
  };

  const applyFollow = useCallback(() => {
    const el = scroller.current;
    const f = follow.current;
    if (!el) return;
    if (f.mode === "bottom") el.scrollTop = el.scrollHeight;
    else if (f.mode === "anchor") {
      const top = messageTop(f.runId, f.newest);
      if (top !== null) el.scrollTop = top;
    }
  }, []);

  useLayoutEffect(() => {
    const observer = new ResizeObserver(() => {
      applyFollow();
      // Content can grow without a scroll event (e.g. opened at the top), so keep "↓ Latest" in step.
      const el = scroller.current;
      if (el) setAtBottom(el.scrollHeight - el.scrollTop - el.clientHeight < NEAR_BOTTOM_PX);
    });
    if (content.current) observer.observe(content.current);
    if (scroller.current) observer.observe(scroller.current);
    return () => observer.disconnect();
  }, [applyFollow]);

  /** Glide over short distances; jump straight there over long ones (a long glide feels sluggish). */
  const scrollToTop = (top: number) => {
    const el = scroller.current;
    if (!el) return;
    const near = Math.abs(el.scrollTop - top) < el.clientHeight * 2;
    el.scrollTo({ top, behavior: near ? "smooth" : "auto" });
  };

  useEffect(() => {
    if (!jump || !session.runs.some((r) => r.id === jump.runId)) return;
    const top = messageTop(jump.runId);
    if (jump.smooth && top !== null) {
      follow.current = { mode: "free" };
      scrollToTop(top);
    } else {
      // Content may still be loading: keep re-anchoring until the user scrolls.
      follow.current = { mode: "anchor", runId: jump.runId };
      applyFollow();
    }
    setFlash(jump.runId);
    const t = setTimeout(() => setFlash(null), 1600);
    return () => clearTimeout(t);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [jump]);

  function onScroll() {
    const el = scroller.current!;
    const near = el.scrollHeight - el.scrollTop - el.clientHeight < NEAR_BOTTOM_PX;
    if (follow.current.mode !== "anchor") follow.current = near ? { mode: "bottom" } : { mode: "free" };
    setAtBottom(near);
  }

  function onUserScrollIntent() {
    if (follow.current.mode === "anchor") follow.current = { mode: "free" };
  }

  function scrollToLatest() {
    follow.current = { mode: "bottom" };
    if (scroller.current) scrollToTop(scroller.current.scrollHeight - scroller.current.clientHeight);
  }

  // ---- composer: a component of its own, so typing doesn't re-render the transcript
  const composerHandle = useRef<ComposerHandle | null>(null);
  /** Put a message the agent never read back in the composer, to send again. */
  const restore = useCallback((prompt: string, images: string[]) => composerHandle.current?.restore(prompt, images), []);

  // ---- a worktree session: the changes panel shows its branch and how to finish it (MER-85)
  const branchRunId = runs.find((r) => r.branch)?.id;
  const worktree = useMemo(
    () =>
      branchRunId !== undefined && latest.branch && latest.cwd
        ? {
            runId: branchRunId,
            folder: latest.cwd,
            prTitle: task ? `${taskRef(project.key, task)}: ${task.title}` : "",
            onAskClaude: (prompt: string) => restore(prompt, []),
          }
        : undefined,
    [branchRunId, latest.branch, latest.cwd, task, project.key, restore],
  );
  const followLatest = useCallback(() => {
    follow.current = { mode: "bottom" };
    applyFollow(); // a queued message may already be in the transcript
  }, [applyFollow]);

  // ---- the linked task: once a run has succeeded, the user can sign it off from here
  const [finishing, setFinishing] = useState(false);
  const [taskError, setTaskError] = useState<string | null>(null);
  const canFinishTask = latest.status === "succeeded" && !!task && task.status !== "done";

  async function finishTask() {
    if (!task) return;
    setTaskError(null);
    setFinishing(true);
    try {
      onTaskSaved(await api.updateTask(task.id, { status: "done" }));
    } catch (e) {
      setTaskError(`Couldn't move the task to Done: ${errorText(e)}`);
    } finally {
      setFinishing(false);
    }
  }

  return (
    <FilesContext.Provider value={files}>
    <div className={`session-layout ${showPanel ? "with-changes" : ""}`}>
    <div className="run-view">
      {/* When there isn't room for both, the details and buttons drop to a second line. */}
      <div className="run-head">
        <div className="run-head-name">
          <span className={`status ${latest.status}`}>{latest.status.replace("_", " ")}</span>
          <span className="session-title" title={runLabel(runs[0])}>
            {runLabel(runs[0])}
          </span>
        </div>
        <div className="run-head-details faint">
          {task && (
            <span>
              {taskRef(project.key, task)}
              {task.status === "done" && " · done"}
            </span>
          )}
          {latest.branch && (
            <span
              className="run-head-branch"
              role="button"
              tabIndex={0}
              onClick={() => (setFocused(false), setPanelOpen(true))}
              onKeyDown={(e) => e.key === "Enter" && (setFocused(false), setPanelOpen(true))}
              title={`Works in its own worktree, ${latest.cwd}, on this branch${
                latest.base_branch ? ` (from ${latest.base_branch})` : ""
              }.
Click to see its changes and merge, open a PR or discard it.`}
            >
              {task ? "· " : ""}⎇ {latest.branch}
            </span>
          )}
          {turns > 0 && <span className="run-head-stat">· {turns} turns</span>}
          {cost > 0 && <span className="run-head-stat">· ${cost.toFixed(4)}</span>}
        </div>
        <div className="run-head-actions">
          {canFinishTask && (
            <button
              className="btn primary small"
              disabled={finishing}
              onClick={() => void finishTask()}
              title={`Move ${taskRef(project.key, task)} to Done: ${task.title}`}
            >
              Mark Task as Done
            </button>
          )}
          {project.scratch && !active && latest.purpose === "work" && (
            <MoveOutButton project={project} what={{ run_id: latest.id }} onStarted={onMoveStarted} />
          )}
          {!focused && (
            <button
              className={`btn small ${panelOpen ? "active" : ""}`}
              onClick={() => setPanelOpen(!panelOpen)}
              title={panelOpen ? "Hide the files changed in this session" : "Show the files changed in this session"}
            >
              Files changed{fileCount > 0 ? ` · ${fileCount}` : ""}
            </button>
          )}
          <button
            className={`btn small ${focused ? "active" : ""}`}
            onClick={() => setFocused(!focused)}
            title={focused ? "Show the sidebar, tabs and session list again (Ctrl+Shift+F)" : "Show only this conversation (Ctrl+Shift+F)"}
          >
            {focused ? "Exit focus" : "Focus"}
          </button>
        </div>
      </div>

      <div className="transcript-wrap">
        <div
          className="transcript"
          ref={scroller}
          onScroll={onScroll}
          onWheel={onUserScrollIntent}
          onTouchStart={onUserScrollIntent}
          onPointerDown={onUserScrollIntent}
          onKeyDown={onUserScrollIntent}
          tabIndex={-1}
        >
          <div className="transcript-content" ref={content}>
            {runs.map((run, i) => (
              <Turn
                key={run.id}
                run={run}
                first={i === 0}
                flash={flash === run.id}
                onRun={onRun}
                onEdits={onEdits}
                onTasksChanged={onChanged}
                onRestore={resumeFrom || active ? restore : undefined}
                onRetry={canRetry && run.id === latest.id ? retry : undefined}
              />
            ))}
          </div>
        </div>
        {!atBottom && (
          <button className="btn small jump-latest" onClick={scrollToLatest}>
            ↓ Latest
          </button>
        )}
      </div>

      <Composer
        handle={composerHandle}
        latest={latest}
        resumeFrom={resumeFrom}
        notice={taskError}
        onRun={onRun}
        onSent={onSent}
        onCleared={followLatest}
        onJumpToLatest={scrollToLatest}
      />
    </div>
    {showPanel && (
      <ChangesPanel
        project={project}
        edits={edits}
        active={active}
        selected={selectedFile}
        onSelect={setSelectedFile}
        onClose={() => setPanelOpen(false)}
        worktree={worktree}
      />
    )}
    </div>
    </FilesContext.Provider>
  );
}

// ------------------------------------------------------------------------- composer

interface ComposerHandle {
  restore: (prompt: string, images: string[]) => void;
}

/**
 * The message box under a session. The draft lives here, not in SessionView: there, every
 * keypress re-rendered the whole transcript and typing lagged behind in long sessions.
 */
function Composer({
  handle,
  latest,
  resumeFrom,
  notice,
  onRun,
  onSent,
  onCleared,
  onJumpToLatest,
}: {
  handle: React.MutableRefObject<ComposerHandle | null>;
  latest: AgentRun;
  /** The newest run with a Claude session to continue from. */
  resumeFrom?: AgentRun;
  /** An error from outside the composer (e.g. finishing the task), shown above it. */
  notice: string | null;
  onRun: (run: AgentRun) => void;
  onSent: (run: AgentRun) => void;
  /** After a message is sent or queued. */
  onCleared: () => void;
  onJumpToLatest: () => void;
}) {
  const active = ACTIVE.has(latest.status);
  const [text, setText] = useState("");
  const [nextMode, setNextMode] = useState<PermissionMode | null>(null);
  const [nextModel, setNextModel] = useState<AgentModel | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [sending, setSending] = useState(false);
  const pasted = usePastedImages();
  const addImages = pasted.add;
  const composer = useRef<HTMLTextAreaElement>(null);
  const skills = useSkillPicker({
    projectId: latest.project_id,
    textarea: composer,
    text,
    onChange: setText,
    disabled: !active && !resumeFrom,
    small: true,
  });
  const shownMode = active ? latest.permission_mode : nextMode ?? latest.permission_mode;
  // Runs from before models could be chosen have none recorded; they ran on Opus 5.5.
  const sessionModel = latest.model ?? BUILT_IN_DEFAULT_MODEL;
  const shownModel = active ? sessionModel : nextModel ?? sessionModel;
  // While the agent works, messages are queued for it (organizer runs don't take any).
  const canQueue = active && latest.purpose === "work";
  const canSend = (active ? canQueue : !!resumeFrom) && (!!text.trim() || pasted.images.length > 0) && !sending;

  function clearComposer(sent: string) {
    setText((now) => (now === sent ? "" : now)); // keep anything typed while it was sending
    pasted.clear();
    onCleared();
  }

  /** Queue the message for the working run. False if the run ended first, with `ended` updated to match. */
  async function queue(): Promise<{ queued: true } | { queued: false; ended: AgentRun }> {
    try {
      await api.sendMessage(latest.id, text, pasted.payload);
      return { queued: true };
    } catch (e) {
      if (!(e instanceof ApiError && e.status === 409)) throw e;
      const ended = await api.run(latest.id);
      if (ACTIVE.has(ended.status)) throw e;
      onRun(ended);
      return { queued: false, ended };
    }
  }

  async function send() {
    if (!canSend) return;
    setActionError(null);
    setSending(true);
    try {
      let from = resumeFrom;
      if (active) {
        const outcome = await queue();
        if (outcome.queued) return clearComposer(text);
        if (outcome.ended.session_id) from = outcome.ended; // too late to queue: send it as a follow-up
      }
      if (!from) throw new Error("This session never started, so it can't be continued.");
      const run = await api.followUp(from.id, text, shownMode, pasted.payload, nextModel);
      clearComposer(text);
      onSent(run);
    } catch (e) {
      setActionError(errorText(e));
    } finally {
      setSending(false);
    }
  }

  async function changeMode(mode: PermissionMode) {
    if (!active) return setNextMode(mode);
    setActionError(null);
    try {
      onRun(await api.setRunMode(latest.id, mode));
    } catch (e) {
      setActionError(errorText(e));
    }
  }

  const restore = useCallback(
    async (prompt: string, images: string[]) => {
      setActionError(null);
      setText((now) => [now.trim(), prompt].filter(Boolean).join("\n\n"));
      composer.current?.focus();
      try {
        const files = await Promise.all(
          images.map(async (name) => {
            const res = await fetch(api.attachmentUrl(name));
            if (!res.ok) throw new Error(res.statusText);
            const blob = await res.blob();
            return new File([blob], name, { type: blob.type });
          }),
        );
        await addImages(files);
      } catch (e) {
        setActionError(`Couldn't attach the message's pictures again: ${errorText(e)}`);
      }
    },
    [addImages],
  );
  handle.current = { restore };

  async function stop() {
    setActionError(null);
    try {
      await api.cancelRun(latest.id);
    } catch (e) {
      setActionError(errorText(e));
    }
  }

  return (
    <div className="composer">
      {notice && <p className="error-text">{notice}</p>}
      {actionError && <p className="error-text">{actionError}</p>}
      {pasted.error && <p className="error-text">{pasted.error}</p>}
      {!active && !resumeFrom && (
        <p className="faint" style={{ fontSize: 12 }}>
          This session never started, so it can't be continued. Start a new session instead.
        </p>
      )}
      <div className="skill-anchor">
        <textarea
          ref={composer}
          rows={2}
          value={text}
          onChange={(e) => setText(e.target.value)}
          disabled={!active && !resumeFrom}
          placeholder={
            canQueue ? "Queue another message…" : active ? "Claude is working… you can type your next message." : "Reply to Claude…"
          }
          onKeyDown={(e) => {
            if (skills.onKeyDown(e)) return;
            if (isSendKey(e)) {
              e.preventDefault();
              void send();
            }
          }}
          {...pasted.handlers}
        />
        {skills.menu}
      </div>
      <ImageStrip images={pasted.images} onRemove={pasted.remove} />
      <div className="row composer-row">
        <ModelSelect
          className="small"
          value={shownModel}
          onChange={setNextModel}
          disabled={active}
          title={
            active
              ? "You can switch models for your next message once this turn finishes."
              : `${modelInfo(shownModel)?.hint ?? ""} Applies from your next message on.`.trim()
          }
        />
        <ModeSelect
          className="small"
          value={shownMode}
          onChange={(m) => void changeMode(m)}
          title={
            active
              ? "Change permissions for the current turn. Pending approvals the new mode allows are approved automatically."
              : modeInfo(shownMode)?.hint
          }
        />
        {latest.status === "waiting_approval" ? (
          <span className="composer-status faint">
            <a href="#" onClick={(e) => (e.preventDefault(), onJumpToLatest())}>
              Waiting for you ↓
            </a>
          </span>
        ) : active ? (
          <span
            className="composer-status faint"
            title={canQueue ? "Claude reads queued messages as soon as it can, without stopping what it's doing." : undefined}
          >
            Working…
          </span>
        ) : (
          <span
            className="composer-status composer-hint faint"
            title="Enter to send · Shift+Enter for a new line · Paste screenshots · / for skills"
          >
            Enter to send · Shift+Enter for a new line · Paste screenshots
          </span>
        )}
        <div className="composer-actions">
          <AttachButton textarea={composer} onChange={setText} className="small" disabled={!active && !resumeFrom} />
          {skills.button}
          {active && (
            <button className="btn small danger" onClick={() => void stop()}>
              ■ Stop
            </button>
          )}
          {(!active || canQueue) && (
            <button
              className="btn primary small"
              disabled={!canSend}
              onClick={() => void send()}
              title={active ? "Claude reads it as soon as it can, without stopping what it's doing" : undefined}
            >
              {active ? "Queue" : "Send"}
            </button>
          )}
        </div>
      </div>
    </div>
  );
}

// ------------------------------------------------------------------------- one turn (run)

/** Events for one run: streamed live while it's active, loaded once if it's finished. */
function useRunEvents(run: AgentRun, onRun: (run: AgentRun) => void) {
  const [events, setEvents] = useState<AgentEvent[]>([]);
  const [connError, setConnError] = useState<string | null>(null);
  const [live] = useState(() => ACTIVE.has(run.status));
  const onRunRef = useRef(onRun);
  onRunRef.current = onRun;

  useEffect(() => {
    if (!live) {
      let cancelled = false;
      api
        .runEvents(run.id)
        .then((evs) => !cancelled && setEvents(evs))
        .catch((e) => !cancelled && setConnError(`Couldn't load this turn: ${errorText(e)}`));
      return () => {
        cancelled = true;
      };
    }

    // On reconnect the server replays history; `seen` dedupes it.
    const seen = new Set<number>();
    let ws: WebSocket | null = null;
    let disposed = false;
    let retry: ReturnType<typeof setTimeout> | undefined;
    let attempt = 0;

    const connect = () => {
      ws = new WebSocket(api.streamUrl(run.id));
      ws.onopen = () => {
        attempt = 0;
        setConnError(null);
      };
      ws.onmessage = (msg) => {
        const data = JSON.parse(msg.data) as StreamMessage;
        if (data.type === "run") onRunRef.current(data.run);
        else if (!seen.has(data.seq)) {
          seen.add(data.seq);
          setEvents((prev) => [...prev, data]);
        }
      };
      ws.onclose = (e) => {
        if (disposed) return; // we closed it ourselves (switched sessions / unmounted)
        if (e.code >= 4000) {
          setConnError(`Mercury refused the live feed for this run: ${e.reason || e.code}.`);
          return;
        }
        attempt += 1;
        setConnError("Live updates paused: lost contact with the Mercury backend. Reconnecting…");
        retry = setTimeout(connect, Math.min(1000 * 2 ** (attempt - 1), 10_000));
      };
    };
    // Connect on the next tick: React StrictMode (dev) mounts, unmounts and remounts right away,
    // and this way the throwaway mount never opens a socket.
    retry = setTimeout(connect, 0);
    return () => {
      disposed = true;
      clearTimeout(retry);
      // Closing a socket that's still connecting aborts it, and Vite's dev proxy then logs
      // "ws proxy error: write ECONNABORTED" when the backend's replay arrives. Close it once open.
      if (ws?.readyState === WebSocket.CONNECTING) {
        const pending = ws;
        pending.onmessage = null;
        pending.onopen = () => pending.close();
      } else ws?.close();
    };
  }, [run.id, live]);

  return { events, connError, live };
}

function Turn({
  run,
  first,
  flash,
  onRun,
  onEdits,
  onTasksChanged,
  onRestore,
  onRetry,
}: {
  run: AgentRun;
  first: boolean;
  flash: boolean;
  onRun: (run: AgentRun) => void;
  onEdits: (runId: number, edits: FileEdit[]) => void;
  onTasksChanged: () => void;
  /** Absent when the session can't take another message. */
  onRestore?: (prompt: string, images: string[]) => void;
  /** Only on the session's last turn, once it's over: follow up after signing in again. */
  onRetry?: () => Promise<void>;
}) {
  const { events, connError, live } = useRunEvents(run, onRun);

  // Report this turn's file edits to the session (only when the set of finished edits changes).
  const edits = useMemo(() => fileEditsFrom(run.id, events), [run.id, events]);
  const editsKey = edits.map((e) => e.seq).join(",");
  useEffect(() => {
    onEdits(run.id, edits);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [run.id, editsKey, onEdits]);
  const decided = new Set(events.filter((e) => e.kind === "approval_decision").map((e) => e.payload.approval_id));
  const results = new Map(events.filter((e) => e.kind === "tool_result").map((e) => [e.payload.tool_use_id, e.payload]));
  const hasText = events.some((e) => e.kind === "text");
  // When the sign-in ran out, the sign-in card says so: the CLI's own copy of the message would only repeat it.
  const authText = events.find((e) => e.kind === "result" && resultAuthFailed(e.payload))?.payload.result;
  const shown = authText ? events.filter((e) => !(e.kind === "text" && e.payload.text?.trim() === authText.trim())) : events;
  const active = ACTIVE.has(run.status);
  const asking = events.some(
    (e) => e.kind === "approval_request" && e.payload.tool_name === QUESTION_TOOL && !decided.has(e.payload.approval_id),
  );
  // Messages sent during this run that the agent hasn't read (or, once it's over, never did).
  const read = new Set(events.filter((e) => e.kind === "user_message").map((e) => e.payload.message_id));
  const unread = events.filter((e) => e.kind === "queued_message" && !read.has(e.payload.message_id));

  // The agent edited Mercury tasks while we watched: refresh task lists.
  const taskToolIds = new Set(events.filter((e) => e.kind === "tool_use" && (isTaskTool(e.payload.name) || isMoveOutTool(e.payload.name))).map((e) => e.payload.id));
  const taskEdits = events.filter((e) => e.kind === "tool_result" && taskToolIds.has(e.payload.tool_use_id)).length;
  const seenTaskEdits = useRef(0);
  useEffect(() => {
    if (live && taskEdits > seenTaskEdits.current) onTasksChanged();
    seenTaskEdits.current = taskEdits;
  }, [live, taskEdits, onTasksChanged]);

  return (
    <div className="turn">
      <UserMessage id={`msg-${run.id}`} className={flash ? "flash" : ""} prompt={run.prompt} images={run.images ?? []}>
        {run.model && `${modelLabel(run.model)} · `}
        {modeInfo(run.permission_mode)?.label} · {timeAgo(run.created_at)}
      </UserMessage>
      {shown.map((e) => (
        <EventItem
          key={e.seq}
          event={e}
          runId={run.id}
          projectId={run.project_id}
          active={active}
          decided={decided}
          results={results}
          first={first}
          hasText={hasText}
          onRetry={onRetry}
        />
      ))}
      {active && (
        <div className="ev-working">
          <span className="pulse" />
          {run.status === "waiting_approval"
            ? `Waiting for your ${asking ? "answer" : "approval"}`
            : run.status === "queued"
              ? "Starting…"
              : "Working…"}
        </div>
      )}
      {unread.map((e) => (
        <UserMessage key={e.seq} className="unread" prompt={e.payload.prompt} images={e.payload.images}>
          {active ? (
            "Queued · Claude hasn't read it yet"
          ) : (
            <>
              Not sent · the run ended before Claude read it
              {onRestore && (
                <>
                  {" · "}
                  <button className="link-btn" onClick={() => onRestore(e.payload.prompt, e.payload.images)}>
                    Put back in the message box
                  </button>
                </>
              )}
            </>
          )}
        </UserMessage>
      ))}
      {connError && <p className="error-text">{connError}</p>}
    </div>
  );
}

/** Something the user said: its pictures and text, with a line of details under them. */
function UserMessage({
  id,
  className = "",
  prompt,
  images,
  children,
}: {
  id?: string;
  className?: string;
  prompt: string;
  images: string[];
  children: React.ReactNode;
}) {
  return (
    <div id={id} className={`msg-user ${className}`}>
      <MessageImages names={images} />
      {prompt.trim() && <div className="msg-text">{prompt}</div>}
      <div className="msg-meta">{children}</div>
    </div>
  );
}

function EventItem({
  event,
  runId,
  projectId,
  active,
  decided,
  results,
  first,
  hasText,
  onRetry,
}: {
  event: AgentEvent;
  runId: number;
  projectId: number;
  active: boolean; // the turn is still going
  decided: Set<string>;
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  results: Map<string, Record<string, any>>;
  first: boolean; // first turn of the session
  hasText: boolean; // the turn has assistant text (so the result needn't repeat it)
  onRetry?: () => Promise<void>;
}) {
  const p = event.payload;
  switch (event.kind) {
    case "system":
      // Every turn re-initialises the same session; only the first is worth showing.
      return first ? <div className="ev-system">Session started · {p.model} · {p.cwd}</div> : null;
    case "user_message":
      return (
        <UserMessage prompt={p.prompt} images={p.images}>
          Sent while Claude was working
        </UserMessage>
      );
    case "queued_message":
      return null; // until it's read, Turn shows it below the latest output
    case "text":
      return (
        <div className="ev-text">
          <Markdown>{p.text}</Markdown>
        </div>
      );
    case "thinking":
      return <div className="ev-thinking">{p.text}</div>;
    case "tool_use": {
      // The question card (then its answers, or "dismissed") stands in for this call.
      if (p.name === QUESTION_TOOL) return null;
      const result = results.get(p.id);
      if (isEditTool(p.name)) return <EditCard name={p.name} input={p.input} result={result} />;
      if (p.name === CREATE_TASK_TOOL && result && !result.is_error) return <CreatedTaskCard input={p.input} result={result} />;
      // What Mercury will remember (the user's rules), with Edit and Undo, instead of a raw tool call.
      if ((p.name === ADD_RULE_TOOL || p.name === UPDATE_RULE_TOOL) && result && !result.is_error) {
        return <RememberedCard added={p.name === ADD_RULE_TOOL} content={result.content} projectId={projectId} />;
      }
      if (p.name === OFFER_RULE_TOOL && result && !result.is_error) return <RememberOffer content={result.content} projectId={projectId} />;
      return (
        <details className="ev-tool">
          <summary>
            <b>{toolLabel(p.name)}</b> {toolSummary(p.name, p.input)}
            {result?.is_error && <span className="error-text"> · error</span>}
          </summary>
          <div className="body">
            <pre>{JSON.stringify(p.input, null, 2)}</pre>
          </div>
          {result && (
            <div className={`body ${result.is_error ? "err" : ""}`}>
              <pre>{result.content || "(no output)"}</pre>
            </div>
          )}
        </details>
      );
    }
    case "tool_result":
      return null; // rendered inside its tool_use
    case "approval_request": {
      const pending = !decided.has(p.approval_id);
      if (p.tool_name === QUESTION_TOOL) {
        if (!pending) return null; // the decision below shows the outcome
        if (!active) return <div className="ev-system">Question not answered · the run ended first</div>;
        return <QuestionCard runId={runId} approvalId={p.approval_id} input={p.input} />;
      }
      // Once the run is over nothing is waiting for an answer (the backend has dropped it).
      const unanswered = pending && !active;
      return (
        <div className={`ev-approval${unanswered ? " ended" : ""}`}>
          <div>
            <b>{unanswered ? "Approval requested:" : "Approval needed:"}</b> {toolLabel(p.tool_name)}{" "}
            {toolSummary(p.tool_name, p.input)}
          </div>
          {isEditTool(p.tool_name) ? (
            <div style={{ marginTop: 6 }}>
              <EditCard name={p.tool_name} input={p.input} />
            </div>
          ) : (
            <pre style={{ marginTop: 6, maxHeight: 200, overflow: "auto" }}>{JSON.stringify(p.input, null, 2)}</pre>
          )}
          {unanswered && (
            <div className="ev-system" style={{ marginTop: 8 }}>
              Not answered · the run ended first
            </div>
          )}
          {pending && active && (
            <div className="row" style={{ marginTop: 8 }}>
              <button className="btn primary small" onClick={() => void api.decide(runId, p.approval_id, true)}>
                Allow
              </button>
              <button
                className="btn small danger"
                onClick={() => {
                  const reason = prompt("Tell the agent why (optional):") ?? "";
                  void api.decide(runId, p.approval_id, false, reason);
                }}
              >
                Deny
              </button>
            </div>
          )}
        </div>
      );
    }
    case "approval_decision":
      if (p.answers) {
        return (
          <div className="ev-answers">
            {Object.entries(p.answers as Record<string, string>).map(([question, answer]) => (
              <div key={question}>
                <div className="faint">{question}</div>
                <div>{answer}</div>
              </div>
            ))}
          </div>
        );
      }
      if (p.tool_name === QUESTION_TOOL && !p.allow) {
        return <div className="ev-system">Question dismissed{p.message ? `: ${p.message}` : ""}</div>;
      }
      return <div className="ev-system">{p.allow ? "✓ Allowed" : `✗ Denied${p.message ? `: ${p.message}` : ""}`}</div>;
    case "result": {
      // cost_usd is this run's share; older events only have the session's running total.
      const runCost = p.cost_usd !== undefined ? p.cost_usd : p.total_cost_usd;
      const cost = runCost != null ? ` · $${Number(runCost).toFixed(4)}` : "";
      const showText = p.result && (p.is_error || !hasText);
      const limited = resultHitLimit(p);
      if (resultAuthFailed(p)) return <SignInCard result={p.result} onRetry={onRetry} />;
      return (
        <div className={limited ? "ev-limit" : p.is_error ? "ev-error" : "ev-done"}>
          <div>
            {limited ? "Stopped at a usage limit" : p.is_error ? `✗ Finished with error (${p.subtype})` : "✓ Done"} ·{" "}
            {p.num_turns} turns{cost}
          </div>
          {showText && <Markdown>{p.result}</Markdown>}
        </div>
      );
    }
    case "error":
      // the SDK's bare "rate_limit": the agent's message and the result already say which limit and when it resets
      if (p.message === "rate_limit") return null;
      if (p.message === "authentication_failed") return null; // the result's sign-in card covers it
      return <div className="ev-error">{p.message}</div>;
    case "status":
      return (
        <div className={p.warning ? "ev-system ev-warning" : "ev-system"}>
          {p.message}
          {p.output && <pre className="ev-status-output">{p.output}</pre>}
        </div>
      );
    default:
      return null;
  }
}

// ------------------------------------------------------------------------- sign-in ran out

const RETRY_AFTER_SIGN_IN = "I've signed in to Claude again. Carry on where you left off.";

/**
 * A turn that stopped because Claude Code's sign-in ran out (or was never there). On the session's last
 * turn the user can sign in again right here, then try again; earlier ones just say what happened.
 */
function SignInCard({ result, onRetry }: { result?: string | null; onRetry?: () => Promise<void> }) {
  const [retrying, setRetrying] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function retry() {
    if (!onRetry) return;
    setError(null);
    setRetrying(true);
    try {
      await onRetry();
    } catch (e) {
      setError(`Couldn't try again: ${errorText(e)}`);
      setRetrying(false);
    }
  }

  return (
    <div className="ev-auth">
      <div className="ev-auth-head">Claude needs you to sign in again</div>
      {result && <div className="faint ev-auth-detail">{result}</div>}
      {onRetry && (
        <ClaudeSignIn
          signedInAction={
            <button className="btn primary small" disabled={retrying} onClick={() => void retry()}>
              {retrying ? "Starting…" : "Try again"}
            </button>
          }
        />
      )}
      {error && <p className="error-text">{error}</p>}
    </div>
  );
}

// ------------------------------------------------------------------------- tasks the agent created

/** What a "Created task" card needs from the Agents tab. */
interface SpunOffTasks {
  projectKey: string;
  /** The project's tasks by ref (MER-12); null until they've loaded. */
  byRef: Map<string, Task> | null;
  canRun: boolean;
  /** The newest session started on a task, if any. */
  sessionFor: (taskId: number) => AgentRun | undefined;
  open: (task: Task) => void;
  /** Start a session on the task right away, with the default model and permissions. */
  run: (task: Task) => Promise<void>;
  openSession: (runId: number) => void;
}

const SpunOffContext = createContext<SpunOffTasks | null>(null);

/** The task create_task made, from its result: JSON with the task's ref as "id". */
function createdTaskOf(content: unknown): { id: string; title?: string } | null {
  if (typeof content !== "string") return null;
  try {
    const data = JSON.parse(content);
    if (data && typeof data.id === "string") return data;
  } catch {
    /* truncated or not JSON: look for the ref instead */
  }
  const m = /"id":\s*"([^"]+)"/.exec(content);
  return m ? { id: m[1] } : null;
}

/**
 * A task the agent created, in place of the tool call: open it, or start an agent on it with one press.
 * It shows the task as it is on the board now, so later renames and status changes show here too.
 */
// eslint-disable-next-line @typescript-eslint/no-explicit-any
function CreatedTaskCard({ input, result }: { input: Record<string, any>; result: Record<string, any> }) {
  const ctx = useContext(SpunOffContext);
  const [starting, setStarting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const created = createdTaskOf(result.content);
  const ref = created?.id ?? "";
  const task = created ? ctx?.byRef?.get(created.id) : undefined;
  const title = task?.title ?? created?.title ?? input?.title ?? "";
  const session = task ? ctx?.sessionFor(task.id) : undefined;
  const gone = !!ctx?.byRef && !task;

  async function run() {
    if (!ctx || !task) return;
    setError(null);
    setStarting(true);
    try {
      await ctx.run(task);
    } catch (e) {
      setError(`Couldn't start a session: ${errorText(e)}`);
    } finally {
      setStarting(false);
    }
  }

  return (
    <div className="ev-task">
      <div className="ev-task-title">
        <span className="faint">Created task</span> {ref && <b>{ref}</b>} {title}
      </div>
      <div className="ev-task-row">
        {task && <span className={`prio ${task.priority}`}>{task.priority}</span>}
        {task && <span className="faint">{TASK_COLUMNS.find((c) => c.status === task.status)?.label}</span>}
        {gone && <span className="faint">No longer on the board</span>}
        {session && (
          <span className={`status ${session.status}`} title="The newest session on this task">
            {session.status.replace("_", " ")}
          </span>
        )}
        <span className="spacer" />
        {ctx && task && (
          <>
            <button className="btn small" onClick={() => ctx.open(task)} title={`Open ${ref}`}>
              Open
            </button>
            {/* Same spot and look as Run now, which turns into this once a session has started. */}
            {session ? (
              <button
                className="btn primary small"
                onClick={() => ctx.openSession(session.id)}
                title={`Switch to the session on ${ref}`}
              >
                View task session →
              </button>
            ) : (
              ctx.canRun &&
              task.status !== "done" && (
                <button
                  className="btn primary small"
                  disabled={starting}
                  onClick={() => void run()}
                  title={`Start a session on ${ref} with your default model and permissions. You stay in this one.`}
                >
                  {starting ? "Starting…" : "▶ Run now"}
                </button>
              )
            )}
          </>
        )}
      </div>
      {error && <p className="error-text">{error}</p>}
    </div>
  );
}

const CREATE_TASK_TOOL = "mcp__mercury__create_task";
const ADD_RULE_TOOL = "mcp__mercury__add_rule";
const UPDATE_RULE_TOOL = "mcp__mercury__update_rule";
const OFFER_RULE_TOOL = "mcp__mercury__offer_rule";
const MERCURY_TOOL_PREFIX = "mcp__mercury__";
const TASK_TOOL_LABELS: Record<string, string> = {
  list_tasks: "List tasks",
  create_task: "Create task",
  update_task: "Update task",
};
const DOC_TOOL_LABELS: Record<string, string> = {
  browse_docs: "Browse docs",
  move_docs: "File docs",
  create_collection: "Create collection",
  update_collection: "Update collection",
  delete_collection: "Delete collection",
  search_docs: "Search docs",
  list_docs: "List docs",
  read_doc: "Read doc",
  create_doc: "Create doc",
  update_doc: "Update doc",
  delete_doc: "Delete doc",
};
const SETTINGS_TOOL_LABELS: Record<string, string> = {
  get_settings: "Read settings",
  update_settings: "Change settings",
};
/** The user's rules (services/rules.py). */
const RULE_TOOL_LABELS: Record<string, string> = {
  list_rules: "List rules",
  add_rule: "Add rule",
  update_rule: "Update rule",
  delete_rule: "Delete rule",
  offer_rule: "Offer to remember",
};
/** Moving work out of Scratch. */
const MOVE_OUT_TOOL_LABELS: Record<string, string> = {
  list_projects: "List projects",
  list_sessions: "List sessions",
  read_session: "Read session",
  create_project: "Create project",
  move_to_project: "Move to project",
};

function isMercuryTool(name: string): boolean {
  return name?.startsWith(MERCURY_TOOL_PREFIX) ?? false;
}

function isTaskTool(name: string): boolean {
  return isMercuryTool(name) && name.slice(MERCURY_TOOL_PREFIX.length) in TASK_TOOL_LABELS;
}

function isRuleTool(name: string): boolean {
  return isMercuryTool(name) && name.slice(MERCURY_TOOL_PREFIX.length) in RULE_TOOL_LABELS;
}

function isMoveOutTool(name: string): boolean {
  return isMercuryTool(name) && name.slice(MERCURY_TOOL_PREFIX.length) in MOVE_OUT_TOOL_LABELS;
}

function toolLabel(name: string): string {
  if (!isMercuryTool(name)) return name;
  const short = name.slice(MERCURY_TOOL_PREFIX.length);
  return (
    TASK_TOOL_LABELS[short] ??
    DOC_TOOL_LABELS[short] ??
    SETTINGS_TOOL_LABELS[short] ??
    RULE_TOOL_LABELS[short] ??
    MOVE_OUT_TOOL_LABELS[short] ??
    name
  );
}

// eslint-disable-next-line @typescript-eslint/no-explicit-any
function taskToolSummary(input: Record<string, any>): string {
  const parts: string[] = [];
  // Agents name tasks by their project id (MER-12) or, sometimes, the bare number.
  if (input.task_id != null) parts.push(typeof input.task_id === "number" ? `#${input.task_id}` : String(input.task_id));
  if (input.title) parts.push(input.title);
  if (input.status) parts.push(`→ ${String(input.status).replace("_", " ")}`);
  else if (input.include_done) parts.push("(incl. done)");
  return parts.join(" ");
}

// eslint-disable-next-line @typescript-eslint/no-explicit-any
function settingsToolSummary(input: Record<string, any>): string {
  const changes = input.changes && typeof input.changes === "object" ? input.changes : {};
  return Object.entries(changes)
    .map(([k, v]) => `${k} → ${typeof v === "string" ? v : JSON.stringify(v)}`)
    .join(", ");
}

// eslint-disable-next-line @typescript-eslint/no-explicit-any
function ruleToolSummary(input: Record<string, any>): string {
  const parts: string[] = [];
  if (input.rule_id != null) parts.push(`rule ${input.rule_id}`);
  if (input.level) parts.push(`[${input.level}${input.scope === "everywhere" ? ", everywhere" : ""}]`);
  else if (input.scope) parts.push(`[${input.scope}]`);
  if (input.text) parts.push(input.text);
  return parts.join(" ");
}

// eslint-disable-next-line @typescript-eslint/no-explicit-any
function moveOutToolSummary(input: Record<string, any>): string {
  if (input.name) return String(input.name);
  if (input.session != null) return `session ${input.session}`;
  if (!input.project) return "";
  const list = (v: unknown): unknown[] => (Array.isArray(v) ? v : v == null ? [] : [v]);
  const what = [
    ...list(input.tasks),
    ...list(input.docs),
    ...list(input.sessions).map((s) => `session ${s}`),
    ...(input.include_this_session ? ["this session"] : []),
  ];
  return `${what.join(", ")} → ${input.project}`;
}

// eslint-disable-next-line @typescript-eslint/no-explicit-any
function docToolSummary(input: Record<string, any>): string {
  const parts: string[] = [];
  if (input.doc_id != null) parts.push(`doc ${input.doc_id}`);
  if (Array.isArray(input.doc_ids)) parts.push(`${input.doc_ids.length} doc(s)`);
  if (input.collection_id != null) parts.push(`collection ${input.collection_id}`);
  else if ("collection_id" in input && input.doc_ids) parts.push("→ unfiled");
  if (input.unfiled) parts.push("unfiled");
  if (input.name) parts.push(input.name);
  if (input.start_line != null) parts.push(`lines ${input.start_line}–${input.end_line ?? "end"}`);
  if (input.title) parts.push(input.title);
  if (input.query) parts.push(`“${input.query}”`);
  return parts.join(" ");
}

// eslint-disable-next-line @typescript-eslint/no-explicit-any
function toolSummary(name: string, input: Record<string, any>): string {
  if (!input) return "";
  if (isTaskTool(name)) return taskToolSummary(input);
  if (name === `${MERCURY_TOOL_PREFIX}update_settings`) return settingsToolSummary(input);
  if (isMoveOutTool(name)) return moveOutToolSummary(input);
  if (isRuleTool(name)) return ruleToolSummary(input);
  if (isMercuryTool(name)) return docToolSummary(input);
  const v = input.command ?? input.file_path ?? input.path ?? input.pattern ?? input.url ?? input.description ?? input.query;
  if (typeof v !== "string") return "";
  const s = v.length > 90 ? v.slice(0, 90) + "…" : v;
  return name === "Bash" ? `$ ${s}` : s;
}
