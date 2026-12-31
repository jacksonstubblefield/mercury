"""GitHub access via the `gh` CLI, so Mercury reuses your existing `gh auth login`."""

from __future__ import annotations

import json
import os
import shutil
import subprocess


class GitHubError(RuntimeError):
    pass


def friendly_error(stderr: str, repo: str | None) -> str:
    """Turn gh's output into a message that says what's wrong and what to do about it."""
    low = stderr.lower()
    if "gh auth login" in low or "not logged in" in low or "authentication" in low:
        return "The GitHub CLI isn't signed in. Run `gh auth login` in a terminal, then refresh."
    if "could not resolve to a repository" in low or "http 404" in low:
        return (
            f"GitHub can't find {repo or 'this repository'}. Check the repository name in project Settings, "
            "or that the account `gh` is signed in to can see it."
        )
    if "has disabled issues" in low:
        return f"Issues are turned off for {repo} on GitHub."
    if "error connecting to" in low or "could not connect" in low or "timeout" in low:
        return "Couldn't reach GitHub. Check your internet connection and refresh."
    return stderr


def run_text(*args: str, repo: str | None = None, cwd: str | None = None, timeout: int = 30) -> str:
    """Run `gh` and return what it printed. `cwd` lets gh work out the repository from a checkout's remote."""
    if shutil.which("gh") is None:
        raise GitHubError("The GitHub CLI (gh) isn't installed. Install it from cli.github.com and run `gh auth login`.")
    try:
        proc = subprocess.run(
            ["gh", *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            env={**os.environ, "GH_PROMPT_DISABLED": "1"},  # fail rather than wait on a prompt no one sees
        )
    except subprocess.TimeoutExpired as exc:
        raise GitHubError("GitHub took too long to answer. Try refreshing in a moment.") from exc
    if proc.returncode != 0:
        err = proc.stderr.strip()
        raise GitHubError(friendly_error(err, repo) if err else f"gh {' '.join(args)} failed")
    return proc.stdout


def run_json(*args: str, repo: str | None = None, cwd: str | None = None) -> object:
    return json.loads(run_text(*args, repo=repo, cwd=cwd) or "null")


_gh = run_json


ISSUE_FIELDS = "number,title,body,state,url,labels,assignees,updatedAt"
PR_FIELDS = "number,title,state,url,headRefName,isDraft,author,updatedAt,reviewDecision"


def list_issues(repo: str, state: str = "open", limit: int = 100) -> list[dict]:
    return _gh("issue", "list", "--repo", repo, "--state", state, "--limit", str(limit), "--json", ISSUE_FIELDS, repo=repo)  # type: ignore[return-value]


def list_pulls(repo: str, state: str = "open", limit: int = 50) -> list[dict]:
    return _gh("pr", "list", "--repo", repo, "--state", state, "--limit", str(limit), "--json", PR_FIELDS, repo=repo)  # type: ignore[return-value]
