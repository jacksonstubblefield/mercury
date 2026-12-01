"""A real browser for work-run agents: Playwright MCP driving the user's installed Google Chrome.

Off unless the user turns on `Preferences.agent_browser`. Nothing is bundled with Mercury: the server is
fetched with npx into the npm cache on first use (so it needs Node.js), and it drives the Chrome that's
already installed, so Playwright never downloads a browser. Each run gets a fresh in-memory profile
(--isolated), so the agent never sees the user's own Chrome profile, logins or tabs. Snapshots and
screenshots go to <data dir>/browser instead of the project's repo.
"""

from __future__ import annotations

import shutil
import sys
from typing import Any

from .. import config

SERVER_NAME = "browser"
# Pinned so a new release can't change behaviour (or what runs) under the user without them knowing.
PACKAGE = "@playwright/mcp@0.0.86"

# Looking, navigating and ordinary page input. In Auto-edit these run without asking; in Ask for
# everything and Plan only they ask. Everything else (running arbitrary JavaScript, uploading local
# files, raw network requests, drag and drop, media emulation) follows the run's mode like any other tool.
AUTO_TOOL_NAMES = (
    "browser_navigate",
    "browser_navigate_back",
    "browser_snapshot",
    "browser_take_screenshot",
    "browser_find",
    "browser_click",
    "browser_hover",
    "browser_type",
    "browser_press_key",
    "browser_fill_form",
    "browser_select_option",
    "browser_wait_for",
    "browser_tabs",
    "browser_resize",
    "browser_handle_dialog",
    "browser_console_messages",
    "browser_network_requests",
    "browser_close",
)
AUTO_TOOLS = frozenset(f"mcp__{SERVER_NAME}__{n}" for n in AUTO_TOOL_NAMES)


def output_dir():
    path = config.data_dir() / "browser"
    path.mkdir(parents=True, exist_ok=True)
    return path


def server_config() -> dict[str, Any]:
    args = ["-y", PACKAGE, "--browser", "chrome", "--isolated", "--output-dir", str(output_dir())]
    if sys.platform == "win32":
        # npx is a .cmd script on Windows, which can't be started directly as a process.
        return {"type": "stdio", "command": "cmd", "args": ["/c", "npx", *args]}
    return {"type": "stdio", "command": "npx", "args": args}


def available() -> bool:
    return shutil.which("npx") is not None


def instructions() -> str:
    return (
        f"You have a web browser: the mcp__{SERVER_NAME}__* tools (Playwright) drive a visible Google Chrome window "
        "with a fresh, empty profile (not the user's logins). Use it when you need to see or interact with a page: "
        "JavaScript-heavy sites, clicking through a flow, filling a form, or a screenshot. For just reading a "
        "public page, WebFetch is quicker. Read the page with browser_snapshot and act on the refs it gives; "
        "take a new snapshot after the page changes, because old refs go stale. Keep browser tasks short, and "
        "close the browser (browser_close) when you're done. Don't sign in, buy anything or submit forms that "
        "send something on the user's behalf unless the user asked you to."
    )
