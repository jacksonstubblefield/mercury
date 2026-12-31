import type {
  AgentEvent,
  AgentModel,
  AgentRun,
  Appearance,
  ClaudeAuthStatus,
  ClaudeLogin,
  ClaudeUsage,
  CommandRun,
  CommandShell,
  DiffKind,
  GhIssue,
  GhPull,
  GitSummary,
  Health,
  Doc,
  DocCollection,
  DocListItem,
  DocSearchHit,
  DocSearchStatus,
  DocStatus,
  MemoryImportPreview,
  PermissionMode,
  Preferences,
  Project,
  ProjectInput,
  Rule,
  RuleCreate,
  RuleLength,
  RuleSuggestion,
  RuleSuggestionAccept,
  RuleUpdate,
  SetupAnswers,
  SetupQuestion,
  RunWorkspace,
  ScmActionResult,
  ScmDiff,
  ScmFileChanges,
  ScmFileContent,
  ScmRepoStatus,
  ScmStatus,
  SessionAttention,
  SummaryBackfill,
  SkillInfo,
  Task,
  TaskChanges,
  TaskSuggestion,
  Theme,
  WorktreeMergeResult,
  ProjectWorktrees,
  WorktreePullRequest,
  WorktreeStatus,
  WorktreeSupport,
} from "./types";

export class ApiError extends Error {
  constructor(public status: number, message: string) {
    super(message);
  }
}

