"""The user's rules (services/rules.py): project rules and app-wide ones (project_id null), and the rules Mercury
noticed in sessions for the user to accept or dismiss (services/rule_suggestions.py). Settings' "What Mercury
remembers" card and the session's "Remembered" card use it."""

from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, HTTPException
from sqlmodel import Session

from ..models import (
    AgentRun,
    Rule,
    RuleCreate,
    RuleLength,
    RuleRead,
    RuleSuggestion,
    RuleSuggestionAccept,
    RuleSuggestionRead,
    RuleLearning,
    RuleUpdate,
    SetupAnswers,
    SetupQuestion,
    SuggestionKind,
)
from ..services import agent_memory, preferences, rule_suggestions, setup_questions
from ..services import rules as rule_store
from ..services.session_index import root_of
from .deps import SessionDep, get_project_or_404

router = APIRouter(prefix="/api/rules", tags=["rules"])


def _get(session, rule_id: int) -> Rule:
    rule = session.get(Rule, rule_id)
    if rule is None:
        raise HTTPException(404, "Rule not found")
    return rule


def _read(session: Session, rule: Rule) -> RuleRead:
    """The rule with the session it was learned in (its project and title), for the page's link."""
    out = RuleRead.model_validate(rule, from_attributes=True)
    run = session.get(AgentRun, rule.source_run_id) if rule.source_run_id is not None else None
    if run is not None:
        out.source_project_id = run.project_id
        out.source_title = root_of(session, run).prompt.strip()[:200]
    return out


@router.get("", response_model=list[RuleRead])
def list_rules(session: SessionDep, project_id: Optional[int] = None, all: bool = False):
    """With project_id: the rules that project's runs get (its own and the app-wide ones). Without: app-wide only.
    all=true: every rule, every project's and the app-wide ones (Settings)."""
    if all:
        return [_read(session, r) for r in rule_store.every(session)]
    if project_id is not None:
        get_project_or_404(session, project_id)
    return [_read(session, r) for r in rule_store.for_project(session, project_id)]


@router.get("/length", response_model=RuleLength)
def rules_length(session: SessionDep, project_id: Optional[int] = None):
    """How long the rules a run gets are (with project_id: that project's runs, rules docs included; without:
    the app-wide rules alone), and what the length cut leaves out."""
    docs, docs_chars = 0, 0
    if project_id is not None:
        get_project_or_404(session, project_id)
        docs, docs_chars = agent_memory.rules_docs_length(session, project_id)
    return rule_store.length(rule_store.for_project(session, project_id), docs=docs, docs_chars=docs_chars)


@router.post("", response_model=RuleRead, status_code=201)
def create_rule(data: RuleCreate, session: SessionDep):
    try:
        rule = rule_store.create(session, data.text, why=data.why, level=data.level, project_id=data.project_id)
    except rule_store.RuleError as e:
        raise HTTPException(422, str(e)) from None
    return _read(session, rule)


@router.patch("/{rule_id}", response_model=RuleRead)
def update_rule(rule_id: int, data: RuleUpdate, session: SessionDep):
    rule = _get(session, rule_id)
    try:
        rule = rule_store.update(session, rule, data.model_dump(exclude_unset=True))
    except rule_store.RuleError as e:
        session.rollback()
        raise HTTPException(422, str(e)) from None
    return _read(session, rule)


@router.delete("/{rule_id}", status_code=204)
def delete_rule(rule_id: int, session: SessionDep):
    rule_store.delete(session, _get(session, rule_id))


# --------------------------------------------------------------------------- suggestions (MER-73)


