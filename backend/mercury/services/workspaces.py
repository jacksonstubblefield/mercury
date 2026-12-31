"""Where a work session runs: the project's shared folder, or its own git worktree (MER-82, MER-D41).

Shared folder is the default. Worktrees need a coding project whose folder is inside a git repo, so personal
projects, Scratch and plain folders always use the shared folder, and the UI hides the choice for them.
"""

from __future__ import annotations

import logging
import os
import shutil
import stat
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from .. import config
from ..models import Project, ProjectKind, RunWorkspace
from . import commands
from .gitinfo import GitError
from .source_control import SLOW_TIMEOUT, _git, _run, repo_root

BRANCH_PREFIX = "mercury/"

log = logging.getLogger(__name__)


class WorkspaceError(ValueError):
    """A worktree was asked for in a project that can't use one."""


def worktree_unavailable_reason(project: Project) -> str | None:
    """Why sessions in `project` can't run in a worktree, or None when they can. Runs git, so keep it off hot paths."""
    if project.scratch:
        return "Scratch sessions share the scratch folder."
    if project.kind != ProjectKind.code:
        return "Personal projects don't use git."
    if not project.repo_path:
        return "This project has no folder yet."
    if not Path(project.repo_path).is_dir():
        return f"Folder not found: {project.repo_path}"
    try:
        root = repo_root(project.repo_path)
    except GitError as e:
        return str(e)
    if root is None:
        return "Worktrees need a git repository, and this folder isn't one."
    if _run(root, "rev-parse", "--verify", "--quiet", "HEAD", ok=(0, 1)).returncode != 0:
        return "A worktree starts from the last commit, and this repository has no commits yet."
    return None


def uncommitted_count(root: str) -> int:
    """How many files have uncommitted changes (untracked ones included) in the checkout at `root`."""
    return sum(1 for line in _git(root, "status", "--porcelain").splitlines() if line.strip())


def resolve(project: Project, requested: RunWorkspace | None) -> RunWorkspace:
    """The workspace a new work session gets: the one asked for, else the project's default.

    Asking for a worktree where there can't be one is an error. A project default of worktree that no longer
    applies (the folder stopped being a repo, the project became personal) quietly falls back to the shared folder.
    """
    wanted = requested or project.default_workspace
    if wanted != RunWorkspace.worktree:
        return RunWorkspace.shared
    reason = worktree_unavailable_reason(project)
    if reason is None:
        return RunWorkspace.worktree
    if requested == RunWorkspace.worktree:
        raise WorkspaceError(f"This project can't use worktrees. {reason}")
    return RunWorkspace.shared


# --------------------------------------------------------------------------- creating one (MER-84)


def worktrees_dir() -> Path:
    """Where session worktrees live: <data dir>/worktrees/<project key>/<run id>."""
    return config.data_dir() / "worktrees"


@dataclass
class Worktree:
    path: str  # the worktree's top folder
    cwd: str  # where the session runs: the project's folder inside the worktree
    branch: str  # the new branch it's on
    base: str  # the main checkout's branch (or commit, when detached) it started from
    uncommitted: int  # files with uncommitted changes in the main checkout, which don't come along


_create_lock = threading.Lock()  # picking a branch name and adding the worktree happen together


def branch_name(task_ref: str | None, run_id: int) -> str:
    return f"{BRANCH_PREFIX}{task_ref}" if task_ref else f"{BRANCH_PREFIX}run-{run_id}"


def _branch_exists(root: str, branch: str) -> bool:
    return _run(root, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}", ok=(0, 1)).returncode == 0


def _free_branch(root: str, wanted: str, run_id: int, used: set[str] = frozenset()) -> str:
    """`wanted`, or a variant of it no branch has yet (a second session on the same task gets its run id added).

    `used` are names earlier sessions had, whose branches may be deleted by now. They aren't reused, because a
    session finds its worktree and branch by name, so an old session would otherwise pick up the new one's.
    """
    taken = lambda name: name in used or _branch_exists(root, name)  # noqa: E731
    candidates = [wanted] if wanted.endswith(f"run-{run_id}") else [wanted, f"{wanted}-{run_id}"]
    for candidate in candidates:
        if not taken(candidate):
            return candidate
    n = 2
    while taken(f"{candidates[-1]}-{n}"):
        n += 1
    return f"{candidates[-1]}-{n}"


def create(project: Project, run_id: int, task_ref: str | None, used: set[str] = frozenset()) -> Worktree:
    """Add a worktree for a new session, on a new branch from the main checkout's HEAD. Raises GitError.

    `used`: branch names the project's earlier sessions had (see _free_branch).
    """
    assert project.repo_path
    root = repo_root(project.repo_path)
    if root is None:
        raise GitError(f"Not a git repository: {project.repo_path}")
    base = _git(root, "rev-parse", "--abbrev-ref", "HEAD").strip()
    if base == "HEAD":  # detached: name the commit instead
        base = _git(root, "rev-parse", "--short", "HEAD").strip()
    folder = worktrees_dir() / (project.key or f"project-{project.id}") / str(run_id)
    if folder.exists():
        raise GitError(f"The worktree folder for this session already exists: {folder}")
    folder.parent.mkdir(parents=True, exist_ok=True)
    # Two sessions on one task starting together would otherwise both pick the same free branch name.
    with _create_lock:
        branch = _free_branch(root, branch_name(task_ref, run_id), run_id, used)
        _git(root, "worktree", "add", "-b", branch, str(folder), "HEAD", timeout=SLOW_TIMEOUT)
    # A project folder inside a bigger repo runs from the same spot inside the worktree.
    try:
        rel = os.path.relpath(project.repo_path, root)
    except ValueError:  # another drive (Windows); can't happen for a folder inside the repo
        rel = "."
    cwd = folder if rel in (".", "") or rel.startswith("..") else folder / rel
    return Worktree(
        path=str(folder), cwd=str(cwd), branch=branch, base=base, uncommitted=uncommitted_count(root)
    )