async function request<T>(method: string, path: string, body?: unknown): Promise<T> {
  const res = await fetch(path, {
    method,
    headers: body === undefined ? undefined : { "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (!res.ok) {
    let message = res.statusText;
    try {
      const data = await res.json();
      message = typeof data.detail === "string" ? data.detail : JSON.stringify(data.detail ?? data);
    } catch {
      /* not JSON */
    }
    throw new ApiError(res.status, message);
  }
  return (res.status === 204 ? undefined : await res.json()) as T;
}

const get = <T>(p: string) => request<T>("GET", p);
const post = <T>(p: string, b?: unknown) => request<T>("POST", p, b ?? {});
const patch = <T>(p: string, b: unknown) => request<T>("PATCH", p, b);
const put = <T>(p: string, b: unknown) => request<T>("PUT", p, b);
const del = (p: string) => request<void>("DELETE", p);

export const api = {
  health: () => get<Health>("/api/health"),
  appearance: () => get<Appearance>("/api/appearance"),
  saveAppearance: (a: Appearance) => put<Appearance>("/api/appearance", a),
  themes: () => get<Theme[]>("/api/appearance/themes"),
  createTheme: (body: { name: string; colors?: Record<string, string>; based_on?: string }) =>
    post<Theme>("/api/appearance/themes", body),
  updateTheme: (id: string, body: { name?: string; colors?: Record<string, string | null> }) =>
    patch<Theme>(`/api/appearance/themes/${encodeURIComponent(id)}`, body),
  deleteTheme: (id: string) => del(`/api/appearance/themes/${encodeURIComponent(id)}`),
  preferences: () => get<Preferences>("/api/preferences"),
  /** Changes only the given settings, so the Settings page and agents don't undo each other's changes. */
  updatePreferences: (changes: Partial<Preferences>) => patch<Preferences>("/api/preferences", changes),

  claudeAuth: () => get<ClaudeAuthStatus>("/api/claude-auth"),
  claudeLogin: () => get<ClaudeLogin>("/api/claude-auth/login"),
  startClaudeLogin: () => post<ClaudeLogin>("/api/claude-auth/login"),
  sendClaudeLoginCode: (code: string) => post<ClaudeLogin>("/api/claude-auth/login/code", { code }),
  cancelClaudeLogin: () => post<ClaudeLogin>("/api/claude-auth/login/cancel"),
  claudeUsage: (refresh = false) => get<ClaudeUsage>(`/api/usage/claude-code${refresh ? "?refresh=true" : ""}`),

  projects: () => get<Project[]>("/api/projects"),
  project: (id: number) => get<Project>(`/api/projects/${id}`),
  createProject: (body: ProjectInput) => post<Project>("/api/projects", body),
  updateProject: (id: number, body: ProjectInput) => patch<Project>(`/api/projects/${id}`, body),
  deleteProject: (id: number) => del(`/api/projects/${id}`),
  /** Sidebar order: these projects first, in this order. Returns the whole list, reordered. */
  reorderProjects: (ids: number[]) => request<Project[]>("PUT", "/api/projects/order", { ids }),
  suggestProjectKey: (name: string) =>
    get<{ key: string }>(`/api/projects/suggest-key?name=${encodeURIComponent(name)}`),
  git: (id: number) => get<GitSummary>(`/api/projects/${id}/git`),
  /** Not for personal projects, Scratch or folders that aren't git repos. Runs git, so fetch it when needed. */
  worktreeSupport: (id: number) => get<WorktreeSupport>(`/api/projects/${id}/worktree-support`),

  tasks: (projectId: number) => get<Task[]>(`/api/projects/${projectId}/tasks`),
  createTask: (projectId: number, body: TaskChanges) => post<Task>(`/api/projects/${projectId}/tasks`, body),
  updateTask: (id: number, body: TaskChanges) => patch<Task>(`/api/tasks/${id}`, body),
  deleteTask: (id: number) => del(`/api/tasks/${id}`),
  /** One task to do in `minutes`, skipping the `exclude` ids. null: nothing (left) to pick from. */
  suggestTask: (projectId: number, minutes: number, exclude: number[]) =>
    post<TaskSuggestion | null>(`/api/projects/${projectId}/suggest-task`, { minutes, exclude }),

  /** With a project: the rules its runs get (its own and the app-wide ones). null: the app-wide rules only. */
  rules: (projectId: number | null) => get<Rule[]>(`/api/rules${projectId != null ? `?project_id=${projectId}` : ""}`),
  /** Every rule: every project's and the app-wide ones (Settings' "What Mercury remembers"). */
  allRules: () => get<Rule[]>("/api/rules?all=true"),
  /** One rule as it is now; 404 once it's deleted. */
  rule: (id: number) => get<Rule>(`/api/rules/${id}`),
  rulesLength: (projectId: number | null) =>
    get<RuleLength>(`/api/rules/length${projectId != null ? `?project_id=${projectId}` : ""}`),
  createRule: (body: RuleCreate) => post<Rule>("/api/rules", body),
  updateRule: (id: number, body: RuleUpdate) => patch<Rule>(`/api/rules/${id}`, body),
  deleteRule: (id: number) => del(`/api/rules/${id}`),
  /** Rules Mercury noticed: with a project, those noticed in it; null: the ones suggested for all projects. */
  ruleSuggestions: (projectId: number | null) =>
    get<RuleSuggestion[]>(`/api/rules/suggestions${projectId != null ? `?project_id=${projectId}` : ""}`),
  /** Every waiting suggestion, wherever it was noticed (Settings). */
  allRuleSuggestions: () => get<RuleSuggestion[]>("/api/rules/suggestions?all=true"),
  acceptRuleSuggestion: (id: number, body: RuleSuggestionAccept) => post<Rule>(`/api/rules/suggestions/${id}/accept`, body),
  dismissRuleSuggestion: (id: number) => post<void>(`/api/rules/suggestions/${id}/dismiss`, {}),
  /** One suggestion as it is now, answered or not (an agent's "Remember this?"). */
  ruleSuggestion: (id: number) => get<RuleSuggestion>(`/api/rules/suggestions/${id}`),
  /** The optional questions to ask after creating a project; its answers become rules. */
  setupQuestions: (projectId: number) => get<SetupQuestion[]>(`/api/rules/setup/${projectId}`),
  answerSetupQuestions: (projectId: number, body: SetupAnswers) => post<Rule[]>(`/api/rules/setup/${projectId}`, body),

  docs: (projectId: number) => get<DocListItem[]>(`/api/projects/${projectId}/docs`),
  searchDocs: (projectId: number, q: string, collectionId?: number) =>
    get<DocSearchHit[]>(
      `/api/projects/${projectId}/docs/search?q=${encodeURIComponent(q)}` +
        (collectionId != null ? `&collection_id=${collectionId}` : ""),
    ),
  moveDocs: (projectId: number, docIds: number[], collectionId: number | null) =>
    post<{ moved: number }>(`/api/projects/${projectId}/docs/move`, { doc_ids: docIds, collection_id: collectionId }),
  collections: (projectId: number) => get<DocCollection[]>(`/api/projects/${projectId}/collections`),
  createCollection: (projectId: number, body: { name: string; description?: string; parent_id?: number | null }) =>
    post<DocCollection>(`/api/projects/${projectId}/collections`, body),
  updateCollection: (id: number, body: Partial<Pick<DocCollection, "name" | "description" | "parent_id" | "summary">>) =>
    patch<DocCollection>(`/api/collections/${id}`, body),
  deleteCollection: (id: number) => del(`/api/collections/${id}`),
  regenerateCollectionSummary: (id: number) => post<DocCollection>(`/api/collections/${id}/summary`),
  docSearchStatus: (projectId: number) => get<DocSearchStatus>(`/api/projects/${projectId}/docs/search-status`),
  doc: (id: number) => get<Doc>(`/api/docs/${id}`),
  createDoc: (projectId: number, body: Partial<Doc>) => post<Doc>(`/api/projects/${projectId}/docs`, body),
  updateDoc: (id: number, body: Partial<Doc>) => patch<Doc>(`/api/docs/${id}`, body),
  deleteDoc: (id: number) => del(`/api/docs/${id}`),
  regenerateDocSummary: (id: number) => post<Doc>(`/api/docs/${id}/summary`),
  previewMemoryImport: (projectId: number, memoryDir?: string) =>
    get<MemoryImportPreview>(
      `/api/projects/${projectId}/docs/import/claude-memory` +
        (memoryDir ? `?memory_dir=${encodeURIComponent(memoryDir)}` : ""),
    ),
  applyMemoryImport: (
    projectId: number,
    body: { memory_dir?: string; choices: Record<string, { include?: boolean; status?: DocStatus }> },
  ) => post<{ created: number; updated: number; skipped: number }>(`/api/projects/${projectId}/docs/import/claude-memory`, body),
  removeMemoryImport: (projectId: number) =>
    request<{ deleted: number }>("DELETE", `/api/projects/${projectId}/docs/import/claude-memory`),

  issues: (projectId: number, state = "open") => get<GhIssue[]>(`/api/projects/${projectId}/github/issues?state=${state}`),
  pulls: (projectId: number, state = "open") => get<GhPull[]>(`/api/projects/${projectId}/github/pulls?state=${state}`),
  syncIssues: (projectId: number) =>
    post<{ created: number; updated: number; closed: number }>(`/api/projects/${projectId}/github/sync-issues`),

  scmStatus: (projectId: number) => get<ScmStatus>(`/api/projects/${projectId}/scm/status`),
  scmInit: (projectId: number) => post<ScmRepoStatus>(`/api/projects/${projectId}/scm/init`),
  scmDiff: (projectId: number, path: string, kind: DiffKind, origPath?: string | null) => {
    const q = new URLSearchParams({ path, kind });
    if (origPath) q.set("orig_path", origPath);
    return get<ScmDiff>(`/api/projects/${projectId}/scm/diff?${q}`);
  },
  /** `path` may be absolute (as agents report it) or repo-relative. */
  scmFileChanges: (projectId: number, path: string) =>
    get<ScmFileChanges>(`/api/projects/${projectId}/scm/file-changes?${new URLSearchParams({ path })}`),
  scmFile: (projectId: number, path: string) => get<ScmFileContent>(`/api/projects/${projectId}/scm/file?${new URLSearchParams({ path })}`),
  /** `paths: null` means every file in the group. */
  scmStage: (projectId: number, paths: string[] | null) => post<ScmRepoStatus>(`/api/projects/${projectId}/scm/stage`, { paths }),
  scmUnstage: (projectId: number, paths: string[] | null) => post<ScmRepoStatus>(`/api/projects/${projectId}/scm/unstage`, { paths }),
  scmDiscard: (projectId: number, paths: string[] | null) => post<ScmRepoStatus>(`/api/projects/${projectId}/scm/discard`, { paths }),
  scmCommit: (projectId: number, body: { message: string; stage_all: boolean; push: boolean }) =>
    post<ScmActionResult>(`/api/projects/${projectId}/scm/commit`, body),
  scmPush: (projectId: number) => post<ScmActionResult>(`/api/projects/${projectId}/scm/push`),
  scmPull: (projectId: number) => post<ScmActionResult>(`/api/projects/${projectId}/scm/pull`),
  scmFetch: (projectId: number) => post<ScmActionResult>(`/api/projects/${projectId}/scm/fetch`),
  scmGenerateMessage: (projectId: number) => post<{ message: string }>(`/api/projects/${projectId}/scm/generate-message`),
  scmSummarizeChange: (projectId: number, body: { path: string; diff: string; source?: string }) =>
    post<{ summary: string }>(`/api/projects/${projectId}/scm/summarize-change`, body),

  runs: (projectId: number, taskId?: number) =>
    get<AgentRun[]>(`/api/projects/${projectId}/runs${taskId == null ? "" : `?task_id=${taskId}`}`),
  run: (id: number) => get<AgentRun>(`/api/runs/${id}`),
  runEvents: (id: number) => get<AgentEvent[]>(`/api/runs/${id}/events`),
  // A worktree session's branch, and finishing it (MER-85). Any run of the session works.
  worktreeStatus: (runId: number) => get<WorktreeStatus>(`/api/runs/${runId}/worktree`),
  worktreeFileChanges: (runId: number, path: string) =>
    get<ScmFileChanges>(`/api/runs/${runId}/worktree/file-changes?${new URLSearchParams({ path })}`),
  worktreeFile: (runId: number, path: string) => get<ScmFileContent>(`/api/runs/${runId}/worktree/file?${new URLSearchParams({ path })}`),
  worktreeCommit: (runId: number, message: string) =>
    post<{ sha: string; output: string; status: WorktreeStatus }>(`/api/runs/${runId}/worktree/commit`, { message }),
  worktreeGenerateMessage: (runId: number) => post<{ message: string }>(`/api/runs/${runId}/worktree/generate-message`),
  worktreeMerge: (runId: number) => post<WorktreeMergeResult>(`/api/runs/${runId}/worktree/merge`),
  worktreePullRequest: (runId: number) => get<{ pr: WorktreePullRequest | null }>(`/api/runs/${runId}/worktree/pull-request`),
  worktreeOpenPullRequest: (runId: number, body: { title: string; body: string }) =>
    post<{ url: string; created: boolean; output: string; status: WorktreeStatus }>(`/api/runs/${runId}/worktree/pull-request`, body),
  worktreeDiscard: (runId: number) => post<WorktreeStatus>(`/api/runs/${runId}/worktree/discard`),
  // A project's worktrees and their sessions, and cleaning up old ones (MER-87).
  projectWorktrees: (projectId: number) => get<ProjectWorktrees>(`/api/projects/${projectId}/worktrees`),
  /** Remove a worktree Mercury made (folder and local branch), by folder, or by branch when it has no folder. */
  removeWorktree: (projectId: number, target: { path: string | null; branch: string | null }) =>
    post<ProjectWorktrees>(`/api/projects/${projectId}/worktrees/remove`, target),
  /** `git worktree prune`: forget worktrees whose folders were deleted. */
  pruneWorktrees: (projectId: number) => post<ProjectWorktrees>(`/api/projects/${projectId}/worktrees/prune`),
  /** Whether each file these runs' file tools touched still exists, keyed by the path the agent used. */
  editedFiles: (runIds: number[]) =>
    get<Record<string, boolean>>(`/api/edited-files?${new URLSearchParams(runIds.map((id) => ["run_id", String(id)]))}`),
  /** Skills the project's agent sessions can use, from Claude Code (cached on the backend for a couple of minutes). */
  skills: (projectId: number, refresh = false) =>
    get<SkillInfo[]>(`/api/projects/${projectId}/skills${refresh ? "?refresh=true" : ""}`),
  startRun: (
    projectId: number,
    body: {
      prompt: string;
      task_id?: number | null;
      /** Absent: the project's default, else the app's (the same goes for the model). */
      permission_mode?: PermissionMode | null;
      model?: AgentModel | null;
      /** Absent: the project's default. Worktree is refused where it isn't available. */
      workspace?: RunWorkspace | null;
      max_budget_usd?: number | null;
      /** base64 image data (no data: prefix) */
      images?: string[];
    },
  ) => post<AgentRun>(`/api/projects/${projectId}/runs`, body),
  /** Starts an organizer run, or returns the one already organizing that target. */
  organize: (projectId: number, target: "board" | "docs") => post<AgentRun>(`/api/projects/${projectId}/organize`, { target }),
  /** Starts a conversation about moving something (or whatever has outgrown it) from Scratch to a project. */
  moveOut: (scratchId: number, what: { task_id?: number; doc_id?: number; run_id?: number }) =>
    post<AgentRun>(`/api/projects/${scratchId}/move-out`, what),
  cancelRun: (id: number) => post<AgentRun>(`/api/runs/${id}/cancel`),
  /** Sessions across all projects that are running, waiting on the user, or finished and unseen. */
  attention: () => get<SessionAttention[]>("/api/sessions/attention"),
  /** The conversations the user had last, across all projects, running then most recently finished (sidebar Recent). */
  recentSessions: (limit = 10) => get<SessionAttention[]>(`/api/sessions/recent?limit=${limit}`),
  /** The user has looked at a finished run (ignored for runs still going). */
  markSeen: (id: number) => post<AgentRun>(`/api/runs/${id}/seen`),
  /** Write the plain-language summary of the session ending in this run, if it has none yet. */
  summarizeRun: (id: number) => post<AgentRun>(`/api/runs/${id}/summary`),
  /** How many of a project's sessions have no summary for agents yet, and how a backfill is going. */
  summaryBackfill: (projectId: number) => get<SummaryBackfill>(`/api/projects/${projectId}/session-summaries`),
  /** Write those summaries in the background, one Haiku call per session (spends plan usage). */
  startSummaryBackfill: (projectId: number) => post<SummaryBackfill>(`/api/projects/${projectId}/session-summaries/backfill`),
  stopSummaryBackfill: (projectId: number) => post<SummaryBackfill>(`/api/projects/${projectId}/session-summaries/stop`),
  followUp: (id: number, prompt: string, permission_mode?: PermissionMode, images?: string[], model?: AgentModel | null) =>
    post<AgentRun>(`/api/runs/${id}/follow-up`, { prompt, permission_mode, images, model }),
  /** Queue a message for a working run; the agent reads it as soon as it can. 409 once the run is ending. */
  sendMessage: (runId: number, prompt: string, images: string[]) =>
    post<{ message_id: string }>(`/api/runs/${runId}/messages`, { prompt, images }),
  attachmentUrl: (name: string) => `/api/attachments/${encodeURIComponent(name)}`,
  setRunMode: (id: number, permission_mode: PermissionMode) =>
    post<AgentRun>(`/api/runs/${id}/permission-mode`, { permission_mode }),
  decide: (runId: number, approvalId: string, allow: boolean, message = "") =>
    post(`/api/runs/${runId}/approvals/${approvalId}`, { allow, message }),
  /** Answer an agent's questions: question text -> answer. */
  answer: (runId: number, approvalId: string, answers: Record<string, string>) =>
    post(`/api/runs/${runId}/approvals/${approvalId}`, { allow: true, answers }),

  /** Run a code block's command in the project's folder (MER-43); poll `command` for its output. */
  runCommand: (projectId: number, command: string, shell: CommandShell) =>
    post<CommandRun>(`/api/projects/${projectId}/commands`, { command, shell }),
  command: (id: number, since: number) => get<CommandRun>(`/api/commands/${id}?since=${since}`),
  stopCommand: (id: number, since: number) => post<CommandRun>(`/api/commands/${id}/stop?since=${since}`),

  streamUrl: (runId: number) => {
    const proto = location.protocol === "https:" ? "wss" : "ws";
    return `${proto}://${location.host}/api/runs/${runId}/stream`;
  },
};

/** Desktop bridge exposed by Electron's preload script (absent in a plain browser). */
export interface MercuryBridge {
  pickFolder(): Promise<string | null>;
  /** The full paths of the files the user picked; empty if they cancelled. */
  pickFiles(): Promise<string[]>;
  /** The full path of a dropped or pasted file; "" when it has none (e.g. a screenshot from the clipboard). */
  pathForFile?(file: File): string;
  openExternal(url: string): Promise<void>;
  /** Open an absolute file path in VS Code, in the window that has `folder` open (or a new one). */
  openInVSCode(file: string, folder: string | null): Promise<{ error?: string }>;
  /** Show a desktop notification and flash the taskbar; clicking it fires onOpenRun. */
  notify(n: { title: string; body: string; projectId: number; runId: number }): void;
  /** Called when the user clicks a notification. Returns an unsubscribe function. */
  onOpenRun(callback: (target: { projectId: number; runId: number }) => void): () => void;
}

declare global {
  interface Window {
    mercury?: MercuryBridge;
  }
}

export function openExternal(url: string) {
  if (window.mercury) void window.mercury.openExternal(url);
  else window.open(url, "_blank", "noopener");
}
