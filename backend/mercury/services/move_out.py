"""Moving work out of Scratch, once it has become more than scratch work.

Scratch sessions get tools (mercury_tools.build_move_out_tools) to look at the user's projects, create one,
and move Scratch's tasks, docs and conversations into it. The "Move to a project" buttons start a session that
works out with the user what should go where; the user approves creating and moving (unless in full auto).

What a move does:

- A task takes its subtasks along, and the conversations linked to any of them. Tasks and docs are renumbered
  in their new project (SCR-4 becomes TRL-1), and mentions of the old ids in tasks and docs are rewritten.
- A conversation moves whole (every follow-up). Claude can only resume one from the folder it ran in, so its
  runs keep that folder in AgentRun.cwd, and follow-ups get the project's folder as an extra directory.
- Nothing moves while an agent is working on it, except the conversation doing the moving: that one follows
  when its run ends (RunManager._follow_move).
- Files in the Scratch folder aren't touched here; the agent copies what belongs to the project.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from sqlmodel import Session, func, select

from ..models import (
    ACTIVE_RUN_STATUSES,
    AgentEvent,
    AgentRun,
    Doc,
    PermissionMode,
    Project,
    ProjectCreate,
    ProjectKind,
    RunPurpose,
    Task,
    utcnow,
)
from . import doc_collections, doc_store, projects, refs, task_tree

MAX_TITLE_CHARS = 80
_EDIT_TOOLS = ("Write", "Edit", "MultiEdit", "NotebookEdit")


class MoveError(ValueError):
    """A move or new project that can't go ahead; the message says why."""


def scratch_project(session: Session) -> Optional[Project]:
    return session.exec(select(Project).where(Project.scratch)).first()


# --------------------------------------------------------------------------- conversations


def root_of(session: Session, run: AgentRun) -> AgentRun:
    seen = {run.id}
    while run.parent_run_id is not None and run.parent_run_id not in seen:
        parent = session.get(AgentRun, run.parent_run_id)
        if parent is None:
            break
        seen.add(parent.id)
        run = parent
    return run


def chain_of(session: Session, run: AgentRun) -> list[AgentRun]:
    """Every run of the conversation `run` is part of, oldest first."""
    root = root_of(session, run)
    found = {root.id: root}
    frontier = [root.id]
    while frontier:
        children = session.exec(select(AgentRun).where(AgentRun.parent_run_id.in_(frontier))).all()
        frontier = [c.id for c in children if c.id not in found]
        found.update({c.id: c for c in children})
    return [found[i] for i in sorted(found)]


def title_of(run: AgentRun) -> str:
    text = " ".join(run.prompt.split()) or "[pictures]"
    return text if len(text) <= MAX_TITLE_CHARS else text[:MAX_TITLE_CHARS] + "…"


def is_active(chain: list[AgentRun]) -> bool:
    return any(r.status in ACTIVE_RUN_STATUSES for r in chain)


def sessions(session: Session, project_id: int) -> list[dict[str, Any]]:
    """The project's conversations for agents, newest activity first. Named by their first run's id."""
    runs = session.exec(
        select(AgentRun).where(AgentRun.project_id == project_id, AgentRun.purpose == RunPurpose.work).order_by(AgentRun.id)
    ).all()
    chains: dict[int, list[AgentRun]] = {}
    for run in runs:
        chains.setdefault(root_of(session, run).id, []).append(run)
    key = refs.project_key(session, project_id)
    out = []
    for root_id, chain in sorted(chains.items(), key=lambda c: -c[1][-1].id):
        task_id = next((r.task_id for r in reversed(chain) if r.task_id), None)
        task = session.get(Task, task_id) if task_id else None
        last = next((r.result for r in reversed(chain) if r.result), None)
        out.append(
            {
                "session": root_id,
                "title": title_of(chain[0]),
                "status": chain[-1].status.value,
                "messages": len(chain),
                **({"task": refs.task_ref(key, task.number)} if task else {}),
                "started": chain[0].created_at.date().isoformat(),
                **({"last_reply": last[:300] + ("…" if len(last) > 300 else "")} if last else {}),
            }
        )
    return out


