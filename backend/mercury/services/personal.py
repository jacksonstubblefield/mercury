"""Personal projects: projects about something in the user's life rather than a codebase.

They have a board, docs and agent sessions, but no git, Source Control or GitHub. Agents still
need a folder to work in, so unless the user picks one, each personal project gets its own,
``<data dir>/projects/<id>``. It's stored as the project's ``repo_path`` (like Scratch's folder),
because a Claude session can only be resumed from the folder it ran in.
"""

from __future__ import annotations

from pathlib import Path

from .. import config
from ..models import Project, ProjectKind


def default_folder(project_id: int) -> Path:
    return config.data_dir() / "projects" / str(project_id)


def is_default_folder(project: Project) -> bool:
    return project.id is not None and project.repo_path == str(default_folder(project.id))


def assign_folder(project: Project) -> None:
    """Give a personal project without a folder Mercury's own. A coding project that still points at
    Mercury's folder (it was personal) loses it, so it asks for a real repo instead. Needs the project's id."""
    if project.kind == ProjectKind.personal and not (project.repo_path or "").strip():
        project.repo_path = str(default_folder(project.id))  # type: ignore[arg-type]
    elif project.kind == ProjectKind.code and is_default_folder(project):
        project.repo_path = None


def prepare_folder(project: Project) -> None:
    """Make sure Mercury's folder for a personal project exists. A folder the user chose is left to them."""
    if project.kind == ProjectKind.personal and is_default_folder(project):
        default_folder(project.id).mkdir(parents=True, exist_ok=True)  # type: ignore[arg-type]
