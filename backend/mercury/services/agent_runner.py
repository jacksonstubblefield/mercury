"""Runs Claude coding agents (via the Claude Agent SDK) against a project's repo.

Each run is an asyncio task. Everything the agent does is stored as an
AgentEvent row and pushed to any WebSocket subscribers. Tool calls that need
permission pause the run and surface an approval request in the UI. So does
a question for the user (the AskUserQuestion tool), in every permission mode.

The user can send more messages while a work run is going (``send_message``).
They go straight to the Claude CLI, which takes each one in after the current
tool call, or starts another turn for it if the current one ends first. So one
run can span several turns, each with its own result.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import uuid
import warnings
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Callable

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    PermissionResultAllow,
    PermissionResultDeny,
    RateLimitEvent,
    ResultMessage,
    SystemMessage,
    TextBlock,
    ThinkingBlock,
    ToolPermissionContext,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)
from claude_agent_sdk.types import CanUseToolShadowedWarning
from sqlmodel import Session, func, select

from .. import config
from ..db import get_engine
from ..models import (
    ACTIVE_RUN_STATUSES,
    AgentEvent,
    AgentRun,
    PermissionMode,
    Project,
    ProjectKind,
    RunPurpose,
    RunStatus,
    Task,
    TaskStatus,
    utcnow,
)
from . import attachments, browser_tools, claude_usage, move_out, organizer, personal, preferences, refs, scratch, session_summaries
from .skills import SkillCatalog
from .agent_memory import docs_instructions, memory_hooks, scratch_docs_instructions
from .mercury_tools import MOVE_OUT_TOOLS, ORGANIZER_TASK_TOOLS, SETTINGS_TOOLS, MoveOutRun
from .mercury_tools import PREAPPROVED_TOOL_NAMES as MERCURY_TOOLS
from .mercury_tools import SERVER_NAME as MERCURY_SERVER
from .mercury_tools import build_mercury_server, precheck

log = logging.getLogger(__name__)

MAX_TOOL_RESULT_CHARS = 20_000
# The most the SDK will read as one line from the CLI. Its 1 MB default is too small for the CLI's echo
# of a message with several images (each is some hundreds of KB even after the CLI shrinks it).
MAX_CLI_LINE_BYTES = 64 * 1024 * 1024
# After a turn ends with queued messages still waiting, how long to wait for the CLI to start on them.
NEXT_TURN_TIMEOUT = 30.0
# After writing a session summary fails, how long before another try (so reopening a task doesn't hammer Claude).
SUMMARY_RETRY_SECONDS = 300.0

# Tools that acceptEdits mode auto-approves; used when switching modes mid-run.
EDIT_TOOLS = {"Edit", "MultiEdit", "Write", "NotebookEdit"}

# The CLI's tool for asking the user multiple-choice questions. It reaches can_use_tool even in Full auto,
# and the answers go back inside the tool's input: allowing it unchanged tells the agent nobody answered.
QUESTION_TOOL = "AskUserQuestion"

# Mercury's own task and doc tools (except delete_doc) are pre-approved in every mode
# via allowed_tools, which (intentionally) bypasses can_use_tool for them; don't warn about that.
warnings.filterwarnings("ignore", message=f"can_use_tool will not be invoked for: mcp__{MERCURY_SERVER}__", category=CanUseToolShadowedWarning)

MODE_LABELS = {
    PermissionMode.plan: "Plan only",
    PermissionMode.default: "Ask for everything",
    PermissionMode.acceptEdits: "Auto-edit",
    PermissionMode.bypassPermissions: "Full auto",
}


@dataclass
class _PendingApproval:
    run_id: int
    future: asyncio.Future
    tool_name: str = ""


@dataclass
class _QueuedMessage:
    prompt: str
    images: list[str]
    written: bool = False  # handed to the Claude CLI


@dataclass
class _Inbox:
    """Messages the user sends to a run while it works, until the agent takes them in."""

    queued: dict[str, _QueuedMessage] = field(default_factory=dict)  # message uuid -> message, oldest first
    client: Any = None  # set once the run's own prompt has gone out
    closed: bool = False  # the run is ending, so it takes no more messages
    writing: asyncio.Lock = field(default_factory=asyncio.Lock)  # keeps messages in order

    def payload(self, message_id: str) -> dict:
        message = self.queued[message_id]
        return {"message_id": message_id, "prompt": message.prompt, "images": message.images}


def _truncate(text: str, limit: int = MAX_TOOL_RESULT_CHARS) -> str:
    return text if len(text) <= limit else text[:limit] + f"\n… [truncated {len(text) - limit} chars]"


def _tool_result_text(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(item.get("text", ""))
            elif isinstance(item, dict) and item.get("type") == "image":
                parts.append("[image]")  # keep base64 out of the transcript
            else:
                parts.append(json.dumps(item, default=str))
        return "\n".join(parts)
    return json.dumps(content, default=str)


def serialize_message(message: Any) -> list[tuple[str, dict]]:
    """Turn an Agent SDK message into (kind, payload) events for storage and the UI."""
    events: list[tuple[str, dict]] = []
    if isinstance(message, AssistantMessage):
        parent = message.parent_tool_use_id
        for block in message.content:
            if isinstance(block, TextBlock) and block.text.strip():
                events.append(("text", {"text": block.text, "parent_tool_use_id": parent}))
            elif isinstance(block, ThinkingBlock) and block.thinking.strip():
                events.append(("thinking", {"text": block.thinking, "parent_tool_use_id": parent}))
            elif isinstance(block, ToolUseBlock):
                events.append(
                    ("tool_use", {"id": block.id, "name": block.name, "input": block.input, "parent_tool_use_id": parent})
                )
        if message.error:
            events.append(("error", {"message": str(message.error)}))
    elif isinstance(message, UserMessage):
        if isinstance(message.content, list):
            for block in message.content:
                if isinstance(block, ToolResultBlock):
                    events.append(
                        (
                            "tool_result",
                            {
                                "tool_use_id": block.tool_use_id,
                                "content": _truncate(_tool_result_text(block.content)),
                                "is_error": bool(block.is_error),
                            },
                        )
                    )
    elif isinstance(message, SystemMessage):
        if message.subtype == "init":
            data = message.data or {}
            events.append(
                (
                    "system",
                    {
                        "subtype": "init",
                        "session_id": data.get("session_id"),
                        "model": data.get("model"),
                        "cwd": data.get("cwd"),
                    },
                )
            )
    elif isinstance(message, ResultMessage):
        events.append(
            (
                "result",
                {
                    "subtype": message.subtype,
                    "is_error": message.is_error,
                    "result": message.result,
                    "num_turns": message.num_turns,
                    "duration_ms": message.duration_ms,
                    "total_cost_usd": message.total_cost_usd,
                    "session_id": message.session_id,
                },
            )
        )
    return events


_LIMIT_TEXT = re.compile(r"\bhit your\b.*\blimit\b", re.IGNORECASE)  # "You've hit your 5-hour limit · resets 3:20pm"


def hit_limit(message: Any) -> bool:
    """Whether this SDK message says a Claude usage or rate limit stopped the agent."""
    if isinstance(message, AssistantMessage):
        return message.error == "rate_limit"
    if isinstance(message, RateLimitEvent):
        return message.rate_limit_info.status == "rejected"
    if isinstance(message, ResultMessage):
        return message.is_error and (message.api_error_status == 429 or bool(_LIMIT_TEXT.search(message.result or "")))
    return False


# What the CLI says when its sign-in has run out or is missing: "Failed to authenticate: this login reached
# its time limit and cannot be renewed. Run `claude auth login` ...", or "Not logged in · Please run /login".
_AUTH_TEXT = re.compile(
    r"\bfailed to authenticate\b|\bnot logged in\b|\bclaude auth login\b|\boauth token has expired\b|\binvalid api key\b",
    re.IGNORECASE,
)


def auth_failed(message: Any) -> bool:
    """Whether this SDK message says Claude Code couldn't sign in, so the user has to sign in again."""
    if isinstance(message, AssistantMessage):
        return message.error == "authentication_failed"
    if isinstance(message, ResultMessage):
        return message.is_error and (message.api_error_status == 401 or bool(_AUTH_TEXT.search(message.result or "")))
    return False