def transcript(session: Session, chain: list[AgentRun]) -> str:
    """What was said in a conversation, and the files it edited, without the tool output."""
    parts: list[str] = []
    files: list[str] = []
    for run in chain:
        parts.append(f"## User\n{run.prompt.strip() or '[pictures]'}")
        events = session.exec(
            select(AgentEvent)
            .where(AgentEvent.run_id == run.id, AgentEvent.kind.in_(["text", "user_message", "tool_use"]))
            .order_by(AgentEvent.seq)
        ).all()
        for e in events:
            payload = json.loads(e.payload)
            if e.kind == "text" and not payload.get("parent_tool_use_id"):
                parts.append(f"## Claude\n{payload['text'].strip()}")
            elif e.kind == "user_message":
                parts.append(f"## User\n{payload['prompt'].strip() or '[pictures]'}")
            elif e.kind == "tool_use" and payload.get("name") in _EDIT_TOOLS:
                tool_input = payload.get("input") or {}
                path = tool_input.get("file_path") or tool_input.get("notebook_path")
                if path and path not in files:
                    files.append(path)
    if files:
        parts.append("## Files it wrote or edited\n" + "\n".join(f"- {f}" for f in files))
    return "\n\n".join(parts)


# --------------------------------------------------------------------------- projects


def find_project(session: Session, value: Any) -> Project:
    """A project work could move into, by key (TRL) or name."""
    wanted = str(value or "").strip().lower()
    candidates = [p for p in session.exec(select(Project)).all() if not p.scratch]
    by_key = [p for p in candidates if wanted and (p.key or "").lower() == wanted]
    found = by_key or [p for p in candidates if wanted and p.name.strip().lower() == wanted]
    if not found:
        raise MoveError(f"There's no project {value!r}. Use list_projects to see them, or create_project to make one.")
    if len(found) > 1:
        raise MoveError(f"More than one project is called {value!r}; pass its key instead.")
    return found[0]


def check_new_project(session: Session, args: dict[str, Any]) -> ProjectCreate:
    """The project an agent asked to create. Raises MoveError when it can't be made."""
    name = str(args.get("name") or "").strip()
    if not name:
        raise MoveError("A project needs a name.")
    taken = next((p for p in session.exec(select(Project)).all() if p.name.strip().lower() == name.lower()), None)
    if taken is not None:
        raise MoveError(f"There's already a project called {taken.name} ({taken.key}). Use that one, or pick another name.")
    key = None
    if args.get("key"):
        try:
            key = refs.normalize_key(args["key"])
        except refs.ProjectKeyError as exc:
            raise MoveError(str(exc)) from exc
        if key in refs.taken_keys(session):
            raise MoveError(f"Another project already uses the key {key}.")
    try:
        kind = ProjectKind(args.get("kind") or ProjectKind.code)
    except ValueError as exc:
        raise MoveError('kind must be "code" or "personal".') from exc
    folder = str(args.get("folder") or "").strip() or None
    if folder:
        path = Path(folder)
        if not path.is_absolute() or not path.is_dir():
            raise MoveError(f"{folder} isn't an existing folder (pass a full path). Create it first.")
        scratch = scratch_project(session)
        if scratch is not None and scratch.repo_path and path.resolve() == Path(scratch.repo_path).resolve():
            raise MoveError("That's the Scratch folder, which all scratch sessions share. Give the project its own.")
        folder = str(path)
    return ProjectCreate(
        name=name, key=key, kind=kind, repo_path=folder, description=str(args.get("description") or "").strip()
    )


def create_project(session: Session, args: dict[str, Any]) -> Project:
    return projects.create(session, check_new_project(session, args))


# --------------------------------------------------------------------------- moving


@dataclass
class Plan:
    """A move that has been checked and can go ahead."""

    scratch: Project
    target: Project
    tasks: list[Task] = field(default_factory=list)
    docs: list[Doc] = field(default_factory=list)
    chains: list[list[AgentRun]] = field(default_factory=list)
    # The conversation doing the moving is to go too, so it follows when its run ends.
    own_later: bool = False
    collection_id: Optional[int] = None


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    return list(value) if isinstance(value, (list, tuple)) else [value]


def find_session(session: Session, project_id: int, value: Any) -> AgentRun:
    try:
        run = session.get(AgentRun, int(value))
    except (TypeError, ValueError):
        run = None
    if run is None or run.project_id != project_id:
        raise MoveError(f"Session {value} isn't in Scratch. Use list_sessions to see its sessions.")
    if run.purpose != RunPurpose.work:
        raise MoveError(f"Session {value} is an Organize run; only conversations can be read or moved.")
    return run


