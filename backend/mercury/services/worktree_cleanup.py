"""A project's worktrees and the sessions in them, and cleaning up old ones (MER-87, MER-D41).

Worktree sessions (services/workspaces.py) each leave a folder under <data dir>/worktrees/<project key>/<run id>
and a `mercury/...` branch until the user discards them (services/worktree_finish.py). This lists what's left:

- **worktrees** git knows about, the project's sessions in each, and whether removing one would lose anything
  (uncommitted files, commits its base branch doesn't have). A worktree whose folder was deleted by hand is
  "missing" until `git worktree prune` forgets it.
- **branches** of the project's sessions that are still there with no worktree (after a prune, say).
- **folders** under the project's worktrees folder that git doesn't know about (a `git worktree add` that broke
  half way, or a repo whose worktree records were cleared).

Mercury only removes what it made: worktrees under its worktrees folder, and branches starting with `mercury/`.
The user's own worktrees are listed, but can't be removed from here.

Deleting a project removes its worktree folders but keeps their branches, so committed work stays in the repo
(remove_for_project). Runs aren't deleted on their own, only with their project.
"""

from __future__ import annotations

import logging
import os
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path

from sqlmodel import Session, select

from ..models import ACTIVE_RUN_STATUSES, AgentRun, Project, RunPurpose, Task
from . import refs
from .gitinfo import GitError
from .source_control import _git, _run, repo_root
from .workspaces import BRANCH_PREFIX, in_worktrees_dir, remove_folder, remove_worktree, worktrees_dir
from .worktree_finish import _current_branch, _is_branch, _norm, _rev, _worktrees

log = logging.getLogger(__name__)

_ACTIVE = {s.value for s in ACTIVE_RUN_STATUSES}


@dataclass
class WorktreeSession:
    root_run_id: int  # the session's first run; its prompt names the session
    run_id: int  # its newest run, whose status this is
    status: str
    title: str
    task_ref: str | None
    last_active_at: datetime | None


@dataclass
class WorktreeEntry:
    kind: str  # "worktree" (git knows it), "branch" (a session's branch with no worktree), "folder" (git doesn't know it)
    path: str | None
    branch: str | None
    base: str | None  # the branch the session started from, when a session names one
    exists: bool  # the folder is there
    missing: bool  # git has a worktree whose folder is gone; `git worktree prune` forgets it
    locked: bool
    mercury: bool  # Mercury made it, so it can remove it
    busy: bool  # Claude is working in one of its sessions
    uncommitted: int | None  # files with uncommitted changes (None: no folder to look in)
    ahead: int | None  # commits on the branch its base doesn't have, which removing it deletes (None: unknown)
    last_commit_at: str | None
    sessions: list[WorktreeSession] = field(default_factory=list)


def _inside(path: str, folder: Path) -> bool:
    return _norm(path).startswith(_norm(str(folder)) + os.sep)


def _project_folder(project: Project) -> Path:
    return worktrees_dir() / (project.key or f"project-{project.id}")


def _top_folder(cwd: str | None) -> str | None:
    """The worktree folder (<worktrees>/<key>/<run id>) a session's cwd is in, or None when it isn't in one."""
    if not cwd or not _inside(cwd, worktrees_dir()):
        return None
    rel = Path(os.path.relpath(cwd, worktrees_dir())).parts
    return str(worktrees_dir().joinpath(*rel[:2])) if len(rel) >= 2 else None


def _sessions(session: Session, project: Project) -> list[tuple[WorktreeSession, AgentRun]]:
    """The project's worktree sessions, each with its first run (which carries the branch and folder)."""
    runs = session.exec(
        select(AgentRun).where(
            AgentRun.project_id == project.id, AgentRun.purpose == RunPurpose.work, AgentRun.branch.is_not(None)
        )
    ).all()
    by_id = {r.id: r for r in runs}

    def root_of(run: AgentRun) -> AgentRun:
        root = run
        for _ in range(1000):
            parent = by_id.get(root.parent_run_id) if root.parent_run_id is not None else None
            if parent is None:
                return root
            root = parent
        return root

    newest: dict[int, AgentRun] = {}
    for run in runs:
        root = root_of(run)
        if root.id not in newest or run.id > newest[root.id].id:
            newest[root.id] = run
    tasks = {}
    task_ids = {by_id[rid].task_id for rid in newest if by_id[rid].task_id}
    if task_ids:
        tasks = {t.id: t for t in session.exec(select(Task).where(Task.id.in_(task_ids))).all()}
    out = []
    for root_id, run in sorted(newest.items(), key=lambda kv: -kv[1].id):
        root = by_id[root_id]
        task = tasks.get(root.task_id) if root.task_id else None
        out.append(
            (
                WorktreeSession(
                    root_run_id=root.id,
                    run_id=run.id,
                    status=run.status.value,
                    title=(task.title if task else root.prompt.strip().splitlines()[0] if root.prompt.strip() else "")[:200],
                    task_ref=refs.task_ref(project.key, task.number) if task and task.number else None,
                    last_active_at=run.finished_at or run.started_at or run.created_at,
                ),
                root,
            )
        )
    return out