def prompt_input(prompt: str, images: list[str], message_id: str | None = None) -> Any:
    """What to pass to ``client.query``: the plain prompt, or a user message dict.

    Images need the dict form. So does a message sent mid-run (``message_id``): the CLI reports that
    uuid back when the agent takes the message in.
    """
    if not images and message_id is None:
        return prompt
    # read now, so a missing file fails the run up front
    content = attachments.content_blocks(prompt, images) if images else prompt
    message = {"type": "user", "message": {"role": "user", "content": content}, "parent_tool_use_id": None}
    if message_id is not None:
        message |= {"uuid": message_id, "origin": {"kind": "human"}}  # from the user, not an automated source

    async def messages():
        yield message

    return messages()


async def _turn(client: Any, start_within: float | None) -> AsyncIterator[Any]:
    """One turn's messages, up to its result. With ``start_within``, none if the turn doesn't start in time."""
    messages = client.receive_response().__aiter__()
    if start_within is not None:
        try:
            yield await asyncio.wait_for(messages.__anext__(), start_within)
        except (asyncio.TimeoutError, StopAsyncIteration):
            return
    async for message in messages:
        yield message


def task_family(task: Task | None) -> tuple[Task | None, list[Task]]:
    """The task's parent and its direct subtasks (board order), for the run's instructions."""
    if task is None or task.id is None:
        return None, []
    with Session(get_engine()) as s:
        parent = s.get(Task, task.parent_id) if task.parent_id else None
        subtasks = s.exec(select(Task).where(Task.parent_id == task.id).order_by(Task.position, Task.id)).all()
        s.expunge_all()
    return parent, list(subtasks)


