export type ProjectStatus = "active" | "paused" | "archived";
/** "personal": something in the user's life, not a codebase. No git, Source Control or GitHub. */
export type ProjectKind = "code" | "personal";
export type TaskStatus = "backlog" | "todo" | "in_progress" | "review" | "done";
export type TaskPriority = "low" | "medium" | "high" | "urgent";
export type RunStatus = "queued" | "running" | "waiting_approval" | "succeeded" | "failed" | "limit_hit" | "cancelled";
export type PermissionMode = "plan" | "default" | "acceptEdits" | "bypassPermissions";
/** Where a work session runs: the project's own folder (shared with other sessions), or its own git worktree. */
export type RunWorkspace = "shared" | "worktree";

export interface Project {
  id: number;
  name: string;
  /** Unique, 2-4 characters: the prefix of the project's task and doc ids (MER-12, MER-D3). */
  key: string;
  description: string;
  kind: ProjectKind;
  /** The repo agents work in; for a personal project, its folder (Mercury's own unless the user picked one). */
  repo_path: string | null;
  github_repo: string | null;
  status: ProjectStatus;
  color: string;
  /** Preselected for new agent sessions. null: the app-wide default (Preferences). */
  default_permission_mode: PermissionMode | null;
  /** Preselected model for new agent sessions. null: the app-wide default (Preferences). */
  default_model: AgentModel | null;
  /** Where new sessions run unless Set up run picks otherwise. Ignored where worktrees can't be used (api.worktreeSupport). */
  default_workspace: RunWorkspace;
  /** Run in every new worktree before its session starts, e.g. `npm run setup`. null: none. */
  worktree_setup: string | null;
  /** The built-in Scratch project, for sessions without a project of their own. It can't be deleted or renamed. */
  scratch: boolean;
  /** Its place in the sidebar, lowest first (ties by name). Change it with api.reorderProjects. */
  position: number;
  created_at: string;
  updated_at: string;
  open_tasks: number;
  active_runs: number;
}

export type ProjectInput = Partial<
  Omit<Project, "id" | "scratch" | "position" | "created_at" | "updated_at" | "open_tasks" | "active_runs">
>;

export interface Task {
  id: number;
  project_id: number;
  /** Per-project id: shown as `${project.key}-${number}` (see refs.ts). */
  number: number;
  title: string;
  description: string;
  status: TaskStatus;
  priority: TaskPriority;
  position: number;
  /** The task this is a subtask of (same project); null for a top-level task. Subtasks can have subtasks. */
  parent_id: number | null;
  github_issue_number: number | null;
  github_url: string | null;
  /** Attached pictures (attachment names; load them from api.attachmentUrl(name)). A run started on the task gets copies. */
  images: string[];
  /** When it moved to Done; null while it's anywhere else. */
  done_at: string | null;
  /** Done for longer than the archive_done_tasks_after_days setting, so the board tucks it away. */
  archived: boolean;
  created_at: string;
  updated_at: string;
}

/** A task change. `images` lists the pictures to keep, in order; `add_images` appends new ones (base64). */
export type TaskChanges = Partial<Omit<Task, "images">> & { images?: string[]; add_images?: string[] };

/** The board's "I have some time" pick (backend: services/task_suggestions.py). */
export interface TaskSuggestion {
  task_id: number;
  /** e.g. "MER-12" */
  ref: string;
  title: string;
  why: string;
  first_step: string;
}

export type DocStatus = "current" | "draft" | "superseded" | "archived";
export type DocKind = "doc" | "rules";
export type DocOrigin = "user" | "agent" | "import";

export interface Doc {
  id: number;
  project_id: number;
  /** Per-project id: shown as `${project.key}-D${number}` (see refs.ts). */
  number: number;
  title: string;
  body: string;
  pinned: boolean;
  status: DocStatus;
  kind: DocKind;
  superseded_by: number | null;
  /** null: unfiled. */
  collection_id: number | null;
  origin: DocOrigin;
  /** Written for agents: what they see in search results. */
  summary: string;
  /** The summary was written for an older version; Mercury rewrites it shortly. */
  summary_stale: boolean;
  source_key: string | null;
  created_at: string;
  updated_at: string;
}