def plan(session: Session, args: dict[str, Any], own_run_id: Optional[int] = None) -> Plan:
    """Check a move an agent asked for. Raises MoveError, before anything changes, when it can't go ahead."""
    scratch = scratch_project(session)
    if scratch is None:
        raise MoveError("There's no Scratch project to move from.")
    out = Plan(scratch, find_project(session, args.get("project")))

    missing = []
    task_ids: set[int] = set()
    for ref in _as_list(args.get("tasks")):
        task = refs.get_task(session, scratch.id, ref)
        if task is None:
            missing.append(str(ref))
        else:
            task_ids |= {task.id} | task_tree.descendant_ids(session, task.id)
    docs: dict[int, Doc] = {}
    for ref in _as_list(args.get("docs")):
        doc = refs.get_doc(session, scratch.id, ref)
        if doc is None:
            missing.append(str(ref))
        else:
            docs[doc.id] = doc
    if missing:
        raise MoveError(f"Not in Scratch: {', '.join(missing)}. Nothing was moved.")
    # In board order, so they keep it in their new columns.
    out.tasks = list(session.exec(select(Task).where(Task.id.in_(task_ids)).order_by(Task.position, Task.id)).all())
    out.docs = list(docs.values())

    starts = [find_session(session, scratch.id, s) for s in _as_list(args.get("sessions"))]
    if task_ids:
        starts += session.exec(
            select(AgentRun).where(AgentRun.task_id.in_(task_ids), AgentRun.project_id == scratch.id)
        ).all()
    done: set[int] = set()
    for run in starts:
        chain = chain_of(session, run)
        if chain[0].id in done:
            continue
        done.add(chain[0].id)
        if own_run_id is not None and any(r.id == own_run_id for r in chain):
            out.own_later = True
        elif is_active(chain):
            raise MoveError(
                f'Session {chain[0].id} ("{title_of(chain[0])}") is still working. Wait for it to finish, or leave it '
                "and its task out. Nothing was moved."
            )
        else:
            out.chains.append(chain)

    if not (out.tasks or out.docs or out.chains or out.own_later):
        raise MoveError("Pass at least one task, doc or session to move.")
    collection = args.get("collection_id")
    if collection is not None:
        if doc_collections.get(session, out.target.id, collection) is None:
            raise MoveError(f"Collection {collection} isn't in {out.target.name}. list_projects shows its collections.")
        out.collection_id = collection
    return out


def apply(session: Session, p: Plan) -> dict[str, Any]:
    """Carry out a checked move, all or nothing. Returns what moved, with the new ids, for the agent."""
    old_key, new_key = p.scratch.key, p.target.key
    renamed: dict[str, str] = {}
    moved_tasks = {t.id for t in p.tasks}
    last: dict[Any, float] = {}
    for task in p.tasks:
        old = refs.task_ref(old_key, task.number)
        if task.parent_id not in moved_tasks:
            task.parent_id = None
        if task.status not in last:
            bottom = session.exec(
                select(func.max(Task.position)).where(Task.project_id == p.target.id, Task.status == task.status)
            ).one()
            last[task.status] = bottom or 0
        last[task.status] += 1
        task.position = last[task.status]
        refs.move(session, task, p.target.id)
        renamed[old] = refs.task_ref(new_key, task.number)

    moved_docs = {d.id for d in p.docs}
    for doc in p.docs:
        old = refs.doc_ref(old_key, doc.number)
        refs.move(session, doc, p.target.id)
        doc.collection_id = p.collection_id
        # An import from Claude Code's memory belongs to the project it was imported into.
        doc.source_key = doc.source_hash = None
        if doc.superseded_by not in moved_docs:
            doc.superseded_by = None
        renamed[old] = refs.doc_ref(new_key, doc.number)
    if moved_docs:
        left = session.exec(select(Doc).where(Doc.superseded_by.in_(moved_docs), Doc.id.not_in(moved_docs))).all()
        for doc in left:  # the doc that replaced it is in another project now
            doc.superseded_by = None
            session.add(doc)
    session.flush()

    _rewrite_mentions(session, p, renamed)
    for chain in p.chains:
        _move_chain(session, chain, p.scratch, p.target)
    now = utcnow()
    for project in (p.scratch, p.target):
        project.updated_at = now
        session.add(project)
    session.commit()
    doc_store.bump_generation()  # search caches are per project

    return {
        "moved_to": f"{p.target.name} ({new_key})",
        "new_ids": renamed,
        "sessions": [c[0].id for c in p.chains],
        **({"this_session": f"Moves to {p.target.name} when this run ends."} if p.own_later else {}),
        "folder": p.target.repo_path,
    }


