from __future__ import annotations

from fastapi import APIRouter, HTTPException

from ..models import CommandRunRead, CommandStart
from ..services import commands
from .deps import SessionDep, get_project_or_404

router = APIRouter(tags=["commands"])


@router.post("/api/projects/{project_id}/commands", response_model=CommandRunRead, status_code=201)
def run_command(project_id: int, body: CommandStart, session: SessionDep):
    """Run a code block's command in the project's folder (MER-43). Poll GET /api/commands/{id}."""
    project = get_project_or_404(session, project_id)
    try:
        return commands.runner.start(project.id, project.repo_path, body.command, body.shell)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get("/api/commands/{command_id}", response_model=CommandRunRead)
def read_command(command_id: int, since: int = 0):
    """The command's state, and its output from character `since` on."""
    run = commands.runner.get(command_id)
    if run is None:
        raise HTTPException(404, "That command isn't around any more.")
    return run.read(max(0, since))


@router.post("/api/commands/{command_id}/stop", response_model=CommandRunRead)
def stop_command(command_id: int, since: int = 0):
    run = commands.runner.stop(command_id, max(0, since))
    if run is None:
        raise HTTPException(404, "That command isn't around any more.")
    return run