def build_system_append(
    project: Project,
    task: Task | None,
    parent: Task | None = None,
    subtasks: list[Task] | None = None,
    browser: bool = False,
    cwd: str | None = None,
) -> str:
    """`cwd`: the folder the session runs in, when that isn't the project's (it was moved out of Scratch)."""
    lines = [
        "You are running inside Mercury, the user's project manager and coding workspace.",
        f"Project: {project.name}",
    ]
    if project.scratch:
        lines.append(
            "This is a scratch session: it doesn't belong to any of the user's projects, and may be about anything. "
            f"Your working folder ({project.repo_path}) is a scratch space rather than a project's codebase. All "
            "scratch sessions share it, so don't change or delete files this session didn't create unless the user "
            "asks. The board and docs described below are Scratch's own."
        )
    elif project.kind == ProjectKind.personal:
        lines.append(
            "This is a personal project, not a software project: something in the user's life that they keep track "
            "of here with the board and docs. Most of the work is planning, research, writing and keeping the board "
            f"and docs up to date. Your working folder ({project.repo_path}) is where this project's files live, "
            "not a codebase."
        )
    if cwd and cwd != project.repo_path:
        lines.append(
            "This conversation started in Mercury's Scratch space and was then moved to this project. Your working "
            f"folder is still {cwd}, because a conversation can only be continued from the folder it started in. "
            + (
                f"The project's own files are in {project.repo_path}: work there, with full paths (and git -C)."
                if project.repo_path
                else "The project has no folder of its own yet."
            )
            + " Task and doc ids from before the move have new ones in this project."
        )
    if project.description:
        lines.append(f"Project description: {project.description}")
    if project.github_repo:
        lines.append(f"GitHub repository: {project.github_repo}")
    if task is not None:
        lines.append(f"You are working on task {refs.task_ref(project.key, task.number)}: {task.title}")
        if task.description:
            lines.append(f"Task details:\n{task.description}")
        if parent is not None:
            lines.append(f"It is a subtask of {refs.task_ref(project.key, parent.number)}: {parent.title}")
        if subtasks:
            listed = "\n".join(
                f"- {refs.task_ref(project.key, t.number)} [{t.status.value}]: {t.title}" for t in subtasks
            )
            lines.append(
                f"It has subtasks (list_tasks shows their details; finish or update them as you go):\n{listed}"
            )
        if task.images:
            n = len(task.images)
            lines.append(
                f"The task has {n} picture{'s' if n != 1 else ''} attached (screenshots and the like). A session "
                "started on the task gets them with its first message, before the text; to look at them again, call "
                f"mcp__{MERCURY_SERVER}__view_task_images."
            )
    lines.append(
        f"Tasks and docs have per-project ids: {project.key}-12 is task 12 and {project.key}-D3 is doc 3 of this project. "
        f"When you mention a task or doc in your messages, write its id ({project.key}-12, {project.key}-D3): the user can click it to open it. "
        "You can read and manage this project's tasks on the Mercury board with the "
        f"mcp__{MERCURY_SERVER}__list_tasks, create_task and update_task tools (view_task_images shows a task's pictures). When the user asks you to plan, "
        "break down or record work, create the tasks directly rather than giving them a list to paste. "
        "Keep related work connected: when you break work into parts, or record follow-up work that belongs to an "
        "existing task (such as the one you're working on), create it as a subtask with parent_id; subtasks can "
        "have subtasks. Leave unrelated work top-level. "
        "When you finish a task's work and have verified it, mark it done with update_task."
    )
    if task is not None:
        lines.append(
            f"Task {refs.task_ref(project.key, task.number)} moves to Review automatically when this run succeeds; mark it done yourself "
            "only if the user asked you to, or the work needs no review."
        )
    lines.append(
        "When you finish, end with a short summary of what you changed, what you verified, "
        "and anything the user still needs to do."
    )
    lines.append(
        f"Mercury's app-wide settings (the user's Settings page) can be read with mcp__{MERCURY_SERVER}__get_settings "
        "and changed with update_settings, as far as the user allows. Only change them when the user asks you to. "
        "Mercury's look (the Appearance page) works the same way: read it with get_appearance; at the user's "
        "request, make and switch to new themes with create_theme, change or delete the user's own themes with "
        "update_theme and delete_theme (system themes can't be changed), and switch theme, colors, fonts or "
        "corners with set_appearance."
    )
    if browser:
        lines.append(browser_tools.instructions())
    if project.id is not None:
        docs = scratch_docs_instructions if project.scratch else docs_instructions
        lines.append("\n" + docs(project.id))
    if project.scratch:
        lines.append("\n" + move_out.instructions(f"mcp__{MERCURY_SERVER}__"))
    return "\n".join(lines)


def _organizer_dir():
    path = config.data_dir() / "organizer"
    path.mkdir(parents=True, exist_ok=True)
    return path


