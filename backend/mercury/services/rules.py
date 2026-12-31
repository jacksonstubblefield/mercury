"""The user's rules: short items with a level and a scope, given to every run (MER-71; design in MER-D39).

A rule belongs to one project (``project_id``) or to every project (``project_id`` None, "app-wide"),
Scratch included. Its level is wording to the model, not a guarantee:

- always: follow it every time; if you can't, stop and ask. Never cut for length.
- usually: the default; depart from it for a good reason, and say so.
- leaning: a tie-breaker only, never a reason to go against a request.

Always rules have no cap. Usually and leaning rules share ``BUDGET_CHARS``; when they don't fit, leaning rules
lose their why (oldest first), then leaning rules are dropped (oldest first), then usually rules lose their why,
then usually rules are dropped. Agents can always see every rule with the list_rules tool.

Rules docs (``DocKind.rules``) from before rule items keep working next to them (services/agent_memory.py).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, Optional

from sqlmodel import Session, or_, select

from ..models import Project, Rule, RuleLength, RuleLevel, RuleSuggestion, SuggestionStatus, utcnow

BUDGET_CHARS = 8_000  # usually + leaning rules, as rendered
# Past this many characters of rules in a run (rule items + rules docs), the Settings' rules list suggests tidying: long
# "do this" lists get followed less reliably, even when nothing is cut.
LONG_CHARS = 6_000
MAX_TEXT_CHARS = 500
MAX_WHY_CHARS = 500

LEVELS = list(RuleLevel)  # always, usually, leaning: the order they're shown in
_RANK = {level: i for i, level in enumerate(LEVELS)}

# Each level's heading and what it asks of the agent.
_LEVEL_TEXT = {
    RuleLevel.always: (
        "Always: follow every time",
        "Follow these every time. If you can't (the request goes against one, or it can't be done here), stop and "
        "ask the user before going on; never skip one quietly.",
    ),
    RuleLevel.usually: (
        "Usually: the default",
        "Do these unless there's a good reason not to in this case. When you depart from one, say so and why.",
    ),
    RuleLevel.leaning: (
        "Leaning: tie-breakers",
        "What the user tends to like. Use them only to choose between options that are otherwise equal, never as a "
        "reason to go against what the user asks or against a rule above.",
    ),
}


class RuleError(ValueError):
    pass


# --------------------------------------------------------------------------- reading and writing


def visible(project_id: Optional[int]):
    """The filter for rules a project's runs get: its own and the app-wide ones."""
    if project_id is None:
        return Rule.project_id.is_(None)
    return or_(Rule.project_id == project_id, Rule.project_id.is_(None))


def ordered(rules: Iterable[Rule]) -> list[Rule]:
    """Display order: by level, the project's own rules before app-wide ones, then oldest first."""
    return sorted(rules, key=lambda r: (_RANK[r.level], r.project_id is None, r.created_at, r.id or 0))


def for_project(s: Session, project_id: Optional[int]) -> list[Rule]:
    return ordered(s.exec(select(Rule).where(visible(project_id))).all())


def every(s: Session) -> list[Rule]:
    """All the user's rules, every project's and the app-wide ones."""
    return ordered(s.exec(select(Rule)).all())


def get(s: Session, project_id: Optional[int], rule_id: Any) -> Optional[Rule]:
    """A rule this project's runs can see and change, or None."""
    try:
        rid = int(str(rule_id).strip().lstrip("#"))
    except (TypeError, ValueError):
        return None
    rule = s.get(Rule, rid)
    if rule is None or (rule.project_id is not None and rule.project_id != project_id):
        return None
    return rule


def _text(value: Any, name: str, limit: int, required: bool) -> str:
    text = " ".join(str(value or "").split())  # one line each, so the prompt stays a tidy list
    if required and not text:
        raise RuleError(f"A rule needs its {name}.")
    if len(text) > limit:
        raise RuleError(f"Keep a rule's {name} under {limit} characters (it's {len(text)}); one rule per item.")
    return text


def _level(value: Any) -> RuleLevel:
    if isinstance(value, RuleLevel):
        return value
    try:
        return RuleLevel(str(value).strip().lower())
    except ValueError:
        raise RuleError(f"level must be one of: {', '.join(l.value for l in LEVELS)}.") from None


def clean(text: Any, why: Any = "", level: Any = RuleLevel.usually) -> tuple[str, str, RuleLevel]:
    """A rule's text, why and level, checked and tidied as create() would store them. Raises RuleError."""
    return _text(text, "text", MAX_TEXT_CHARS, True), _text(why, "why", MAX_WHY_CHARS, False), _level(level)


def _scope(s: Session, project_id: Optional[int]) -> Optional[int]:
    if project_id is not None and s.get(Project, project_id) is None:
        raise RuleError("Project not found.")
    return project_id


def create(
    s: Session,
    text: Any,
    *,
    why: Any = "",
    level: Any = RuleLevel.usually,
    project_id: Optional[int] = None,
    source_run_id: Optional[int] = None,
) -> Rule:
    rule = Rule(
        text=_text(text, "text", MAX_TEXT_CHARS, True),
        why=_text(why, "why", MAX_WHY_CHARS, False),
        level=_level(level),
        project_id=_scope(s, project_id),
        source_run_id=source_run_id,
    )
    s.add(rule)
    s.commit()
    s.refresh(rule)
    return rule


