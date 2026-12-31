"""Mercury tools that agents can call during a run.

They are served from an in-process MCP server (one per run) and are scoped to
the run's project, so an agent can't touch other projects:

- Tasks: list, create and update (including marking done), but not delete.
  Board organizer runs also get merge_tasks (which folds duplicates into one task
  without losing what they say) and reorder_tasks.
- Docs (the project's long-term memory): search, list, read, create, update and
  delete. Deleting goes through Mercury's normal approval rules instead of being
  pre-approved (see PREAPPROVED_TOOL_NAMES). All writes go through doc_store so
  sections and the search index stay current.
- Settings (Mercury's app-wide settings, in work runs only): get_settings is always
  allowed; update_settings goes through the approval rules like delete_doc. Both
  also respect the user's Settings > Agent access (services/preferences.py).
- Rules (in work runs only, services/rules.py): list_rules, add_rule and update_rule are always allowed, so
  agents can record the user's corrections as they happen; delete_rule goes through the approval rules. They
  see and change this project's rules and the app-wide ones, never another project's. offer_rule (always
  allowed, once per run) shows the user "Remember this?" for an answer to a choice that will come up again; it
  saves a suggestion (services/rule_suggestions.py), not a rule.
- Past sessions (in work runs only, services/session_index.py): search_sessions finds earlier
  conversations by their summaries, and read_session shows a small part of one. Both are read-only
  and always allowed. Scratch's runs read more at once, for moving conversations out.
- Moving out (in Scratch's work runs only, services/move_out.py): list_projects and list_sessions
  are always allowed; create_project and move_to_project go through the approval rules. They're the
  exception to the project scope: they hand Scratch's work to a project.
- Appearance (in work runs only, services/themes.py): get_appearance is always allowed;
  create_theme, update_theme, delete_theme and set_appearance go through the approval
  rules. System themes can't be changed or deleted. Agent access applies here too.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from typing import Any, Callable

from claude_agent_sdk import SdkMcpTool, ToolAnnotations, create_sdk_mcp_server, tool
from sqlmodel import Session, func, select

from ..db import get_engine
from ..models import (
    ACTIVE_RUN_STATUSES,
    AgentRun,
    AgentSettingsAccess,
    Doc,
    DocKind,
    DocOrigin,
    DocStatus,
    Project,
    Rule,
    RuleLearning,
    RuleLevel,
    RuleSuggestion,
    SuggestionStatus,
    Task,
    TaskPriority,
    TaskStatus,
    utcnow,
)
from . import appearance as appearance_store
from . import attachments, doc_collections, doc_store, move_out, preferences, refs, session_index, task_tree, themes
from . import rule_suggestions
from . import rules as rule_store

SERVER_NAME = "mercury"
TASK_TOOL_NAMES = ("list_tasks", "create_task", "update_task", "view_task_images")
ORGANIZER_TASK_TOOL_NAMES = ("merge_tasks", "reorder_tasks")  # only in board organizer runs
DOC_TOOL_NAMES = (
    "browse_docs",
    "search_docs",
    "list_docs",
    "read_doc",
    "create_doc",
    "update_doc",
    "delete_doc",
    "move_docs",
    "create_collection",
    "update_collection",
    "delete_collection",
)
APPEARANCE_CHANGE_TOOL_NAMES = ("create_theme", "update_theme", "delete_theme", "set_appearance")
# Only in work runs.
SETTINGS_TOOL_NAMES = ("get_settings", "update_settings", "get_appearance", *APPEARANCE_CHANGE_TOOL_NAMES)
# Only in work runs.
SESSION_TOOL_NAMES = ("search_sessions", "read_session")
# Only in work runs.
RULE_TOOL_NAMES = ("list_rules", "add_rule", "update_rule", "delete_rule", "offer_rule")
MOVE_OUT_CHANGE_TOOL_NAMES = ("create_project", "move_to_project")
# Only in Scratch's work runs.
MOVE_OUT_TOOL_NAMES = ("list_projects", "list_sessions", *MOVE_OUT_CHANGE_TOOL_NAMES)
# Tools that go through Mercury's normal approval rules instead of always being allowed.
ASK_TOOL_NAMES = ("delete_doc", "delete_rule", "update_settings", *APPEARANCE_CHANGE_TOOL_NAMES, *MOVE_OUT_CHANGE_TOOL_NAMES)


def qualified(name: str) -> str:
    """Full tool name as the agent (and Mercury's permission callback) sees it."""
    return f"mcp__{SERVER_NAME}__{name}"


QUALIFIED_TOOL_NAMES = frozenset(
    qualified(n)
    for n in TASK_TOOL_NAMES
    + ORGANIZER_TASK_TOOL_NAMES
    + DOC_TOOL_NAMES
    + SETTINGS_TOOL_NAMES
    + SESSION_TOOL_NAMES
    + RULE_TOOL_NAMES
    + MOVE_OUT_TOOL_NAMES
)
PREAPPROVED_TOOL_NAMES = QUALIFIED_TOOL_NAMES - {qualified(n) for n in ASK_TOOL_NAMES}
ORGANIZER_TASK_TOOLS = frozenset(qualified(n) for n in ORGANIZER_TASK_TOOL_NAMES)
SETTINGS_TOOLS = frozenset(qualified(n) for n in SETTINGS_TOOL_NAMES)
SESSION_TOOLS = frozenset(qualified(n) for n in SESSION_TOOL_NAMES)
RULE_TOOLS = frozenset(qualified(n) for n in RULE_TOOL_NAMES)
MOVE_OUT_TOOLS = frozenset(qualified(n) for n in MOVE_OUT_TOOL_NAMES)

MAX_LISTED_DESCRIPTION = 400
MAX_MERGED_TASKS = 20
SEARCH_LIMIT = 8
LIST_LIMIT = 50
LISTED_SUMMARY_CHARS = 160
BROWSE_SUMMARY_CHARS = 400
READ_LIMIT_CHARS = 20_000  # longer docs are read by line range
READ_OPENING_CHARS = 3_000

_STATUSES = [s.value for s in TaskStatus]
_PRIORITIES = [p.value for p in TaskPriority]
_STATUS_RANK = {s: i for i, s in enumerate(TaskStatus)}  # backlog < todo < ... < done
_PRIORITY_RANK = {p: i for i, p in enumerate(TaskPriority)}
_DOC_STATUSES = [s.value for s in DocStatus]
_DOC_KINDS = [k.value for k in DocKind]
# Tasks and docs are named by their per-project ids (services/refs.py); agents may pass the bare number too.
_TASK_ID = {"type": ["string", "integer"], "description": "The task's id, e.g. \"MER-12\" (or 12)."}
_DOC_ID = {"type": ["string", "integer"], "description": "The doc's id, e.g. \"MER-D3\" (or 3)."}


def next_position(session: Session, project_id: int, status: TaskStatus) -> float:
    """Position that puts a task at the bottom of its board column."""
    last = session.exec(
        select(func.max(Task.position)).where(Task.project_id == project_id, Task.status == status)
    ).one()
    return (last or 0) + 1


class _Tree:
    """Each task's number and subtask count in a project, for naming parents and counting subtasks."""

    def __init__(self, s: Session, project_id: int):
        rows = s.exec(select(Task.id, Task.number, Task.parent_id).where(Task.project_id == project_id)).all()
        self.numbers = {tid: number for tid, number, _ in rows}
        self.children: dict[int, int] = {}
        for _, _, parent_id in rows:
            if parent_id is not None:
                self.children[parent_id] = self.children.get(parent_id, 0) + 1


def _task_dict(task: Task, key: str | None, tree: _Tree | None = None, full: bool = True) -> dict[str, Any]:
    description = task.description
    if not full and len(description) > MAX_LISTED_DESCRIPTION:
        description = description[:MAX_LISTED_DESCRIPTION] + "…"
    subtasks = tree.children.get(task.id, 0) if tree else 0
    return {
        "id": refs.task_ref(key, task.number),
        "title": task.title,
        "status": task.status.value,
        "priority": task.priority.value,
        **({"parent": refs.task_ref(key, tree.numbers.get(task.parent_id))} if tree and task.parent_id else {}),
        **({"subtasks": subtasks} if subtasks else {}),
        "description": description,
        **({"pictures": len(task.images)} if task.images else {}),
    }


def _parent_arg(s: Session, project_id: int, task: Task, value: Any) -> int | None:
    """The parent task id an agent asked for ("" or null: top level). Raises TaskTreeError when it's no good."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    parent = refs.get_task(s, project_id, value)
    if parent is None:
        raise task_tree.TaskTreeError(f"Task {value} isn't in this project. Use list_tasks to find task ids.")
    task_tree.check_parent(s, task, parent.id)
    return parent.id


def _ok(data: Any) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": json.dumps(data, indent=2)}]}


def _error(message: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": message}], "is_error": True}


def build_task_tools(project_id: int) -> list[SdkMcpTool[Any]]:
    @tool(
        "list_tasks",
        "List this project's tasks in Mercury (the user's project board). Done tasks are left out "
        "unless you ask for them or filter by status. A subtask names its \"parent\" task; a task with "
        "subtasks says how many (\"subtasks\").",
        {
            "type": "object",
            "properties": {
                "status": {"type": "string", "enum": _STATUSES, "description": "Only tasks with this status."},
                "include_done": {"type": "boolean", "description": "Include done tasks. Default false."},
                "full": {
                    "type": "boolean",
                    "description": f"Return whole descriptions (by default they're cut at {MAX_LISTED_DESCRIPTION} characters).",
                },
            },
        },
        annotations=ToolAnnotations(readOnlyHint=True),
    )
    async def list_tasks(args: dict[str, Any]) -> dict[str, Any]:
        query = select(Task).where(Task.project_id == project_id)
        if args.get("status"):
            query = query.where(Task.status == TaskStatus(args["status"]))
        elif not args.get("include_done"):
            query = query.where(Task.status != TaskStatus.done)
        with Session(get_engine()) as s:
            key = refs.project_key(s, project_id)
            tasks = s.exec(query.order_by(Task.status, Task.position, Task.id)).all()
            tree = _Tree(s, project_id)
            return _ok([_task_dict(t, key, tree, full=bool(args.get("full"))) for t in tasks])

    @tool(
        "create_task",
        "Create a task on this project's Mercury board. Use it when the user asks you to plan, "
        "break down, or record follow-up work, instead of giving them a list to paste. When it's part of a "
        "bigger task (a piece of a breakdown, or follow-up on an existing task), pass parent_id to make it a "
        "subtask so related work stays together. The user can start a new agent on the task with one press "
        "from your transcript, so write the description so someone without this conversation could pick it up.",
        {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "Short, imperative title."},
                "description": {"type": "string", "description": "Details, acceptance criteria, context (Markdown)."},
                "status": {"type": "string", "enum": _STATUSES, "description": "Default: todo."},
                "priority": {"type": "string", "enum": _PRIORITIES, "description": "Default: medium."},
                "parent_id": {
                    **_TASK_ID,
                    "description": "Make it a subtask of this task, e.g. \"MER-12\". Subtasks can have subtasks.",
                },
            },
            "required": ["title"],
        },
    )
    async def create_task(args: dict[str, Any]) -> dict[str, Any]:
        title = (args.get("title") or "").strip()
        if not title:
            return _error("A task needs a non-empty title.")
        status = TaskStatus(args.get("status") or TaskStatus.todo)
        with Session(get_engine()) as s:
            task = Task(
                project_id=project_id,
                title=title,
                description=args.get("description") or "",
                status=status,
                priority=TaskPriority(args.get("priority") or TaskPriority.medium),
                position=next_position(s, project_id, status),
            )
            try:
                task.parent_id = _parent_arg(s, project_id, task, args.get("parent_id"))
            except task_tree.TaskTreeError as exc:
                return _error(str(exc))
            s.add(task)
            s.commit()
            s.refresh(task)
            return _ok(_task_dict(task, refs.project_key(s, project_id), _Tree(s, project_id)))

    @tool(
        "update_task",
        "Update a task on this project's Mercury board. Set status to \"done\" to complete it once the "
        "work is finished and verified. Only the fields you pass are changed.",
        {
            "type": "object",
            "properties": {
                "task_id": _TASK_ID,
                "title": {"type": "string"},
                "description": {"type": "string", "description": "Replaces the whole description."},
                "append_note": {
                    "type": "string",
                    "description": "Appended to the description, e.g. what you did or what's left.",
                },
                "status": {"type": "string", "enum": _STATUSES},
                "priority": {"type": "string", "enum": _PRIORITIES},
                "parent_id": {
                    "type": ["string", "integer", "null"],
                    "description": "Move it under this task, e.g. \"MER-12\"; null or \"\" makes it a top-level task.",
                },
            },
            "required": ["task_id"],
        },
    )
    async def update_task(args: dict[str, Any]) -> dict[str, Any]:
        with Session(get_engine()) as s:
            task = refs.get_task(s, project_id, args.get("task_id"))
            if task is None:
                return _error(f"Task {args.get('task_id')} isn't in this project. Use list_tasks to find task ids.")
            if "title" in args:
                title = (args["title"] or "").strip()
                if not title:
                    return _error("A task needs a non-empty title.")
                task.title = title
            if "description" in args:
                task.description = args["description"] or ""
            if args.get("append_note"):
                task.description = f"{task.description.rstrip()}\n\n{args['append_note']}".lstrip()
            if args.get("priority"):
                task.priority = TaskPriority(args["priority"])
            if "parent_id" in args:
                try:
                    task.parent_id = _parent_arg(s, project_id, task, args["parent_id"])
                except task_tree.TaskTreeError as exc:
                    return _error(str(exc))
            if args.get("status") and TaskStatus(args["status"]) != task.status:
                task.status = TaskStatus(args["status"])
                task.position = next_position(s, project_id, task.status)
            task.updated_at = utcnow()
            s.add(task)
            s.commit()
            s.refresh(task)
            return _ok(_task_dict(task, refs.project_key(s, project_id), _Tree(s, project_id)))

    @tool(
        "view_task_images",
        "Look at the pictures (screenshots and the like) the user attached to a task. list_tasks shows "
        "how many a task has as \"pictures\".",
        {"type": "object", "properties": {"task_id": _TASK_ID}, "required": ["task_id"]},
        annotations=ToolAnnotations(readOnlyHint=True),
    )
    async def view_task_images(args: dict[str, Any]) -> dict[str, Any]:
        with Session(get_engine()) as s:
            task = refs.get_task(s, project_id, args.get("task_id"))
            if task is None:
                return _error(f"Task {args.get('task_id')} isn't in this project. Use list_tasks to find task ids.")
            ref = refs.task_ref(refs.project_key(s, project_id), task.number)
            names = list(task.images or [])
        if not names:
            return _ok({"task": ref, "pictures": 0, "note": "This task has no pictures attached."})
        blocks = attachments.image_blocks_for_tool(names)
        missing = len(names) - len(blocks)
        note = f"{ref} has {len(blocks)} picture{'s' if len(blocks) != 1 else ''}, in the order the user attached them."
        if missing:
            note += f" {missing} more couldn't be found in Mercury's attachments folder."
        return {"content": [{"type": "text", "text": note}, *blocks]}

    return [list_tasks, create_task, update_task, view_task_images]


def build_organizer_task_tools(project_id: int) -> list[SdkMcpTool[Any]]:
    """Tools for tidying the board: folding duplicate tasks together and ordering columns."""

    @tool(
        "merge_tasks",
        "Fold duplicate or overlapping tasks into one. The tasks in merge_ids are deleted; keep_id stays. "
        "Without a description, each merged task's description is appended to the kept one, so nothing is lost; "
        "if you pass a description it replaces the kept one and must carry every detail from all of them. "
        "Mercury notes which tasks were merged, moves their agent sessions and pictures to the kept task, and keeps the "
        "highest priority and the furthest-along status. Done tasks, tasks with a running agent, and tasks "
        "linked to GitHub issues can't be merged away (a GitHub-linked task can be the one you keep).",
        {
            "type": "object",
            "properties": {
                "keep_id": {**_TASK_ID, "description": "The task that remains, e.g. \"MER-12\"."},
                "merge_ids": {
                    "type": "array",
                    "items": {"type": ["string", "integer"]},
                    "minItems": 1,
                    "maxItems": MAX_MERGED_TASKS,
                    "description": "Tasks folded into keep_id and then deleted.",
                },
                "title": {"type": "string", "description": "New title for the kept task."},
                "description": {"type": "string", "description": "Consolidated description (Markdown)."},
                "priority": {"type": "string", "enum": _PRIORITIES, "description": "Default: the highest of them."},
            },
            "required": ["keep_id", "merge_ids"],
        },
    )
    async def merge_tasks(args: dict[str, Any]) -> dict[str, Any]:
        raw_keep, raw_merge = args.get("keep_id"), list(args.get("merge_ids") or [])
        if raw_keep is None or not raw_merge:
            return _error("Pass keep_id and the merge_ids to fold into it.")
        if len(raw_merge) > MAX_MERGED_TASKS:
            return _error(f"Merge at most {MAX_MERGED_TASKS} tasks at a time.")
        with Session(get_engine()) as s:
            key = refs.project_key(s, project_id)

            def ref(t: Task) -> str:
                return refs.task_ref(key, t.number)

            keep = refs.get_task(s, project_id, raw_keep)
            found = [refs.get_task(s, project_id, r) for r in raw_merge]
            missing = [r for r, t in zip([raw_keep, *raw_merge], [keep, *found]) if t is None]
            if missing:
                return _error(f"Not tasks in this project: {missing}. Use list_tasks to find task ids.")
            merged = list({t.id: t for t in found}.values())
            if keep.id in {t.id for t in merged}:
                return _error("keep_id can't also be in merge_ids.")
            merge_ids = [t.id for t in merged]
            if keep.status == TaskStatus.done:
                return _error(f"{ref(keep)} is done; keep an open task instead.")
            active = set(
                s.exec(
                    select(AgentRun.task_id).where(
                        AgentRun.task_id.in_(merge_ids), AgentRun.status.in_(list(ACTIVE_RUN_STATUSES))
                    )
                ).all()
            )
            problems = []
            for t in merged:
                if t.status == TaskStatus.done:
                    problems.append(f"{ref(t)} is done")
                elif t.id in active:
                    problems.append(f"{ref(t)} has an agent running on it")
                elif t.github_issue_number is not None:
                    problems.append(f"{ref(t)} is linked to GitHub issue #{t.github_issue_number} (keep it instead)")
            if problems:
                return _error("Nothing was merged: " + "; ".join(problems) + ".")

            if "title" in args:
                title = (args["title"] or "").strip()
                if not title:
                    return _error("A task needs a non-empty title.")
                keep.title = title
            if (args.get("description") or "").strip():
                body = args["description"].strip()
            else:
                parts = [keep.description.strip()]
                for t in merged:
                    if t.description.strip():
                        parts.append(f"### From {ref(t)}: {t.title}\n\n{t.description.strip()}")
                body = "\n\n".join(p for p in parts if p)
            note = "_Merged in: " + ", ".join(f"{ref(t)} ({t.title})" for t in merged) + "._"
            keep.description = f"{body}\n\n{note}".strip()
            if args.get("priority"):
                keep.priority = TaskPriority(args["priority"])
            else:
                keep.priority = max([keep, *merged], key=lambda t: _PRIORITY_RANK[t.priority]).priority
            furthest = max([keep, *merged], key=lambda t: _STATUS_RANK[t.status]).status
            if furthest != keep.status:
                keep.status = furthest
                keep.position = next_position(s, project_id, furthest)
            keep.images = list(keep.images or []) + [n for t in merged for n in (t.images or [])]
            keep.updated_at = utcnow()
            s.add(keep)
            for run in s.exec(select(AgentRun).where(AgentRun.task_id.in_(merge_ids))).all():
                run.task_id = keep.id
                s.add(run)
            task_tree.fold_children(s, keep, merged)  # their subtasks become keep's
            deleted = [ref(t) for t in merged]
            for t in merged:
                s.delete(t)
            s.commit()
            s.refresh(keep)
            return _ok({"kept": _task_dict(keep, key, _Tree(s, project_id)), "deleted": deleted})

    @tool(
        "reorder_tasks",
        "Set the order of tasks in one board column, top first. Tasks in the column that you leave out keep "
        "their relative order below the ones you list.",
        {
            "type": "object",
            "properties": {
                "status": {"type": "string", "enum": _STATUSES, "description": "The column."},
                "task_ids": {"type": "array", "items": {"type": ["string", "integer"]}, "minItems": 1},
            },
            "required": ["status", "task_ids"],
        },
    )
    async def reorder_tasks(args: dict[str, Any]) -> dict[str, Any]:
        status = TaskStatus(args["status"])
        raw = list(args.get("task_ids") or [])
        if not raw:
            return _error("Pass the task_ids in the order you want.")
        with Session(get_engine()) as s:
            key = refs.project_key(s, project_id)
            column = s.exec(
                select(Task).where(Task.project_id == project_id, Task.status == status).order_by(Task.position, Task.id)
            ).all()
            by_number = {t.number: t for t in column}
            numbers = [refs.parse_task_number(r, key) for r in raw]
            stray = [r for r, n in zip(raw, numbers) if n not in by_number]
            if stray:
                return _error(f"Not in the {status.value} column: {stray}. Nothing was reordered.")
            order = list(dict.fromkeys(numbers))
            listed = set(order)
            ordered = [by_number[n] for n in order] + [t for t in column if t.number not in listed]
            for pos, t in enumerate(ordered, start=1):
                if t.position != pos:
                    t.position = pos
                    s.add(t)
            s.commit()
            return _ok({"status": status.value, "order": [refs.task_ref(key, t.number) for t in ordered]})

    return [merge_tasks, reorder_tasks]


def _missing_doc(doc_id: Any) -> dict[str, Any]:
    return _error(f"Doc {doc_id} isn't in this project. Use search_docs or list_docs to find doc ids.")


def _doc_header(s: Session, doc: Doc, paths: dict[int, str] | None = None) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": refs.doc_ref(refs.project_key(s, doc.project_id), doc.number),
        "title": doc.title,
        "collection_id": doc.collection_id,
        "status": doc.status.value,
        "kind": doc.kind.value,
        "pinned": doc.pinned,
        "origin": doc.origin.value,
        "updated_at": doc.updated_at.isoformat(),
        "summary": doc.summary or None,
        "summary_stale": doc_store.summary_stale(doc),
    }
    if doc.superseded_by:
        data["superseded_by"] = refs.doc_refs(s, [doc.superseded_by]).get(doc.superseded_by)
    if paths and doc.collection_id in paths:
        data["collection"] = paths[doc.collection_id]
    return data


def _collection_row(c: Any, counts: dict[Any, int], paths: dict[int, str], *, summary_chars: int) -> dict[str, Any]:
    row: dict[str, Any] = {"id": c.id, "name": paths.get(c.id, c.name), "docs": counts.get(c.id, 0)}
    if c.description:
        row["description"] = c.description
    row["summary"] = _short(c.summary, summary_chars) if c.summary else None
    return row


def _short(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def build_doc_tools(project_id: int) -> list[SdkMcpTool[Any]]:
    def get_doc(s: Session, doc_id: Any) -> Doc | None:
        return refs.get_doc(s, project_id, doc_id)

    def doc_ref(s: Session, doc: Doc) -> str:
        return refs.doc_ref(refs.project_key(s, project_id), doc.number)

    def collection_problem(s: Session, collection_id: Any) -> str | None:
        if collection_id is None or doc_collections.get(s, project_id, collection_id) is not None:
            return None
        return f"Collection {collection_id} isn't in this project. Use browse_docs to see the collections."

    def filing_hint(s: Session, doc: Doc) -> str | None:
        """For an unfiled new doc: the collections that similar docs are in."""
        if not doc_collections.all_for(s, project_id):
            return None
        hits = doc_store.search(s, project_id, f"{doc.title}\n{doc.summary}", limit=8)
        seen: dict[int, str] = {}
        for h in hits:
            if h.doc.id != doc.id and h.doc.collection_id and h.collection:
                seen.setdefault(h.doc.collection_id, h.collection)
        if not seen:
            return "Not filed in a collection. See browse_docs, and file it with move_docs if one fits."
        options = ", ".join(f"{name} (id {cid})" for cid, name in list(seen.items())[:3])
        return f"Not filed in a collection. Similar docs are in: {options}. File it with move_docs if one fits."

    @tool(
        "browse_docs",
        "Get oriented in this project's Mercury docs. Without collection_id: the collections (folders, at most "
        "two levels) with their summaries and doc counts, plus how many docs are unfiled. With collection_id: "
        "that collection's summary, its subcollections, and its docs (a page at a time). unfiled=true lists "
        "docs in no collection. Use it to see what knowledge exists before you know what to search for; use "
        "search_docs to find specific things.",
        {
            "type": "object",
            "properties": {
                "collection_id": {"type": "integer"},
                "unfiled": {"type": "boolean", "description": "List the docs that aren't in any collection."},
                "limit": {"type": "integer", "description": f"Docs per page. Default {LIST_LIMIT}, at most 200."},
                "offset": {"type": "integer"},
            },
        },
        annotations=ToolAnnotations(readOnlyHint=True),
    )
    async def browse_docs(args: dict[str, Any]) -> dict[str, Any]:
        limit = max(1, min(int(args.get("limit") or LIST_LIMIT), 200))
        offset = max(0, int(args.get("offset") or 0))
        with Session(get_engine()) as s:
            counts = doc_collections.doc_counts(s, project_id)
            paths = doc_collections.paths(s, project_id)
            cid = args.get("collection_id")
            if cid is None and not args.get("unfiled"):
                top = []
                for node in doc_collections.tree(s, project_id):
                    row = _collection_row(node["collection"], counts, paths, summary_chars=BROWSE_SUMMARY_CHARS)
                    row["docs"] = node["doc_count"]
                    if node["children"]:
                        row["subcollections"] = [
                            {"id": k.id, "name": k.name, "docs": counts.get(k.id, 0)} for k in node["children"]
                        ]
                    top.append(row)
                return _ok({"total_docs": sum(counts.values()), "unfiled_docs": counts.get(None, 0), "collections": top})
            if cid is not None:
                c = doc_collections.get(s, project_id, cid)
                if c is None:
                    return _error(collection_problem(s, cid) or "No such collection.")
                query = select(Doc).where(Doc.collection_id == c.id)
                data: dict[str, Any] = {
                    "id": c.id,
                    "name": paths[c.id],
                    "parent_id": c.parent_id,
                    "description": c.description or None,
                    "summary": c.summary or None,
                    "summary_stale": doc_collections.summary_stale(s, c),
                }
                children = [k for k in doc_collections.all_for(s, project_id) if k.parent_id == c.id]
                if children:
                    data["subcollections"] = [
                        _collection_row(k, counts, paths, summary_chars=BROWSE_SUMMARY_CHARS) for k in children
                    ]
            else:
                query = select(Doc).where(Doc.project_id == project_id, Doc.collection_id.is_(None))
                data = {"name": "(unfiled)"}
            total = s.exec(select(func.count()).select_from(query.subquery())).one()
            docs = s.exec(query.order_by(Doc.pinned.desc(), Doc.updated_at.desc()).offset(offset).limit(limit)).all()
            data["total_docs"] = total
            data["offset"] = offset
            data["docs"] = [
                {"id": doc_ref(s, d), "title": d.title, "status": d.status.value,
                 "summary": _short(d.summary, LISTED_SUMMARY_CHARS) or None}
                for d in docs
            ]
            return _ok(data)

    @tool(
        "create_collection",
        "Create a collection (folder) for this project's docs. Make one when several docs share a topic and no "
        "existing collection fits. Collections nest at most two levels, so parent_id must be a top-level "
        "collection. Mercury writes the collection's summary from its docs.",
        {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Short and topical, e.g. \"Save file format\"."},
                "description": {"type": "string", "description": "What belongs here, to guide filing."},
                "parent_id": {"type": "integer"},
            },
            "required": ["name"],
        },
    )
    async def create_collection(args: dict[str, Any]) -> dict[str, Any]:
        with Session(get_engine()) as s:
            try:
                c = doc_collections.create(
                    s, project_id, args.get("name") or "", args.get("description") or "", args.get("parent_id")
                )
            except doc_collections.CollectionError as e:
                return _error(str(e))
            return _ok({"id": c.id, "name": doc_collections.paths(s, project_id)[c.id], "description": c.description or None})

    @tool(
        "update_collection",
        "Rename a collection, change its description, or move it (parent_id: a top-level collection, or null "
        "for the top level). Only the fields you pass change.",
        {
            "type": "object",
            "properties": {
                "collection_id": {"type": "integer"},
                "name": {"type": "string"},
                "description": {"type": "string"},
                "parent_id": {"type": ["integer", "null"]},
            },
            "required": ["collection_id"],
        },
    )
    async def update_collection(args: dict[str, Any]) -> dict[str, Any]:
        with Session(get_engine()) as s:
            c = doc_collections.get(s, project_id, args.get("collection_id"))
            if c is None:
                return _error(collection_problem(s, args.get("collection_id")) or "No such collection.")
            changes = {k: args[k] for k in ("name", "description", "parent_id") if k in args}
            try:
                c = doc_collections.update(s, c, changes)
            except doc_collections.CollectionError as e:
                s.rollback()
                return _error(str(e))
            return _ok({"id": c.id, "name": doc_collections.paths(s, project_id)[c.id], "description": c.description or None})

    @tool(
        "delete_collection",
        "Delete a collection. Its docs and subcollections move up a level (docs in a top-level collection "
        "become unfiled); no doc is deleted.",
        {"type": "object", "properties": {"collection_id": {"type": "integer"}}, "required": ["collection_id"]},
    )
    async def delete_collection(args: dict[str, Any]) -> dict[str, Any]:
        with Session(get_engine()) as s:
            c = doc_collections.get(s, project_id, args.get("collection_id"))
            if c is None:
                return _error(collection_problem(s, args.get("collection_id")) or "No such collection.")
            result = {"deleted": c.id, "name": c.name, "docs_moved_to": c.parent_id}
            doc_collections.delete(s, c)
            return _ok(result)

    @tool(
        "move_docs",
        "File docs into a collection, or unfile them (collection_id null). Moving doesn't change the docs.",
        {
            "type": "object",
            "properties": {
                "doc_ids": {"type": "array", "items": {"type": ["string", "integer"]}, "minItems": 1, "maxItems": 500},
                "collection_id": {"type": ["integer", "null"]},
            },
            "required": ["doc_ids", "collection_id"],
        },
    )
    async def move_docs(args: dict[str, Any]) -> dict[str, Any]:
        raw = list(args.get("doc_ids") or [])
        if not raw:
            return _error("Pass the doc_ids to move.")
        target = args.get("collection_id")
        with Session(get_engine()) as s:
            docs = [get_doc(s, r) for r in raw]
            missing = [r for r, d in zip(raw, docs) if d is None]
            if missing:
                return _error(f"Not docs in this project: {missing}. Nothing was moved.")
            doc_ids = list(dict.fromkeys(d.id for d in docs))
            try:
                moved = doc_collections.move_docs(s, project_id, doc_ids, target)
            except doc_collections.CollectionError as e:
                return _error(str(e))
            name = doc_collections.paths(s, project_id).get(target) if target is not None else "(unfiled)"
            return _ok({"moved": moved, "to": name})

    def resolve_target(s: Session, doc_id: int | None, target: Any) -> tuple[int | None, str | None]:
        """superseded_by as the other doc's primary key, or a problem."""
        if target is None:
            return None, None
        other = get_doc(s, target)
        if other is None or other.id == doc_id:
            return None, "superseded_by must be the id of another doc in this project."
        return other.id, None

    @tool(
        "search_docs",
        "Search this project's Mercury docs (its long-term memory: decisions, findings, specs, notes). "
        "Matches both words and meaning, so a plain-language question works, and exact names and "
        "identifiers help. Returns the best-matching docs, each with its summary, the best-matching "
        "section, that section's line range, a snippet, and whether it matched on words, meaning or both. "
        "Read more with read_doc(doc_id, start_line, end_line). Archived docs are left out unless you ask.",
        {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "limit": {"type": "integer", "description": f"Default {SEARCH_LIMIT}, at most 25."},
                "include_archived": {"type": "boolean"},
                "collection_id": {"type": "integer", "description": "Only search this collection and its subcollections."},
            },
            "required": ["query"],
        },
        annotations=ToolAnnotations(readOnlyHint=True),
    )
    async def search_docs(args: dict[str, Any]) -> dict[str, Any]:
        limit = max(1, min(int(args.get("limit") or SEARCH_LIMIT), 25))
        cid = args.get("collection_id")
        with Session(get_engine()) as s:
            problem = collection_problem(s, cid)
            if problem:
                return _error(problem)
            scope = doc_collections.with_children(s, project_id, cid) if cid is not None else None

        def run() -> list[dict[str, Any]]:  # embedding the query is CPU work: keep it off the event loop
            with Session(get_engine()) as s:
                hits = doc_store.search(
                    s,
                    project_id,
                    args.get("query") or "",
                    limit=limit,
                    include_archived=bool(args.get("include_archived")),
                    collection_ids=scope,
                )
                key = refs.project_key(s, project_id)
                return [{**h.as_dict(), "doc_id": refs.doc_ref(key, h.doc.number)} for h in hits]

        results = await asyncio.to_thread(run)
        if not results:
            return _ok({"results": [], "hint": "No matches. Try other words, or list_docs to browse."})
        return _ok({"results": results})

    @tool(
        "list_docs",
        "List this project's Mercury docs across all collections, most recently updated first (pinned first), "
        "a page at a time; filter by status or kind. To explore by topic use browse_docs; to find docs about "
        "something use search_docs.",
        {
            "type": "object",
            "properties": {
                "status": {"type": "string", "enum": _DOC_STATUSES},
                "kind": {"type": "string", "enum": _DOC_KINDS},
                "limit": {"type": "integer", "description": f"Default {LIST_LIMIT}, at most 200."},
                "offset": {"type": "integer"},
            },
        },
        annotations=ToolAnnotations(readOnlyHint=True),
    )
    async def list_docs(args: dict[str, Any]) -> dict[str, Any]:
        limit = max(1, min(int(args.get("limit") or LIST_LIMIT), 200))
        offset = max(0, int(args.get("offset") or 0))
        query = select(Doc).where(Doc.project_id == project_id)
        if args.get("status"):
            query = query.where(Doc.status == DocStatus(args["status"]))
        if args.get("kind"):
            query = query.where(Doc.kind == DocKind(args["kind"]))
        with Session(get_engine()) as s:
            total = s.exec(select(func.count()).select_from(query.subquery())).one()
            docs = s.exec(query.order_by(Doc.pinned.desc(), Doc.updated_at.desc()).offset(offset).limit(limit)).all()
            rows = [
                {"id": doc_ref(s, d), "title": d.title, "status": d.status.value, "collection_id": d.collection_id,
                 "updated_at": d.updated_at.date().isoformat(), "summary": _short(d.summary, LISTED_SUMMARY_CHARS) or None}
                for d in docs
            ]
            return _ok({"total": total, "offset": offset, "docs": rows})

    @tool(
        "read_doc",
        "Read one of this project's Mercury docs. Short docs come back whole. For a long doc you get its "
        "outline (sections with line ranges) and the opening; then read the parts you need with "
        "start_line/end_line. outline=true returns just the outline.",
        {
            "type": "object",
            "properties": {
                "doc_id": _DOC_ID,
                "start_line": {"type": "integer", "description": "1-based, inclusive."},
                "end_line": {"type": "integer", "description": "1-based, inclusive. Default: end of doc."},
                "outline": {"type": "boolean"},
            },
            "required": ["doc_id"],
        },
        annotations=ToolAnnotations(readOnlyHint=True),
    )
    async def read_doc(args: dict[str, Any]) -> dict[str, Any]:
        with Session(get_engine()) as s:
            doc = get_doc(s, args.get("doc_id"))
            if doc is None:
                return _missing_doc(args.get("doc_id"))
            data = _doc_header(s, doc)
            total_lines = doc.body.count("\n") + 1
            data["total_lines"] = total_lines
            data["chars"] = len(doc.body)
            if args.get("outline"):
                data["outline"] = doc_store.outline(s, doc)
                return _ok(data)
            if args.get("start_line") is not None or args.get("end_line") is not None:
                text, a, b, _ = doc_store.line_range(doc.body, int(args.get("start_line") or 1), args.get("end_line"))
                if len(text) > READ_LIMIT_CHARS:
                    text = text[:READ_LIMIT_CHARS]
                    data["note"] = f"Cut at {READ_LIMIT_CHARS} characters; read a smaller range for the rest."
                data["lines"] = [a, b]
                data["body"] = text
                return _ok(data)
            if len(doc.body) <= READ_LIMIT_CHARS:
                data["body"] = doc.body
                return _ok(data)
            data["outline"] = doc_store.outline(s, doc)
            data["opening"] = doc.body[:READ_OPENING_CHARS]
            data["note"] = "This doc is long: read the sections you need with start_line/end_line."
            return _ok(data)

    @tool(
        "create_doc",
        "Create a Markdown doc in this project's Mercury docs. Search first and update an existing doc "
        "when one covers the topic: if a doc with a similar title exists you get it back instead, and must "
        "pass confirm_new=true to create a separate doc anyway.",
        {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "Specific and searchable."},
                "body": {"type": "string", "description": "Markdown. Use ## headings for distinct topics."},
                "summary": {
                    "type": "string",
                    "description": "Required when the body isn't empty. 2-4 sentences for other agents deciding "
                    "whether to read it: what it covers, key decisions/facts with names and values, what's open.",
                },
                "kind": {"type": "string", "enum": _DOC_KINDS, "description": "\"rules\" docs go into every run's instructions. Default doc. Record the user's rules with add_rule instead."},
                "status": {"type": "string", "enum": _DOC_STATUSES, "description": "Default current."},
                "pinned": {"type": "boolean"},
                "collection_id": {"type": "integer", "description": "The collection to file it in (see browse_docs)."},
                "confirm_new": {"type": "boolean", "description": "Create it even though similar docs exist."},
            },
            "required": ["title"],
        },
    )
    async def create_doc(args: dict[str, Any]) -> dict[str, Any]:
        title = (args.get("title") or "").strip()
        body = args.get("body") or ""
        summary = (args.get("summary") or "").strip()
        if not title:
            return _error("A doc needs a non-empty title.")
        if body.strip() and not summary:
            return _error("Pass a summary for agents along with the body.")
        with Session(get_engine()) as s:
            problem = collection_problem(s, args.get("collection_id"))
            if problem:
                return _error(problem)
            if not args.get("confirm_new"):
                similar = doc_store.similar_titles(s, project_id, title)
                if similar:
                    return _error(
                        "Docs with similar titles already exist. Update one of them with update_doc, or call "
                        "create_doc again with confirm_new=true if this really is a separate topic:\n"
                        + json.dumps([{"id": doc_ref(s, d), "title": d.title, "summary": _short(d.summary, LISTED_SUMMARY_CHARS)} for d in similar], indent=2)
                    )
            doc = Doc(
                project_id=project_id,
                title=title,
                body=body,
                kind=DocKind(args.get("kind") or DocKind.doc),
                status=DocStatus(args.get("status") or DocStatus.current),
                pinned=bool(args.get("pinned")),
                collection_id=args.get("collection_id"),
                origin=DocOrigin.agent,
            )
            doc_store.save_doc(s, doc, summary=summary or None)
            data = _doc_header(s, doc, doc_collections.paths(s, project_id))
            if doc.collection_id is None and doc.kind == DocKind.doc:
                hint = filing_hint(s, doc)
                if hint:
                    data["note"] = hint
            return _ok(data)

    @tool(
        "update_doc",
        "Update one of this project's Mercury docs; only the fields you pass change. To edit part of a doc, "
        "pass old_text and new_text (old_text must occur exactly once) instead of rewriting the body. Pass "
        "an updated summary whenever the meaning changes. To retire a doc, set status \"superseded\" with "
        "superseded_by, or \"archived\".",
        {
            "type": "object",
            "properties": {
                "doc_id": _DOC_ID,
                "title": {"type": "string"},
                "body": {"type": "string", "description": "Replaces the whole body (Markdown)."},
                "old_text": {"type": "string", "description": "Exact text to replace; must occur once."},
                "new_text": {"type": "string", "description": "Replacement for old_text."},
                "append": {"type": "string", "description": "Appended to the end of the body."},
                "summary": {"type": "string", "description": "Replaces the agent summary."},
                "status": {"type": "string", "enum": _DOC_STATUSES},
                "superseded_by": {**_DOC_ID, "description": "The doc that replaces this one, e.g. \"MER-D3\"."},
                "kind": {"type": "string", "enum": _DOC_KINDS},
                "pinned": {"type": "boolean"},
                "collection_id": {"type": ["integer", "null"], "description": "Move it to this collection (null: unfiled)."},
            },
            "required": ["doc_id"],
        },
    )
    async def update_doc(args: dict[str, Any]) -> dict[str, Any]:
        if "body" in args and "old_text" in args:
            return _error("Pass either body or old_text/new_text, not both.")
        if ("old_text" in args) != ("new_text" in args):
            return _error("old_text and new_text go together.")
        with Session(get_engine()) as s:
            doc = get_doc(s, args.get("doc_id"))
            if doc is None:
                return _missing_doc(args.get("doc_id"))
            if "superseded_by" in args:
                target, problem = resolve_target(s, doc.id, args["superseded_by"])
                if problem:
                    return _error(problem)
                doc.superseded_by = target
                if args["superseded_by"] is not None and not args.get("status"):
                    doc.status = DocStatus.superseded
            if "title" in args:
                title = (args["title"] or "").strip()
                if not title:
                    return _error("A doc needs a non-empty title.")
                doc.title = title
            if "body" in args:
                doc.body = args["body"] or ""
            if "old_text" in args:
                old = args["old_text"] or ""
                count = doc.body.count(old) if old else 0
                if count != 1:
                    found = "isn't in the doc" if count == 0 else f"occurs {count} times"
                    return _error(f"old_text {found}; it must occur exactly once. Nothing was changed.")
                doc.body = doc.body.replace(old, args["new_text"] or "", 1)
            if args.get("append"):
                doc.body = f"{doc.body.rstrip()}\n\n{args['append']}".lstrip()
            if args.get("status"):
                doc.status = DocStatus(args["status"])
            if args.get("kind"):
                doc.kind = DocKind(args["kind"])
            if "pinned" in args:
                doc.pinned = bool(args["pinned"])
            if "collection_id" in args:
                problem = collection_problem(s, args["collection_id"])
                if problem:
                    return _error(problem)
                doc.collection_id = args["collection_id"]
            summary = args.get("summary")
            doc_store.save_doc(s, doc, summary=summary.strip() if isinstance(summary, str) and summary.strip() else None)
            data = _doc_header(s, doc, doc_collections.paths(s, project_id))
            if data["summary_stale"]:
                data["note"] = "The summary no longer matches the doc; pass summary to update it (otherwise Mercury rewrites it shortly)."
            return _ok(data)

    @tool(
        "delete_doc",
        "Delete one of this project's Mercury docs. Unless the run is in full-auto mode, the user is "
        "asked to approve it. Only delete a doc when the user asked you to; to retire one, set its status.",
        {"type": "object", "properties": {"doc_id": _DOC_ID}, "required": ["doc_id"]},
        annotations=ToolAnnotations(destructiveHint=True),
    )
    async def delete_doc(args: dict[str, Any]) -> dict[str, Any]:
        with Session(get_engine()) as s:
            doc = get_doc(s, args.get("doc_id"))
            if doc is None:
                return _missing_doc(args.get("doc_id"))
            result = {"deleted": doc_ref(s, doc), "title": doc.title}
            doc_store.delete_doc(s, doc)
            return _ok(result)

    return [
        browse_docs,
        search_docs,
        list_docs,
        read_doc,
        create_doc,
        update_doc,
        delete_doc,
        move_docs,
        create_collection,
        update_collection,
        delete_collection,
    ]


