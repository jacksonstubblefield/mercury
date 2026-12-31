from __future__ import annotations

import json
import logging
from pathlib import Path

from fastapi import APIRouter, HTTPException, Query, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from sqlmodel import Session, and_, or_, select

from ..db import get_engine
from ..models import (
    ACTIVE_RUN_STATUSES,
    AgentEvent,
    AgentFollowUp,
    AgentMessageCreate,
    AgentMessageQueued,
    AgentModel,
    AgentRun,
    AgentRunCreate,
    ApprovalDecision,
    Doc,
    MoveOutRequest,
    OrganizeRequest,
    PermissionMode,
    PermissionModeUpdate,
    Preferences,
    Project,
    RunPurpose,
    RunStatus,
    SessionAttention,
    SkillInfo,
    SummaryBackfill,
    Task,
)
from ..services import attachments, move_out, organizer, personal, preferences, scratch, workspaces
from ..services.agent_memory import FILE_TOOLS
from .deps import RunsDep, SessionDep, get_project_or_404

router = APIRouter(prefix="/api", tags=["agents"])
log = logging.getLogger(__name__)


def _event_dict(e: AgentEvent) -> dict:
    return {
        "type": "event",
        "seq": e.seq,
        "kind": e.kind,
        "payload": json.loads(e.payload),
        "created_at": e.created_at.isoformat(),
    }


def _save_images(images: list[str]) -> list[str]:
    try:
        return attachments.save_images(images)
    except attachments.AttachmentError as exc:
        raise HTTPException(400, str(exc)) from exc


def _resolve_model(requested: AgentModel | None, project: Project, prefs: Preferences | None = None) -> str:
    """The model sent in the request, else the project's default, else the app's."""
    model = requested or project.default_model or (prefs or preferences.load()).default_model
    return model.value


def _get_run(session, run_id: int) -> AgentRun:
    run = session.get(AgentRun, run_id)
    if run is None:
        raise HTTPException(404, "Run not found")
    return run


@router.get("/projects/{project_id}/runs", response_model=list[AgentRun])
def list_runs(project_id: int, session: SessionDep, task_id: int | None = None):
    get_project_or_404(session, project_id)
    query = select(AgentRun).where(AgentRun.project_id == project_id)
    if task_id is not None:
        query = query.where(AgentRun.task_id == task_id)
    return session.exec(query.order_by(AgentRun.id.desc())).all()


@router.get("/projects/{project_id}/skills", response_model=list[SkillInfo])
async def list_skills(project_id: int, session: SessionDep, runs: RunsDep, refresh: bool = False):
    """The skills this project's agent sessions can use (see services/skills.py). Empty without a folder."""
    project = get_project_or_404(session, project_id)
    scratch.prepare_folder(project)
    personal.prepare_folder(project)
    if not project.repo_path or not Path(project.repo_path).is_dir():
        return []
    try:
        return await runs.skills.list(project.repo_path, refresh=refresh)
    except Exception as e:
        log.warning("couldn't list the skills for project %s", project_id, exc_info=True)
        raise HTTPException(502, f"Couldn't ask Claude Code for its skills: {str(e) or type(e).__name__}") from e


@router.post("/projects/{project_id}/runs", response_model=AgentRun, status_code=201)
async def create_run(project_id: int, body: AgentRunCreate, session: SessionDep, runs: RunsDep):
    project = get_project_or_404(session, project_id)
    if not project.repo_path:
        raise HTTPException(400, "Set a local repository folder for this project before running an agent.")
    task = None
    if body.task_id is not None:
        task = session.get(Task, body.task_id)
        if task is None or task.project_id != project_id:
            raise HTTPException(400, "Task does not belong to this project.")
    if not body.prompt.strip() and not body.images:
        raise HTTPException(400, "Prompt is empty.")
    try:
        workspace = workspaces.resolve(project, body.workspace)
    except workspaces.WorkspaceError as e:
        raise HTTPException(400, str(e)) from e
    images = _save_images(body.images)
    if task is not None and task.images:
        # The task's pictures go first, as the run's own copies, so editing the task later
        # doesn't change what this session was sent.
        images = attachments.copy(task.images) + images
    prefs = preferences.load()
    mode = body.permission_mode or project.default_permission_mode or prefs.default_permission_mode
    run = AgentRun.model_validate(
        body,
        update={
            "project_id": project_id,
            "images": images,
            "permission_mode": mode,
            "model": _resolve_model(body.model, project, prefs),
            "workspace": workspace,
        },
    )
    session.add(run)
    session.commit()
    session.refresh(run)
    runs.start(run.id)
    return run