def update(s: Session, rule: Rule, changes: dict[str, Any]) -> Rule:
    """Apply the changes given (text, why, level, project_id; project_id None makes it app-wide)."""
    if "text" in changes and changes["text"] is not None:
        rule.text = _text(changes["text"], "text", MAX_TEXT_CHARS, True)
    if "why" in changes and changes["why"] is not None:
        rule.why = _text(changes["why"], "why", MAX_WHY_CHARS, False)
    if "level" in changes and changes["level"] is not None:
        rule.level = _level(changes["level"])
    if "project_id" in changes:
        rule.project_id = _scope(s, changes["project_id"])
    rule.updated_at = utcnow()
    s.add(rule)
    s.commit()
    s.refresh(rule)
    return rule


def delete(s: Session, rule: Rule) -> None:
    """Delete it. Pending suggestions about it go too; the rest count as dismissed from now on, so a rule the
    user deleted isn't suggested to them again (services/rule_suggestions.py)."""
    for sug in s.exec(select(RuleSuggestion).where(RuleSuggestion.rule_id == rule.id)).all():
        if sug.status == SuggestionStatus.pending:
            s.delete(sug)
        else:
            sug.status, sug.rule_id = SuggestionStatus.dismissed, None
            s.add(sug)
    s.delete(rule)
    s.commit()


def duplicate(s: Session, project_id: Optional[int], text: str) -> Optional[Rule]:
    """A visible rule with the same text (ignoring case and spacing)."""
    norm = " ".join(text.split()).lower()
    return next((r for r in for_project(s, project_id) if " ".join(r.text.split()).lower() == norm), None)


# --------------------------------------------------------------------------- what runs are told


def line(rule: Rule, with_why: bool = True) -> str:
    scope = "this project" if rule.project_id is not None else "all projects"
    why = f" Why: {rule.why}" if with_why and rule.why else ""
    return f"- {rule.text}{why} (rule {rule.id}, {scope})"


@dataclass
class Fitted:
    rules: list[Rule]  # the ones shown, in display order
    no_why: set[int] = field(default_factory=set)  # ids of rules shown without their why
    dropped: dict[RuleLevel, int] = field(default_factory=dict)

    def shown(self, rule: Rule) -> str:
        return line(rule, rule.id not in self.no_why)


def fit(rules: list[Rule], budget: int = BUDGET_CHARS) -> Fitted:
    """Which rules to show, and which with their why, so usually + leaning rules fit the budget.

    Always rules are all shown. Leaning rules are shortened, then dropped, before usually rules are touched;
    within a level the least recently changed go first."""
    out = Fitted(rules=ordered(rules))
    flex = [r for r in out.rules if r.level != RuleLevel.always]
    used = sum(len(line(r)) + 1 for r in flex)
    for level in (RuleLevel.leaning, RuleLevel.usually):
        oldest = sorted((r for r in flex if r.level == level), key=lambda r: (r.updated_at, r.id or 0))
        for r in oldest:  # shorten: drop the why
            if used <= budget:
                break
            if r.why:
                used -= len(line(r)) - len(line(r, False))
                out.no_why.add(r.id)
        for r in oldest:  # then drop the rule
            if used <= budget:
                break
            used -= len(out.shown(r)) + 1
            out.rules.remove(r)
            out.no_why.discard(r.id)
            out.dropped[level] = out.dropped.get(level, 0) + 1
    return out


def render(rules: list[Rule], *, tools: str | None = None, budget: int = BUDGET_CHARS) -> str:
    """The rules section of a run's instructions, or "" without rules.

    tools: the prefix of the rule tools (e.g. "mcp__mercury__") when the run has them."""
    if not rules:
        return ""
    fitted = fit(rules, budget)
    parts = [
        "\n## The user's rules (follow each at its level)",
        "Rules the user has set for this project and for all their projects. When two disagree, the higher "
        "level wins; at the same level, the project rule wins over the all-projects one."
        + (f" Change them with {tools}update_rule (by rule id) and add new ones with add_rule." if tools else ""),
    ]
    for level in LEVELS:
        shown = [r for r in fitted.rules if r.level == level]
        if not shown:
            continue
        heading, ask = _LEVEL_TEXT[level]
        parts.append(f"\n### {heading}\n{ask}\n" + "\n".join(fitted.shown(r) for r in shown))
    if fitted.no_why or fitted.dropped:
        cut = [f"{n} {level.value}" for level, n in fitted.dropped.items()]
        note = "[Rules cut for length: " + (", ".join(cut) + " rule(s) left out" if cut else "")
        if fitted.no_why:
            note += ("; " if cut else "") + f"{len(fitted.no_why)} shown without their why"
        note += f". {tools}list_rules shows them all.]" if tools else ".]"
        parts.append(note)
    return "\n".join(parts)


def length(rules: list[Rule], *, docs: int = 0, docs_chars: int = 0, budget: Optional[int] = None) -> RuleLength:
    """How long these rules (and the rules docs next to them) are in a run, and what the cut leaves out."""
    budget = BUDGET_CHARS if budget is None else budget
    always = sum(len(line(r)) + 1 for r in rules if r.level == RuleLevel.always)
    flex = sum(len(line(r)) + 1 for r in rules if r.level != RuleLevel.always)
    fitted = fit(rules, budget)
    cut_rules = sum(fitted.dropped.values())
    total = always + flex + docs_chars
    status = "cut" if cut_rules or fitted.no_why else "long" if total > LONG_CHARS else "ok"
    return RuleLength(
        rules=len(rules),
        chars=always + flex,
        always_chars=always,
        flex_chars=flex,
        budget=budget,
        cut_rules=cut_rules,
        cut_whys=len(fitted.no_why),
        docs=docs,
        docs_chars=docs_chars,
        total_chars=total,
        long_chars=LONG_CHARS,
        status=status,
    )