/** A doc in the list (no body; the editor loads one doc at a time). */
export interface DocListItem {
  id: number;
  number: number;
  title: string;
  pinned: boolean;
  status: DocStatus;
  kind: DocKind;
  origin: DocOrigin;
  collection_id: number | null;
  updated_at: string;
}

/** How firmly a rule holds: always (stop and ask if it can't be followed), usually (the default), leaning (a tie-breaker). */
export type RuleLevel = "always" | "usually" | "leaning";

/** One of the user's rules, given to every run in its scope (backend services/rules.py). */
export interface Rule {
  id: number;
  text: string;
  /** A short reason; "" when none was given. */
  why: string;
  level: RuleLevel;
  /** null: app-wide, every project (Scratch included). */
  project_id: number | null;
  /** The run (session) an agent recorded it in. */
  source_run_id: number | null;
  /** That session's project and title (its first prompt), for a link to it. */
  source_project_id: number | null;
  source_title: string | null;
  created_at: string;
  updated_at: string;
}

export interface RuleCreate {
  text: string;
  why?: string;
  level?: RuleLevel;
  project_id?: number | null;
}

/** How long the rules a run gets are (GET /api/rules/length), for the Settings' rules list's warning. */
export interface RuleLength {
  rules: number;
  /** Rule items as rendered, before any cut. */
  chars: number;
  always_chars: number;
  /** Usually + leaning rules, which share `budget`. */
  flex_chars: number;
  budget: number;
  /** Rules left out of runs for length, and rules shown without their why. */
  cut_rules: number;
  cut_whys: number;
  /** Rules docs runs get too (from before rule items). */
  docs: number;
  docs_chars: number;
  total_chars: number;
  /** Past this total, suggest tidying. */
  long_chars: number;
  status: "ok" | "long" | "cut";
}

/** Only the fields given change; project_id null makes the rule app-wide. */
export type RuleUpdate = Partial<Pick<Rule, "text" | "why" | "level" | "project_id">>;

/**
 * A rule Mercury noticed in a session, waiting for the user's yes or no (backend services/rule_suggestions.py).
 * add: a new rule. merge: reword `rule` to take in something new. promote: raise `rule` to `level`.
 */
export interface RuleSuggestion {
  id: number;
  /** The project it was noticed in. */
  project_id: number;
  kind: "add" | "merge" | "promote";
  /** add, merge: the rule as suggested. promote: the rule's text. */
  text: string;
  why: string;
  /** The suggested level (promote: the level to raise it to). */
  level: RuleLevel;
  /** Suggested for all projects rather than this one. */
  everywhere: boolean;
  rule_id: number | null;
  status: "pending" | "accepted" | "dismissed";
  /** merge, promote: the rule as it is now. add, once accepted: the rule it became. */
  rule: Rule | null;
  /** How many sessions it came up in. */
  sessions: number;
  source_run_id: number | null;
  source_project_id: number | null;
  source_title: string | null;
  created_at: string;
  updated_at: string;
}

/** One of the optional questions asked when a project is created (services/setup_questions.py). */
export interface SetupQuestion {
  id: string;
  question: string;
  choices: { id: string; label: string; /** the rule it becomes */ rule: string }[];
}

export interface SetupAnswers {
  /** Question id -> choice id; skipped questions are left out. */
  answers: Record<string, string | null>;
  /** Keep them for every project, not just this one. */
  everywhere?: boolean;
}

/** What the user changed on the card before accepting; anything left out is taken as suggested. */
export type RuleSuggestionAccept = Partial<Pick<RuleSuggestion, "text" | "why" | "level" | "everywhere">>;

/** A folder of docs; collections nest at most two levels. */
export interface DocCollection {
  id: number;
  project_id: number;
  name: string;
  /** What belongs here (guides filing). */
  description: string;
  parent_id: number | null;
  /** Written by Mercury from the docs' summaries, for orienting agents. */
  summary: string;
  summary_stale: boolean;
  /** Docs directly in this collection. */
  doc_count: number;
  created_at: string;
  updated_at: string;
}