@router.post("/projects/{project_id}/organize", response_model=AgentRun, status_code=201)
async def organize(project_id: int, body: OrganizeRequest, session: SessionDep, runs: RunsDep, response: Response):
    """Start an organizer run for the board or the docs, or return the one already running."""
    project = get_project_or_404(session, project_id)
    purpose = organizer.purpose_for(body.target)
    active = session.exec(
        select(AgentRun)
        .where(
            AgentRun.project_id == project_id,
            AgentRun.purpose == purpose,
            AgentRun.status.in_(list(ACTIVE_RUN_STATUSES)),
        )
        .order_by(AgentRun.id.desc())
    ).first()
    if active is not None:
        response.status_code = 200
        return active
    run = AgentRun(
        project_id=project_id,
        purpose=purpose,
        prompt=organizer.PROMPTS[purpose],
        model=_resolve_model(None, project),
        # Organizer tools are all pre-approved, so this mode never stops to ask; anything else would.
        permission_mode=PermissionMode.default,
    )
    session.add(run)
    session.commit()
    session.refresh(run)
    runs.start(run.id)
    return run


@router.post("/projects/{project_id}/move-out", response_model=AgentRun, status_code=201)
async def start_move_out(project_id: int, body: MoveOutRequest, session: SessionDep, runs: RunsDep):
    """Start a conversation that helps the user move work out of Scratch and into a project (services/move_out.py)."""
    project = get_project_or_404(session, project_id)
    if not project.scratch:
        raise HTTPException(400, "Only work in Scratch can be moved to a project.")
    if sum(i is not None for i in (body.task_id, body.doc_id, body.run_id)) > 1:
        raise HTTPException(400, "Pass one task, doc or session.")
    task = session.get(Task, body.task_id) if body.task_id is not None else None
    doc = session.get(Doc, body.doc_id) if body.doc_id is not None else None
    moving = session.get(AgentRun, body.run_id) if body.run_id is not None else None
    for wanted, item in ((body.task_id, task), (body.doc_id, doc), (body.run_id, moving)):
        if wanted is not None and (item is None or item.project_id != project_id):
            raise HTTPException(404, "That isn't in Scratch.")
    if moving is not None:
        if moving.purpose != RunPurpose.work:
            raise HTTPException(400, "Organizer runs can't be moved.")
        chain = move_out.chain_of(session, moving)
        if move_out.is_active(chain):
            raise HTTPException(409, "Wait for this conversation to finish before moving it.")
        moving = chain[0]
    prefs = preferences.load()
    run = AgentRun(
        project_id=project_id,
        # Not linked to the task: a linked run would put it in progress and then in review.
        prompt=move_out.prompt(project, task, doc, moving),
        model=_resolve_model(None, project, prefs),
        permission_mode=move_out.permission_mode(project.default_permission_mode or prefs.default_permission_mode),
    )
    session.add(run)
    session.commit()
    session.refresh(run)
    runs.start(run.id)
    return run


_FINISHED_TO_REVIEW = [RunStatus.succeeded, RunStatus.failed, RunStatus.limit_hit]  # cancelled: the user stopped it, so they know


def _excerpt(text: str | None, limit: int = 500) -> str | None:
    return text[:limit] if text else None


def _root_of(session: Session, run: AgentRun) -> AgentRun:
    """The first run of the session `run` belongs to (follow-ups point back at the run they continue)."""
    root = run
    for _ in range(1000):  # follow-up chains are short; the bound only guards against a cycle
        parent = session.get(AgentRun, root.parent_run_id) if root.parent_run_id is not None else None
        if parent is None:
            break
        root = parent
    return root


