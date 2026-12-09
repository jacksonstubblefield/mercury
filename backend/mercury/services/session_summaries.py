"""Plain-language summaries of agent sessions, shown on the task they worked on.

An agent's own wrap-up is written for someone reviewing the work: file names, tests, details. The task
card needs one or two sentences a person can take in at a glance, so a single tool-less Claude call
rewrites the session's wrap-ups into that. The summary is stored on the session's newest run
(AgentRun.summary) and covers the whole session up to it; RunManager.summarize_session writes it.
"""

from __future__ import annotations

from typing import Any, Callable

from claude_agent_sdk import AssistantMessage, ClaudeAgentOptions, ResultMessage, TextBlock
from sqlmodel import Session

from .. import config
from ..models import AgentRun, RunPurpose, RunStatus, Task

MAX_PROMPT_CHARS = 2_000  # per message from the person
MAX_RESULT_CHARS = 8_000  # per wrap-up
MAX_INPUT_CHARS = 40_000
MAX_SUMMARY_CHARS = 400

SYSTEM_PROMPT = """You write the short status line shown on a task card for a session in which a Claude \
coding agent worked on the task. The reader owns the task and is glancing at the card to see where things \
stand. Reply with only the summary: plain text, no Markdown, no preamble, one or two short sentences, at \
most 180 characters.

- Lead with the outcome in plain words: what now works, what was fixed, found or decided. Write in the past \
tense without a subject ("Added...", "Found..."). Never write "the agent", "Claude" or "I".
- If something is left for the reader (a decision, a manual step, a restart, uncommitted work, a failing \
check), end with it in a few words. Otherwise don't mention next steps.
- Say it the way you'd tell a colleague, not a changelog: no file or function names, no test counts or \
"tests pass", no task ids, unless the outcome is only about them.
- Use only what the input says. Don't invent results or praise the work.

Examples of the style:
Split the game data from the memory offsets and cleaned up stale comments. Still needs committing.
Session usage now shows as a ring in the top bar. Restart Mercury to see it.
Found the crash comes from an expired login, not the sync code. Nothing changed yet."""


def can_summarize(run: AgentRun) -> bool:
    """Only finished work sessions on a task, with a wrap-up to go on, get a summary."""
    return (
        run.purpose == RunPurpose.work
        and run.task_id is not None
        and run.status == RunStatus.succeeded
        and bool((run.result or "").strip())
    )


def session_runs(session: Session, run: AgentRun) -> list[AgentRun]:
    """The session up to and including this run, oldest first."""
    chain = [run]
    seen = {run.id}
    while chain[0].parent_run_id is not None and chain[0].parent_run_id not in seen:
        parent = session.get(AgentRun, chain[0].parent_run_id)
        if parent is None:
            break
        seen.add(parent.id)
        chain.insert(0, parent)
    return chain


def _clip(text: str, limit: int) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[:limit] + "\n[cut short]"


def build_prompt(task: Task | None, runs: list[AgentRun]) -> str:
    parts = []
    if task is not None:
        parts.append(f"Task: {task.title}")
    for i, run in enumerate(runs, 1):
        said = run.prompt.strip() or "[only pictures]"
        lines = [f"Message {i} from the person:\n{_clip(said, MAX_PROMPT_CHARS)}"]
        if run.result and run.result.strip():
            lines.append(f"The agent's wrap-up:\n{_clip(run.result, MAX_RESULT_CHARS)}")
        elif run.status == RunStatus.limit_hit:
            lines.append(f"The agent stopped at a Claude usage limit: {_clip(run.error or 'no reason given', 500)}")
        elif run.status == RunStatus.failed:
            lines.append(f"The agent failed: {_clip(run.error or 'no reason given', 500)}")
        else:
            lines.append("The agent was stopped before it wrapped up.")
        parts.append("\n\n".join(lines))
    text = "\n\n---\n\n".join(parts)
    if len(text) > MAX_INPUT_CHARS:
        text = "[earlier messages cut]\n" + text[-MAX_INPUT_CHARS:]  # the latest outcome matters most
    return text + "\n\nWrite the status line for where this task stands after the session."


async def generate(prompt: str, client_factory: Callable[[ClaudeAgentOptions], Any]) -> str:
    options = ClaudeAgentOptions(
        model=config.SESSION_SUMMARY_MODEL,
        system_prompt=SYSTEM_PROMPT,
        tools=[],
        max_turns=1,
        setting_sources=[],  # no settings, hooks, CLAUDE.md or memory
        strict_mcp_config=True,
    )
    texts: list[str] = []
    result: str | None = None
    async with client_factory(options) as client:
        await client.query(prompt)
        async for message in client.receive_response():
            if isinstance(message, AssistantMessage):
                texts.extend(b.text for b in message.content if isinstance(b, TextBlock))
            elif isinstance(message, ResultMessage):
                if message.is_error:
                    raise RuntimeError(message.result or f"Claude couldn't write a summary ({message.subtype}).")
                result = message.result
    summary = " ".join((result or "\n".join(texts)).split()).strip("\"' ")
    if not summary:
        raise RuntimeError("Claude returned an empty summary.")
    return summary[:MAX_SUMMARY_CHARS]