export interface DocSearchHit {
  doc_id: number;
  title: string;
  status: DocStatus;
  kind?: DocKind;
  summary: string | null;
  summary_stale: boolean;
  /** Heading path of the best-matching section; null for text before the first heading. */
  section: string | null;
  lines: [number, number];
  /** Matched words are wrapped in « ». */
  snippet: string;
  superseded_by?: number;
  other_matching_sections?: number;
  /** How the section matched the query. */
  matched: "words" | "meaning" | "words+meaning";
  /** The doc's collection path, e.g. "Design › Storage". */
  collection?: string;
}

export interface DocSearchStatus {
  /** Meaning-based search: off, loading (first run downloads the model), ready, or error. */
  state: "off" | "loading" | "ready" | "error";
  model: string;
  error: string | null;
  sections: number;
  embedded: number;
}

export type MemoryImportAction = "create" | "update" | "unchanged" | "edited";

export interface MemoryImportItem {
  key: string;
  file: string;
  title: string;
  kind: DocKind;
  summary: string;
  pinned: boolean;
  flags: string[];
  action: MemoryImportAction;
  doc_id: number | null;
  chars: number;
  include: boolean;
  /** Collection a new doc is filed in (split memories). */
  collection: string | null;
}

export interface MemoryImportPreview {
  memory_dir: string;
  items: MemoryImportItem[];
}

/** A skill (or custom slash command) the project's agent sessions can use. Start a message with `/name args` to use it. */
export interface SkillInfo {
  name: string;
  description: string;
  /** What goes after the name, e.g. "<file>". */
  argument_hint: string | null;
  /** "user", "project", "claude.ai sync", a plugin…; null for Claude Code's own skills. */
  source: string | null;
}

/** What a run is for: coding work, or tidying the board or the docs (the Organize buttons). */
export type RunPurpose = "work" | "organize_board" | "organize_docs";

export interface AgentRun {
  id: number;
  project_id: number;
  task_id: number | null;
  parent_run_id: number | null;
  purpose: RunPurpose;
  prompt: string;
  /** The Claude model id; null on runs from before models could be chosen. */
  model: string | null;
  permission_mode: PermissionMode;
  max_budget_usd: number | null;
  status: RunStatus;
  session_id: string | null;
  /** The folder it runs in when that isn't the project's (a session moved out of Scratch). */
  cwd: string | null;
  /** Shared folder or its own worktree; follow-ups keep their parent's. */
  workspace: RunWorkspace;
  /** A worktree session's branch, and the main checkout's branch it started from; set once its worktree exists. */
  branch: string | null;
  base_branch: string | null;
  /** Pasted images sent with the prompt; load them from api.attachmentUrl(name). */
  images: string[];
  result: string | null;
  /** One or two plain sentences on where things stand after the session up to this run (finished work sessions). */
  summary: string | null;
  /** The same session described for agents searching past sessions: Did / Decided / Didn't work / Left lines. */
  agent_summary: string | null;
  error: string | null;
  cost_usd: number | null; // this run's own cost
  session_cost_usd: number | null; // the Claude session's running total when this run ended
  num_turns: number | null;
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
  /** The user has looked at it since it finished; unseen finished sessions stay in the sidebar. */
  seen: boolean;
}

/** Writing the missing summaries of a project's older sessions. Mirrors `SummaryBackfill` in models.py. */
export interface SummaryBackfill {
  /** Conversations whose newest finished run has no summary for agents yet. */
  missing: number;
  running: boolean;
  /** How many the current or last pass set out to write. */
  total: number;
  done: number;
  failed: number;
  /** Why the last pass stopped early. */
  error: string | null;
}