# --------------------------------------------------------------------------- rules


_RULE_ID = {"type": ["string", "integer"], "description": "The rule's id, e.g. 12 (shown as \"rule 12\")."}
_LEVELS = [level.value for level in RuleLevel]
_SCOPES = ["project", "everywhere"]


def _rule_dict(rule: Rule) -> dict[str, Any]:
    return {
        "id": rule.id,
        "level": rule.level.value,
        "scope": "everywhere" if rule.project_id is None else "project",
        "text": rule.text,
        **({"why": rule.why} if rule.why else {}),
        **({"session": rule.source_run_id} if rule.source_run_id else {}),
        "updated": rule.updated_at.date().isoformat(),
    }


def build_rule_tools(project_id: int, run_id: int | None = None) -> list[SdkMcpTool[Any]]:
    """The user's rules for this project and every project (services/rules.py). run_id: the run that records them."""

    def scope_arg(value: Any) -> int | None:
        if value not in (None, *_SCOPES):
            raise rule_store.RuleError(f"scope must be one of: {', '.join(_SCOPES)}.")
        return None if value == "everywhere" else project_id

    def missing(rule_id: Any) -> dict[str, Any]:
        return _error(f"Rule {rule_id} isn't one of this project's rules or the app-wide ones. Use list_rules.")

    level_help = (
        "always: follow every time, stop and ask if you can't (for \"always\" / \"never\", or a correction after "
        "something went wrong). usually: the default, departed from only with a reason (how the user wants things "
        "done). leaning: a tie-breaker (likes, \"I like it when...\")."
    )
    scope_help = (
        "project: this project only (in Scratch, scratch sessions only). everywhere: all the user's projects, for "
        "how they work in general. Default project."
    )

    @tool(
        "list_rules",
        "List the user's rules that apply here: this project's and the app-wide ones (scope everywhere), with "
        "their ids, levels and whys. Your instructions already include them, though long ones can be cut; use this "
        "to see them all, or before adding a rule, to change an existing one instead of adding a near-duplicate.",
        {
            "type": "object",
            "properties": {
                "level": {"type": "string", "enum": _LEVELS},
                "scope": {"type": "string", "enum": _SCOPES},
            },
        },
        annotations=ToolAnnotations(readOnlyHint=True),
    )
    async def list_rules(args: dict[str, Any]) -> dict[str, Any]:
        with Session(get_engine()) as s:
            found = [_rule_dict(r) for r in rule_store.for_project(s, project_id)]
        found = [r for r in found if args.get("level") in (None, r["level"]) and args.get("scope") in (None, r["scope"])]
        return _ok({"rules": found} if found else {"rules": [], "note": "No rules yet. Record them with add_rule."})

    @tool(
        "add_rule",
        "Record one of the user's rules: a correction to how you work, or how they want work done. Rules go into "
        "every run's instructions, grouped by level. One short rule per call, written as an instruction (\"Run "
        "the tests before finishing\"), with a short why.",
        {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": f"The rule, at most {rule_store.MAX_TEXT_CHARS} characters."},
                "why": {"type": "string", "description": "A short reason, so later runs can judge edge cases."},
                "level": {"type": "string", "enum": _LEVELS, "description": level_help},
                "scope": {"type": "string", "enum": _SCOPES, "description": scope_help},
            },
            "required": ["text", "level"],
        },
    )
    async def add_rule(args: dict[str, Any]) -> dict[str, Any]:
        with Session(get_engine()) as s:
            try:
                scope = scope_arg(args.get("scope"))
                same = rule_store.duplicate(s, project_id, str(args.get("text") or ""))
                if same is not None:
                    return _error(f"Rule {same.id} already says that. Change it with update_rule if it needs to.")
                rule = rule_store.create(
                    s,
                    args.get("text"),
                    why=args.get("why") or "",
                    level=args.get("level"),
                    project_id=scope,
                    source_run_id=run_id,
                )
            except rule_store.RuleError as e:
                return _error(str(e))
            return _ok(_rule_dict(rule))

    @tool(
        "update_rule",
        "Change one of the user's rules: reword it, change its why, its level or its scope. Only the fields you "
        "pass change. Change a level only when the user says so.",
        {
            "type": "object",
            "properties": {
                "rule_id": _RULE_ID,
                "text": {"type": "string"},
                "why": {"type": "string"},
                "level": {"type": "string", "enum": _LEVELS, "description": level_help},
                "scope": {"type": "string", "enum": _SCOPES, "description": scope_help},
            },
            "required": ["rule_id"],
        },
    )
    async def update_rule(args: dict[str, Any]) -> dict[str, Any]:
        with Session(get_engine()) as s:
            rule = rule_store.get(s, project_id, args.get("rule_id"))
            if rule is None:
                return missing(args.get("rule_id"))
            changes = {k: args[k] for k in ("text", "why", "level") if k in args}
            try:
                if "scope" in args:
                    changes["project_id"] = scope_arg(args["scope"])
                rule = rule_store.update(s, rule, changes)
            except rule_store.RuleError as e:
                s.rollback()
                return _error(str(e))
            return _ok(_rule_dict(rule))

    @tool(
        "delete_rule",
        "Delete one of the user's rules, when they ask you to drop it. Unless the run is in full-auto mode, the "
        "user approves it.",
        {"type": "object", "properties": {"rule_id": _RULE_ID}, "required": ["rule_id"]},
    )
    async def delete_rule(args: dict[str, Any]) -> dict[str, Any]:
        with Session(get_engine()) as s:
            rule = rule_store.get(s, project_id, args.get("rule_id"))
            if rule is None:
                return missing(args.get("rule_id"))
            result = {"deleted": rule.id, "text": rule.text}
            rule_store.delete(s, rule)
            return _ok(result)

    @tool(
        "offer_rule",
        "Offer to remember the user's answer to a choice that will clearly come up again (whether to commit, how "
        "much to check in, which tool or style to use), after they've answered your question about it. The user "
        "sees \"Remember this?\" with the rule, a level and a scope, and Remember / No thanks; nothing is saved "
        "unless they say yes. Don't wait for it. Once per run at most, and not for one-off choices about this task, "
        "or when the user asked you to remember it (then use add_rule).",
        {
            "type": "object",
            "properties": {
                "text": {
                    "type": "string",
                    "description": f"Their answer as a rule, written as an instruction, at most "
                    f"{rule_store.MAX_TEXT_CHARS} characters.",
                },
                "why": {"type": "string", "description": "A short reason, e.g. what they said."},
                "level": {"type": "string", "enum": _LEVELS, "description": level_help + " Default usually."},
                "scope": {"type": "string", "enum": _SCOPES, "description": scope_help},
            },
            "required": ["text"],
        },
    )
    async def offer_rule(args: dict[str, Any]) -> dict[str, Any]:
        if preferences.rule_learning() != RuleLearning.ask:  # MER-75: the user doesn't want to be asked
            return _error(
                "The user turned off being asked what to remember (Settings > What Mercury remembers), so don't "
                "offer. If they ask you to remember something, use add_rule."
            )
        with Session(get_engine()) as s:
            try:
                everywhere = scope_arg(args.get("scope")) is None
                text, why, level = rule_store.clean(args.get("text"), args.get("why"), args.get("level") or RuleLevel.usually)
            except rule_store.RuleError as e:
                return _error(str(e))
            if run_id is not None and s.exec(select(RuleSuggestion).where(RuleSuggestion.source_run_id == run_id)).first():
                return _error("You've already offered to remember something in this run; once per run, so it doesn't nag.")
            same = next((r for r in rule_store.for_project(s, project_id) if rule_suggestions.similar(text, r.text)), None)
            if same is not None:
                return _error(f"Rule {same.id} already covers that: {same.text}")
            before = rule_suggestions.matching(s, project_id, text)
            if before is not None:
                if before.status != SuggestionStatus.pending:
                    return _error("The user said no to remembering that before; don't offer it again.")
                return _error(f"That's already waiting for the user's answer (suggestion {before.id}).")
            sug = RuleSuggestion(
                project_id=project_id,
                text=text,
                why=why,
                level=level,
                everywhere=everywhere,
                source_run_id=run_id,
                seen_in=[],
            )
            s.add(sug)
            s.commit()
            s.refresh(sug)
            return _ok(
                {
                    "suggestion": sug.id,
                    "text": sug.text,
                    **({"why": sug.why} if sug.why else {}),
                    "level": sug.level.value,
                    "scope": "everywhere" if everywhere else "project",
                    "note": "Shown to the user as \"Remember this?\". Carry on; it becomes a rule only if they say yes.",
                }
            )

    return [list_rules, add_rule, update_rule, delete_rule, offer_rule]