class RunManager:
    def __init__(self, client_factory: Callable[[ClaudeAgentOptions], Any] = ClaudeSDKClient):
        self.client_factory = client_factory
        self._tasks: dict[int, asyncio.Task] = {}
        self._clients: dict[int, Any] = {}
        self._subscribers: dict[int, set[asyncio.Queue]] = {}
        self._approvals: dict[str, _PendingApproval] = {}
        self._seq: dict[int, int] = {}
        self._modes: dict[int, PermissionMode] = {}  # live permission mode of active runs
        self._inboxes: dict[int, _Inbox] = {}
        self._move_later: dict[int, int] = {}  # run id -> project its conversation moves to when the run ends
        self._background: set[asyncio.Task] = set()  # work that outlives the run that started it
        self._summaries: dict[int, asyncio.Future] = {}  # run id -> session summary being written
        self._summary_failed: dict[int, float] = {}  # run id -> when writing its summary last failed
        self.skills = SkillCatalog(client_factory)  # what the user can pick in the message box

    # ------------------------------------------------------------------ lifecycle

    def recover_orphans(self) -> None:
        """Runs left active by a previous process can't continue; mark them failed."""
        with Session(get_engine()) as s:
            runs = s.exec(select(AgentRun).where(AgentRun.status.in_(list(ACTIVE_RUN_STATUSES)))).all()
            for run in runs:
                run.status = RunStatus.failed
                run.error = "Mercury was closed while this run was active."
                run.finished_at = utcnow()
                s.add(run)
            s.commit()

    def start(self, run_id: int) -> None:
        self._inboxes[run_id] = _Inbox()  # now, so messages can be queued while the run is still starting
        self._tasks[run_id] = asyncio.create_task(self._execute(run_id), name=f"agent-run-{run_id}")

    def pending_tool(self, run_id: int) -> str | None:
        """The tool a run is waiting for the user to approve, if any."""
        return next((p.tool_name for p in self._approvals.values() if p.run_id == run_id), None)

    def is_running(self, run_id: int) -> bool:
        task = self._tasks.get(run_id)
        return task is not None and not task.done()

    async def cancel(self, run_id: int) -> bool:
        task = self._tasks.get(run_id)
        if task is None or task.done():
            return False
        inbox = self._inboxes.get(run_id)
        queued = bool(inbox and inbox.queued)
        if inbox is not None:
            inbox.closed = True
        client = self._clients.get(run_id)
        if client is not None:
            await self._interrupt(run_id, client, withdraw_queued=queued)
        task.cancel()
        return True

    async def wait(self, run_id: int, timeout: float = 10) -> None:
        """Wait (a while) for a run that's ending to be recorded as finished."""
        task = self._tasks.get(run_id)
        if task is not None and not task.done():
            await asyncio.wait([task], timeout=timeout)

    @staticmethod
    async def _interrupt(run_id: int, client: Any, withdraw_queued: bool) -> None:
        """Stop the current turn. ``withdraw_queued`` also drops messages the CLI still holds, which it
        would otherwise start on next."""
        # The SDK has no public call that withdraws queued messages (checked in 0.2.188).
        control = getattr(client, "_query", None) if withdraw_queued else None
        try:
            if control is not None:
                request = control._send_control_request({"subtype": "interrupt", "cancel_queued": True})
            else:
                request = client.interrupt()
            await asyncio.wait_for(request, timeout=5)
        except Exception:  # best-effort; ending the run is what counts
            log.debug("interrupt failed for run %s", run_id, exc_info=True)

    async def shutdown(self) -> None:
        for run_id in list(self._tasks):
            await self.cancel(run_id)
        pending = [t for t in self._tasks.values() if not t.done()]
        if pending:
            await asyncio.wait(pending, timeout=10)

    # ------------------------------------------------------------------ messages sent mid-run

    async def send_message(self, run_id: int, prompt: str, images: list[str]) -> str | None:
        """Queue a message for a working run; returns its id, or None if the run takes no more messages.

        A "queued_message" event records it now, and a "user_message" event with the same id marks where
        the agent took it in. One without the other, on a finished run, was never read.
        """
        inbox = self._inboxes.get(run_id)
        if inbox is None or inbox.closed:
            return None
        message_id = str(uuid.uuid4())
        inbox.queued[message_id] = _QueuedMessage(prompt, images)
        self._emit(run_id, "queued_message", inbox.payload(message_id))
        await self._write_queued(run_id, inbox)
        return message_id

    async def _write_queued(self, run_id: int, inbox: _Inbox) -> None:
        """Hand the CLI the queued messages it doesn't have yet, oldest first."""
        async with inbox.writing:
            if inbox.client is None:
                return  # the run sends them once it's under way
            for message_id, message in list(inbox.queued.items()):
                if inbox.closed:
                    return
                if message.written:
                    continue
                try:
                    await inbox.client.query(prompt_input(message.prompt, message.images, message_id))
                except Exception:  # the connection is going down; the message stays unread
                    log.warning("couldn't send a queued message to run %s", run_id, exc_info=True)
                    return
                message.written = True

    def _take_in(self, run_id: int, inbox: _Inbox, message_ids: list[str | None]) -> None:
        """Record that the agent has read these messages (ids that aren't queued messages are ignored)."""
        for message_id in message_ids:
            if message_id in inbox.queued:
                self._emit(run_id, "user_message", inbox.payload(message_id))
                del inbox.queued[message_id]

    # ------------------------------------------------------------------ approvals

    def resolve_approval(
        self, run_id: int, approval_id: str, allow: bool, message: str = "", answers: dict[str, str] | None = None
    ) -> bool:
        """Settle a pending approval. ``answers`` (question text -> answer) is how a question is allowed."""
        pending = self._approvals.get(approval_id)
        if pending is None or pending.run_id != run_id or pending.future.done():
            return False
        pending.future.set_result((allow, message, answers))
        return True

    def awaits_answers(self, approval_id: str) -> bool:
        pending = self._approvals.get(approval_id)
        return pending is not None and pending.tool_name == QUESTION_TOOL

    def pending_approvals(self, run_id: int) -> list[str]:
        return [aid for aid, p in self._approvals.items() if p.run_id == run_id and not p.future.done()]

    async def set_permission_mode(self, run_id: int, mode: PermissionMode) -> None:
        """Switch an active run's permission mode, and resolve approvals the new mode wouldn't ask for."""
        self._modes[run_id] = mode
        client = self._clients.get(run_id)
        if client is not None and hasattr(client, "set_permission_mode"):
            try:
                await client.set_permission_mode(mode.value)
            except Exception:  # Mercury still enforces the mode in can_use_tool below
                log.warning("set_permission_mode failed for run %s", run_id, exc_info=True)
        self._update_run(run_id, permission_mode=mode)
        self._emit(run_id, "status", {"message": f"Permissions switched to {MODE_LABELS[mode]}."})
        for pending in list(self._approvals.values()):
            if pending.run_id == run_id and not pending.future.done() and self._auto_allowed(mode, pending.tool_name):
                pending.future.set_result((True, "", None))

    @staticmethod
    def _auto_allowed(mode: PermissionMode, tool_name: str) -> bool:
        if tool_name == QUESTION_TOOL:
            return False  # only the user can answer, whatever the mode
        if tool_name in MERCURY_TOOLS:
            return True
        if mode == PermissionMode.acceptEdits and tool_name in browser_tools.AUTO_TOOLS:
            return True  # looking and clicking around in the browser; JS, uploads and the like still ask
        return mode == PermissionMode.bypassPermissions or (mode == PermissionMode.acceptEdits and tool_name in EDIT_TOOLS)

    # ------------------------------------------------------------------ pub/sub

    def subscribe(self, run_id: int) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue()
        self._subscribers.setdefault(run_id, set()).add(q)
        return q

    def unsubscribe(self, run_id: int, q: asyncio.Queue) -> None:
        subs = self._subscribers.get(run_id)
        if subs:
            subs.discard(q)
            if not subs:
                self._subscribers.pop(run_id, None)

    def _publish(self, run_id: int, message: dict) -> None:
        for q in list(self._subscribers.get(run_id, ())):
            q.put_nowait(message)

    def _emit(self, run_id: int, kind: str, payload: dict) -> None:
        if run_id not in self._seq:
            with Session(get_engine()) as s:
                current = s.exec(select(func.max(AgentEvent.seq)).where(AgentEvent.run_id == run_id)).one()
            self._seq[run_id] = current if current is not None else -1
        self._seq[run_id] += 1
        seq = self._seq[run_id]
        with Session(get_engine()) as s:
            event = AgentEvent(run_id=run_id, seq=seq, kind=kind, payload=json.dumps(payload, default=str))
            s.add(event)
            s.commit()
            created = event.created_at
        self._publish(
            run_id, {"type": "event", "seq": seq, "kind": kind, "payload": payload, "created_at": created.isoformat()}
        )

    def _update_run(self, run_id: int, **fields: Any) -> AgentRun:
        with Session(get_engine()) as s:
            run = s.get(AgentRun, run_id)
            assert run is not None
            for key, value in fields.items():
                setattr(run, key, value)
            s.add(run)
            s.commit()
            s.refresh(run)
            self._publish(run_id, {"type": "run", "run": json.loads(run.model_dump_json())})
            return run

    def _set_task_status(self, task_id: int | None, status: TaskStatus, only_from: set[TaskStatus]) -> None:
        if task_id is None:
            return
        with Session(get_engine()) as s:
            task = s.get(Task, task_id)
            if task is not None and task.status in only_from:
                task.status = status
                task.updated_at = utcnow()
                s.add(task)
                s.commit()

    @staticmethod
    def _session_cost_before(run: AgentRun, session_id: str | None) -> float:
        """The session's running total as of the nearest earlier run in this chain that recorded one.

        Runs that were cancelled or crashed record no total; their spend lands on the next run."""
        parent_id = run.parent_run_id
        with Session(get_engine()) as s:
            while parent_id is not None:
                parent = s.get(AgentRun, parent_id)
                if parent is None:
                    break
                if parent.session_cost_usd is not None and parent.session_id == session_id:
                    return parent.session_cost_usd
                parent_id = parent.parent_run_id
        return 0.0

    def _refresh_usage(self) -> None:
        """A session just used some of the plan: get a new reading, without holding anything up."""

        async def refresh() -> None:
            try:
                await asyncio.to_thread(claude_usage.get_usage, refresh=True)
            except Exception:  # only the usage gauge depends on it
                log.warning("couldn't refresh Claude usage", exc_info=True)

        task = asyncio.create_task(refresh())
        self._background.add(task)  # the event loop alone doesn't keep a task alive
        task.add_done_callback(self._background.discard)

    # ------------------------------------------------------------------ session summaries

    async def summarize_session(self, run_id: int) -> str:
        """The plain-language summary of the session ending in this run, written once and stored on the run.

        Raises LookupError for an unknown run, ValueError when it can't have one (see
        session_summaries.can_summarize, or summaries are off), RuntimeError when writing it failed.
        """
        pending = self._summaries.get(run_id)
        if pending is None:
            pending = asyncio.ensure_future(self._write_summary(run_id))
            self._summaries[run_id] = pending
            pending.add_done_callback(lambda _: self._summaries.pop(run_id, None))
        return await asyncio.shield(pending)  # a caller giving up doesn't stop it for the others

    async def _write_summary(self, run_id: int) -> str:
        with Session(get_engine()) as s:
            run = s.get(AgentRun, run_id)
            if run is None:
                raise LookupError("Run not found")
            if run.summary:
                return run.summary
            if not config.session_summaries_enabled():
                raise ValueError("Session summaries are turned off.")
            if not session_summaries.can_summarize(run):
                raise ValueError("Only finished task sessions with a wrap-up get a summary.")
            failed_at = self._summary_failed.get(run_id)
            if failed_at is not None and time.monotonic() - failed_at < SUMMARY_RETRY_SECONDS:
                raise RuntimeError("Writing this session's summary failed a moment ago; try again later.")
            prompt = session_summaries.build_prompt(s.get(Task, run.task_id), session_summaries.session_runs(s, run))
        try:
            summary = await session_summaries.generate(prompt, self.client_factory)
        except Exception:
            self._summary_failed[run_id] = time.monotonic()
            raise
        self._summary_failed.pop(run_id, None)
        self._update_run(run_id, summary=summary)
        return summary

    def _summarize_later(self, run_id: int) -> None:
        """Write a finished task session's summary in the background, so it's there when the user looks."""
        if not config.session_summaries_enabled():
            return

        async def write() -> None:
            try:
                await self.summarize_session(run_id)
            except ValueError:
                pass  # not a task session, or no wrap-up to summarize
            except Exception:  # the task card falls back to the start of the wrap-up
                log.warning("couldn't summarize the session ending in run %s", run_id, exc_info=True)

        task = asyncio.create_task(write())
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    # ------------------------------------------------------------------ execution

    def _build_options(self, run: AgentRun, project: Project, task: Task | None, resume: str | None) -> ClaudeAgentOptions:
        async def can_use_tool(tool_name: str, tool_input: dict, _ctx: ToolPermissionContext):
            # Don't ask the user to approve a call that would fail anyway (e.g. settings agents may not change).
            problem = precheck(tool_name, tool_input, run.id)
            if problem:
                return PermissionResultDeny(message=problem)
            # Honour a mode switched mid-run even if the CLI still asks.
            if self._auto_allowed(self._modes.get(run.id, run.permission_mode), tool_name):
                return PermissionResultAllow()
            approval_id = uuid.uuid4().hex
            future: asyncio.Future = asyncio.get_running_loop().create_future()
            self._approvals[approval_id] = _PendingApproval(run.id, future, tool_name)
            self._emit(run.id, "approval_request", {"approval_id": approval_id, "tool_name": tool_name, "input": tool_input})
            self._update_run(run.id, status=RunStatus.waiting_approval)
            try:
                allow, message, answers = await future
            finally:
                self._approvals.pop(approval_id, None)
            decision = {"approval_id": approval_id, "tool_name": tool_name, "allow": allow, "message": message}
            if answers:
                decision["answers"] = answers
            self._emit(run.id, "approval_decision", decision)
            self._update_run(run.id, status=RunStatus.running)
            if allow:
                return PermissionResultAllow(updated_input={**tool_input, "answers": answers} if answers else None)
            denied = "The user denied this action in Mercury."
            if tool_name == QUESTION_TOOL:
                denied = "The user dismissed the question in Mercury without answering it."
            return PermissionResultDeny(message=message or denied)

        options: dict[str, Any] = {}
        if run.purpose == RunPurpose.work:
            # The CLI echoes each message as the agent takes it in, which places queued ones in the transcript.
            options["extra_args"] = {"replay-user-messages": None}
            options["max_buffer_size"] = MAX_CLI_LINE_BYTES
        organize_board = run.purpose == RunPurpose.organize_board
        mercury_tools = MERCURY_TOOLS if organize_board else MERCURY_TOOLS - ORGANIZER_TASK_TOOLS
        if run.purpose != RunPurpose.work:
            mercury_tools -= SETTINGS_TOOLS  # organizers tidy the board or docs, nothing else
        move_out_run = None
        if project.scratch and run.purpose == RunPurpose.work:
            move_out_run = MoveOutRun(run.id, lambda target_id: self._move_later.__setitem__(run.id, target_id))
        else:
            mercury_tools -= MOVE_OUT_TOOLS
        mcp_servers: dict[str, Any] = {
            MERCURY_SERVER: build_mercury_server(
                project.id,
                organize_board=organize_board,
                settings=run.purpose == RunPurpose.work,
                move_out_run=move_out_run,
            )
        }
        if run.purpose == RunPurpose.work:
            cwd: str = run.cwd or project.repo_path  # type: ignore[assignment]  (checked in _execute)
            if run.cwd and project.repo_path and run.cwd != project.repo_path:
                options["add_dirs"] = [project.repo_path]
            browser = preferences.load().agent_browser
            if browser and not browser_tools.available():
                log.warning("the agent browser is on but npx isn't on PATH, so run %s gets no browser", run.id)
                browser = False
            if browser:
                mcp_servers[browser_tools.SERVER_NAME] = browser_tools.server_config()
            append = build_system_append(project, task, *task_family(task), browser=browser, cwd=run.cwd)
            system_prompt: Any = {"type": "preset", "preset": "claude_code", "append": append}
            allowed = sorted(mercury_tools)
        else:
            # Organizer runs only read the repo (if any); without one they need just an empty folder to run in.
            cwd = project.repo_path or str(_organizer_dir())
            system_prompt = organizer.system_prompt(project, run.purpose)
            read_only = organizer.builtin_tools(project)
            options["tools"] = read_only
            options["disallowed_tools"] = organizer.disallowed_tools(run.purpose)
            allowed = sorted(mercury_tools | set(read_only))  # nothing asks, so the run never waits on the user

        return ClaudeAgentOptions(
            cwd=cwd,
            model=run.model or config.DEFAULT_AGENT_MODEL,
            permission_mode=run.permission_mode.value,
            system_prompt=system_prompt,
            resume=resume,
            max_budget_usd=run.max_budget_usd,
            can_use_tool=can_use_tool,
            mcp_servers=mcp_servers,
            allowed_tools=allowed,
            hooks=memory_hooks(),  # Claude Code memory is read-only in Mercury runs
            **options,
        )

    async def _execute(self, run_id: int) -> None:
        with Session(get_engine()) as s:
            run = s.get(AgentRun, run_id)
            assert run is not None
            project = s.get(Project, run.project_id)
            task = s.get(Task, run.task_id) if run.task_id else None
            parent = s.get(AgentRun, run.parent_run_id) if run.parent_run_id else None
            s.expunge_all()

        self._modes[run_id] = run.permission_mode
        resume = parent.session_id if parent else None
        self._update_run(run_id, status=RunStatus.running, started_at=utcnow())
        self._set_task_status(run.task_id, TaskStatus.in_progress, {TaskStatus.backlog, TaskStatus.todo})
        inbox = self._inboxes.setdefault(run_id, _Inbox())

        try:
            if not project:
                raise RuntimeError("This project no longer exists.")
            if run.purpose == RunPurpose.work and not (run.cwd or project.repo_path):
                raise RuntimeError("This project has no local repository folder. Set one in project settings.")
            scratch.prepare_folder(project)
            personal.prepare_folder(project)
            scratch.prepare_cwd(run.cwd)
            if run.model == "codex-default" or (run.model or "").startswith("gpt-"):
                if run.purpose != RunPurpose.work:
                    raise RuntimeError("The Codex prototype currently supports work sessions only.")
                final = await self._execute_codex(run, project, task, parent, inbox)
                self._update_run(run_id, finished_at=utcnow(), **final)
                if final["status"] == RunStatus.succeeded:
                    self._set_task_status(run.task_id, TaskStatus.review, {TaskStatus.in_progress})
                return
            options = self._build_options(run, project, task, resume)
            client = self.client_factory(options)
            self._clients[run_id] = client
            async with client:
                await client.query(prompt_input(run.prompt, run.images))
                inbox.client = client
                await self._write_queued(run_id, inbox)
                final = await self._receive(run, client, inbox)
            self._update_run(run_id, finished_at=utcnow(), **final)
            if final["status"] == RunStatus.succeeded:
                self._set_task_status(run.task_id, TaskStatus.review, {TaskStatus.in_progress})
                self._refresh_usage()
                self._summarize_later(run_id)
            elif final["status"] == RunStatus.limit_hit:
                self._refresh_usage()  # so the usage gauge shows the limit
        except asyncio.CancelledError:
            self._emit(run_id, "status", {"message": "Run cancelled."})
            self._update_run(run_id, status=RunStatus.cancelled, finished_at=utcnow())
        except Exception as exc:  # surface any failure on the run instead of crashing the server
            log.exception("agent run %s failed", run_id)
            self._emit(run_id, "error", {"message": str(exc)})
            self._update_run(run_id, status=RunStatus.failed, error=str(exc), finished_at=utcnow())
        finally:
            self._clients.pop(run_id, None)
            self._seq.pop(run_id, None)
            self._modes.pop(run_id, None)
            inbox.closed = True
            self._inboxes.pop(run_id, None)
            for aid in self.pending_approvals(run_id):
                self._approvals.pop(aid, None)
            self._follow_move(run_id)

    async def _execute_codex(
        self, run: AgentRun, project: Project, task: Task | None, parent: AgentRun | None, inbox: _Inbox
    ) -> dict[str, Any]:
        """Small Codex runtime slice: local repo work, streamed transcript, and resumable follow-ups."""
        from openai_codex import ApprovalMode, AsyncCodex, LocalImageInput, Sandbox, TextInput

        cwd = run.cwd or project.repo_path
        if not cwd:
            raise RuntimeError("This project has no local repository folder.")
        sandbox = Sandbox.read_only if run.permission_mode == PermissionMode.plan else Sandbox.workspace_write
        codex_model = None if run.model == "codex-default" else run.model
        instructions = (
            "You are a coding agent running inside Mercury. Work only in the supplied project directory. "
            "Use the available Codex file and command tools to complete the user's request. Mercury-specific "
            "task, document, settings, browser, and approval tools are not connected in this prototype. "
            "When finished, summarize the files changed and checks you ran.\n"
            f"Project: {project.name}\n{project.description}"
        )
        if task is not None:
            instructions += f"\nAssigned task: {task.title}\n{task.description}"
        prompt = run.prompt

        final_text = ""
        num_turns = 0
        session_id = parent.session_id if parent else None
        self._emit(run.id, "status", {"message": "Starting OpenAI Codex…"})
        self._emit(
            run.id,
            "status",
            {"message": "Codex sandbox: Plan is read-only; other permission modes allow writes inside the workspace."},
        )
        async with AsyncCodex() as codex:
            if session_id:
                thread = await codex.thread_resume(
                    session_id, cwd=cwd, model=codex_model, sandbox=sandbox, approval_mode=ApprovalMode.auto_review
                )
            else:
                thread = await codex.thread_start(
                    cwd=cwd,
                    model=codex_model,
                    sandbox=sandbox,
                    approval_mode=ApprovalMode.auto_review,
                    developer_instructions=instructions,
                    thread_source="mercury",
                )
            session_id = thread.id
            self._update_run(run.id, session_id=session_id)

            next_prompt = prompt
            next_images = run.images
            while True:
                turn_input: Any = next_prompt
                if next_images:
                    image_inputs = []
                    for name in next_images:
                        path = attachments.path_for(name)
                        if path is None:
                            raise RuntimeError(f"Attached image {name} is missing.")
                        image_inputs.append(LocalImageInput(str(path)))
                    turn_input = [*([TextInput(next_prompt)] if next_prompt else []), *image_inputs]
                turn = await thread.turn(turn_input, cwd=cwd, model=codex_model, sandbox=sandbox)
                turn_result = None
                async for notification in turn.stream():
                    method = notification.method
                    payload = notification.payload
                    if method == "item/agentMessage/delta":
                        delta = getattr(payload, "delta", "")
                        if delta:
                            final_text += delta
                            self._emit(run.id, "text", {"text": delta, "parent_tool_use_id": None})
                    elif method in {"item/started", "item/completed"}:
                        item = getattr(payload, "item", None)
                        if item is None:
                            continue
                        data = item.model_dump(mode="json", by_alias=True)
                        item_type = data.get("type", "")
                        item_id = data.get("id", "")
                        if item_type == "commandExecution":
                            if method == "item/started":
                                self._emit(run.id, "tool_use", {"id": item_id, "name": "Bash", "input": {"command": data.get("command", ""), "cwd": data.get("cwd", cwd)}})
                            else:
                                self._emit(run.id, "tool_result", {"tool_use_id": item_id, "content": _truncate(data.get("aggregatedOutput") or ""), "is_error": data.get("exitCode") not in (None, 0)})
                        elif item_type == "fileChange":
                            if method == "item/started":
                                self._emit(run.id, "tool_use", {"id": item_id, "name": "FileChange", "input": {"changes": data.get("changes", [])}})
                            else:
                                self._emit(run.id, "tool_result", {"tool_use_id": item_id, "content": data.get("status", "completed"), "is_error": data.get("status") == "failed"})
                        elif item_type == "mcpToolCall":
                            if method == "item/started":
                                self._emit(run.id, "tool_use", {"id": item_id, "name": data.get("tool", "MCP tool"), "input": data.get("arguments", {})})
                            else:
                                self._emit(run.id, "tool_result", {"tool_use_id": item_id, "content": _truncate(str(data.get("result", ""))), "is_error": data.get("status") == "failed"})
                    elif method == "turn/completed":
                        turn_result = payload.turn
                num_turns += 1
                if turn_result is None:
                    raise RuntimeError("Codex ended the stream without a turn completion event.")
                status = getattr(turn_result.status, "value", turn_result.status)
                if status != "completed":
                    detail = getattr(getattr(turn_result, "error", None), "message", None)
                    raise RuntimeError(detail or f"Codex turn ended with status: {status}")

                # Messages arriving during a Codex turn become the next turn on the same thread.
                queued = list(inbox.queued.items())
                if not queued:
                    break
                message_id, message = queued[0]
                self._emit(run.id, "user_message", inbox.payload(message_id))
                del inbox.queued[message_id]
                next_prompt = message.prompt
                next_images = message.images

        self._emit(run.id, "result", {"subtype": "success", "is_error": False, "result": final_text, "num_turns": num_turns, "session_id": session_id})
        return {"status": RunStatus.succeeded, "result": final_text, "session_id": session_id, "num_turns": num_turns}

    def _follow_move(self, run_id: int) -> None:
        """A scratch conversation that moved its work to a project, itself included, goes there once it's done."""
        target_id = self._move_later.pop(run_id, None)
        if target_id is None:
            return
        try:
            with Session(get_engine()) as s:
                moved = move_out.move_own(s, run_id, target_id)
            if moved:
                self._update_run(run_id)  # tell whoever is watching where it went
        except Exception:  # it stays in Scratch, where the user can move it again
            log.exception("couldn't move the conversation ending in run %s", run_id)

    async def _receive(self, run: AgentRun, client: Any, inbox: _Inbox) -> dict[str, Any]:
        """Record the agent's turns until it has answered everything it was sent.

        Returns the fields that finish the run. Closes the inbox.
        """
        final: dict[str, Any] = {}
        cost: float | None = None  # this run's share, over all its turns
        session_total: float | None = None  # the session's running total, as of the latest turn
        num_turns = 0
        initialised = False
        start_within: float | None = None  # the first turn may take as long as it likes to start

        while True:
            result: ResultMessage | None = None
            heard = False
            limited = False
            signed_out = False
            async for message in _turn(client, start_within):
                heard = True
                limited = limited or hit_limit(message)
                signed_out = signed_out or auth_failed(message)
                turn_cost = None
                if isinstance(message, UserMessage):
                    self._take_in(run.id, inbox, [message.uuid])
                elif isinstance(message, ResultMessage):
                    result = message
                    self._take_in(run.id, inbox, list(message.user_message_uuids or []))
                    if message.total_cost_usd is not None:
                        # total_cost_usd is the resumed session's running total, not this turn's.
                        before = session_total
                        if before is None:
                            before = self._session_cost_before(run, message.session_id)
                        turn_cost = max(0.0, message.total_cost_usd - before)
                        cost = (cost or 0.0) + turn_cost
                        session_total = message.total_cost_usd
                for kind, payload in serialize_message(message):
                    if kind == "system":
                        if initialised:
                            continue  # the CLI re-announces the session at the start of every turn
                        initialised = True
                    elif kind == "result":
                        payload["cost_usd"] = turn_cost
                        payload["limit_hit"] = bool(message.is_error and limited)
                        payload["auth_failed"] = bool(message.is_error and signed_out)  # the UI offers to sign in
                    self._emit(run.id, kind, payload)
                    if kind == "system" and payload.get("session_id"):
                        self._update_run(run.id, session_id=payload["session_id"])

            if result is None:
                if heard or not final:
                    final |= {"status": RunStatus.failed, "error": "The agent ended without a result."}
                break  # else the CLI never started on what was still queued; the last turn's outcome stands
            num_turns += result.num_turns
            progress = {
                "result": result.result,
                "cost_usd": cost,
                "session_cost_usd": session_total,
                "num_turns": num_turns,
                "session_id": result.session_id,
            }
            if not result.is_error:
                status = RunStatus.succeeded
            else:
                status = RunStatus.limit_hit if limited else RunStatus.failed
            final = {"status": status, **progress}
            if result.is_error:
                final["error"] = result.result or result.subtype
            if result.is_error or not inbox.queued:
                break
            self._update_run(run.id, **progress)  # kept even if the user stops the next turn
            start_within = NEXT_TURN_TIMEOUT

        withdraw = bool(inbox.queued) and not inbox.closed  # a Stop has already withdrawn them
        inbox.closed = True
        if withdraw:
            await self._interrupt(run.id, client, withdraw_queued=True)
        return final