/** A session in the sidebar's Sessions or Recent list. Mirrors `SessionAttention` in models.py. */
export interface SessionAttention {
  project_id: number;
  /** The session's first run; its prompt names the session. */
  root_run_id: number;
  /** The session's newest run, whose status this is. */
  run_id: number;
  status: RunStatus;
  title: string;
  image_count: number;
  /** The tool waiting for approval, when status is waiting_approval. */
  pending_tool: string | null;
  result: string | null;
  error: string | null;
  finished_at: string | null;
  /** When the newest run finished, else started, else was created. */
  last_active_at: string | null;
}

export type EventKind =
  | "system"
  | "text"
  | "thinking"
  | "tool_use"
  | "tool_result"
  | "approval_request"
  | "approval_decision"
  | "result"
  | "status"
  | "error"
  // A message sent while the agent worked: queued when sent, then "user_message" where the agent read it.
  // Both carry message_id, prompt and images.
  | "queued_message"
  | "user_message";

export interface AgentEvent {
  type: "event";
  seq: number;
  kind: EventKind;
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  payload: Record<string, any>;
  created_at: string;
}

export type StreamMessage = AgentEvent | { type: "run"; run: AgentRun };

/** GET /git: `is_repo: false` when the folder isn't a git repository yet (a normal state, not an error). */
export type GitSummary = { is_repo: false } | GitRepoSummary;

export interface GitRepoSummary {
  is_repo: true;
  branch: string | null;
  remote: string | null;
  github_repo: string | null;
  changed_files: { status: string; path: string }[];
  ahead: number | null;
  behind: number | null;
  commits: { sha: string; short_sha: string; author: string; date: string; subject: string }[];
}

export interface GhIssue {
  number: number;
  title: string;
  body: string;
  state: string;
  url: string;
  labels: { name: string; color: string }[];
  updatedAt: string;
}

export interface GhPull {
  number: number;
  title: string;
  state: string;
  url: string;
  headRefName: string;
  isDraft: boolean;
  author: { login: string };
  updatedAt: string;
  reviewDecision: string;
}

export interface Health {
  ok: boolean;
  version: string;
  default_model: string;
  gh_installed: boolean;
  git_installed: boolean;
}

export const TASK_COLUMNS: { status: TaskStatus; label: string }[] = [
  { status: "backlog", label: "Backlog" },
  { status: "todo", label: "To do" },
  { status: "in_progress", label: "In progress" },
  { status: "review", label: "Review" },
  { status: "done", label: "Done" },
];

export interface ScmFile {
  path: string;
  /** Letter shown next to the file: M, A, D, R, C, T, U (untracked) or ! (conflict). */
  status: string;
  orig_path?: string | null;
}

export type ScmStatus =
  | { is_repo: false }
  | {
      is_repo: true;
      root: string;
      branch: string | null;
      head: string | null;
      upstream: string | null;
      ahead: number | null;
      behind: number | null;
      remotes: string[];
      staged: ScmFile[];
      unstaged: ScmFile[];
      untracked: ScmFile[];
      conflicted: ScmFile[];
      truncated: boolean;
    };

export type ScmRepoStatus = Extract<ScmStatus, { is_repo: true }>;

/** A worktree session's branch against the branch it started from (GET /api/runs/{id}/worktree, MER-85). */
export interface WorktreeStatus {
  branch: string;
  /** The branch (or commit, if the main checkout was detached) the session started from. */
  base: string;
  base_is_branch: boolean;
  base_exists: boolean;
  /** The worktree's folder, while it's still there. */
  path: string | null;
  exists: boolean;
  branch_exists: boolean;
  /** What the main checkout has checked out now; merging needs it on `base`. */
  main_branch: string | null;
  /** Commits on the branch that aren't in `base`, and the other way round. */
  ahead: number;
  behind: number;
  commits: { sha: string; subject: string; date: string }[];
  /** Everything the branch changed since it left `base`, uncommitted changes included. Repo-relative. */
  files: ScmFile[];
  uncommitted: ScmFile[];
  upstream: string | null;
  /** Commits not pushed to `upstream` (null when it doesn't track one). */
  unpushed: number | null;
  remotes: string[];
  /** Claude is still working in the session, so the actions wait. */
  busy: boolean;
}