# --------------------------------------------------------------------------- settings


def precheck(tool_name: str, tool_input: dict[str, Any], run_id: int | None = None) -> str | None:
    """Why a Mercury tool call would fail anyway, or None. Checked before asking the user to approve it."""
    if tool_name == qualified("update_settings"):
        return preferences.change_problem(tool_input.get("changes"), by_agent=True)
    for name in APPEARANCE_CHANGE_TOOL_NAMES:
        if tool_name == qualified(name):
            return appearance_problem(name, tool_input)
    try:
        if tool_name == qualified("create_project"):
            with Session(get_engine()) as s:
                move_out.check_new_project(s, tool_input)
        elif tool_name == qualified("move_to_project"):
            with Session(get_engine()) as s:
                move_out.plan(s, _move_args(tool_input, run_id), run_id)
    except move_out.MoveError as exc:
        return str(exc)
    return None


def _settings_result(prefs=None) -> dict[str, Any]:
    return _ok(
        {
            "settings": preferences.describe(prefs),
            "note": "Change settings with update_settings. Unless the run is in full-auto mode, the user approves each change.",
        }
    )


def build_settings_tools() -> list[SdkMcpTool[Any]]:
    @tool(
        "get_settings",
        "Read Mercury's app-wide settings (the user's Settings page): each setting's key, value, default, "
        "allowed values, and whether agents may change it.",
        {"type": "object", "properties": {}},
        annotations=ToolAnnotations(readOnlyHint=True),
    )
    async def get_settings(args: dict[str, Any]) -> dict[str, Any]:
        access = preferences.load().agent_settings_access
        if access == AgentSettingsAccess.off:
            return _error("The user has turned off agent access to Mercury's settings (Settings > Agent access).")
        return _settings_result()

    @tool(
        "update_settings",
        "Change Mercury's app-wide settings. Only change settings when the user asked you to. Unless the "
        "run is in full-auto mode, the user is asked to approve the change. Read get_settings first for "
        "the keys and allowed values.",
        {
            "type": "object",
            "properties": {
                "changes": {
                    "type": "object",
                    "description": 'Setting keys to new values, e.g. {"default_permission_mode": "plan"}.',
                }
            },
            "required": ["changes"],
        },
    )
    async def update_settings(args: dict[str, Any]) -> dict[str, Any]:
        try:
            prefs = preferences.apply_changes(args.get("changes"), by_agent=True)  # type: ignore[arg-type]
        except preferences.SettingsError as exc:
            return _error(f"{exc} Nothing was changed.")
        return _settings_result(prefs)

    return [get_settings, update_settings]


