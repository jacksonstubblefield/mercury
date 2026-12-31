"""Finishing a worktree session (MER-85, MER-D41): its branch's changes, then commit, merge, open a PR or discard.

A worktree session (services/workspaces.py) works on its own branch, `mercury/<task ref>`, in a folder under
<data dir>/worktrees. Once it's done the user takes the work somewhere:

- **Commit** whatever the agent left uncommitted, in the worktree.
- **Merge** the branch into the branch it started from, in the main checkout. Conflicts are checked first with
  `git merge-tree`, which touches no files: on a conflict nothing changes and the conflicting files are returned,
  so the user (or the agent, in the worktree) can resolve them. Mercury never picks a side.
- **Push and open a PR** with the `gh` CLI.
- **Discard**: remove the worktree folder and delete the local branch (a pushed branch stays on the remote).

Everything here is found from the session's branch name, so it works for any run of the session.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

from . import github
from . import source_control as scm
from .gitinfo import GitError
from .source_control import SLOW_TIMEOUT, _git, _run
from .workspaces import BRANCH_PREFIX, in_worktrees_dir, remove_worktree

MAX_COMMITS = 50


@dataclass
class SessionBranch:
    root: str  # the main checkout's top folder
    branch: str  # the session's branch
    base: str  # the branch (or commit) it started from
    path: str | None  # the worktree's folder, while it's still there


def _norm(p: str) -> str:
    return os.path.normcase(os.path.normpath(p))


def _worktrees(root: str) -> list[dict]:
    """`git worktree list --porcelain`, one dict per worktree. The first is the main checkout."""
    out: list[dict] = []
    cur: dict = {}
    for line in _git(root, "worktree", "list", "--porcelain").splitlines():
        if not line.strip():
            if cur:
                out.append(cur)
            cur = {}
            continue
        key, _, value = line.partition(" ")
        cur[key] = value or True
    if cur:
        out.append(cur)
    return out


def locate(root: str, branch: str, base: str) -> SessionBranch:
    """The session's branch and, if it's still there, its worktree folder."""
    path = None
    for wt in _worktrees(root)[1:]:
        if wt.get("branch") == f"refs/heads/{branch}" and "prunable" not in wt and Path(wt["worktree"]).is_dir():
            path = str(Path(wt["worktree"]))
            break
    return SessionBranch(root=root, branch=branch, base=base, path=path)


def _rev(root: str, rev: str) -> str | None:
    proc = _run(root, "rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}", ok=(0, 1, 128))
    if proc.returncode != 0:
        return None
    return proc.stdout.strip() or None


def _is_branch(root: str, name: str) -> bool:
    return _run(root, "show-ref", "--verify", "--quiet", f"refs/heads/{name}", ok=(0, 1)).returncode == 0


def _current_branch(root: str) -> str | None:
    proc = _run(root, "symbolic-ref", "--short", "-q", "HEAD", ok=(0, 1))
    return proc.stdout.strip() or None


def _name_status(root: str, *revs: str) -> list[dict]:
    """`git diff --name-status` as [{path, status, orig_path}]."""
    tokens = _git(root, "diff", "--name-status", "-z", "-M", "--no-color", *revs).split("\0")
    out: list[dict] = []
    i = 0
    while i < len(tokens):
        code = tokens[i]
        i += 1
        if not code:
            continue
        if code[0] in "RC":
            orig, path = tokens[i], tokens[i + 1]
            i += 2
            out.append({"path": path, "status": code[0], "orig_path": orig})
        else:
            out.append({"path": tokens[i], "status": code[0], "orig_path": None})
            i += 1
    return out


def _uncommitted(st: dict) -> list[dict]:
    seen: dict[str, dict] = {}
    for f in [*st["conflicted"], *st["staged"], *st["unstaged"], *st["untracked"]]:
        seen.setdefault(f["path"], {"path": f["path"], "status": f["status"]})
    return sorted(seen.values(), key=lambda f: f["path"])


def status(sb: SessionBranch) -> dict:
    """Where the session's branch stands against its base: commits, changed files, uncommitted work."""
    root = sb.root
    tip = _rev(root, f"refs/heads/{sb.branch}")
    base_tip = _rev(root, f"refs/heads/{sb.base}") or _rev(root, sb.base)
    result: dict = {
        "branch": sb.branch,
        "base": sb.base,
        "base_is_branch": _is_branch(root, sb.base),
        "base_exists": base_tip is not None,
        "path": sb.path,
        "exists": sb.path is not None,
        "branch_exists": tip is not None,
        "main_branch": _current_branch(root),
        "ahead": 0,
        "behind": 0,
        "commits": [],
        "files": [],
        "uncommitted": [],
        "upstream": None,
        "unpushed": None,
        "remotes": [r for r in _git(root, "remote").splitlines() if r],
    }
    if tip is None:
        return result
    wt_status = scm.status(sb.path) if sb.path else None
    if wt_status:
        result["uncommitted"] = _uncommitted(wt_status)
        result["upstream"] = wt_status["upstream"]
        result["unpushed"] = wt_status["ahead"] if wt_status["upstream"] else None
    if base_tip is None:
        return result
    ahead, behind = (int(n) for n in _git(root, "rev-list", "--left-right", "--count", f"{tip}...{base_tip}").split())
    result["ahead"], result["behind"] = ahead, behind
    log = _git(root, "log", f"-n{MAX_COMMITS}", "--format=%h%x1f%s%x1f%cI", f"{base_tip}..{tip}")
    result["commits"] = [
        dict(zip(("sha", "subject", "date"), line.split("\x1f"))) for line in log.splitlines() if line.strip()
    ]
    merge_base = _git(root, "merge-base", base_tip, tip, ok=(0, 1)).strip()
    if merge_base:
        if sb.path:  # the worktree as it is now, uncommitted changes included
            files = _name_status(sb.path, merge_base)
            known = {f["path"] for f in files}
            files += [{"path": f["path"], "status": "U", "orig_path": None} for f in wt_status["untracked"] if f["path"] not in known]
        else:
            files = _name_status(root, merge_base, tip)
        result["files"] = sorted(files, key=lambda f: f["path"])
    return result


