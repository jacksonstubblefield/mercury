"""Creating projects: shared by the API and by agents moving work out of Scratch (services/move_out.py)."""

from __future__ import annotations

from sqlmodel import Session, func, select

from ..models import Project, ProjectCreate, ProjectKind
from . import gitinfo, personal


def detect_github_repo(project: Project) -> None:
    if project.kind == ProjectKind.code and project.repo_path and not project.github_repo:
        try:
            project.github_repo = gitinfo.repo_summary(project.repo_path, commit_limit=0)["github_repo"]
        except gitinfo.GitError:
            pass


def create(session: Session, body: ProjectCreate) -> Project:
    """Save a new project. `body.key` must already be checked (None: refs generates one)."""
    project = Project.model_validate(body.model_dump(exclude={"key"}), update={"key": body.key})
    detect_github_repo(project)
    last = session.exec(select(func.max(Project.position))).one()
    project.position = (last or 0) + 1  # new projects go to the bottom of their sidebar group
    session.add(project)
    session.flush()  # personal projects' folders are named by id
    personal.assign_folder(project)
    personal.prepare_folder(project)
    session.commit()
    session.refresh(project)
    return project