# --------------------------------------------------------------------------- appearance


def _appearance_access_problem(change: bool) -> str | None:
    access = preferences.load().agent_settings_access
    if access == AgentSettingsAccess.off:
        return "The user has turned off agent access to Mercury's settings and appearance (Settings > Agent access)."
    if change and access != AgentSettingsAccess.change:
        return (
            "The user doesn't let agents change Mercury's appearance (Settings > Agent access is "
            f"{access.value!r}). Tell the user what to change on the Appearance page instead."
        )
    return None


def appearance_problem(tool_name: str, args: dict[str, Any]) -> str | None:
    """Why an appearance change would fail, without looking at the colors, or None. Checked before asking the user."""
    problem = _appearance_access_problem(change=True)
    if problem:
        return problem
    if tool_name in ("update_theme", "delete_theme"):
        return themes.change_problem(args.get("theme_id"))
    if tool_name == "create_theme" and args.get("based_on") is not None:
        return themes.known_problem(args["based_on"])
    if tool_name == "set_appearance" and args.get("theme") is not None:
        return themes.known_problem(args["theme"])
    return None


def _appearance_result(note: str | None = None) -> dict[str, Any]:
    current = appearance_store.load()
    theme = themes.get(current.preset) or themes.default_theme()
    data: dict[str, Any] = {
        "current": {
            "theme": theme.id,
            "theme_name": theme.name,
            "theme_is_system": theme.system,
            "color_overrides": current.colors,
            "colors": themes.resolve(current),
            "font_ui": current.font_ui,
            "font_mono": current.font_mono,
            "radius": current.radius,
        },
        "themes": [t.model_dump() for t in themes.all_themes()],
        "tokens": themes.BASE_TOKENS,
        "derived_tokens": themes.DERIVED_TOKENS,
        "notes": [
            "Colors are #rrggbb. Every theme sets all the tokens; derived tokens are worked out from the others "
            "unless a theme or a color override pins them.",
            "color_overrides are the user's tweaks on top of the current theme; switching theme clears them.",
            "font_ui / font_mono are CSS font-family lists (null: Segoe UI / Cascadia Code). radius is the corner "
            "radius in px, 0-16 (null: 8).",
            "System themes can't be changed or deleted; make a custom theme from one with create_theme instead.",
            "Unless the run is in full-auto mode, the user approves each change.",
        ],
    }
    if note:
        data["note"] = note
    return _ok(data)