def _count(root: str, *args: str) -> int | None:
    proc = _run(root, "rev-list", "--count", *args, ok=(0, 128))
    return int(proc.stdout.strip() or 0) if proc.returncode == 0 else None


def _ahead(root: str, branch: str | None, base: str | None) -> int | None:
    if not branch or not base or _rev(root, f"refs/heads/{branch}") is None:
        return None
    base_tip = _rev(root, f"refs/heads/{base}") or _rev(root, base)
    return _count(root, f"{base_tip}..refs/heads/{branch}") if base_tip else None


def _last_commit(root: str, ref: str) -> str | None:
    proc = _run(root, "log", "-1", "--format=%cI", ref, "--", ok=(0, 128))
    return proc.stdout.strip() or None if proc.returncode == 0 else None


def _uncommitted(path: str) -> int | None:
    proc = _run(path, "status", "--porcelain", ok=(0, 128))
    return sum(1 for line in proc.stdout.splitlines() if line.strip()) if proc.returncode == 0 else None


def entries(session: Session, project: Project) -> tuple[str | None, list[WorktreeEntry]]:
    """The repo root and everything worktree-shaped the project has. The root is None when it's not a repo."""
    root = repo_root(project.repo_path) if project.repo_path else None
    sessions = _sessions(session, project)
    out: list[WorktreeEntry] = []
    claimed: set[str] = set()  # sessions (root run ids) matched to an entry
    seen_paths: set[str] = set()
    git_branches: set[str] = set()

    def match(path: str | None, branch: str | None, claim: bool = True) -> list[WorktreeSession]:
        """Sessions in this folder; else, for a folder of no session, sessions on this branch."""
        found = [ws for ws, root_run in sessions if path and _top_folder(root_run.cwd) and _norm(_top_folder(root_run.cwd)) == _norm(path)]
        if not found and branch:
            found = [ws for ws, root_run in sessions if root_run.branch == branch and ws.root_run_id not in claimed]
        if claim:
            claimed.update(ws.root_run_id for ws in found)
        return found

    def base_of(found: list[WorktreeSession]) -> str | None:
        ids = {ws.root_run_id for ws in found}
        return next((r.base_branch for ws, r in sessions if ws.root_run_id in ids and r.base_branch), None)

    if root is not None:
        for wt in _worktrees(root)[1:]:
            path = str(Path(wt["worktree"]))
            seen_paths.add(_norm(path))
            ref = wt.get("branch")
            branch = ref.removeprefix("refs/heads/") if isinstance(ref, str) else None
            if branch:
                git_branches.add(branch)
            mercury = in_worktrees_dir(path)
            if mercury and not _inside(path, _project_folder(project)) and not match(path, None, claim=False):
                # Another Mercury project in the same repo (a project folder inside a bigger repo): it's theirs
                # to list and remove, and deleting this project mustn't touch it.
                continue
            exists = Path(path).is_dir()
            found = match(path, branch)
            base = base_of(found)
            out.append(
                WorktreeEntry(
                    kind="worktree",
                    path=path,
                    branch=branch,
                    base=base,
                    exists=exists,
                    missing="prunable" in wt or not exists,
                    locked="locked" in wt,
                    mercury=mercury,
                    busy=any(ws.status in _ACTIVE for ws in found),
                    uncommitted=_uncommitted(path) if exists else None,
                    ahead=_ahead(root, branch, base),
                    last_commit_at=_last_commit(root, f"refs/heads/{branch}" if branch else wt.get("HEAD", "HEAD")),
                    sessions=found,
                )
            )
        # Sessions whose branch outlived its worktree.
        for ws, root_run in sessions:
            branch = root_run.branch
            if ws.root_run_id in claimed or not branch or branch in git_branches or not _is_branch(root, branch):
                continue
            git_branches.add(branch)
            found = match(None, branch)
            out.append(
                WorktreeEntry(
                    kind="branch",
                    path=None,
                    branch=branch,
                    base=root_run.base_branch,
                    exists=False,
                    missing=False,
                    locked=False,
                    mercury=branch.startswith(BRANCH_PREFIX),
                    busy=any(s.status in _ACTIVE for s in found),
                    uncommitted=None,
                    ahead=_ahead(root, branch, root_run.base_branch),
                    last_commit_at=_last_commit(root, f"refs/heads/{branch}"),
                    sessions=found,
                )
            )

    # Folders under the project's worktrees folder that git doesn't know about.
    folder = _project_folder(project)
    if folder.is_dir():
        for child in sorted(folder.iterdir()):
            if not child.is_dir() or _norm(str(child)) in seen_paths:
                continue
            found = match(str(child), None)
            out.append(
                WorktreeEntry(
                    kind="folder",
                    path=str(child),
                    branch=None,
                    base=None,
                    exists=True,
                    missing=False,
                    locked=False,
                    mercury=True,
                    busy=any(s.status in _ACTIVE for s in found),
                    uncommitted=None,
                    ahead=None,
                    last_commit_at=None,
                    sessions=found,
                )
            )
    return root, out