def _session_item(session: Session, runs, run: AgentRun, root: AgentRun) -> SessionAttention:
    """A session for the sidebar: named by its first run's prompt, in the state of its newest run `run`."""
    finished = run.status in _FINISHED_TO_REVIEW
    return SessionAttention(
        project_id=run.project_id,
        root_run_id=root.id,
        run_id=run.id,
        status=run.status,
        title=root.prompt.strip()[:300],
        image_count=len(root.images or []),
        pending_tool=runs.pending_tool(run.id) if run.status == RunStatus.waiting_approval else None,
        result=_excerpt(run.result) if finished else None,
        error=_excerpt(run.error) if finished else None,
        finished_at=run.finished_at,
        last_active_at=run.finished_at or run.started_at or run.created_at,
    )


@router.get("/sessions/attention", response_model=list[SessionAttention])
def sessions_needing_attention(session: SessionDep, runs: RunsDep):
    """Sessions across all projects (organizer runs included) that are running, waiting on the user, or
    finished and unseen.

    Only a session's newest run counts. Waiting sessions come first, then finished ones, then running ones.
    """
    candidates = session.exec(
        select(AgentRun).where(
            or_(
                AgentRun.status.in_(list(ACTIVE_RUN_STATUSES)),
                and_(AgentRun.status.in_(_FINISHED_TO_REVIEW), AgentRun.seen == False),  # noqa: E712
            ),
        )
    ).all()
    if not candidates:
        return []
    followed_up = set(
        session.exec(select(AgentRun.parent_run_id).where(AgentRun.parent_run_id.in_([r.id for r in candidates]))).all()
    )
    out = [_session_item(session, runs, run, _root_of(session, run)) for run in candidates if run.id not in followed_up]
    rank = {RunStatus.waiting_approval: 0, RunStatus.succeeded: 1, RunStatus.failed: 1, RunStatus.limit_hit: 1}
    out.sort(key=lambda a: (rank.get(a.status, 2), -a.run_id))
    return out


# How far back /sessions/recent looks, in runs. Plenty for a handful of sessions, even with long follow-up chains.
_RECENT_RUNS_SCANNED = 400


@router.get("/sessions/recent", response_model=list[SessionAttention])
def recent_sessions(session: SessionDep, runs: RunsDep, limit: int = Query(8, ge=1, le=50)):
    """The conversations the user had last, across all projects: work sessions (not organizer runs), whatever
    their state. Running ones come first, then the rest by when their newest run finished. Only a session's newest
    run counts, so a follow-up moves it up.
    """
    recent = session.exec(
        select(AgentRun).where(AgentRun.purpose == RunPurpose.work).order_by(AgentRun.id.desc()).limit(_RECENT_RUNS_SCANNED)
    ).all()
    newest: dict[int, tuple[AgentRun, AgentRun]] = {}  # root id -> (newest run, root)
    for run in recent:  # newest first, so the first run met of each session is its newest
        root = _root_of(session, run)
        newest.setdefault(root.id, (run, root))
    items = [_session_item(session, runs, run, root) for run, root in newest.values()]
    items.sort(key=lambda a: (a.status in ACTIVE_RUN_STATUSES, a.last_active_at, a.run_id), reverse=True)
    return items[:limit]


@router.post("/runs/{run_id}/seen", response_model=AgentRun)
def mark_run_seen(run_id: int, session: SessionDep):
    """The user has looked at this run. Active runs are left alone, so they still show up when they finish."""
    run = _get_run(session, run_id)
    if run.status not in ACTIVE_RUN_STATUSES and not run.seen:
        run.seen = True
        session.add(run)
        session.commit()
        session.refresh(run)
    return run


@router.get("/runs/{run_id}", response_model=AgentRun)
def get_run(run_id: int, session: SessionDep):
    return _get_run(session, run_id)