def build_appearance_tools() -> list[SdkMcpTool[Any]]:
    colors_schema = {
        "type": "object",
        "additionalProperties": {"type": ["string", "null"]},
        "description": 'Color tokens to #rrggbb, e.g. {"--accent": "#ff3ea5", "--bg": "#120914"}. '
        "See get_appearance for the tokens.",
    }

    def refused(tool_name: str, args: dict[str, Any]) -> dict[str, Any] | None:
        # precheck() already ran for calls the user approves, but not for ones the run's mode lets straight through.
        problem = appearance_problem(tool_name, args)
        return _error(f"{problem} Nothing was changed.") if problem else None

    @tool(
        "get_appearance",
        "Read Mercury's appearance (the user's Appearance page): the active theme, the user's color tweaks, fonts "
        "and corner radius, every theme with its colors (system and custom), and what each color token colors.",
        {"type": "object", "properties": {}},
        annotations=ToolAnnotations(readOnlyHint=True),
    )
    async def get_appearance(args: dict[str, Any]) -> dict[str, Any]:
        problem = _appearance_access_problem(change=False)
        return _error(problem) if problem else _appearance_result()

    @tool(
        "create_theme",
        "Create a custom theme for the user and, by default, switch to it. It starts from based_on's colors (by "
        "default the current theme with the user's tweaks) with your colors on top, so pass only the tokens you "
        "change. Only when the user asks. Unless the run is in full-auto mode, the user approves it.",
        {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Shown on the Appearance page; must be unique."},
                "colors": colors_schema,
                "based_on": {"type": "string", "description": "A theme id to start from (see get_appearance)."},
                "apply": {"type": "boolean", "description": "Switch to the new theme. Default true."},
            },
            "required": ["name"],
        },
    )
    async def create_theme(args: dict[str, Any]) -> dict[str, Any]:
        no = refused("create_theme", args)
        if no:
            return no
        colors = args.get("colors") or {}
        based_on = args.get("based_on")
        if based_on is None:
            current = appearance_store.load()
            based_on = current.preset if themes.get(current.preset) else themes.DEFAULT_THEME_ID
            if isinstance(colors, dict):
                tweaks = {k: v for k, v in current.colors.items() if k in themes.TOKENS}
                colors = {**tweaks, **colors}
        apply = args.get("apply", True) is not False
        try:
            theme = themes.create(args.get("name"), colors, based_on)
            if apply:
                themes.set_appearance({"theme": theme.id, "clear_colors": True})
        except themes.ThemeError as exc:
            return _error(f"{exc} Nothing was changed.")
        return _appearance_result(f"Created {theme.name!r} ({theme.id}){' and switched to it' if apply else ''}.")

    @tool(
        "update_theme",
        "Rename one of the user's custom themes or change its colors (merged in: only the tokens you pass change, "
        "and null drops a pinned derived token). System themes can't be changed. Only when the user asks. Unless "
        "the run is in full-auto mode, the user approves it.",
        {
            "type": "object",
            "properties": {"theme_id": {"type": "string"}, "name": {"type": "string"}, "colors": colors_schema},
            "required": ["theme_id"],
        },
    )
    async def update_theme(args: dict[str, Any]) -> dict[str, Any]:
        no = refused("update_theme", args)
        if no:
            return no
        if "name" not in args and not args.get("colors"):
            return _error("Pass a new name and/or colors. Nothing was changed.")
        try:
            theme = themes.update(args.get("theme_id"), args.get("name"), args.get("colors"))
        except themes.ThemeError as exc:
            return _error(f"{exc} Nothing was changed.")
        return _appearance_result(f"Updated {theme.name!r} ({theme.id}).")

    @tool(
        "delete_theme",
        "Delete one of the user's custom themes. System themes can't be deleted. If it's the active theme, "
        "Mercury switches back to Mercury Dark. Only when the user asks. Unless the run is in full-auto mode, the "
        "user approves it.",
        {"type": "object", "properties": {"theme_id": {"type": "string"}}, "required": ["theme_id"]},
        annotations=ToolAnnotations(destructiveHint=True),
    )
    async def delete_theme(args: dict[str, Any]) -> dict[str, Any]:
        no = refused("delete_theme", args)
        if no:
            return no
        try:
            theme, in_use = themes.delete(args.get("theme_id"))
        except themes.ThemeError as exc:
            return _error(f"{exc} Nothing was changed.")
        after = " It was in use, so Mercury switched back to Mercury Dark." if in_use else ""
        return _appearance_result(f"Deleted {theme.name!r} ({theme.id}).{after}")

    @tool(
        "set_appearance",
        "Change what Mercury looks like now; only the fields you pass change. theme switches to a theme (clearing "
        "the user's color tweaks); colors are tweaks on top of the theme (null removes one); clear_colors drops all "
        "tweaks; font_ui, font_mono and radius set fonts and corners (null: default). To keep a look as a named "
        "theme, use create_theme. Only when the user asks. Unless the run is in full-auto mode, the user approves it.",
        {
            "type": "object",
            "properties": {
                "theme": {"type": "string", "description": "A theme id (see get_appearance)."},
                "colors": colors_schema,
                "clear_colors": {"type": "boolean"},
                "font_ui": {"type": ["string", "null"], "description": 'CSS font-family list, e.g. "Inter, sans-serif".'},
                "font_mono": {"type": ["string", "null"], "description": "CSS font-family list for code."},
                "radius": {"type": ["integer", "null"], "description": "Corner radius in px, 0-16."},
            },
        },
    )
    async def set_appearance(args: dict[str, Any]) -> dict[str, Any]:
        no = refused("set_appearance", args)
        if no:
            return no
        try:
            themes.set_appearance(args)
        except themes.ThemeError as exc:
            return _error(f"{exc} Nothing was changed.")
        return _appearance_result("Changed. Mercury's window picks it up within a few seconds.")

    return [get_appearance, create_theme, update_theme, delete_theme, set_appearance]