def _read_suggestion(session: Session, sug: RuleSuggestion) -> RuleSuggestionRead:
    rule = session.get(Rule, sug.rule_id) if sug.rule_id is not None else None
    seen = sug.seen_in or []
    if sug.kind == SuggestionKind.promote and rule is not None:
        seen = rule_suggestions.rule_sessions(session, rule)  # how often the rule itself came up
    out = RuleSuggestionRead.model_validate(
        {**sug.model_dump(), "rule": _read(session, rule) if rule else None, "sessions": max(1, len(seen))}
    )
    run = session.get(AgentRun, sug.source_run_id) if sug.source_run_id is not None else None
    if run is not None:
        out.source_project_id = run.project_id
        out.source_title = root_of(session, run).prompt.strip()[:200]
    return out


def _get_suggestion(session, suggestion_id: int) -> RuleSuggestion:
    sug = session.get(RuleSuggestion, suggestion_id)
    if sug is None:
        raise HTTPException(404, "Suggestion not found")
    return sug


@router.get("/suggestions", response_model=list[RuleSuggestionRead])
def list_suggestions(session: SessionDep, project_id: Optional[int] = None, all: bool = False):
    """Waiting suggestions. With project_id: those noticed in that project. Without: the all-projects ones.
    all=true: every waiting suggestion, wherever it was noticed (Settings)."""
    if all:
        return [_read_suggestion(session, g) for g in rule_suggestions.pending(session, project_id, every=True)]
    if project_id is not None:
        get_project_or_404(session, project_id)
        if preferences.rule_learning() == RuleLearning.off:
            return []  # the Overview card stays out of the way; Settings (all=true) still lists what's waiting
    return [_read_suggestion(session, g) for g in rule_suggestions.pending(session, project_id)]


@router.get("/suggestions/{suggestion_id}", response_model=RuleSuggestionRead)
def read_suggestion(suggestion_id: int, session: SessionDep):
    """One suggestion as it is now, answered or not (the session's "Remember this?" card)."""
    return _read_suggestion(session, _get_suggestion(session, suggestion_id))


@router.post("/suggestions/{suggestion_id}/accept", response_model=RuleRead)
def accept_suggestion(suggestion_id: int, data: RuleSuggestionAccept, session: SessionDep):
    """Make it a rule, or apply it to the rule it's about, with the user's changes. Returns the rule."""
    sug = _get_suggestion(session, suggestion_id)
    try:
        rule = rule_suggestions.accept(session, sug, data)
    except rule_store.RuleError as e:
        session.rollback()
        raise HTTPException(422, str(e)) from None
    return _read(session, rule)


@router.post("/suggestions/{suggestion_id}/dismiss", status_code=204)
def dismiss_suggestion(suggestion_id: int, session: SessionDep):
    """It won't be suggested again."""
    try:
        rule_suggestions.dismiss(session, _get_suggestion(session, suggestion_id))
    except rule_store.RuleError as e:
        raise HTTPException(422, str(e)) from None


# --------------------------------------------------------------------------- project setup questions (MER-74)


@router.get("/setup/{project_id}", response_model=list[SetupQuestion])
def setup_questions_for(project_id: int, session: SessionDep):
    """The optional questions to ask after creating this project (none already answered by a rule, and none
    unless the user lets Mercury ask, MER-75)."""
    if preferences.rule_learning() != RuleLearning.ask:
        get_project_or_404(session, project_id)
        return []
    return setup_questions.for_project(session, get_project_or_404(session, project_id))


@router.post("/setup/{project_id}", response_model=list[RuleRead])
def answer_setup_questions(project_id: int, data: SetupAnswers, session: SessionDep):
    """Save the picked answers as rules. Returns the rules made."""
    project = get_project_or_404(session, project_id)
    try:
        made = setup_questions.answer(session, project, data.answers, data.everywhere)
    except rule_store.RuleError as e:
        session.rollback()
        raise HTTPException(422, str(e)) from None
    return [_read(session, r) for r in made]


# Last, so "/{rule_id}" doesn't catch /length and /suggestions.
@router.get("/{rule_id}", response_model=RuleRead)
def read_rule(rule_id: int, session: SessionDep):
    """One rule as it is now (the session's "Remembered" card shows later edits, or that it's gone)."""
    return _read(session, _get(session, rule_id))