/** A session in one of a project's worktrees (GET /api/projects/{id}/worktrees, MER-87). */
export interface WorktreeSessionRef {
  /** The session's first run; its prompt names the session. */
  root_run_id: number;
  /** Its newest run, whose status this is. */
  run_id: number;
  status: RunStatus;
  /** The task's title, else the first line of the prompt. */
  title: string;
  task_ref: string | null;
  last_active_at: string | null;
}

/**
 * Something worktree-shaped a project has: a worktree git knows about, a session's branch with no worktree left,
 * or a folder in Mercury's worktrees folder that git doesn't know about.
 */
export interface WorktreeEntry {
  kind: "worktree" | "branch" | "folder";
  path: string | null;
  branch: string | null;
  /** The branch its session started from, when a session names one. */
  base: string | null;
  exists: boolean;
  /** Git still lists it, but its folder is gone: Prune forgets it. */
  missing: boolean;
  locked: boolean;
  /** Mercury made it, so it can remove it. The user's own worktrees are only listed. */
  mercury: boolean;
  /** Claude is working in one of its sessions. */
  busy: boolean;
  /** Files with uncommitted changes; null when there's no folder to look in. */
  uncommitted: number | null;
  /** Commits on the branch that `base` doesn't have, which removing it deletes; null when unknown. */
  ahead: number | null;
  last_commit_at: string | null;
  sessions: WorktreeSessionRef[];
}

export interface ProjectWorktrees {
  is_repo: boolean;
  root: string | null;
  /** Where this project's worktrees go: <data dir>/worktrees/<key>. */
  folder: string;
  main_branch: string | null;
  entries: WorktreeEntry[];
  /** Entries whose folder is gone. */
  missing: number;
}

export interface WorktreeMergeResult {
  merged: boolean;
  /** Files that would conflict. Nothing was changed. */
  conflicts?: string[];
  output?: string;
  status: WorktreeStatus;
}

export interface WorktreePullRequest {
  number: number;
  title: string;
  state: string;
  url: string;
  isDraft: boolean;
}

export type DiffKind = "staged" | "unstaged" | "untracked";

export interface ScmDiff {
  path: string;
  kind: DiffKind;
  diff: string;
  truncated: boolean;
}

/** One file's changes since the last commit (staged and unstaged together). */
export interface ScmFileChanges {
  /** Repo-relative path. */
  path: string;
  tracked: boolean;
  exists: boolean;
  diff: string;
  truncated: boolean;
}

export interface ScmFileContent {
  path: string;
  binary: boolean;
  content: string;
  truncated: boolean;
}

/** Result of commit/push/pull/fetch: git's output plus the refreshed status. */
export interface ScmActionResult {
  status: ScmRepoStatus;
  output?: string;
  sha?: string;
  /** Set when a commit succeeded but the push that followed it failed. */
  error?: string;
}

/** One Claude Code plan limit, e.g. the 5-hour session window. */
export interface UsageWindow {
  key: string;
  label: string;
  /** Percent of the limit used, 0-100. */
  utilization: number;
  resets_at: string | null;
  window_seconds: number;
}

export interface ClaudeUsage {
  /** signed_out: no Claude subscription sign-in; expired: renew it by running `claude`.
   * Once there has been a good reading it's always "ok", and a message says why it isn't newer. */
  status: "ok" | "signed_out" | "expired" | "error";
  message: string | null;
  plan: string | null;
  windows: UsageWindow[];
  fetched_at: string | null;
  /** After a failure: when Anthropic will be asked again. */
  retry_at: string | null;
}

/** The in-app `claude auth login`. Mirrors `ClaudeLogin` in models.py. */
export interface ClaudeLogin {
  state: "idle" | "running" | "succeeded" | "failed";
  /** The sign-in page, in case the browser didn't open. */
  url: string | null;
  /** A pasted code is being checked. */
  code_sent: boolean;
  /** Why it failed. */
  message: string | null;
}

