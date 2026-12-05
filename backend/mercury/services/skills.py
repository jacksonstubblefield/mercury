"""The skills a project's agent sessions can use, so the user can pick one in the message box.

Skills come from the user's ``~/.claude/skills``, the repo's ``.claude/skills``, plugins, claude.ai
and Claude Code itself, so rather than scan for them we ask the Claude CLI: started in the
project's folder, its initialize response lists every slash command the session would have. That
takes about a second and doesn't call the model. The CLI's own commands (``builtin``: /clear,
/color, /model…) are left out; most of them only make sense in a terminal.

A skill is used by starting the message with ``/name args``. The CLI expands it the way the
terminal does (checked 2026-11-30), so Mercury sends the text as typed.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from pathlib import Path
from typing import Any, Callable

from claude_agent_sdk import ClaudeAgentOptions

from ..models import SkillInfo

log = logging.getLogger(__name__)

CACHE_SECONDS = 120  # long enough for every composer that opens, short enough to pick up a new skill
LOAD_TIMEOUT = 30.0

# The CLI ends a description with where the skill came from, e.g. "… (user)", "… (claude.ai sync)".
_SOURCE = re.compile(r"\s*\((user|project|local|claude\.ai sync|plugin[^()]*)\)\s*$")


def parse_commands(info: dict[str, Any] | None) -> list[SkillInfo]:
    """The skills in a CLI initialize response, sorted by name."""
    skills: dict[str, SkillInfo] = {}
    for command in (info or {}).get("commands") or []:
        name = command.get("name")
        if not isinstance(name, str) or not name or command.get("builtin") or name.startswith("_"):
            continue
        description = str(command.get("description") or "").strip()
        source = None
        if match := _SOURCE.search(description):
            source = match.group(1)
            description = description[: match.start()].rstrip()
        skills.setdefault(
            name,
            SkillInfo(
                name=name,
                description=description,
                argument_hint=str(command.get("argumentHint") or "").strip() or None,
                source=source,
            ),
        )
    return sorted(skills.values(), key=lambda s: s.name.lower())


class SkillCatalog:
    """Skills per folder, asked of the CLI and kept for a couple of minutes.

    Concurrent requests for the same folder share one CLI start."""

    def __init__(self, client_factory: Callable[[ClaudeAgentOptions], Any]):
        self.client_factory = client_factory
        self._cache: dict[str, tuple[float, list[SkillInfo]]] = {}
        self._loading: dict[str, asyncio.Future] = {}

    async def list(self, folder: str, refresh: bool = False) -> list[SkillInfo]:
        key = str(Path(folder).resolve())
        cached = self._cache.get(key)
        if cached and not refresh and time.monotonic() - cached[0] < CACHE_SECONDS:
            return cached[1]
        if key not in self._loading:
            future = asyncio.ensure_future(self._load(key))
            self._loading[key] = future
            future.add_done_callback(lambda _f: self._loading.pop(key, None))
        return await asyncio.shield(self._loading[key])

    async def _load(self, folder: str) -> list[SkillInfo]:
        async def ask() -> dict[str, Any] | None:
            async with self.client_factory(ClaudeAgentOptions(cwd=folder)) as client:
                return await client.get_server_info()

        skills = parse_commands(await asyncio.wait_for(ask(), LOAD_TIMEOUT))
        self._cache[folder] = (time.monotonic(), skills)
        return skills