def merge_base(sb: SessionBranch) -> str:
    """Where the branch left its base, for "what did this session change" diffs."""
    base_tip = _rev(sb.root, f"refs/heads/{sb.base}") or _rev(sb.root, sb.base)
    if base_tip is None:
        raise GitError(f"The base branch {sb.base} doesn't exist anymore.")
    return _git(sb.root, "merge-base", base_tip, f"refs/heads/{sb.branch}").strip()


def require_worktree(sb: SessionBranch) -> str:
    if sb.path is None:
        raise GitError("This session's worktree has been removed.")
    return sb.path


def _needs_commit(sb: SessionBranch, doing: str) -> None:
    if sb.path and _uncommitted(scm.status(sb.path)):
        raise GitError(f"The worktree has uncommitted changes. Commit them first, or they won't be in the {doing}.")


# --------------------------------------------------------------------------- merge


def conflicts(root: str, base: str, branch: str) -> list[str] | None:
    """Files that would conflict merging `branch` into `base`, without touching any checkout.

    None when this git is too old for `merge-tree --write-tree` (2.38+), so the caller has to try the merge.
    """
    proc = _run(
        root, "merge-tree", "--write-tree", "--name-only", "--no-messages", "-z", base, branch, ok=(0, 1, 128, 129)
    )
    if proc.returncode == 0:
        return []
    if proc.returncode != 1:
        return None
    names = [n for n in proc.stdout.split("\0")[1:] if n]
    return sorted(set(names))