/** Who Claude Code (and so every agent run) is signed in as. Mirrors `ClaudeAuthStatus` in models.py. */
export interface ClaudeAuthStatus {
  signed_in: boolean;
  /** Signed in once, but the sign-in reached its time limit. */
  expired: boolean;
  method: string | null;
  email: string | null;
  plan: string | null;
  expires_at: string | null;
  /** The status couldn't be read. */
  error: string | null;
  login: ClaudeLogin;
}

/** A named palette. Mirrors `Theme` in models.py; system themes can't be changed or deleted. */
export interface Theme {
  id: string;
  name: string;
  system: boolean;
  /** Every base token -> "#rrggbb", plus any derived tokens the theme pins. */
  colors: Record<string, string>;
}

/** The UI theme: the active theme plus the user's changes. Mirrors `Appearance` in models.py. */
export interface Appearance {
  /** The active theme's id (system or custom). */
  preset: string;
  /** CSS custom property (e.g. "--accent") -> "#rrggbb". Overrides the preset. */
  colors: Record<string, string>;
  font_ui: string | null;
  font_mono: string | null;
  /** Corner radius in px, 0-16. null means the default. */
  radius: number | null;
}

/** Claude models offered for agent sessions. Mirrors `AgentModel` in models.py. */
export type AgentModel = "claude-opus-5-5" | "claude-sonnet-5-5" | "claude-haiku-5-5" | "claude-fable-5-2";

/** How much of the settings agents may see and change. Mirrors `AgentSettingsAccess` in models.py. */
export type AgentSettingsAccess = "off" | "read" | "change";

/** Where an agent conversation opens when selected. Mirrors `SessionOpenScroll` in models.py. */
export type SessionOpenScroll = "top" | "last_message" | "bottom";

/** How much Mercury learns the user's rules on its own (MER-75). Mirrors `RuleLearning` in models.py. */
export type RuleLearning = "off" | "quiet" | "ask";

/** App-wide settings (the Settings page). Mirrors `Preferences` in models.py. */
export interface Preferences {
  /** Preselected when starting a new agent session. */
  default_permission_mode: PermissionMode;
  /** Model preselected for new agent sessions in projects without their own default. */
  default_model: AgentModel;
  /** Only the user can change this; agents can't widen their own access. */
  agent_settings_access: AgentSettingsAccess;
  /** Desktop notification when a session finishes or needs an answer while Mercury isn't in focus. */
  agent_notifications: boolean;
  /** Where an agent conversation opens when selected (links to a specific message still go there). */
  session_open_scroll: SessionOpenScroll;
  /** Days a task stays in Done before the board archives it. 0: never. */
  archive_done_tasks_after_days: number;
  /** Agent sessions get a Chrome browser (Playwright MCP). Only the user can change this. */
  agent_browser: boolean;
  /** Suggestions after sessions (quiet, ask) and questions (ask only). Only the user can change this. */
  rule_learning: RuleLearning;
}

/** The shell a code block's Run button uses (MER-43). Mirrors `CommandShell` in models.py. */
export type CommandShell = "powershell" | "cmd" | "bash";

/** A command started from a code block, with its output since `since`. Mirrors `CommandRunRead` in models.py. */
export interface CommandRun {
  id: number;
  project_id: number;
  command: string;
  /** The shell it actually ran in: bash falls back to PowerShell where there's no Git Bash. */
  shell: CommandShell;
  cwd: string;
  status: "running" | "succeeded" | "failed" | "stopped";
  exit_code: number | null;
  started_at: string;
  ended_at: string | null;
  /** Output from `since` on, without ANSI codes. */
  output: string;
  /** Characters of output so far: the next `since`. */
  total: number;
  /** Older output was dropped before `since`. */
  truncated: boolean;
}

/** Whether a project's sessions can run in a git worktree (GET /api/projects/{id}/worktree-support). */
export interface WorktreeSupport {
  available: boolean;
  /** Why not, when it isn't available. */
  reason: string | null;
  /** Files with uncommitted changes in the main folder, which a new worktree won't have. */
  uncommitted: number;
}