@router.post("/runs/{run_id}/summary", response_model=AgentRun)
async def summarize_run(run_id: int, session: SessionDep, runs: RunsDep):
    """Write the plain-language summary of the session ending in this run, if it has none yet.

    Finished work sessions get one in the background; this is for older ones and failed attempts."""
    _get_run(session, run_id)
    try:
        await runs.summarize_session(run_id)
    except LookupError as e:
        raise HTTPException(404, str(e)) from e
    except ValueError as e:
        raise HTTPException(409, str(e)) from e
    except Exception as e:
        raise HTTPException(502, str(e) or "Couldn't write a summary.") from e
    session.expire_all()
    return _get_run(session, run_id)


@router.get("/projects/{project_id}/session-summaries", response_model=SummaryBackfill)
def summary_backfill(project_id: int, session: SessionDep, runs: RunsDep):
    """How many of the project's sessions lack a summary for agents, and how a backfill is going."""
    get_project_or_404(session, project_id)
    return runs.backfill_status(project_id)


@router.post("/projects/{project_id}/session-summaries/backfill", response_model=SummaryBackfill)
async def start_summary_backfill(project_id: int, session: SessionDep, runs: RunsDep):
    """Write the missing summaries in the background, one Claude call per session. The user's button only."""
    get_project_or_404(session, project_id)
    try:
        return runs.start_backfill(project_id)
    except ValueError as e:
        raise HTTPException(409, str(e)) from e


@router.post("/projects/{project_id}/session-summaries/stop", response_model=SummaryBackfill)
async def stop_summary_backfill(project_id: int, session: SessionDep, runs: RunsDep):
    get_project_or_404(session, project_id)
    return runs.stop_backfill(project_id)


@router.get("/runs/{run_id}/events")
def run_events(run_id: int, session: SessionDep):
    _get_run(session, run_id)
    events = session.exec(select(AgentEvent).where(AgentEvent.run_id == run_id).order_by(AgentEvent.seq)).all()
    return [_event_dict(e) for e in events]


@router.get("/edited-files")
def edited_files(session: SessionDep, run_id: list[int] = Query(default=[])):
    """Whether each file the given runs' file tools touched still exists, keyed by path as the agent wrote it.

    The session's "Files changed" panel is built from Edit/Write calls, so it can't see a file the
    agent later deleted with a shell command; this lets it say so. Only paths from these runs' own
    tool calls are checked, so it isn't a way to probe arbitrary paths.
    """
    out: dict[str, bool] = {}
    for rid in run_id[:200]:
        run = _get_run(session, rid)
        project = session.get(Project, run.project_id)
        folder = run.cwd or (project.repo_path if project else None)
        base = Path(folder) if folder else None
        events = session.exec(
            select(AgentEvent).where(AgentEvent.run_id == rid, AgentEvent.kind == "tool_use")
        ).all()
        for e in events:
            payload = json.loads(e.payload)
            key = FILE_TOOLS.get(payload.get("name"))
            path = (payload.get("input") or {}).get(key) if key else None
            if not isinstance(path, str) or not path or path in out:
                continue
            p = Path(path)
            if not p.is_absolute():
                if base is None:
                    continue
                p = base / p
            try:
                out[path] = p.is_file()
            except OSError:
                out[path] = False
    return out


@router.post("/runs/{run_id}/cancel", response_model=AgentRun)
async def cancel_run(run_id: int, session: SessionDep, runs: RunsDep):
    run = _get_run(session, run_id)
    if run.status not in ACTIVE_RUN_STATUSES:
        raise HTTPException(409, f"Run is already {run.status.value}.")
    await runs.cancel(run_id)
    session.refresh(run)
    run.seen = True  # the user stopped it, so there's nothing to come back to
    session.add(run)
    session.commit()
    session.refresh(run)
    return run


