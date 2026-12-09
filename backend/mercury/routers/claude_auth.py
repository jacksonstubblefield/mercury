from __future__ import annotations

from fastapi import APIRouter, HTTPException

from ..models import ClaudeAuthStatus, ClaudeLogin, ClaudeLoginCode
from ..services import claude_auth

router = APIRouter(prefix="/api/claude-auth", tags=["claude-auth"])


@router.get("", response_model=ClaudeAuthStatus)
def auth_status():
    """Who Claude Code is signed in as, and how an in-app sign-in is going."""
    return claude_auth.read_status()


@router.get("/login", response_model=ClaudeLogin)
def login_state():
    """How the in-app sign-in is going (cheap; poll this while it runs)."""
    return claude_auth.flow.state()


@router.post("/login", response_model=ClaudeLogin)
def start_login():
    """Run `claude auth login`: it opens the browser, and the URL comes back here in case it didn't."""
    return claude_auth.flow.start()


@router.post("/login/code", response_model=ClaudeLogin)
def submit_code(body: ClaudeLoginCode):
    """The code the sign-in page shows when it can't hand back to Mercury by itself."""
    try:
        return claude_auth.flow.submit_code(body.code)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/login/cancel", response_model=ClaudeLogin)
def cancel_login():
    return claude_auth.flow.cancel()