# --------------------------------------------------------------------------- removing one (MER-85, MER-87)


def in_worktrees_dir(path: str) -> bool:
    """Whether `path` is inside Mercury's worktrees folder (so Mercury made it and may delete it)."""
    norm = lambda p: os.path.normcase(os.path.normpath(p))  # noqa: E731
    return norm(path).startswith(norm(str(worktrees_dir())) + os.sep)


def _on_rm_error(func, path, _exc):
    """Clear read-only bits (git objects, some npm files on Windows) and try again."""
    try:
        os.chmod(path, stat.S_IWRITE)
        func(path)
    except OSError:
        pass


def remove_folder(path: str) -> None:
    """Delete a folder Mercury made under its worktrees folder, and nothing outside it. Raises GitError."""
    if not in_worktrees_dir(path):
        raise GitError(f"{path} isn't in Mercury's worktrees folder, so it won't delete it.")
    shutil.rmtree(path, onerror=_on_rm_error)
    if Path(path).exists():
        raise GitError(f"Couldn't delete everything in {path}. Something may still be using files in it.")


def remove_worktree(root: str, path: str) -> None:
    """`git worktree remove --force`, uncommitted work and all. When git can't (e.g. a path too long for it on
    Windows), delete the folder ourselves and let git forget it. The branch is left alone."""
    proc = _run(root, "worktree", "remove", "--force", path, timeout=SLOW_TIMEOUT, ok=(0, 128))
    if proc.returncode != 0:
        log.warning("git worktree remove %s failed: %s", path, proc.stderr.strip())
        remove_folder(path)
        _git(root, "worktree", "prune")


# --------------------------------------------------------------------------- setting one up (MER-86)

# A fresh worktree only has what's committed, so no node_modules or .venv. A project can name a command (its
# `worktree_setup`, e.g. `npm run setup`) that Mercury runs in every new worktree before the agent starts.
SETUP_TIMEOUT = 20 * 60  # seconds; a full install with downloads can take minutes
SETUP_TAIL_LINES = 25  # lines of output kept to show the user and the agent when setup fails
MAX_SETUP_COMMAND = 2_000


def clean_setup_command(command: str | None) -> str | None:
    """A project's worktree setup command as saved: trimmed, None when blank. Raises WorkspaceError when too long."""
    command = (command or "").strip()
    if len(command) > MAX_SETUP_COMMAND:
        raise WorkspaceError("That setup command is too long.")
    return command or None


@dataclass
class SetupResult:
    command: str
    ok: bool
    seconds: float
    exit_code: int | None  # None: it didn't finish (timed out) or couldn't start
    tail: str  # the last lines of its output (stdout and stderr together)

    def describe(self) -> str:
        """One line for the session: how it went."""
        took = _duration(self.seconds)
        if self.ok:
            return f"Set up the worktree with `{self.command}` ({took})."
        if self.exit_code is None:
            return f"The worktree setup command `{self.command}` didn't finish ({took})."
        return f"The worktree setup command `{self.command}` failed with exit code {self.exit_code} ({took})."


def _duration(seconds: float) -> str:
    s = round(seconds)
    return f"{s}s" if s < 60 else f"{s // 60}m {s % 60:02d}s"


def setup_shell() -> str:
    """cmd on Windows (what npm scripts use, so `a && b` works), bash elsewhere."""
    return commands.resolve_shell("cmd" if sys.platform == "win32" else "bash")


def start_setup(command: str, cwd: str) -> tuple[subprocess.Popen[bytes], str | None]:
    """Start the project's setup command in a new worktree. Returns the process and the script file to delete.

    No stdin (so a prompt fails instead of hanging) and no console window, like the Run buttons (commands.py).
    """
    args, script = commands.shell_args(setup_shell(), command)
    proc = subprocess.Popen(
        args,
        cwd=cwd,
        env=commands.child_env(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        creationflags=commands._no_window(),
        start_new_session=sys.platform != "win32",
    )
    return proc, script


def wait_setup(
    proc: subprocess.Popen[bytes], command: str, script: str | None, timeout: float = SETUP_TIMEOUT
) -> SetupResult:
    """Wait for a setup command from start_setup (blocking: run it in a thread) and say how it went."""
    started = time.monotonic()
    try:
        try:
            out, _ = proc.communicate(timeout=timeout)
            code: int | None = proc.returncode
        except subprocess.TimeoutExpired:
            commands._kill_tree(proc)
            out, _ = proc.communicate()
            code = None
    finally:
        if script:
            try:
                os.unlink(script)
            except OSError:
                pass
    text = commands._clean(out.decode("utf-8", errors="replace")) if out else ""
    lines = [line.rstrip() for line in text.replace("\r", "\n").splitlines() if line.strip()]
    tail = "\n".join(lines[-SETUP_TAIL_LINES:])
    if code is None:
        tail = (tail + "\n" if tail else "") + f"(stopped after {_duration(timeout)})"
    return SetupResult(command=command, ok=code == 0, seconds=time.monotonic() - started, exit_code=code, tail=tail)


def stop_setup(proc: subprocess.Popen[bytes]) -> None:
    """Stop a setup command and everything it started, by its own PID (never by name)."""
    commands._kill_tree(proc)