@router.post("/runs/{run_id}/follow-up", response_model=AgentRun, status_code=201)
async def follow_up(run_id: int, body: AgentFollowUp, session: SessionDep, runs: RunsDep):
    parent = _get_run(session, run_id)
    if parent.status in ACTIVE_RUN_STATUSES:
        raise HTTPException(409, "Wait for this run to finish before following up.")
    if not parent.session_id:
        raise HTTPException(409, "This run has no session to continue.")
    if not body.prompt.strip() and not body.images:
        raise HTTPException(400, "Message is empty.")
    images = _save_images(body.images)
    run = AgentRun(
        project_id=parent.project_id,
        task_id=parent.task_id,
        parent_run_id=parent.id,
        cwd=parent.cwd,
        workspace=parent.workspace,
        branch=parent.branch,
        base_branch=parent.base_branch,
        purpose=parent.purpose,
        prompt=body.prompt,
        images=images,
        model=body.model.value if body.model else parent.model,
        permission_mode=body.permission_mode or parent.permission_mode,
        max_budget_usd=parent.max_budget_usd,
    )
    session.add(run)
    session.commit()
    session.refresh(run)
    runs.start(run.id)
    return run


@router.post("/runs/{run_id}/messages", response_model=AgentMessageQueued, status_code=202)
async def send_message(run_id: int, body: AgentMessageCreate, session: SessionDep, runs: RunsDep):
    """Send a message to a working run. The agent reads it as soon as it can, without being interrupted."""
    run = _get_run(session, run_id)
    if run.purpose != RunPurpose.work:
        raise HTTPException(409, "Organizer runs don't take messages while they work.")
    if run.status not in ACTIVE_RUN_STATUSES:
        raise HTTPException(409, "This run has finished. Send your message as a follow-up.")
    if not body.prompt.strip() and not body.images:
        raise HTTPException(400, "Message is empty.")
    images = _save_images(body.images)
    message_id = await runs.send_message(run_id, body.prompt, images)
    if message_id is None:
        attachments.delete(images)
        await runs.wait(run_id)  # so that a follow-up sent on seeing this error is accepted
        raise HTTPException(409, "This run is finishing. Send your message as a follow-up.")
    return AgentMessageQueued(message_id=message_id)


@router.get("/attachments/{name}")
def get_attachment(name: str):
    """A pasted image, for the transcript. Names are random, so they can't be guessed."""
    path = attachments.path_for(name)
    if path is None:
        raise HTTPException(404, "Attachment not found")
    return FileResponse(
        path,
        media_type=attachments.media_type_for(name),
        headers={"Cache-Control": "private, max-age=31536000, immutable", "X-Content-Type-Options": "nosniff"},
    )


@router.post("/runs/{run_id}/permission-mode", response_model=AgentRun)
async def set_permission_mode(run_id: int, body: PermissionModeUpdate, session: SessionDep, runs: RunsDep):
    run = _get_run(session, run_id)
    if run.status not in ACTIVE_RUN_STATUSES or not runs.is_running(run_id):
        raise HTTPException(409, "Only an active run's permissions can be changed. Pick a mode for your follow-up instead.")
    await runs.set_permission_mode(run_id, body.permission_mode)
    session.refresh(run)
    return run


@router.post("/runs/{run_id}/approvals/{approval_id}")
async def decide_approval(run_id: int, approval_id: str, body: ApprovalDecision, runs: RunsDep):
    if body.allow and not body.answers and runs.awaits_answers(approval_id):
        raise HTTPException(400, "Answer the question, or dismiss it.")
    if not runs.resolve_approval(run_id, approval_id, body.allow, body.message, body.answers):
        raise HTTPException(404, "No pending approval with that id.")
    return {"ok": True}


@router.websocket("/runs/{run_id}/stream")
async def stream_run(websocket: WebSocket, run_id: int):
    runs = websocket.app.state.runs
    await websocket.accept()
    # Subscribe before reading history so nothing falls in the gap; the client dedupes by seq.
    queue = runs.subscribe(run_id)
    try:
        with Session(get_engine()) as s:
            run = s.get(AgentRun, run_id)
            if run is None:
                await websocket.close(code=4404, reason="Run not found")
                return
            events = s.exec(select(AgentEvent).where(AgentEvent.run_id == run_id).order_by(AgentEvent.seq)).all()
            await websocket.send_json({"type": "run", "run": json.loads(run.model_dump_json())})
            for e in events:
                await websocket.send_json(_event_dict(e))
        while True:
            await websocket.send_json(await queue.get())
    except WebSocketDisconnect:
        pass
    finally:
        runs.unsubscribe(run_id, queue)
