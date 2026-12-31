"""Short summaries of agent sessions: a status line for the user, and an index entry for later agents.

An agent's own wrap-up is written for someone reviewing the work: file names, tests, details. A single
tool-less Claude call rewrites the session's wrap-ups into two things:

- the card line (AgentRun.summary): one or two sentences a person takes in at a glance, shown on the task;
- the agent entry (AgentRun.agent_summary): Did / Decided / Didn't work / Left lines that later agents find
  with the search_sessions tool (services/session_index.py), so they learn what was done or tried before
  without reading the transcript.

Both are stored on the session's newest run and cover the whole session up to it;
RunManager.summarize_session writes them. Sessions from before agent entries existed get theirs when the user
asks for it per project (missing_runs, RunManager.backfill_summaries), since each one costs a call.
"""

from __future__ import annotations

import re
from typing import Any, Callable

from claude_agent_sdk import AssistantMessage, ClaudeAgentOptions, ResultMessage, TextBlock
from sqlmodel import Session

from .. import config
from ..models import AgentRun, RunPurpose, RunStatus, Task

MAX_PROMPT_CHARS = 2_000  # per message from the person
MAX_RESULT_CHARS = 8_000  # per wrap-up
MAX_INPUT_CHARS = 40_000
MAX_SUMMARY_CHARS = 400
MAX_AGENT_SUMMARY_CHARS = 1_000  # it's asked for 400; on big sessions Haiku writes up to about 800
AGENT_LABELS = ("Did", "Decided", "Didn't work", "Left")

# Tuned on real sessions (2026-12-22, MER-53); see the Mercury doc on session summaries.
SYSTEM_PROMPT = """You write two things about a finished session in which a Claude agent worked in one of the \
user's projects: the status line shown to the user on the session's card, and an index entry that later agents \
search to find out whether something was done or tried before, without reading the session. Reply with only these \
lines, plain text, no Markdown, no preamble:

Card: one or two short sentences, at most 180 characters.
Did: what the session was about and what it changed or found, in one sentence.
Decided: choices made and why, especially what the user asked for or pushed back on.
Didn't work: approaches that were actually tried in the session and then dropped or rejected, and why.
Left: what's unfinished, unverified or waiting on the user.

The Card line is for the reader glancing at the card to see where things stand:
- Lead with the outcome in plain words: what now works, what was fixed, found or decided. If something is left \
for the reader (a decision, a manual step, a restart, uncommitted work, a failing check), end with it in a few words.
- Say it the way you'd tell a colleague, not a changelog: no file or function names, no test counts or "tests \
pass", no task ids, unless the outcome is only about them.

The other lines are for agents, at most 400 characters together:
- Leave out the whole Decided, Didn't work or Left line when the input gives nothing for it; never write "None" \
or "Nothing". Most sessions have no Didn't work line: don't count questions that were only answered, or things \
that simply don't exist yet.
- Name the specific things a search would match: features, screens, files, functions, settings, error messages, \
task ids. One sentence per line, the two or three points that matter most; no test counts, no list of every file \
touched.

Everywhere: past tense without a subject ("Added...", "Found..."). Never write "the agent", "Claude" or "I". Use \
only what the input says. Don't invent results or praise the work.

Example:
Card: Session usage now shows as a ring in the top bar. Restart Mercury to see it.
Did: Added a 5-hour session usage ring to the top bar (UsageGauge.tsx), fed by GET /api/usage/claude-code.
Decided: Polls every 60 s instead of per run, since the usage endpoint is rate limited.
Didn't work: Reading usage from the CLI's /usage output; it isn't machine-readable.
Left: Restart Mercury to load it; not committed."""

# A labelled line, maybe bulleted or in Markdown bold, "didn't" maybe without or with a curly apostrophe.
_LINE = re.compile(r"^[\s*-]*(card|did|decided|didn['’]?t work|left)\s*\**\s*:\s*\**\s*(.*)$", re.IGNORECASE)
# What Haiku writes on a line it was told to leave out ("None.", "Nothing recorded as dropped.").
_EMPTY = re.compile(r"^(none|nothing|n/?a)(\s+(recorded|noted|mentioned|reported|recorded as dropped))?\W*$", re.IGNORECASE)


def can_summarize(run: AgentRun) -> bool:
    """Finished work sessions, with or without a task, that have a wrap-up to go on. Organizer runs don't."""
    return run.purpose == RunPurpose.work and run.status == RunStatus.succeeded and bool((run.result or "").strip())


def missing_runs(session: Session, project_id: int) -> list[int]:
    """Runs to summarize so every conversation in the project has an agent entry, newest first.

    For each conversation, its newest run that can_summarize, when that has no agent entry (agent_summary is
    None; "" means one was written and came back empty). Earlier runs' summaries are covered by it.
    """
    from . import session_index  # it imports the doc store, which this module doesn't otherwise need

    found = []
    for conversation in session_index.conversations(session, project_id):
        last = next((r for r in reversed(conversation.runs) if can_summarize(r)), None)
        if last is not None and last.agent_summary is None:
            found.append(last.id)
    return found  # conversations() is newest activity first


def _label(found: str) -> str:
    plain = found.lower().replace("'", "").replace("’", "")
    return next((n for n in AGENT_LABELS if n.lower().replace("'", "") == plain), "Card")


def parse(reply: str) -> tuple[str, str]:
    """(card line, agent entry) from the reply. A reply without the labels is taken as just the card line."""
    parts: list[list[str]] = []  # [label, text]; unlabelled lines before any label belong to the card
    for raw in reply.splitlines():
        if not raw.strip():
            continue
        m = _LINE.match(raw)
        if m:
            parts.append([_label(m.group(1)), m.group(2)])
        elif parts:
            parts[-1][1] += " " + raw  # a line that wrapped
        else:
            parts.append(["Card", raw])
    card = " ".join(" ".join(text for label, text in parts if label == "Card").split()).strip("\"' ")
    lines = []
    for label, text in parts:
        text = " ".join(text.split())
        if label != "Card" and text and not _EMPTY.match(text):
            lines.append(f"{label}: {text}")
    agent = "\n".join(lines)
    if len(agent) > MAX_AGENT_SUMMARY_CHARS:
        agent = agent[: MAX_AGENT_SUMMARY_CHARS - 1].rstrip() + "…"
    return card[:MAX_SUMMARY_CHARS], agent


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
    return text + "\n\nWrite the lines for this session."


async def generate(prompt: str, client_factory: Callable[[ClaudeAgentOptions], Any]) -> tuple[str, str]:
    """(card line, agent entry); the entry is "" when the reply had no agent lines."""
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
    card, agent = parse(result or "\n".join(texts))
    if not card:
        raise RuntimeError("Claude returned an empty summary.")
    return card, agent
