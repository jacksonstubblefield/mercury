"""Running shell commands from docs and tasks with the click of a button (MER-43).

A fenced code block tagged as a shell language (```powershell, ```bash, ```cmd, ...) gets a Run
button. The command runs in the project's folder (the home folder when it has none), without a
console window and with no stdin, and its output is kept here for the UI to poll. The user can
stop it; stopping kills the process tree by the PID started here, never by name.

Commands only start from a click in the UI, on a block the user can read. Agents can't call this.
"""

from __future__ import annotations

import codecs
import itertools
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Optional

from ..models import CommandRunRead, utcnow

log = logging.getLogger(__name__)

MAX_OUTPUT = 200_000  # characters kept per command; older output is dropped
MAX_KEPT = 50  # finished commands kept for the UI to read back
MAX_COMMAND = 20_000

_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-Z\\-_]")

# PowerShell on a pipe writes in the OEM code page and puts progress bars on stderr as CLIXML.
_PS_PRELUDE = "$ProgressPreference = 'SilentlyContinue'; [Console]::OutputEncoding = $OutputEncoding = [Text.Encoding]::UTF8\n"


def _no_window() -> int:
    return subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0  # type: ignore[attr-defined]


def find_bash() -> Optional[str]:
    """bash, or None. On Windows only Git Bash: `bash` on PATH there is usually WSL's."""
    if sys.platform != "win32":
        return shutil.which("bash") or shutil.which("sh")
    candidates: list[Path] = []
    git = shutil.which("git")
    if git:  # ...\Git\cmd\git.exe or ...\Git\bin\git.exe
        root = Path(git).resolve().parent.parent
        candidates.append(root / "bin" / "bash.exe")
    for env in ("ProgramFiles", "ProgramW6432", "LOCALAPPDATA"):
        base = os.environ.get(env)
        if base:
            candidates.append(Path(base) / ("Programs/Git" if env == "LOCALAPPDATA" else "Git") / "bin" / "bash.exe")
    return next((str(p) for p in candidates if p.is_file()), None)


def find_powershell() -> str:
    """PowerShell 7 if it's installed, else Windows PowerShell."""
    return shutil.which("pwsh") or shutil.which("powershell") or "powershell.exe"


def resolve_shell(shell: str) -> str:
    """The shell a command will actually run in."""
    if shell == "bash" and find_bash() is None:
        return "powershell" if sys.platform == "win32" else "bash"
    if shell in ("powershell", "cmd") and sys.platform != "win32":
        return "powershell" if shell == "powershell" and shutil.which("pwsh") else "bash"
    return shell


# Appended to a PowerShell script so it exits like `powershell -Command` would, but with the exit
# code of a failing native command (npm, git, ...) instead of just 1.
_PS_EPILOGUE = "\nif (-not $?) { if ($LASTEXITCODE) { exit $LASTEXITCODE } else { exit 1 } }\n"


