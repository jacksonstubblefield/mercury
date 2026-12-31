"""Rules Mercury noticed in sessions, waiting for the user to accept or dismiss them (MER-73; design in MER-D39).

No extra Claude call: the end-of-run summary call (services/session_summaries.py) is given the known rules and
suggestions (``known_section``) and asked for up to 3 "Rule (<level>, <scope>[, same as rule N]): ..." lines
next to its summary. ``record`` turns them into suggestions; nothing becomes a rule until the user accepts it.

- The level comes from the wording: "always" / "never" or a correction after a mistake → always; anything else
  → leaning. Usually is only ever suggested for a leaning that came up in ``RAISE_AFTER`` sessions.
- A candidate that's already a rule is a sighting of it (``Rule.seen_in``). When it adds something, it's a
  merge suggestion (reword that rule) instead of a near-duplicate. A sighting can lead to a promote suggestion:
  a leaning seen in ``RAISE_AFTER`` sessions → usually, an always-worded correction of a lower rule → always.
  Nothing moves up on its own.
- One already suggested (pending) gets the sighting instead. Dismissed ones are never suggested again.
- Matching: the model's "same as" / "adds to" references first, then word overlap (``similar``) as a backstop.
- Sightings count sessions (by their first run's id), so a follow-up's summary of the same session doesn't count
  twice, and a rule an agent recorded in this very session isn't a sighting of itself.

Shares the end-of-run pass with MER-56 (suggested doc updates), which isn't built.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Iterable, Optional

from sqlmodel import Session, or_, select

from ..models import (
    AgentRun,
    Rule,
    RuleLevel,
    RuleSuggestion,
    RuleSuggestionAccept,
    SuggestionKind,
    SuggestionStatus,
    utcnow,
)
from . import rules as rule_store

RAISE_AFTER = 3  # sessions a leaning comes up in before it's suggested for Usually
MAX_PER_SESSION = 3
MAX_KNOWN_CHARS = 8_000  # known rules + suggestions in the summary prompt
MAX_KNOWN_DISMISSED = 40  # the newest dismissed ones; older ones are still caught by ``similar``
SAME_WORDS = 0.6  # word overlap (Jaccard) at which two rules say the same thing
SAME_CHARS = 0.85  # or character similarity
_RANK = {RuleLevel.leaning: 0, RuleLevel.usually: 1, RuleLevel.always: 2}


@dataclass
class Candidate:
    """One Rule line from the summary reply."""

    text: str
    why: str = ""
    level: RuleLevel = RuleLevel.leaning
    everywhere: bool = False
    rule_id: Optional[int] = None  # "same as rule N" / "adds to rule N"
    suggestion_id: Optional[int] = None  # "same as suggestion N"
    adds: bool = False  # "adds to": text is the known rule rewritten to take this in


# --------------------------------------------------------------------------- reading the reply

_HEAD = re.compile(r"^[\s*-]*\**\s*rule\b\s*(?:\(([^)]*)\))?\s*\**\s*:\s*\**\s*(.*)$", re.IGNORECASE)
_WHY = re.compile(r"\s*\**\bwhy\b\**\s*:\s*\**\s*", re.IGNORECASE)
_REF = re.compile(r"\b(same as|adds? to)\s+(rule|suggestion)\s*#?\s*(\d+)", re.IGNORECASE)
_EMPTY = re.compile(r"^(none|nothing|n/?a)\W*$", re.IGNORECASE)


def _clip(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def parse(line: str) -> Optional[Candidate]:
    """A Candidate from one "Rule (always, everywhere, same as rule 3): ... Why: ..." line, or None."""
    m = _HEAD.match(line)
    if not m:
        return None
    tags = (m.group(1) or "").lower()
    pieces = _WHY.split(m.group(2), maxsplit=1)
    text = pieces[0].strip(" *\"'“”")
    why = pieces[1].strip(" *\"'“”") if len(pieces) > 1 else ""
    if not text or _EMPTY.match(text):
        return None
    c = Candidate(
        text=_clip(text, rule_store.MAX_TEXT_CHARS),
        why=_clip(why, rule_store.MAX_WHY_CHARS),
        # Only always or leaning: usually is for a leaning that keeps coming up, which record() decides.
        level=RuleLevel.always if re.search(r"\balways\b", tags) else RuleLevel.leaning,
        everywhere=bool(re.search(r"\b(everywhere|all projects|every project|app-wide|global)\b", tags)),
    )
    ref = _REF.search(tags)
    if ref:
        if ref.group(2) == "rule":
            c.rule_id = int(ref.group(3))
            c.adds = ref.group(1).startswith("add")
        else:
            c.suggestion_id = int(ref.group(3))
    return c


# --------------------------------------------------------------------------- matching

_STOP = set(
    "a an the and or but to of in on for with by at as is are be it its this that these those do does don't dont "
    "not no never always when what which who you your yours agent agents user user's them they their there than "
    "then so if any all every each should must can will just only also into from about more most less".split()
)


def _words(text: str) -> set[str]:
    out = set()
    for w in re.findall(r"[a-z0-9']+", text.lower()):
        w = w.strip("'")
        if len(w) > 2 and w not in _STOP:
            out.add(w[:-1] if w.endswith("s") and len(w) > 3 else w)
    return out


def similar(a: str, b: str) -> bool:
    """Whether two rules say the same thing, near enough (a backstop for the model's own references)."""
    wa, wb = _words(a), _words(b)
    if wa and wb and len(wa & wb) / len(wa | wb) >= SAME_WORDS:
        return True
    na, nb = " ".join(a.lower().split()), " ".join(b.lower().split())
    return SequenceMatcher(None, na, nb).ratio() >= SAME_CHARS


def _visible(project_id: int):
    """Suggestions a project's summaries should know about: its own and the all-projects ones noticed anywhere."""
    return or_(RuleSuggestion.project_id == project_id, RuleSuggestion.everywhere.is_(True))  # type: ignore[union-attr]


def _known_suggestions(s: Session, project_id: int) -> list[RuleSuggestion]:
    pending = s.exec(
        select(RuleSuggestion).where(_visible(project_id), RuleSuggestion.status == SuggestionStatus.pending)
    ).all()
    dismissed = s.exec(
        select(RuleSuggestion)
        .where(_visible(project_id), RuleSuggestion.status == SuggestionStatus.dismissed)
        .order_by(RuleSuggestion.updated_at.desc())  # type: ignore[union-attr]
    ).all()
    return list(pending) + list(dismissed)


def matching(s: Session, project_id: int, text: str) -> Optional[RuleSuggestion]:
    """A new-rule suggestion the project knows about (waiting or dismissed) that says the same as text, or None."""
    return next(
        (g for g in _known_suggestions(s, project_id) if g.kind == SuggestionKind.add and similar(text, g.text)), None
    )


def known_section(s: Session, project_id: int) -> str:
    """The known rules and suggestions, for the summary prompt, so it can say "same as" instead of repeating them."""
    lines = ["Known rules (the person's rules for this project and for all projects):"]
    rules = rule_store.for_project(s, project_id)
    for r in rules:
        scope = "everywhere" if r.project_id is None else "this project"
        lines.append(f"- rule {r.id} ({r.level.value}, {scope}): {r.text}")
    if not rules:
        lines.append("- none yet")
    sugs = _known_suggestions(s, project_id)
    pending = [g for g in sugs if g.status == SuggestionStatus.pending and g.kind == SuggestionKind.add]
    dismissed = [g for g in sugs if g.status == SuggestionStatus.dismissed][:MAX_KNOWN_DISMISSED]
    if pending or dismissed:
        lines.append("\nSuggested before:")
        lines.extend(f"- suggestion {g.id} (waiting for the person): {g.text}" for g in pending)
        lines.extend(f"- suggestion {g.id} (dismissed, never suggest again): {g.text}" for g in dismissed)
    text = "\n".join(lines)
    if len(text) > MAX_KNOWN_CHARS:
        text = text[:MAX_KNOWN_CHARS].rsplit("\n", 1)[0] + "\n[more cut for length]"
    return text


# --------------------------------------------------------------------------- recording what the pass noticed


def _add_session(seen: Iterable[int], root: int) -> list[int]:
    """seen_in with this session added (a new list, so the JSON column notices the change)."""
    seen = list(seen or [])
    return seen if root in seen else seen + [root]


def rule_sessions(s: Session, rule: Rule) -> set[int]:
    """The sessions a rule came up in: the one it was recorded in, and later sightings."""
    from .session_index import root_of  # it imports the doc store, which this module doesn't otherwise need

    found = set(rule.seen_in or [])
    if rule.source_run_id is not None:
        run = s.get(AgentRun, rule.source_run_id)
        if run is not None:
            found.add(root_of(s, run).id)
    return found


def _touch(sug: RuleSuggestion) -> RuleSuggestion:
    sug.updated_at = utcnow()
    return sug


def _suggestion_seen(sug: RuleSuggestion, c: Candidate, root: int) -> None:
    """A pending suggestion came up (again)."""
    if root in (sug.seen_in or []):
        # The same session, summarized again after a follow-up: its latest reading is the better one.
        if sug.kind == SuggestionKind.add:
            sug.text, sug.why = c.text, c.why or sug.why
            sug.level = max(sug.level, c.level, key=_RANK.__getitem__)
    else:
        sug.seen_in = _add_session(sug.seen_in, root)
        if _RANK[c.level] > _RANK[sug.level] and sug.kind == SuggestionKind.add:
            sug.level = c.level
        if sug.kind == SuggestionKind.add and sug.level == RuleLevel.leaning and len(sug.seen_in) >= RAISE_AFTER:
            sug.level = RuleLevel.usually  # still only a suggestion
    _touch(sug)


def _rule_came_up(
    s: Session, rule: Rule, c: Candidate, root: int, session_runs: set[int], project_id: int, source_run_id: int
) -> list[RuleSuggestion]:
    """A known rule came up in this session: count it, and suggest a merge or a higher level when that fits."""
    out: list[RuleSuggestion] = []
    about = s.exec(select(RuleSuggestion).where(RuleSuggestion.rule_id == rule.id)).all()
    own_session = rule.source_run_id in session_runs  # an agent recorded it in this very session
    if not own_session:
        rule.seen_in = _add_session(rule.seen_in, root)
        s.add(rule)

    if c.adds and not similar(c.text, rule.text):
        merges = [g for g in about if g.kind == SuggestionKind.merge]
        pending = next((g for g in merges if g.status == SuggestionStatus.pending), None)
        if pending is not None:
            pending.text, pending.why = c.text, c.why or pending.why
            pending.seen_in = _add_session(pending.seen_in, root)
            out.append(_touch(pending))
        elif not any(g.status == SuggestionStatus.dismissed and similar(g.text, c.text) for g in merges):
            out.append(
                RuleSuggestion(
                    project_id=project_id,
                    kind=SuggestionKind.merge,
                    text=c.text,
                    why=c.why or rule.why,
                    level=rule.level,
                    everywhere=rule.project_id is None,
                    rule_id=rule.id,
                    source_run_id=source_run_id,
                    seen_in=[root],
                )
            )

    target = None
    if c.level == RuleLevel.always and rule.level != RuleLevel.always and not own_session:
        target = RuleLevel.always  # an always-worded correction of a softer rule
    elif rule.level == RuleLevel.leaning and len(rule_sessions(s, rule)) >= RAISE_AFTER:
        target = RuleLevel.usually  # a leaning that keeps coming up
    if target is not None:
        promotes = [g for g in about if g.kind == SuggestionKind.promote]
        pending = next((g for g in promotes if g.status == SuggestionStatus.pending), None)
        if pending is not None:
            pending.seen_in = _add_session(pending.seen_in, root)
            pending.level = max(pending.level, target, key=_RANK.__getitem__)
            out.append(_touch(pending))
        elif not any(g.status == SuggestionStatus.dismissed and g.level == target for g in promotes):
            sessions = len(rule_sessions(s, rule))
            why = c.why if target == RuleLevel.always else f"It came up in {sessions} sessions."
            out.append(
                RuleSuggestion(
                    project_id=project_id,
                    kind=SuggestionKind.promote,
                    text=rule.text,
                    why=why,
                    level=target,
                    everywhere=rule.project_id is None,
                    rule_id=rule.id,
                    source_run_id=source_run_id,
                    seen_in=[root],
                )
            )
    return out


def record(s: Session, project_id: int, runs: list[AgentRun], lines: list[str]) -> list[RuleSuggestion]:
    """Turn the summary's Rule lines for this session (runs: oldest first) into suggestions and sightings.

    Returns the suggestions made or changed."""
    if not runs or not lines:
        return []
    root, source = runs[0].id, runs[-1].id
    assert root is not None and source is not None
    session_runs = {r.id for r in runs}
    rules = {r.id: r for r in rule_store.for_project(s, project_id)}
    known = {g.id: g for g in _known_suggestions(s, project_id)}
    changed: list[RuleSuggestion] = []
    made: list[RuleSuggestion] = []  # new this time, so two lines saying the same thing make one

    for c in [c for c in map(parse, lines) if c is not None][:MAX_PER_SESSION]:
        rule = rules.get(c.rule_id) if c.rule_id is not None else None
        sug = known.get(c.suggestion_id) if c.suggestion_id is not None else None
        if rule is None and sug is None:  # no usable reference: match by wording
            rule = next((r for r in rules.values() if similar(c.text, r.text)), None)
            if rule is None:
                sug = next((g for g in list(known.values()) + made if similar(c.text, g.text)), None)
        if sug is not None and sug.kind != SuggestionKind.add and sug.rule_id in rules:
            rule, sug = rules[sug.rule_id], None  # a merge or promote is about a rule: the sighting is the rule's
        if rule is not None:
            changed.extend(_rule_came_up(s, rule, c, root, session_runs, project_id, source))
        elif sug is not None:
            if sug.status == SuggestionStatus.pending:
                _suggestion_seen(sug, c, root)
                changed.append(sug)
            # dismissed: never again
        else:
            new = RuleSuggestion(
                project_id=project_id,
                kind=SuggestionKind.add,
                text=c.text,
                why=c.why,
                level=c.level,
                everywhere=c.everywhere,
                source_run_id=source,
                seen_in=[root],
            )
            made.append(new)
            changed.append(new)
    for g in changed:
        s.add(g)
    s.commit()
    for g in changed:
        s.refresh(g)
    return list({id(g): g for g in changed}.values())


# --------------------------------------------------------------------------- the user's answer


def pending(s: Session, project_id: Optional[int], every: bool = False) -> list[RuleSuggestion]:
    """Waiting suggestions: those noticed in this project, or (None) the all-projects ones from any project, or
    (every) all of them.

    Promotes the user has since made moot (by raising the rule themselves) are dropped."""
    where = [RuleSuggestion.status == SuggestionStatus.pending]
    if not every:
        where.append(
            RuleSuggestion.project_id == project_id if project_id is not None else RuleSuggestion.everywhere.is_(True)  # type: ignore[union-attr,arg-type]
        )
    found = s.exec(
        select(RuleSuggestion)
        .where(*where)
        .order_by(RuleSuggestion.created_at)
    ).all()
    out, moot = [], False
    for g in found:
        rule = s.get(Rule, g.rule_id) if g.rule_id is not None else None
        if g.kind != SuggestionKind.add and (
            rule is None or (g.kind == SuggestionKind.promote and _RANK[rule.level] >= _RANK[g.level])
        ):
            s.delete(g)
            moot = True
            continue
        out.append(g)
    if moot:
        s.commit()
    return out


def _resolve(s: Session, sug: RuleSuggestion, status: SuggestionStatus) -> None:
    sug.status = status
    sug.resolved_at = utcnow()
    _touch(sug)
    s.add(sug)
    s.commit()
    s.refresh(sug)


def accept(s: Session, sug: RuleSuggestion, changes: RuleSuggestionAccept) -> Rule:
    """Make it a rule (add), or change the rule it's about (merge, promote), with the user's edits.

    Raises rule_store.RuleError for bad input, or when it isn't pending or its rule is gone."""
    if sug.status != SuggestionStatus.pending:
        raise rule_store.RuleError("That suggestion was already answered.")
    text = changes.text if changes.text is not None else sug.text
    why = changes.why if changes.why is not None else sug.why
    level = changes.level or sug.level
    everywhere = sug.everywhere if changes.everywhere is None else changes.everywhere
    scope = None if everywhere else sug.project_id
    if sug.kind == SuggestionKind.add:
        rule = rule_store.duplicate(s, sug.project_id, text)
        if rule is None:
            rule = rule_store.create(s, text, why=why, level=level, project_id=scope, source_run_id=sug.source_run_id)
        else:  # the user (or an agent) has added it meanwhile: keep its scope, take the level chosen here
            rule = rule_store.update(s, rule, {"why": why or rule.why, "level": level})
        rule.seen_in = sorted(set(rule.seen_in or []) | set(sug.seen_in or []))
        s.add(rule)
        sug.rule_id = rule.id
    else:
        rule = s.get(Rule, sug.rule_id) if sug.rule_id is not None else None
        if rule is None:
            raise rule_store.RuleError("The rule this suggestion is about was deleted.")
        update: dict = {"text": text, "why": why, "level": level}
        if changes.everywhere is not None:
            update["project_id"] = scope
        rule = rule_store.update(s, rule, update)
    _resolve(s, sug, SuggestionStatus.accepted)
    s.refresh(rule)
    return rule


def dismiss(s: Session, sug: RuleSuggestion) -> None:
    if sug.status != SuggestionStatus.pending:
        raise rule_store.RuleError("That suggestion was already answered.")
    _resolve(s, sug, SuggestionStatus.dismissed)
