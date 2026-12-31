"""Explain one file's change in plain words with a single, tool-less Claude call (the diff views' "Summarize")."""

from __future__ import annotations

from typing import Any, Callable

from claude_agent_sdk import AssistantMessage, ClaudeAgentOptions, ResultMessage, TextBlock

from .. import config
from .commit_message import clean_message

# Plenty for one file; the rest is cut and the model is told so.
MAX_DIFF_CHARS = 60_000

SYSTEM_PROMPT = """You explain a change to one file to the developer who is looking at its diff. \
Reply in Markdown with only the explanation: no preamble, no headings, no code fences around the whole reply.

- Start with one or two sentences on what the change does overall.
- If there is more to say, follow with up to five short "-" bullets on the notable parts: behaviour that changes, \
things removed or renamed, anything that looks risky or unfinished.
- Talk about what the code does, not line numbers. Don't restate the diff line by line.
- Use `backticks` for names from the code.
- Describe only what the diff shows. Don't invent motivation."""


def build_prompt(path: str, diff: str, source: str | None = None) -> str:
    truncated = len(diff) > MAX_DIFF_CHARS
    diff = diff[:MAX_DIFF_CHARS]
    if truncated:
        diff += "\n[diff truncated]"
    parts = [f"File: {path}"]
    if source:
        parts.append(f"What the diff shows: {source}")
    parts.append(f"Diff:\n{diff}")
    parts.append("Explain the change.")
    return "\n\n".join(parts)


async def generate(
    path: str,
    diff: str,
    client_factory: Callable[[ClaudeAgentOptions], Any],
    *,
    source: str | None = None,
    cwd: str | None = None,
) -> str:
    options = ClaudeAgentOptions(
        cwd=cwd,
        model=config.CHANGE_SUMMARY_MODEL,
        system_prompt=SYSTEM_PROMPT,
        tools=[],  # the diff is in the prompt; no file or shell access needed
        max_turns=1,
        setting_sources=[],  # don't load the repo's settings, hooks or CLAUDE.md
        strict_mcp_config=True,
    )
    texts: list[str] = []
    result: str | None = None
    async with client_factory(options) as client:
        await client.query(build_prompt(path, diff, source))
        async for message in client.receive_response():
            if isinstance(message, AssistantMessage):
                texts.extend(b.text for b in message.content if isinstance(b, TextBlock))
            elif isinstance(message, ResultMessage):
                if message.is_error:
                    raise RuntimeError(message.result or f"Claude couldn't summarize the change ({message.subtype}).")
                result = message.result
    text = clean_message(result or "\n".join(texts))
    if not text:
        raise RuntimeError("Claude returned an empty summary.")
    return text
