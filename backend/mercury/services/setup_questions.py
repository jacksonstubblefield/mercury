"""A few optional questions when a project is created, whose answers become its first rules (MER-74; MER-D39).

Different questions for code and personal projects, two or three each, every one skippable. Each choice is a rule
(or nothing, for "no preference"); answering saves them at level usually, for the project or, when the user ticks
it, for every project. A question whose answer is already a rule the project's runs get (most often an app-wide
one from an earlier project's setup) isn't asked again.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from sqlmodel import Session

from ..models import Project, ProjectKind, Rule, RuleLevel, SetupChoice, SetupQuestion
from . import rules as rule_store


@dataclass(frozen=True)
class _Choice:
    id: str
    label: str
    rule: str


@dataclass(frozen=True)
class _Question:
    id: str
    question: str
    choices: tuple[_Choice, ...]


# The same question (and rules) for both kinds, so an answer kept for every project counts for both.
_ASK = _Question(
    "ask",
    "How much should agents ask versus just do?",
    (
        _Choice("big", "Ask before anything big", "Check with me before anything big or hard to undo; just do the small stuff."),
        _Choice("unclear", "Ask when it's unclear", "Only ask when something is really unclear; otherwise make a sensible call and say what you chose."),
        _Choice("do", "Just do it", "Don't stop to ask; make your best call, keep going, and tell me what you decided at the end."),
    ),
)

CODE: tuple[_Question, ...] = (
    _Question(
        "tests",
        "Should agents run the tests before they say they're done?",
        (
            _Choice("always", "Yes, every time", "Run the tests before saying the work is done."),
            _Choice("big", "For bigger changes", "Run the tests before finishing bigger changes; small ones can skip them."),
            _Choice("no", "No, I'll run them", "Don't run the tests unless I ask; I run them myself."),
        ),
    ),
    _Question(
        "commit",
        "When the work's done, should agents commit it?",
        (
            _Choice("commit", "Commit it", "Commit your changes when the work is done, with a short message."),
            _Choice("leave", "Leave it for me", "Don't commit; leave the changes for me to review and commit."),
        ),
    ),
    _ASK,
)

PERSONAL: tuple[_Question, ...] = (
    _ASK,
    _Question(
        "length",
        "How should agents write to you?",
        (
            _Choice("short", "Short and to the point", "Keep replies short and to the point."),
            _Choice("detailed", "Detailed, with the reasoning", "Give detailed replies that explain the reasoning."),
        ),
    ),
    _Question(
        "board",
        "Should agents add next steps to the board?",
        (
            _Choice("yes", "Yes, as they come up", "When next steps come up, add them as tasks on the board."),
            _Choice("ask", "Only when I ask", "Only add tasks to the board when I ask."),
        ),
    ),
)


def _questions(project: Project) -> tuple[_Question, ...]:
    return PERSONAL if project.kind == ProjectKind.personal else CODE


def _answered(s: Session, project: Project, q: _Question) -> bool:
    return any(rule_store.duplicate(s, project.id, c.rule) is not None for c in q.choices)


def for_project(s: Session, project: Project) -> list[SetupQuestion]:
    """The questions to ask for this project: its kind's, minus those already answered by a rule. None for Scratch."""
    if project.scratch:
        return []
    return [
        SetupQuestion(
            id=q.id,
            question=q.question,
            choices=[SetupChoice(id=c.id, label=c.label, rule=c.rule) for c in q.choices],
        )
        for q in _questions(project)
        if not _answered(s, project, q)
    ]


def answer(s: Session, project: Project, answers: dict[str, Optional[str]], everywhere: bool = False) -> list[Rule]:
    """Save the picked choices as rules (level usually; for the project, or every project). Unknown or empty
    answers are skipped, and so is a choice that's already a rule. Returns the rules made."""
    made: list[Rule] = []
    by_id = {q.id: q for q in _questions(project)}
    for qid, cid in answers.items():
        q = by_id.get(qid)
        choice = next((c for c in q.choices if c.id == cid), None) if q is not None and cid else None
        if choice is None or rule_store.duplicate(s, project.id, choice.rule) is not None:
            continue
        made.append(
            rule_store.create(
                s, choice.rule, level=RuleLevel.usually, project_id=None if everywhere else project.id
            )
        )
    return made