@dataclass
class MoveOutRun:
    """The scratch run that's moving things, and how to have its own conversation follow once it ends."""

    run_id: int
    move_when_done: Callable[[int], None]  # takes the project's id


def _move_args(args: dict[str, Any], run_id: int | None) -> dict[str, Any]:
    """include_this_session saves the agent from having to know its own session's id."""
    if not args.get("include_this_session") or run_id is None:
        return args
    sessions = args.get("sessions") or []
    return {**args, "sessions": [*(sessions if isinstance(sessions, list) else [sessions]), run_id]}


def build_move_out_tools(project_id: int, run: MoveOutRun) -> list[SdkMcpTool[Any]]:
    """Tools for moving work out of Scratch and into a project (services/move_out.py)."""

    @tool(
        "list_projects",
        "List the user's projects, as places Scratch's work could move to: key, name, kind, description, folder, "
        "how many tasks and docs each has, and its doc collections.",
        {"type": "object", "properties": {}},
        annotations=ToolAnnotations(readOnlyHint=True),
    )
    async def list_projects(args: dict[str, Any]) -> dict[str, Any]:
        with Session(get_engine()) as s:
            rows = s.exec(select(Project).order_by(Project.position, Project.name)).all()
            return _ok(
                [
                    {
                        "key": p.key,
                        "name": p.name,
                        "kind": p.kind.value,
                        "status": p.status.value,
                        "description": p.description,
                        "folder": p.repo_path,
                        "tasks": s.exec(select(func.count()).select_from(Task).where(Task.project_id == p.id)).one(),
                        "docs": s.exec(select(func.count()).select_from(Doc).where(Doc.project_id == p.id)).one(),
                        "collections": [
                            {"id": cid, "name": path} for cid, path in doc_collections.paths(s, p.id).items()
                        ],
                    }
                    for p in rows
                    if not p.scratch
                ]
            )

    @tool(
        "list_sessions",
        "List Scratch's conversations with agents (this one included), newest first: id, opening message, status, "
        "linked task and the start of the last reply.",
        {"type": "object", "properties": {}},
        annotations=ToolAnnotations(readOnlyHint=True),
    )
    async def list_sessions(args: dict[str, Any]) -> dict[str, Any]:
        with Session(get_engine()) as s:
            return _ok(move_out.sessions(s, project_id))

    @tool(
        "create_project",
        "Create a project for work that has outgrown Scratch. Only once the user has agreed to it, its name and its "
        "folder. Unless the run is in full-auto mode, the user approves it.",
        {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "kind": {
                    "type": "string",
                    "enum": ["code", "personal"],
                    "description": "code: a codebase, with git. personal: something in the user's life (board, docs and "
                    "sessions only). Default: code.",
                },
                "description": {"type": "string", "description": "One plain sentence on what it is."},
                "key": {
                    "type": "string",
                    "description": "2-4 letters or digits, the prefix of its task and doc ids. Default: made from the name.",
                },
                "folder": {
                    "type": "string",
                    "description": "Full path of an existing folder its agents work in. A personal project gets one of "
                    "its own when you leave this out; a coding project needs one before agents can work in it.",
                },
            },
            "required": ["name"],
        },
    )
    async def create_project(args: dict[str, Any]) -> dict[str, Any]:
        with Session(get_engine()) as s:
            try:
                p = move_out.create_project(s, args)
            except move_out.MoveError as exc:
                return _error(f"{exc} Nothing was created.")
            return _ok(
                {"key": p.key, "name": p.name, "kind": p.kind.value, "folder": p.repo_path, "github": p.github_repo}
            )

    @tool(
        "move_to_project",
        "Move tasks, docs and conversations out of Scratch into a project. Only once the user has agreed to what goes "
        "where. Tasks take their subtasks and the conversations linked to them along. Everything gets new ids there "
        "(returned), and mentions of the old ids in tasks and docs are updated. Moves all of it or nothing. Files "
        "aren't moved. Unless the run is in full-auto mode, the user approves it.",
        {
            "type": "object",
            "properties": {
                "project": {"type": "string", "description": "The project's key (e.g. TRL) or name."},
                "tasks": {
                    "type": "array",
                    "items": {"type": ["string", "integer"]},
                    "description": "Task ids, e.g. SCR-4.",
                },
                "docs": {
                    "type": "array",
                    "items": {"type": ["string", "integer"]},
                    "description": "Doc ids, e.g. SCR-D2.",
                },
                "sessions": {
                    "type": "array",
                    "items": {"type": "integer"},
                    "description": "Conversations, by their ids from list_sessions.",
                },
                "include_this_session": {
                    "type": "boolean",
                    "description": "Also move this conversation, when this run ends. Default false.",
                },
                "collection_id": {
                    "type": "integer",
                    "description": "File the docs in this collection of the project. Default: unfiled.",
                },
            },
            "required": ["project"],
        },
    )
    async def move_to_project(args: dict[str, Any]) -> dict[str, Any]:
        with Session(get_engine()) as s:
            try:
                p = move_out.plan(s, _move_args(args, run.run_id), run.run_id)
            except move_out.MoveError as exc:
                return _error(str(exc))
            target_id, own_later = p.target.id, p.own_later
            result = move_out.apply(s, p)
        if own_later:
            run.move_when_done(target_id)
        return _ok(result)

    return [list_projects, list_sessions, create_project, move_to_project]