def _rewrite_mentions(session: Session, p: Plan, renamed: dict[str, str]) -> None:
    """Point mentions of the moved tasks and docs at their new ids, in what moved and what stayed in Scratch."""
    if not renamed:
        return
    pattern = re.compile(rf"\b{re.escape(p.scratch.key or '')}-D?\d+\b")

    def fix(text: str) -> str:
        return pattern.sub(lambda m: renamed.get(m.group(), m.group()), text)

    moved_tasks = [t.id for t in p.tasks]
    for task in session.exec(select(Task).where((Task.project_id == p.scratch.id) | Task.id.in_(moved_tasks))).all():
        task.title, task.description = fix(task.title), fix(task.description)
        session.add(task)
    moved_docs = [d.id for d in p.docs]
    for doc in session.exec(select(Doc).where((Doc.project_id == p.scratch.id) | Doc.id.in_(moved_docs))).all():
        title, body, summary = fix(doc.title), fix(doc.body), fix(doc.summary)
        if (title, body, summary) == (doc.title, doc.body, doc.summary):
            continue
        fresh = not doc_store.summary_stale(doc)
        doc.title, doc.body, doc.summary = title, body, summary
        doc_store.save_doc(session, doc, summary=summary if fresh else None, touch=False, commit=False)


def _move_chain(session: Session, chain: list[AgentRun], scratch: Project, target: Project) -> None:
    for run in chain:
        run.cwd = run.cwd or scratch.repo_path  # the folder Claude resumes it from
        run.project_id = target.id
        task = session.get(Task, run.task_id) if run.task_id else None
        if task is not None and task.project_id != target.id:
            run.task_id = None  # its task stayed behind
        session.add(run)
    newest = chain[-1]
    seq = session.exec(select(func.max(AgentEvent.seq)).where(AgentEvent.run_id == newest.id)).one()
    payload = {"message": f"Moved from {scratch.name} to {target.name}."}
    session.add(
        AgentEvent(run_id=newest.id, seq=(seq if seq is not None else -1) + 1, kind="status", payload=json.dumps(payload))
    )


def move_own(session: Session, run_id: int, target_id: int) -> bool:
    """Move the conversation that did the moving, now that its run has ended."""
    run, target, scratch = session.get(AgentRun, run_id), session.get(Project, target_id), scratch_project(session)
    if run is None or target is None or scratch is None or run.project_id != scratch.id:
        return False
    _move_chain(session, chain_of(session, run), scratch, target)
    session.commit()
    return True


# --------------------------------------------------------------------------- the conversation


def prompt(scratch: Project, task: Optional[Task] = None, doc: Optional[Doc] = None, run: Optional[AgentRun] = None) -> str:
    """The first message of a session started with "Move to a project"; instructions() says how to go about it."""
    if task is not None:
        what = f"{refs.task_ref(scratch.key, task.number)} ({task.title})"
    elif doc is not None:
        what = f"{refs.doc_ref(scratch.key, doc.number)} ({doc.title})"
    elif run is not None:
        what = f'the conversation "{title_of(run)}" (session {run.id})'
    else:
        return (
            "Help me move work out of Scratch and into a project. Look at the tasks, docs and conversations here, and "
            "suggest what has become more than scratch work and where it should go."
        )
    return f"Help me move {what} out of Scratch and into a project."


def permission_mode(preferred: PermissionMode) -> PermissionMode:
    """Plan mode couldn't move anything, so ask for everything instead."""
    return PermissionMode.default if preferred == PermissionMode.plan else preferred


def instructions(tool_prefix: str) -> str:
    """The scratch system prompt's section on moving work into a project."""
    t = tool_prefix
    return (
        "## Moving work out of Scratch\n"
        "Scratch is for work that doesn't need a project. Some of it grows: a few related tasks or docs, code worth "
        "keeping, something the user keeps coming back to. If that plainly happens in this session, say once that you "
        "can move it into a project, and leave it there unless the user wants to. When the user asks you to move "
        "something (Mercury's \"Move to a project\" button does), work it out with them:\n"
        f"1. Look first: {t}list_tasks and {t}list_docs for what's here, {t}list_sessions and {t}read_session for "
        f"conversations, {t}list_projects for where it could go, and the files in the scratch folder. Find everything "
        "that belongs with what they named, not just that one item.\n"
        "2. Ask with AskUserQuestion before changing anything: which existing project, a new one (suggest a name, "
        "coding or personal, and a folder for a coding project), or leaving it in Scratch; and which related items and "
        "files should go along. Recommend an answer. Don't ask what the user has already told you.\n"
        f"3. For a new project: {t}create_project. A coding project's folder has to exist first; create it, and set up "
        "git if the user wants a new repository.\n"
        f"4. {t}move_to_project, with everything that's going in one call. Tasks take their subtasks and their linked "
        "conversations along. To take this conversation along too (when the work happened here), pass include_this_session: "
        "it moves when you finish. Don't move a conversation that was only about doing the moving.\n"
        "5. Copy the files that belong to the project from the scratch folder into the project's folder. Delete the "
        "originals only if the user says so.\n"
        "6. Finish by saying what's now where, with the new ids, and what stayed in Scratch."
    )
