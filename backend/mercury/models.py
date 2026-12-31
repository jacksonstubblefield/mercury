"""Database tables and API schemas."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from enum import Enum
from typing import Literal, Optional

from pydantic import field_validator
from sqlalchemy import JSON, Column
from sqlmodel import Field, SQLModel


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


# --------------------------------------------------------------------------- enums


class ProjectStatus(str, Enum):
    active = "active"
    paused = "paused"
    archived = "archived"


class ProjectKind(str, Enum):
    """A coding project has a repo (git, GitHub, Source Control). A personal one is about something in the
    user's life: just a board, docs and agent sessions, in a folder Mercury keeps for it (services/personal.py)."""

    code = "code"
    personal = "personal"


class TaskStatus(str, Enum):
    backlog = "backlog"
    todo = "todo"
    in_progress = "in_progress"
    review = "review"
    done = "done"


class TaskPriority(str, Enum):
    low = "low"
    medium = "medium"
    high = "high"
    urgent = "urgent"


class RunStatus(str, Enum):
    queued = "queued"
    running = "running"
    waiting_approval = "waiting_approval"
    succeeded = "succeeded"
    failed = "failed"
    limit_hit = "limit_hit"  # failed because a Claude plan or rate limit was reached; try again once it resets
    cancelled = "cancelled"


ACTIVE_RUN_STATUSES = {RunStatus.queued, RunStatus.running, RunStatus.waiting_approval}


class RunPurpose(str, Enum):
    """What a run is for. Organizer runs tidy the board or the docs and never touch the repo."""

    work = "work"  # a coding session (the default)
    organize_board = "organize_board"
    organize_docs = "organize_docs"


class PermissionMode(str, Enum):
    """Subset of Claude Agent SDK permission modes exposed in the UI."""

    plan = "plan"  # read-only: agent investigates and proposes a plan
    default = "default"  # every edit / command needs approval in Mercury
    acceptEdits = "acceptEdits"  # file edits auto-approved, commands need approval
    bypassPermissions = "bypassPermissions"  # no approvals at all


class RunWorkspace(str, Enum):
    """Where a work session runs (MER-82). Worktrees only work in coding projects whose folder is a git repo
    (services/workspaces.py); everything else uses the shared folder."""

    shared = "shared"  # the project's own folder, shared with every other session (the default)
    worktree = "worktree"  # its own git worktree on its own branch


class AgentModel(str, Enum):
    """Claude models offered for agent sessions. Mirror the list in frontend/src/agentModels.ts."""

    opus_5_5 = "claude-opus-5-5"
    sonnet_5_5 = "claude-sonnet-5-5"
    haiku_5_5 = "claude-haiku-5-5"
    fable_5_2 = "claude-fable-5-2"


# --------------------------------------------------------------------------- projects


class ProjectBase(SQLModel):
    name: str
    description: str = ""
    kind: ProjectKind = ProjectKind.code
    repo_path: Optional[str] = None  # local checkout the agent works in (a personal project's folder)
    github_repo: Optional[str] = None  # "owner/name"
    status: ProjectStatus = ProjectStatus.active
    color: str = "#7c8cff"
    # Preselected for new agent sessions in this project. None: the app-wide default (Preferences).
    default_permission_mode: Optional[PermissionMode] = None
    # Preselected model for new agent sessions in this project. None: the app-wide default (Preferences).
    default_model: Optional[AgentModel] = None
    # Where new work sessions run unless Set up run picks otherwise. Ignored where worktrees can't be used.
    default_workspace: RunWorkspace = Field(default=RunWorkspace.shared, sa_column_kwargs={"server_default": "shared"})
    # Run in every new worktree before its session starts, e.g. `npm run setup` (MER-86). None: nothing is run,
    # and the agent is told dependencies aren't installed there.
    worktree_setup: Optional[str] = None