def build_session_tools(project_id: int, run_id: int | None = None) -> list[SdkMcpTool[Any]]:
    """search_sessions and read_session over this project's conversations (services/session_index.py).

    run_id: the run they're for; its own conversation is left out of searches."""
    with Session(get_engine()) as s:
        project = s.get(Project, project_id)
        scratch = bool(project and project.scratch)
    # Moving a conversation out of Scratch needs more of it than finding an earlier decision does.
    read_chars = READ_LIMIT_CHARS if scratch else session_index.READ_CHARS

    @tool(
        "search_sessions",
        "Search this project's past agent sessions (conversations with Claude, earlier than this one) by their short "
        "summaries, to find out whether something was already done, decided or tried. Each match has the session's "
        "id, date, linked task, opening message and summary (Did / Decided / Didn't work / Left), never the "
        "transcript. Matches words and meaning; exact names (a feature, file, error, task id) help. Without a query, "
        "lists the latest sessions. Docs (search_docs) hold what was meant to last, so they come first; this is for "
        "when you're stuck or the work feels like it was done before.",
        {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "What you're looking for. Leave out to list the latest."},
                "task": {**_TASK_ID, "description": "Only sessions linked to this task, e.g. \"MER-12\"."},
                "limit": {
                    "type": "integer",
                    "description": f"Default {session_index.SEARCH_LIMIT}, at most {session_index.MAX_SEARCH_LIMIT}.",
                },
            },
        },
        annotations=ToolAnnotations(readOnlyHint=True),
    )
    async def search_sessions(args: dict[str, Any]) -> dict[str, Any]:
        def run() -> list[dict[str, Any]]:
            with Session(get_engine()) as s:
                return session_index.search(
                    s,
                    project_id,
                    str(args.get("query") or ""),
                    task=args.get("task"),
                    limit=args.get("limit") or session_index.SEARCH_LIMIT,
                    exclude_run=run_id,
                )

        try:
            found = await asyncio.to_thread(run)  # embedding new summaries takes a moment
        except LookupError as exc:
            return _error(str(exc))
        if not found:
            return _ok({"sessions": [], "note": "No earlier session matches. Try other words, or search_docs."})
        data: dict[str, Any] = {"sessions": found}
        if any(not f.get("summary") for f in found):
            data["note"] = "Sessions without a summary (older ones, or ones that didn't finish) only match on their task and opening message."
        return _ok(data)

    @tool(
        "read_session",
        f"Read part of one of this project's past sessions: what the user and Claude said and which files it edited "
        f"(no tool output), at most about {read_chars:,} characters. Pass query to jump to the part that matches it; "
        "otherwise a long session is cut to its end (start=true for its beginning). For the rare \"what exactly did "
        "we try?\" question that a search_sessions summary doesn't answer, not for loading context.",
        {
            "type": "object",
            "properties": {
                "session": {"type": "integer", "description": "The session's id, from search_sessions."},
                "query": {"type": "string", "description": "Show the part that best matches this."},
                "start": {"type": "boolean", "description": "Without a query: read the beginning instead of the end."},
            },
            "required": ["session"],
        },
        annotations=ToolAnnotations(readOnlyHint=True),
    )
    async def read_session(args: dict[str, Any]) -> dict[str, Any]:
        with Session(get_engine()) as s:
            try:
                text = session_index.read(
                    s,
                    project_id,
                    args.get("session"),
                    query=str(args.get("query") or ""),
                    start=bool(args.get("start")),
                    limit=read_chars,
                )
            except LookupError as exc:
                return _error(str(exc))
        return {"content": [{"type": "text", "text": text}]}

    return [search_sessions, read_session]


def build_mercury_server(
    project_id: int,
    organize_board: bool = False,
    settings: bool = False,
    move_out_run: MoveOutRun | None = None,
    sessions: bool = False,
    rules: bool = False,
    run_id: int | None = None,
):
    """settings, sessions, rules: the tools only work runs get. run_id: the run the server is for."""
    tools = build_task_tools(project_id) + build_doc_tools(project_id)
    if organize_board:
        tools += build_organizer_task_tools(project_id)
    if settings:
        tools += build_settings_tools() + build_appearance_tools()
    if sessions:
        tools += build_session_tools(project_id, run_id)
    if rules:
        tools += build_rule_tools(project_id, run_id)
    if move_out_run is not None:
        tools += build_move_out_tools(project_id, move_out_run)
    return create_sdk_mcp_server(name=SERVER_NAME, tools=tools)