def shell_args(shell: str, command: str, script_dir: Optional[str] = None) -> tuple[list[str], Optional[str]]:
    """What to start for `command` in `shell`, and the script file written for it (delete it after).

    PowerShell and cmd get a script file rather than the command line: nothing to quote, no
    length limit, and PowerShell's errors stay plain text (with -EncodedCommand they come out as CLIXML).
    """
    if shell == "powershell":
        path = _write_script(".ps1", _PS_PRELUDE + command + _PS_EPILOGUE, "utf-8-sig", script_dir)  # 5.1 needs the BOM
        return [find_powershell(), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", path], path
    if shell == "cmd":
        lines = ["@echo off", "chcp 65001 >nul", *command.splitlines()]
        path = _write_script(".cmd", "\r\n".join(lines) + "\r\n", "utf-8", script_dir)
        return ["cmd.exe", "/d", "/c", path], path
    return [find_bash() or "sh", "-c", command], None


def _write_script(suffix: str, text: str, encoding: str, script_dir: Optional[str]) -> str:
    fd, path = tempfile.mkstemp(prefix="mercury-command-", suffix=suffix, dir=script_dir)
    with os.fdopen(fd, "w", encoding=encoding, newline="") as f:
        f.write(text)
    return path


def child_env() -> dict[str, str]:
    env = dict(os.environ)
    env.pop("ELECTRON_RUN_AS_NODE", None)  # would make Electron apps (VS Code, ...) run as plain Node
    env.setdefault("PYTHONIOENCODING", "utf-8")
    return env


def working_dir(repo_path: Optional[str]) -> str:
    if repo_path and Path(repo_path).is_dir():
        return str(Path(repo_path))
    return str(Path.home())


@dataclass
class CommandRun:
    id: int
    project_id: int
    command: str
    shell: str
    cwd: str
    started_at: datetime = field(default_factory=utcnow)
    status: str = "running"
    exit_code: Optional[int] = None
    ended_at: Optional[datetime] = None
    output: str = ""
    dropped: int = 0  # characters cut from the front of `output`
    stop_requested: bool = False
    script: Optional[str] = None  # the temp script file it runs, removed when it ends
    proc: Optional[subprocess.Popen[bytes]] = None
    lock: threading.Lock = field(default_factory=threading.Lock)

    def append(self, text: str) -> None:
        with self.lock:
            self.output += text
            extra = len(self.output) - MAX_OUTPUT
            if extra > 0:
                self.output = self.output[extra:]
                self.dropped += extra

    def read(self, since: int = 0) -> CommandRunRead:
        with self.lock:
            total = self.dropped + len(self.output)
            start = max(since, self.dropped)
            return CommandRunRead(
                id=self.id,
                project_id=self.project_id,
                command=self.command,
                shell=self.shell,  # type: ignore[arg-type]
                cwd=self.cwd,
                status=self.status,  # type: ignore[arg-type]
                exit_code=self.exit_code,
                started_at=self.started_at,
                ended_at=self.ended_at,
                output=self.output[start - self.dropped :] if start < total else "",
                total=total,
                truncated=since < self.dropped,
            )


class CommandRunner:
    def __init__(self) -> None:
        self._runs: dict[int, CommandRun] = {}
        self._ids = itertools.count(1)
        self._lock = threading.Lock()

    def start(self, project_id: int, repo_path: Optional[str], command: str, shell: str) -> CommandRunRead:
        command = command.strip()
        if not command:
            raise ValueError("There's no command to run.")
        if len(command) > MAX_COMMAND:
            raise ValueError("That command is too long.")
        shell = resolve_shell(shell)
        with self._lock:
            run = CommandRun(id=next(self._ids), project_id=project_id, command=command, shell=shell, cwd=working_dir(repo_path))
            self._runs[run.id] = run
            self._forget_old()
        try:
            args, run.script = shell_args(shell, command)
            run.proc = subprocess.Popen(
                args,
                cwd=run.cwd,
                env=child_env(),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                creationflags=_no_window(),
                start_new_session=sys.platform != "win32",
            )
        except OSError as exc:
            run.append(f"Couldn't start {shell}: {exc}\n")
            self._finish(run, None)
            return run.read()
        threading.Thread(target=self._pump, args=(run,), name=f"command-{run.id}", daemon=True).start()
        return run.read()

    def get(self, run_id: int) -> Optional[CommandRun]:
        return self._runs.get(run_id)

    def stop(self, run_id: int, since: int = 0) -> Optional[CommandRunRead]:
        run = self._runs.get(run_id)
        if run is None:
            return None
        if run.status == "running" and run.proc is not None:
            run.stop_requested = True
            _kill_tree(run.proc)
        return run.read(since)

    def shutdown(self) -> None:
        for run in list(self._runs.values()):
            if run.status == "running" and run.proc is not None:
                run.stop_requested = True
                _kill_tree(run.proc)

    def _pump(self, run: CommandRun) -> None:
        proc = run.proc
        assert proc is not None and proc.stdout is not None
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        pending = ""  # a trailing \r or a partial escape sequence waits for the next chunk
        while True:
            chunk = proc.stdout.read1(65536) if hasattr(proc.stdout, "read1") else proc.stdout.read(4096)
            if not chunk:
                break
            text = pending + decoder.decode(chunk)
            cut = text.rfind("\x1b")
            if cut != -1 and len(text) - cut < 64 and not _ANSI.match(text, cut):
                text, pending = text[:cut], text[cut:]
            else:
                pending = ""
            run.append(_clean(text))
        rest = pending + decoder.decode(b"", final=True)
        if rest:
            run.append(_clean(rest))
        self._finish(run, proc.wait())

    def _finish(self, run: CommandRun, code: Optional[int]) -> None:
        if run.script:
            try:
                os.unlink(run.script)
            except OSError:
                pass
        with run.lock:
            run.exit_code = code
            run.ended_at = utcnow()
            run.status = "stopped" if run.stop_requested else "succeeded" if code == 0 else "failed"

    def _forget_old(self) -> None:
        done = [r for r in self._runs.values() if r.status != "running"]
        for r in sorted(done, key=lambda r: r.id)[: max(0, len(done) - MAX_KEPT)]:
            del self._runs[r.id]


def _clean(text: str) -> str:
    return _ANSI.sub("", text).replace("\r\n", "\n")


def _kill_tree(proc: subprocess.Popen[bytes]) -> None:
    """Stop a command this module started, with everything it started, by its own PID."""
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
            import signal

            os.killpg(proc.pid, signal.SIGTERM)
    except Exception:
        log.warning("couldn't stop command (pid %s)", proc.pid, exc_info=True)


runner = CommandRunner()