def merge(sb: SessionBranch) -> dict:
    """Merge the session's branch into its base in the main checkout, unless that would conflict.

    Returns {"merged": True, "output"} or {"merged": False, "conflicts": [...]}; on a conflict nothing changes.
    """
    root = sb.root
    if not _is_branch(root, sb.base):
        raise GitError(f"This session started from {sb.base}, which isn't a branch, so there's nothing to merge into.")
    if _rev(root, f"refs/heads/{sb.branch}") is None:
        raise GitError(f"The branch {sb.branch} doesn't exist anymore.")
    current = _current_branch(root)
    if current != sb.base:
        on = f"on {current}" if current else "not on a branch"
        raise GitError(
            f"The main folder is {on}, not {sb.base}. Switch it back to {sb.base} to merge, or open a PR instead."
        )
    if _rev(root, "MERGE_HEAD") is not None or scm.status(root)["conflicted"]:
        raise GitError("The main folder is in the middle of a merge. Finish or abort it first.")
    _needs_commit(sb, "merge")
    if int(_git(root, "rev-list", "--count", f"{sb.base}..{sb.branch}").strip() or 0) == 0:
        raise GitError(f"Nothing to merge: {sb.base} already has every commit on {sb.branch}.")

    found = conflicts(root, sb.base, sb.branch)
    if found:
        return {"merged": False, "conflicts": found}

    proc = _run(root, "merge", "--no-edit", sb.branch, timeout=SLOW_TIMEOUT, ok=(0, 1, 2, 128))
    output = (proc.stdout + proc.stderr).strip()
    if proc.returncode == 0:
        return {"merged": True, "output": output}
    # merge-tree said it was clean (or this git can't tell): a conflict now still stops and is undone.
    conflicted = [f["path"] for f in scm.status(root)["conflicted"]]
    if conflicted:
        _run(root, "merge", "--abort", ok=(0, 128))
        return {"merged": False, "conflicts": sorted(conflicted)}
    if "would be overwritten" in output:
        files = [ln.strip() for ln in output.splitlines() if ln.startswith(("\t", "    "))]
        raise GitError(
            "The main folder has uncommitted changes to files this branch also changes"
            + (f" ({', '.join(files)})" if files else "")
            + ". Commit or stash them there first."
        )
    raise GitError(output or f"git merge {sb.branch} failed")


# --------------------------------------------------------------------------- push and open a PR

_URL = re.compile(r"https://\S+/pull/\d+")


def push_and_open_pr(sb: SessionBranch, title: str, body: str, repo: str | None) -> dict:
    """Push the branch and open a PR into its base. An existing PR for the branch is returned instead."""
    path = require_worktree(sb)
    if not _is_branch(sb.root, sb.base):
        raise GitError(f"This session started from {sb.base}, which isn't a branch, so a PR has nothing to target.")
    _needs_commit(sb, "PR")
    if int(_git(sb.root, "rev-list", "--count", f"{sb.base}..{sb.branch}").strip() or 0) == 0:
        raise GitError(f"There's nothing to open a PR for: {sb.branch} has no commits that {sb.base} doesn't.")
    pushed = scm.push(path)["output"]
    args = ["pr", "create", "--base", sb.base, "--head", sb.branch]
    args += ["--title", title.strip(), "--body", body] if title.strip() else ["--fill"]
    if repo:
        args += ["--repo", repo]
    try:
        out = github.run_text(*args, cwd=path, repo=repo, timeout=90)
    except github.GitHubError as exc:
        existing = _URL.search(str(exc)) if "already exists" in str(exc) else None
        if existing is None:
            raise
        return {"url": existing.group(0), "created": False, "output": pushed}
    found = _URL.search(out)
    return {"url": found.group(0) if found else out.strip(), "created": True, "output": pushed}


def find_pr(sb: SessionBranch, repo: str | None) -> dict | None:
    """The newest PR from the session's branch, if there is one."""
    args = ["pr", "list", "--head", sb.branch, "--state", "all", "--limit", "1", "--json", "number,title,state,url,isDraft"]
    if repo:
        args += ["--repo", repo]
    found = github.run_json(*args, cwd=sb.path or sb.root, repo=repo)
    return found[0] if isinstance(found, list) and found else None


# --------------------------------------------------------------------------- discard


def discard(sb: SessionBranch) -> None:
    """Remove the session's worktree folder and delete its local branch, uncommitted work and all."""
    if not sb.branch.startswith(BRANCH_PREFIX):
        raise GitError(f"{sb.branch} isn't a branch Mercury made, so it won't delete it.")
    if _current_branch(sb.root) == sb.branch:
        raise GitError(f"The main folder has {sb.branch} checked out. Switch it to another branch first.")
    if sb.path is not None:
        if not in_worktrees_dir(sb.path):
            raise GitError(f"The worktree {sb.path} isn't one Mercury made, so it won't delete it.")
        remove_worktree(sb.root, sb.path)
    else:
        _git(sb.root, "worktree", "prune")  # forget a folder that was deleted by hand
    if _is_branch(sb.root, sb.branch):
        _git(sb.root, "branch", "-D", sb.branch)
