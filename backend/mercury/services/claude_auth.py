"""Signing Claude Code in from Mercury, with the same CLI the agents run on.

A Claude subscription sign-in eventually reaches a time limit that can't be renewed. Agent runs
then fail with "Failed to authenticate ... Run `claude auth login`". Rather than send the user to
a terminal, Mercury runs `claude auth login` itself. The CLI works fine without a terminal (checked
on CLI 2.1.331): it opens the browser, prints the sign-in URL, waits for the browser to come back
or for the code the page shows to be pasted on stdin, and exits 0 once signed in (1, with a
reason, if not).

Only one sign-in runs at a time. Its state is kept here for the UI to poll.
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import subprocess
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from ..models import ClaudeAuthStatus, ClaudeLogin

log = logging.getLogger(__name__)

STATUS_TIMEOUT_S = 20
LOGIN_TIMEOUT_S = 10 * 60  # a sign-in left open this long is given up
_MAX_OUTPUT = 20_000

_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07")
_URL = re.compile(r"https://[^\s\"'<>]+")


def cli_command() -> list[str]:
    """The Claude Code CLI the agents use: the SDK's bundled one, else `claude` on PATH."""
    try:
        import claude_agent_sdk

        bundled = Path(claude_agent_sdk.__file__).parent / "_bundled" / ("claude.exe" if sys.platform == "win32" else "claude")
        if bundled.is_file():
            return [str(bundled)]
    except Exception:  # fall back to PATH
        log.debug("no bundled Claude CLI", exc_info=True)
    found = shutil.which("claude")
    if not found:
        raise RuntimeError("Couldn't find the Claude Code CLI.")
    return [found]


def _no_window() -> int:
    return subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0  # type: ignore[attr-defined]


def _parse_time(value: Any) -> Optional[datetime]:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def read_status() -> ClaudeAuthStatus:
    """Who Claude Code is signed in as (`claude auth status`), and the in-app sign-in's progress."""
    login = flow.state()
    try:
        proc = subprocess.run(
            [*cli_command(), "auth", "status", "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=STATUS_TIMEOUT_S,
            creationflags=_no_window(),
        )
        data = json.loads(proc.stdout)  # exit code 1 just means signed out; the JSON says so too
        if not isinstance(data, dict):
            raise ValueError("unexpected output")
    except Exception as exc:
        log.warning("couldn't read Claude sign-in status", exc_info=True)
        return ClaudeAuthStatus(signed_in=False, error=f"Couldn't check the Claude sign-in: {exc}", login=login)

    expires_at = _parse_time(data.get("loginExpiresAt"))
    signed_in = bool(data.get("loggedIn"))
    expired = signed_in and expires_at is not None and expires_at <= datetime.now(timezone.utc)
    return ClaudeAuthStatus(
        signed_in=signed_in and not expired,
        expired=expired,
        method=data.get("authMethod") if data.get("authMethod") not in (None, "none") else None,
        email=data.get("email"),
        plan=data.get("subscriptionType"),
        expires_at=expires_at,
        login=login,
    )


class LoginFlow:
    """One `claude auth login` at a time, fed and watched from the UI."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proc: Optional[subprocess.Popen[bytes]] = None
        self._output = ""
        self._login = ClaudeLogin(state="idle")

    def state(self) -> ClaudeLogin:
        with self._lock:
            return self._login.model_copy()

    def start(self) -> ClaudeLogin:
        """Start signing in, or carry on with the sign-in already going."""
        with self._lock:
            if self._proc is not None:
                return self._login.model_copy()
            try:
                proc = subprocess.Popen(
                    [*cli_command(), "auth", "login"],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    creationflags=_no_window(),
                )
            except Exception as exc:
                log.warning("couldn't start claude auth login", exc_info=True)
                self._login = ClaudeLogin(state="failed", message=f"Couldn't start the sign-in: {exc}")
                return self._login.model_copy()
            self._proc = proc
            self._output = ""
            self._login = ClaudeLogin(state="running")
        threading.Thread(target=self._watch, args=(proc,), name="claude-auth-login", daemon=True).start()
        timer = threading.Timer(LOGIN_TIMEOUT_S, self._time_out, args=(proc,))
        timer.daemon = True
        timer.start()
        return self.state()

    def submit_code(self, code: str) -> ClaudeLogin:
        """Pass on the code the sign-in page showed (when it couldn't hand back to the CLI by itself)."""
        code = code.strip()
        with self._lock:
            proc = self._proc
            if proc is None or proc.stdin is None:
                raise RuntimeError("No sign-in is waiting for a code. Start signing in again.")
            if not code:
                raise ValueError("The code is empty.")
            try:
                proc.stdin.write((code + "\n").encode())
                proc.stdin.flush()
            except OSError as exc:
                raise RuntimeError(f"The sign-in has already ended: {exc}") from exc
            self._login = self._login.model_copy(update={"code_sent": True})
            return self._login.model_copy()

    def cancel(self, message: Optional[str] = None) -> ClaudeLogin:
        with self._lock:
            proc = self._proc
            self._proc = None
            self._login = ClaudeLogin(state="failed", message=message) if message else ClaudeLogin(state="idle")
        if proc is not None:
            _kill(proc)
        return self.state()

    def _time_out(self, proc: subprocess.Popen[bytes]) -> None:
        with self._lock:
            current = self._proc is proc
        if current:
            self.cancel("The sign-in timed out. Start it again when you're ready.")

    def _watch(self, proc: subprocess.Popen[bytes]) -> None:
        """Read the CLI's output as it comes (its prompt has no newline), then record how it ended."""
        assert proc.stdout is not None
        while True:
            chunk = proc.stdout.read1(4096) if hasattr(proc.stdout, "read1") else proc.stdout.read(4096)  # type: ignore[union-attr]
            if not chunk:
                break
            with self._lock:
                if self._proc is not proc:
                    continue  # cancelled; drain until it's gone
                self._output = (self._output + _ANSI.sub("", chunk.decode("utf-8", "replace")))[-_MAX_OUTPUT:]
                if self._login.url is None and (m := _URL.search(self._output)):
                    self._login = self._login.model_copy(update={"url": m.group(0).rstrip(".,)")})
        code = proc.wait()
        with self._lock:
            if self._proc is not proc:
                return  # cancelled: cancel() already set the state
            self._proc = None
            if code == 0:
                self._login = ClaudeLogin(state="succeeded")
            else:
                self._login = ClaudeLogin(state="failed", message=_failure_reason(self._output, code))


def _failure_reason(output: str, code: int) -> str:
    lines = [ln.strip() for ln in output.splitlines() if ln.strip()]
    # the prompt and the reason can share a line: "Paste code here if prompted > Couldn't log in: ..."
    last = lines[-1].split(" > ", 1)[-1].strip() if lines else ""
    return last or f"The sign-in ended without signing in (exit code {code})."


def _kill(proc: subprocess.Popen[bytes]) -> None:
    """Stop the sign-in this module started (by its own PID, with anything it started)."""
    if proc.poll() is not None:
        return
    try:
        if sys.platform == "win32":
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                capture_output=True,
                timeout=10,
                creationflags=_no_window(),
            )
        else:
            proc.kill()
        proc.wait(timeout=10)
    except Exception:
        log.warning("couldn't stop claude auth login (pid %s)", proc.pid, exc_info=True)


flow = LoginFlow()


def shutdown() -> None:
    flow.cancel()