def listing(session: Session, project: Project) -> dict:
    """GET /api/projects/{id}/worktrees."""
    root, found = entries(session, project)
    return {
        "is_repo": root is not None,
        "root": root,
        "folder": str(_project_folder(project)),
        "main_branch": _current_branch(root) if root else None,
        "entries": [asdict(e) for e in found],
        "missing": sum(1 for e in found if e.missing),
    }


def _find(found: list[WorktreeEntry], path: str | None, branch: str | None) -> WorktreeEntry:
    for e in found:
        if path and e.path and _norm(e.path) == _norm(path):
            return e
        if not path and branch and e.kind == "branch" and e.branch == branch:
            return e
    raise LookupError("That worktree isn't there anymore.")


def remove_entry(root: str | None, entry: WorktreeEntry, delete_branch: bool = True) -> None:
    """Remove a worktree Mercury made: its folder, git's record of it and (with `delete_branch`) its branch."""
    if not entry.mercury:
        raise GitError("Mercury didn't make this worktree, so it won't remove it. Use git worktree remove.")
    if entry.busy:
        raise GitError("Claude is still working in this worktree. Wait for it to finish, or stop it first.")
    if entry.locked:
        raise GitError("This worktree is locked. Unlock it with git worktree unlock first.")
    if entry.kind == "folder":
        remove_folder(entry.path)
        return
    assert root is not None
    if entry.branch and delete_branch and _current_branch(root) == entry.branch:
        raise GitError(f"The main folder has {entry.branch} checked out. Switch it to another branch first.")
    if entry.kind == "worktree":
        if entry.exists:
            remove_worktree(root, entry.path)
        else:
            _git(root, "worktree", "prune")
    if delete_branch and entry.branch and entry.branch.startswith(BRANCH_PREFIX) and _is_branch(root, entry.branch):
        _git(root, "branch", "-D", entry.branch)


def remove(session: Session, project: Project, path: str | None, branch: str | None) -> None:
    """POST /api/projects/{id}/worktrees/remove: one entry, found by its folder (or, for a bare branch, its name)."""
    root, found = entries(session, project)
    remove_entry(root, _find(found, path, branch))


def prune(project: Project) -> None:
    """`git worktree prune`: forget worktrees whose folders are gone."""
    root = repo_root(project.repo_path) if project.repo_path else None
    if root is None:
        raise GitError("This project's folder isn't a git repository.")
    _git(root, "worktree", "prune")


# --------------------------------------------------------------------------- deleting a project


def has_folder(project: Project) -> bool:
    """Whether the project has a folder under Mercury's worktrees folder."""
    return _project_folder(project).is_dir()


def busy_sessions(session: Session, project: Project) -> int:
    """Worktree sessions of the project that Claude is still working in."""
    return sum(1 for ws, _ in _sessions(session, project) if ws.status in _ACTIVE)


def remove_for_project(session: Session, project: Project) -> list[str]:
    """Before a project is deleted: remove its worktree folders, keeping their branches. Returns what failed.

    The folders are Mercury's and nothing could show them once the project is gone. The branches are in the
    user's repo and hold any committed work, so they stay (`git branch -D` them by hand). Uncommitted work in
    the folders is lost; the UI says so before deleting.
    """
    problems: list[str] = []
    try:
        root, found = entries(session, project)
    except GitError as exc:  # the project's folder is gone or broken: delete its sessions' folders directly
        root, found = None, []
        problems.append(str(exc))
    done: set[str] = set()
    for e in found:
        if not e.mercury or e.kind == "branch":
            continue
        try:
            if e.kind == "worktree" and e.missing:
                continue  # pruned below
            remove_entry(root, e, delete_branch=False)
            if e.path:
                done.add(_norm(e.path))
        except (GitError, OSError) as exc:
            problems.append(f"{e.path}: {exc}")
    # Without a repo, remove the folders the project's sessions ran in.
    for _, root_run in _sessions(session, project):
        top = _top_folder(root_run.cwd)
        if top and _norm(top) not in done and Path(top).is_dir():
            try:
                remove_folder(top)
            except (GitError, OSError) as exc:
                problems.append(f"{top}: {exc}")
    if root is not None:
        _run(root, "worktree", "prune", ok=(0, 128))
    folder = _project_folder(project)
    try:
        folder.rmdir()  # only when empty
    except OSError:
        pass
    for p in problems:
        log.warning("cleaning up worktrees of project %s: %s", project.id, p)
    return problems