class Project(ProjectBase, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    # Unique, 2-4 characters (services/refs.py): the prefix of the project's task and doc ids, e.g. MER-12.
    # Generated from the name when a project is created without one.
    key: Optional[str] = Field(default=None, max_length=4)
    # The built-in Scratch project, for sessions without a project of their own (services/scratch.py).
    # Exactly one row has it; it isn't in ProjectCreate/ProjectUpdate, so the API can't set it.
    scratch: bool = False
    # The last task / doc number handed out in this project; numbers aren't reused.
    task_seq: int = 0
    doc_seq: int = 0
    # Where it sits in the sidebar, lowest first (ties by name). New projects go last; the user
    # reorders by dragging (PUT /api/projects/order).
    position: float = 0
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class ProjectCreate(ProjectBase):
    key: Optional[str] = None  # None: generated from the name


class ProjectUpdate(SQLModel):
    name: Optional[str] = None
    key: Optional[str] = None
    description: Optional[str] = None
    kind: Optional[ProjectKind] = None
    repo_path: Optional[str] = None
    github_repo: Optional[str] = None
    status: Optional[ProjectStatus] = None
    color: Optional[str] = None
    default_permission_mode: Optional[PermissionMode] = None  # send null to use the app default
    default_model: Optional[AgentModel] = None  # send null to use the app default
    default_workspace: Optional[RunWorkspace] = None
    worktree_setup: Optional[str] = None  # blank or null: none


class ProjectOrder(SQLModel):
    ids: list[int]  # projects in their new sidebar order; ones left out keep their place after these


class ProjectRead(ProjectBase):
    id: int
    key: str
    scratch: bool
    position: float
    created_at: datetime
    updated_at: datetime
    open_tasks: int = 0
    active_runs: int = 0


# --------------------------------------------------------------------------- tasks


class TaskBase(SQLModel):
    title: str
    description: str = ""
    status: TaskStatus = TaskStatus.todo
    priority: TaskPriority = TaskPriority.medium
    position: float = 0
    # The task this one is a subtask of (same project). Subtasks can have subtasks; services/task_tree.py
    # keeps the tree free of loops and lifts a deleted task's subtasks up a level.
    parent_id: Optional[int] = Field(default=None, foreign_key="task.id", index=True, ondelete="SET NULL")


class Task(TaskBase, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    project_id: int = Field(foreign_key="project.id", index=True, ondelete="CASCADE")
    # Per-project id, shown as "<project key>-<number>" (services/refs.py assigns it on insert).
    number: Optional[int] = None
    github_issue_number: Optional[int] = None
    github_url: Optional[str] = None
    # Pictures attached to the task (attachment names, see services/attachments.py). A run started on the
    # task gets its own copies, sent with its first message.
    images: list[str] = Field(default_factory=list, sa_column=Column(JSON, nullable=False, server_default="[]"))
    # When it moved to Done; None while it's anywhere else. Kept by services/task_archive.py.
    done_at: Optional[datetime] = None
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class TaskRead(TaskBase):
    id: int
    project_id: int
    number: int
    github_issue_number: Optional[int]
    github_url: Optional[str]
    images: list[str]
    done_at: Optional[datetime]
    # Done for longer than Preferences.archive_done_tasks_after_days, so the board tucks it away.
    archived: bool
    created_at: datetime
    updated_at: datetime


class TaskCreate(TaskBase):
    add_images: list[str] = []  # base64 PNG/JPEG/GIF/WebP; the type is read from the bytes


class TaskUpdate(SQLModel):
    title: Optional[str] = None
    description: Optional[str] = None
    status: Optional[TaskStatus] = None
    priority: Optional[TaskPriority] = None
    position: Optional[float] = None
    parent_id: Optional[int] = None  # null makes it a top-level task again
    # The task's pictures to keep, in order (names from Task.images); ones left out are deleted.
    images: Optional[list[str]] = None
    add_images: list[str] = []  # new pictures, base64 as in TaskCreate, appended after the kept ones


class TaskSuggestionRequest(SQLModel):
    """The board's "I have some time" button (services/task_suggestions.py)."""

    minutes: int = Field(ge=5, le=480)
    exclude: list[int] = []  # ids of tasks passed over while the panel is open; never stored


class TaskSuggestion(SQLModel):
    task_id: int
    ref: str  # e.g. "MER-12"
    title: str
    why: str
    first_step: str


# --------------------------------------------------------------------------- docs


class DocStatus(str, Enum):
    current = "current"
    draft = "draft"
    superseded = "superseded"  # replaced by superseded_by; ranked low in search
    archived = "archived"  # kept for the record; ranked low in search


class DocKind(str, Enum):
    doc = "doc"  # found through search
    rules = "rules"  # always in agents' instructions: how to work on this project


class DocOrigin(str, Enum):
    user = "user"
    agent = "agent"
    import_ = "import"


class DocBase(SQLModel):
    title: str = "Untitled"
    body: str = ""
    pinned: bool = False
    status: DocStatus = DocStatus.current
    kind: DocKind = DocKind.doc
    superseded_by: Optional[int] = None
    collection_id: Optional[int] = Field(default=None, index=True)  # None: unfiled


class Doc(DocBase, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    project_id: int = Field(foreign_key="project.id", index=True, ondelete="CASCADE")
    # Per-project id, shown as "<project key>-D<number>" (services/refs.py assigns it on insert).
    number: Optional[int] = None
    origin: DocOrigin = DocOrigin.user
    # content_hash() of title + body, kept current by services/doc_store.save_doc.
    content_hash: str = ""
    # A short description written for agents, and the content_hash it describes; when the
    # two differ the summary is stale and the summary worker rewrites it.
    summary: str = ""
    summary_hash: str = ""
    # Where an imported doc came from (e.g. "claude-memory:notes.md") and the content_hash() at import.
    source_key: Optional[str] = Field(default=None, index=True)
    source_hash: Optional[str] = None
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


# --------------------------------------------------------------------------- rules


class RuleLevel(str, Enum):
    """How firmly a rule holds (services/rules.py turns each into wording for the model; MER-D39)."""

    always = "always"  # every time; if the agent can't, it stops and asks. Never cut for length.
    usually = "usually"  # the default; the agent may depart from it for a good reason, and says so
    leaning = "leaning"  # a tie-breaker; shortened or dropped first when the rules run long


class RuleBase(SQLModel):
    text: str
    why: str = ""  # a short reason, so the agent can judge edge cases
    level: RuleLevel = RuleLevel.usually
    # The project it applies to; None: every project (app-wide), Scratch included.
    project_id: Optional[int] = Field(default=None, foreign_key="project.id", index=True, ondelete="CASCADE")


class Rule(RuleBase, table=True):
    """One of the user's rules, given to every run in its scope (services/rules.py)."""

    id: Optional[int] = Field(default=None, primary_key=True)
    # The session (run) it was recorded in, when an agent recorded it.
    source_run_id: Optional[int] = Field(default=None, foreign_key="agentrun.id", ondelete="SET NULL")
    # Sessions (their first run's id) in which the end-of-run pass saw the rule come up again, so a leaning that
    # keeps coming up can be suggested for Usually (services/rule_suggestions.py).
    seen_in: list[int] = Field(default_factory=list, sa_column=Column(JSON, nullable=False, server_default="[]"))
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class RuleRead(RuleBase):
    id: int
    source_run_id: Optional[int] = None
    # The session it was learned in, for the Settings' rules list's link: its project and title (its first prompt).
    source_project_id: Optional[int] = None
    source_title: Optional[str] = None
    created_at: datetime
    updated_at: datetime


class RuleCreate(RuleBase):
    pass


class RuleLength(SQLModel):
    """How long the rules a run gets are, for the Settings' rules list's warning (services/rules.py, ``length``)."""

    rules: int  # rule items
    chars: int  # rule items as rendered, before any cut
    always_chars: int  # never cut
    flex_chars: int  # usually + leaning, which share the budget
    budget: int
    cut_rules: int  # usually/leaning rules left out of runs for length
    cut_whys: int  # rules shown without their why
    docs: int  # rules docs runs get too (from before rule items)
    docs_chars: int
    total_chars: int  # rule items + rules docs
    long_chars: int  # past this total, the page suggests tidying
    status: str  # ok, long (suggest tidying) or cut (some rules aren't reaching runs in full)


class RuleUpdate(SQLModel):
    text: Optional[str] = None
    why: Optional[str] = None
    level: Optional[RuleLevel] = None
    project_id: Optional[int] = None  # pass null to make it app-wide; leave it out to keep the scope


class SuggestionKind(str, Enum):
    add = "add"  # a new rule
    merge = "merge"  # reword an existing rule (rule_id) to take in something new, instead of a near-duplicate
    promote = "promote"  # raise an existing rule's level (it keeps coming up, or a correction broke it)


class SuggestionStatus(str, Enum):
    pending = "pending"
    accepted = "accepted"
    dismissed = "dismissed"  # never suggested again


class RuleSuggestion(SQLModel, table=True):
    """A rule the end-of-run summary pass noticed, waiting for the user's yes or no (services/rule_suggestions.py)."""

    id: Optional[int] = Field(default=None, primary_key=True)
    # The project it was noticed in, whose Overview shows it (Settings shows them all).
    project_id: int = Field(foreign_key="project.id", index=True, ondelete="CASCADE")
    kind: SuggestionKind = SuggestionKind.add
    text: str  # add, merge: the rule as suggested; promote: the rule's text when suggested
    why: str = ""
    level: RuleLevel = RuleLevel.leaning  # the suggested level (promote: the level to raise it to)
    everywhere: bool = False  # suggested scope: all projects, rather than this one
    # merge, promote: the rule it's about. add, once accepted: the rule it became.
    rule_id: Optional[int] = Field(default=None, foreign_key="rule.id", ondelete="SET NULL")
    status: SuggestionStatus = Field(default=SuggestionStatus.pending, index=True)
    source_run_id: Optional[int] = Field(default=None, foreign_key="agentrun.id", ondelete="SET NULL")
    # The sessions (their first run's id) it came up in.
    seen_in: list[int] = Field(default_factory=list, sa_column=Column(JSON, nullable=False, server_default="[]"))
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)
    resolved_at: Optional[datetime] = None


class RuleSuggestionRead(SQLModel):
    id: int
    project_id: int
    kind: SuggestionKind
    text: str
    why: str
    level: RuleLevel
    everywhere: bool
    rule_id: Optional[int] = None
    status: SuggestionStatus = SuggestionStatus.pending
    rule: Optional[RuleRead] = None  # merge, promote: the rule as it is now; add, once accepted: the rule it became
    sessions: int  # how many sessions it came up in
    source_run_id: Optional[int] = None
    source_project_id: Optional[int] = None
    source_title: Optional[str] = None
    created_at: datetime
    updated_at: datetime


class RuleSuggestionAccept(SQLModel):
    """What the user changed on the card before accepting; anything left out is taken as suggested."""

    text: Optional[str] = None
    why: Optional[str] = None
    level: Optional[RuleLevel] = None
    everywhere: Optional[bool] = None


class SetupChoice(SQLModel):
    id: str
    label: str
    rule: str  # the rule it becomes


class SetupQuestion(SQLModel):
    """One of the optional questions asked when a project is created (services/setup_questions.py)."""

    id: str
    question: str
    choices: list[SetupChoice]


class SetupAnswers(SQLModel):
    """Question id -> choice id; questions left out (or null) were skipped."""

    answers: dict[str, Optional[str]] = {}
    everywhere: bool = False  # keep the answers for every project, not just this one


class DocCollectionBase(SQLModel):
    name: str
    # What belongs here, written by a person or an agent; guides filing.
    description: str = ""
    # Collections nest at most two levels: a parent must be a top-level collection.
    parent_id: Optional[int] = None


class DocCollection(DocCollectionBase, table=True):
    """A folder of docs. Its summary, written by Mercury from the docs' summaries, orients agents."""

    id: Optional[int] = Field(default=None, primary_key=True)
    project_id: int = Field(foreign_key="project.id", index=True, ondelete="CASCADE")
    summary: str = ""
    # Hash of the contents the summary was written from (see services/doc_collections.py).
    summary_hash: str = ""
    # Set when an import created it (e.g. "claude-memory:roadmap.md"), so undoing the import can remove it.
    source_key: Optional[str] = None
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class DocCollectionRead(DocCollectionBase):
    id: int
    project_id: int
    summary: str
    summary_stale: bool
    doc_count: int  # docs directly in it
    created_at: datetime
    updated_at: datetime


class DocCollectionCreate(DocCollectionBase):
    pass


class DocCollectionUpdate(SQLModel):
    name: Optional[str] = None
    description: Optional[str] = None
    parent_id: Optional[int] = None
    summary: Optional[str] = None


class DocSection(SQLModel, table=True):
    """A doc split at its Markdown headings: what search indexes and read_doc can read alone.

    Derived from Doc.body by services/doc_index.py; rebuilt whenever the doc changes.
    """

    id: Optional[int] = Field(default=None, primary_key=True)
    doc_id: int = Field(foreign_key="doc.id", index=True, ondelete="CASCADE")
    position: int
    heading: str = ""  # heading path, e.g. "Design › Storage"; "" for text before the first heading
    start_line: int  # 1-based, inclusive
    end_line: int
    text: str
    # Hash of the text this section is embedded as; Embedding rows are looked up by it,
    # so unchanged sections keep their vectors when a doc is re-saved.
    embed_hash: str = Field(default="", index=True)


class Embedding(SQLModel, table=True):
    """A section's vector for meaning-based search, cached by the hash of its text."""

    id: Optional[int] = Field(default=None, primary_key=True)
    model: str = Field(index=True)
    text_hash: str = Field(index=True)
    vector: bytes  # float32, L2-normalized


class MercuryMeta(SQLModel, table=True):
    """Small key/value store for Mercury's own bookkeeping (e.g. the doc index version)."""

    key: str = Field(primary_key=True)
    value: str = ""


class DocRead(DocBase):
    id: int
    project_id: int
    number: int
    origin: DocOrigin
    summary: str
    summary_stale: bool
    source_key: Optional[str]
    created_at: datetime
    updated_at: datetime


class DocListItem(SQLModel):
    id: int
    number: int
    title: str
    pinned: bool
    status: DocStatus
    kind: DocKind
    origin: DocOrigin
    collection_id: Optional[int]
    updated_at: datetime


class DocCreate(DocBase):
    summary: str = ""


class DocUpdate(SQLModel):
    title: Optional[str] = None
    body: Optional[str] = None
    pinned: Optional[bool] = None
    status: Optional[DocStatus] = None
    kind: Optional[DocKind] = None
    superseded_by: Optional[int] = None
    collection_id: Optional[int] = None
    summary: Optional[str] = None


class DocMove(SQLModel):
    doc_ids: list[int]
    collection_id: Optional[int] = None  # None: unfiled


# --------------------------------------------------------------------------- agent runs


class AgentRunBase(SQLModel):
    prompt: str
    task_id: Optional[int] = None
    # The Claude model id. A str rather than AgentModel so runs made with models since dropped from the
    # list still load; None on runs from before models were chosen (they ran on config.DEFAULT_AGENT_MODEL).
    model: Optional[str] = None
    permission_mode: PermissionMode = PermissionMode.acceptEdits
    max_budget_usd: Optional[float] = None


class AgentRun(AgentRunBase, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    project_id: int = Field(foreign_key="project.id", index=True, ondelete="CASCADE")
    parent_run_id: Optional[int] = None  # follow-up of another run
    purpose: RunPurpose = RunPurpose.work  # follow-ups keep their parent's
    status: RunStatus = RunStatus.queued
    session_id: Optional[str] = None  # Claude session id, used to resume / follow up
    # The folder the session runs in when that isn't the project's: one moved out of Scratch can still only be
    # resumed from where it started (services/move_out.py). Follow-ups keep their parent's.
    cwd: Optional[str] = None
    # Shared folder or its own worktree: the request's choice, else the project's default (services/workspaces.py).
    # Follow-ups keep their parent's; organizer and move-out runs always use the shared folder.
    workspace: RunWorkspace = Field(default=RunWorkspace.shared, sa_column_kwargs={"server_default": "shared"})
    # A worktree session's branch, and the main checkout's branch it started from (services/workspaces.py).
    # Set when its first run starts, when cwd becomes the worktree; follow-ups keep their parent's.
    branch: Optional[str] = None
    base_branch: Optional[str] = None
    # Pasted images sent with the prompt: attachment names (see services/attachments.py).
    images: list[str] = Field(default_factory=list, sa_column=Column(JSON, nullable=False, server_default="[]"))
    result: Optional[str] = None
    # One or two plain sentences on where things stand after the session up to this run, for the task's
    # session list (services/session_summaries.py). None until written; only finished work sessions get one.
    summary: Optional[str] = None
    # The same session described for later agents (Did / Decided / Didn't work / Left lines), which they find
    # with the search_sessions tool. Written in the same call as summary; None on sessions from before it, ""
    # when it was written but Claude had nothing to put in it (so a backfill doesn't ask again).
    agent_summary: Optional[str] = None
    error: Optional[str] = None
    # This run's own cost. The SDK reports a resumed session's running total (total_cost_usd), so a
    # follow-up's cost is that total minus the nearest earlier run's (session_cost_usd); see agent_runner.
    cost_usd: Optional[float] = None
    session_cost_usd: Optional[float] = None  # the session's running total as the SDK reported it
    num_turns: Optional[int] = None
    created_at: datetime = Field(default_factory=utcnow)
    started_at: Optional[datetime] = None
    finished_at: Optional[datetime] = None
    # Whether the user has looked at this run since it finished. Unseen finished work runs stay in the
    # sidebar's Sessions list until opened. Rows from before this column existed count as seen (db.py).
    seen: bool = False


class AgentRunCreate(AgentRunBase):
    permission_mode: Optional[PermissionMode] = None  # None: the project's default, else the app's
    model: Optional[AgentModel] = None  # None: the project's default, else the app's
    workspace: Optional[RunWorkspace] = None  # None: the project's default
    images: list[str] = []  # base64 PNG/JPEG/GIF/WebP; the type is read from the bytes


class OrganizeRequest(SQLModel):
    target: Literal["board", "docs"]


class MoveOutRequest(SQLModel):
    """What to move out of Scratch: one of these, or none to let the agent look at everything there."""

    task_id: Optional[int] = None
    doc_id: Optional[int] = None
    run_id: Optional[int] = None  # any run of the conversation


class AgentFollowUp(SQLModel):
    prompt: str
    permission_mode: Optional[PermissionMode] = None
    model: Optional[AgentModel] = None  # None: keep the session's model
    images: list[str] = []  # base64, as in AgentRunCreate


class AgentMessageCreate(SQLModel):
    """A message sent to a run while the agent is working."""

    prompt: str
    images: list[str] = []  # base64, as in AgentRunCreate


class AgentMessageQueued(SQLModel):
    message_id: str  # as in the run's "queued_message" and "user_message" events


class PermissionModeUpdate(SQLModel):
    permission_mode: PermissionMode


class SkillInfo(SQLModel):
    """A skill (or custom slash command) the project's agent sessions can use; see services/skills.py."""

    name: str  # used as "/name args" at the start of a message
    description: str = ""
    argument_hint: Optional[str] = None  # e.g. "<file>"; what goes after the name
    source: Optional[str] = None  # "user", "project", "claude.ai sync", a plugin…; None for Claude Code's own


class AgentEvent(SQLModel, table=True):
    """One streamed item from a run (text, tool call, tool result, ...)."""

    id: Optional[int] = Field(default=None, primary_key=True)
    run_id: int = Field(foreign_key="agentrun.id", index=True, ondelete="CASCADE")
    seq: int
    kind: str
    payload: str  # JSON
    created_at: datetime = Field(default_factory=utcnow)


class SummaryBackfill(SQLModel):
    """Writing the missing summaries of a project's older sessions (RunManager.backfill_summaries)."""

    missing: int  # conversations whose newest summarizable run has no agent entry yet
    running: bool = False
    total: int = 0  # how many the current or last pass set out to write
    done: int = 0
    failed: int = 0
    error: Optional[str] = None  # why the last pass stopped early


class SessionAttention(SQLModel):
    """A session shown in the sidebar: in Sessions (working, waiting on the user, or finished and not yet looked
    at) or in Recent (the conversations the user had last)."""

    project_id: int
    root_run_id: int  # the session's first run; its prompt names the session
    run_id: int  # the session's newest run, whose status this is
    status: RunStatus
    title: str
    image_count: int = 0  # images pasted with the first prompt, for sessions started with only an image
    pending_tool: Optional[str] = None  # the tool waiting for approval, when status is waiting_approval
    result: Optional[str] = None  # the start of the agent's wrap-up, when finished
    error: Optional[str] = None
    finished_at: Optional[datetime] = None
    last_active_at: Optional[datetime] = None  # when the newest run finished, else started, else was created


class ApprovalDecision(SQLModel):
    allow: bool
    message: str = ""
    answers: Optional[dict[str, str]] = None  # AskUserQuestion: question text -> the user's answer


# --------------------------------------------------------------------------- source control


class ScmPaths(SQLModel):
    """Files to stage, unstage or discard. `None` means every file in that group."""

    paths: Optional[list[str]] = None


class ScmCommit(SQLModel):
    message: str
    # Stage every change first when nothing is staged (like VS Code's "smart commit").
    stage_all: bool = False
    push: bool = False


class ScmSummarize(SQLModel):
    """A diff the user is looking at, to explain in plain words. The UI sends the diff it shows."""

    path: str
    diff: str
    # What kind of diff it is, e.g. "staged changes" or "Claude's edits in this session".
    source: Optional[str] = None


class WorktreeCommit(SQLModel):
    """Commit everything uncommitted in a worktree session's folder (services/worktree_finish.py)."""

    message: str


class WorktreeRemove(SQLModel):
    """Remove one of a project's leftover worktrees (services/worktree_cleanup.py): by its folder, or by branch
    for a session's branch that has no worktree anymore."""

    path: Optional[str] = None
    branch: Optional[str] = None


class WorktreePullRequest(SQLModel):
    """Push a worktree session's branch and open a PR into its base. No title: gh fills it from the commits."""

    title: str = ""
    body: str = ""


# --------------------------------------------------------------------------- Claude Code usage


class UsageWindow(SQLModel):
    """One plan limit, e.g. the 5-hour session window."""

    key: str  # five_hour, seven_day, seven_day_opus, seven_day_sonnet
    label: str
    utilization: float  # percent of the limit used, 0-100
    resets_at: Optional[datetime] = None
    window_seconds: int


class ClaudeUsage(SQLModel):
    # signed_out: no Claude subscription sign-in found; expired: the sign-in needs renewing in Claude Code.
    # Once there has been a good reading it's always returned as "ok"; a message then says why it isn't newer.
    # The other statuses are only for when there's no reading at all.
    status: Literal["ok", "signed_out", "expired", "error"]
    message: Optional[str] = None
    plan: Optional[str] = None  # pro, max, team, ...
    windows: list[UsageWindow] = []
    fetched_at: Optional[datetime] = None
    retry_at: Optional[datetime] = None  # after a failure: when Anthropic will be asked again


class ClaudeLogin(SQLModel):
    """The in-app `claude auth login` (services/claude_auth.py)."""

    state: Literal["idle", "running", "succeeded", "failed"]
    url: Optional[str] = None  # the sign-in page, in case the browser didn't open
    code_sent: bool = False  # the user pasted a code; waiting for the CLI to check it
    message: Optional[str] = None  # why it failed


class ClaudeAuthStatus(SQLModel):
    """Who Claude Code (and so every agent run) is signed in as."""

    signed_in: bool
    expired: bool = False  # signed in once, but the sign-in reached its time limit
    method: Optional[str] = None  # claude.ai, console, api key, ...
    email: Optional[str] = None
    plan: Optional[str] = None
    expires_at: Optional[datetime] = None
    error: Optional[str] = None  # the status couldn't be read
    login: ClaudeLogin


class ClaudeLoginCode(SQLModel):
    code: str = Field(min_length=1, max_length=2000)


# --------------------------------------------------------------------------- appearance

_HEX_COLOR = re.compile(r"#[0-9a-fA-F]{6}")
_COLOR_TOKEN = re.compile(r"--[a-z0-9-]{1,40}")
_PRESET_ID = re.compile(r"[a-z0-9-]{1,40}")


def _check_color_map(colors: dict[str, str]) -> dict[str, str]:
    if len(colors) > 64:
        raise ValueError("too many colors")
    for key, value in colors.items():
        if not _COLOR_TOKEN.fullmatch(key):
            raise ValueError(f"not a color token: {key!r}")
        if not _HEX_COLOR.fullmatch(value):
            raise ValueError(f"{key} must be a #rrggbb color, got {value!r}")
    return {k: v.lower() for k, v in colors.items()}


class Appearance(SQLModel):
    """The UI theme: the active theme (`preset`, a system or custom theme id) plus the user's changes on top.

    Kept in appearance.json, not the database. The themes themselves live in services/themes.py.
    """

    preset: str = "mercury-dark"
    colors: dict[str, str] = Field(default_factory=dict)  # CSS custom property -> #rrggbb
    font_ui: Optional[str] = Field(default=None, max_length=200)
    font_mono: Optional[str] = Field(default=None, max_length=200)
    radius: Optional[int] = Field(default=None, ge=0, le=16)

    @field_validator("preset")
    @classmethod
    def _check_preset(cls, value: str) -> str:
        if not _PRESET_ID.fullmatch(value):
            raise ValueError("preset ids are lower-case letters, digits and dashes")
        return value

    @field_validator("colors")
    @classmethod
    def _check_colors(cls, colors: dict[str, str]) -> dict[str, str]:
        return _check_color_map(colors)

    @field_validator("font_ui", "font_mono")
    @classmethod
    def _check_font(cls, value: Optional[str]) -> Optional[str]:
        # The value lands in a CSS font-family; keep it to names, commas and quotes.
        if value is None or not value.strip():
            return None
        if re.search(r"[;{}<>\\]", value):
            raise ValueError("font names can't contain ; { } < > or \\")
        return value.strip()


class Theme(SQLModel):
    """A named palette. System themes ship with Mercury and can't be changed; custom ones are the user's."""

    id: str
    name: str
    system: bool = False
    colors: dict[str, str]  # every base token (services/themes.BASE_TOKENS), plus any derived ones it pins


class ThemeCreate(SQLModel):
    name: str = Field(min_length=1, max_length=60)
    colors: dict[str, str] = Field(default_factory=dict)  # merged over `based_on`'s colors
    based_on: Optional[str] = None  # a theme id; default: Mercury Dark

    @field_validator("colors")
    @classmethod
    def _check_colors(cls, colors: dict[str, str]) -> dict[str, str]:
        return _check_color_map(colors)


class ThemeUpdate(SQLModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=60)
    # Merged into the theme's colors. null removes a derived token's pinned color (base tokens can't be removed).
    colors: Optional[dict[str, Optional[str]]] = None


# --------------------------------------------------------------------------- preferences


class AgentSettingsAccess(str, Enum):
    """How much of `Preferences` and the appearance (themes) Mercury's agents may see and change.

    Applies to the get/update_settings tools and the appearance tools (services/mercury_tools.py).
    """

    off = "off"  # agents can't read or change settings
    read = "read"  # agents can read settings
    change = "change"  # agents can also change them; each change follows the run's permission mode


class SessionOpenScroll(str, Enum):
    """Where an agent session's conversation is scrolled to when the user opens it."""

    top = "top"  # the start of the conversation
    last_message = "last_message"  # the user's most recent message, with the reply below it
    bottom = "bottom"  # the end of the conversation (the latest output)


class RuleLearning(str, Enum):
    """How much Mercury learns the user's rules on its own (MER-75). Rules the user already has apply either way."""

    off = "off"  # no suggestions, no questions; agents record rules only when the user asks them to
    quiet = "quiet"  # end-of-run suggestions ("Mercury noticed…"), but nothing asks
    ask = "ask"  # suggestions, plus the new-project questions and agents' "Remember this?" offers


class Preferences(SQLModel):
    """App-wide settings (the Settings page). Kept in preferences.json next to the database, like `Appearance`.

    Each field's description is what agents see in get_settings, so write it for them.
    Fields listed in `services/preferences.USER_ONLY` can only be changed by the user.
    """

    default_permission_mode: PermissionMode = Field(
        default=PermissionMode.acceptEdits,
        description="Permission mode preselected for new agent sessions in projects that don't set their own.",
    )
    default_model: AgentModel = Field(
        default=AgentModel.opus_5_5,
        description="Claude model preselected for new agent sessions in projects that don't set their own. "
        "The user can still pick another model for each session.",
    )
    agent_settings_access: AgentSettingsAccess = Field(
        default=AgentSettingsAccess.change,
        description="Whether agents may read (read) or also change (change) these settings and the appearance "
        "(themes, fonts), or neither (off).",
    )
    agent_notifications: bool = Field(
        default=True,
        description="Show a desktop notification when an agent session finishes or needs the user's answer "
        "while the Mercury window isn't in focus.",
    )
    session_open_scroll: SessionOpenScroll = Field(
        default=SessionOpenScroll.last_message,
        description="Where an agent conversation opens when the user selects it: at the top, at the user's most "
        "recent message (last_message), or at the bottom. Links to a specific message still go to that message.",
    )
    archive_done_tasks_after_days: int = Field(
        default=7,
        ge=0,
        le=3650,
        description="Days a task stays in the board's Done column before it's archived (hidden behind the column's "
        "'Show archived' button; nothing is deleted). 0 never archives.",
    )
    agent_browser: bool = Field(
        default=False,
        description="Give agent sessions a web browser: Playwright driving the user's installed Google Chrome with "
        "a fresh, empty profile. Applies from the next message. Needs Node.js (npx).",
    )
    rule_learning: RuleLearning = Field(
        default=RuleLearning.ask,
        description="How Mercury learns the user's rules: ask (suggest rules after sessions, ask a few questions "
        "for new projects, and let agents offer to remember answers), quiet (suggestions only, no questions) or off "
        "(none of that; agents add rules only when the user asks). Existing rules apply either way.",
    )


# --------------------------------------------------------------------------- commands


CommandShell = Literal["powershell", "cmd", "bash"]


class CommandStart(SQLModel):
    """Run a shell command from a doc or a task's code block (services/commands.py, MER-43)."""

    command: str
    shell: CommandShell = "powershell"


class CommandRunRead(SQLModel):
    """A command started with the Run button on a code block, and its output since `since`."""

    id: int
    project_id: int
    command: str
    shell: CommandShell  # the shell it actually ran in (bash falls back to PowerShell without Git Bash)
    cwd: str
    status: Literal["running", "succeeded", "failed", "stopped"]
    exit_code: Optional[int] = None
    started_at: datetime
    ended_at: Optional[datetime] = None
    output: str = ""  # output from `since` on (ANSI codes removed)
    total: int = 0  # characters of output so far: the next `since`
    truncated: bool = False  # older output was dropped before `since`
