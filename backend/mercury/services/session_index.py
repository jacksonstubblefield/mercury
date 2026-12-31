"""Past sessions for agents: a cheap, pull-only index of a project's conversations (MER-51).

Nothing from earlier sessions goes into a run up front; keeping each conversation small is the point. Instead
work runs get two tools (mercury_tools.build_session_tools):

- search_sessions -> search(): matches a query against each conversation's summary (AgentRun.agent_summary,
  else the card line; services/session_summaries.py), its linked task and its opening message, by words and,
  when the local embedding model is loaded, by meaning. Returns only those, never transcript text.
- read_session -> read(): the transcript (what was said and which files were edited, no tool output), cut to a
  small window: the part that best matches a query, or else the end or the start.

A conversation is a run and its follow-ups; it's named by its first run's id.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import threading
from dataclasses import dataclass
from typing import Any, Optional

import numpy as np
from sqlmodel import Session, select

from ..models import AgentEvent, AgentRun, RunPurpose, RunStatus, Task
from . import doc_store, refs

log = logging.getLogger(__name__)

MAX_TITLE_CHARS = 80
SEARCH_LIMIT = 6
MAX_SEARCH_LIMIT = 20
READ_CHARS = 6_000  # what read_session shows outside Scratch; Scratch's move-out reads take more
RRF_K = 60
# When a summary counts as a match by meaning. bge-small rates every short summary in a project as somewhat
# similar to a query (on real MER sessions, 2026-12-22: median about 0.5, unrelated ones up to 0.65, real matches
# 0.59-0.77), so a fixed cut lets in noise. A match has to stand out from the query's median by MEANING_MARGIN
# and clear MIN_SIMILARITY; with few sessions there's no useful median, so the cut is SMALL_INDEX_SIMILARITY.
MIN_SIMILARITY = 0.60
MEANING_MARGIN = 0.15
SMALL_INDEX = 10
SMALL_INDEX_SIMILARITY = 0.65
_EDIT_TOOLS = ("Write", "Edit", "MultiEdit", "NotebookEdit")
_SUFFIXES = ("ing", "ed", "es", "s")
_REF = re.compile(r"\b[A-Za-z][A-Za-z0-9]{1,3}-D?\d+\b")
# Keyword matches scoring under this share of the best one are dropped: a word every session shares (the
# project's name) would otherwise pad the results.
MIN_KEYWORD_SHARE = 0.35


# --------------------------------------------------------------------------- conversations


def root_of(session: Session, run: AgentRun) -> AgentRun:
    seen = {run.id}
    while run.parent_run_id is not None and run.parent_run_id not in seen:
        parent = session.get(AgentRun, run.parent_run_id)
        if parent is None:
            break
        seen.add(parent.id)
        run = parent
    return run


def chain_of(session: Session, run: AgentRun) -> list[AgentRun]:
    """Every run of the conversation `run` is part of, oldest first."""
    root = root_of(session, run)
    found = {root.id: root}
    frontier = [root.id]
    while frontier:
        children = session.exec(select(AgentRun).where(AgentRun.parent_run_id.in_(frontier))).all()
        frontier = [c.id for c in children if c.id not in found]
        found.update({c.id: c for c in children})
    return [found[i] for i in sorted(found)]


def title_of(run: AgentRun) -> str:
    text = " ".join(run.prompt.split()) or "[pictures]"
    return text if len(text) <= MAX_TITLE_CHARS else text[:MAX_TITLE_CHARS] + "…"


def transcript_parts(session: Session, chain: list[AgentRun]) -> list[str]:
    """What was said in a conversation, one part per message, and the files it edited; no tool output."""
    parts: list[str] = []
    files: list[str] = []
    for run in chain:
        parts.append(f"## User\n{run.prompt.strip() or '[pictures]'}")
        events = session.exec(
            select(AgentEvent)
            .where(AgentEvent.run_id == run.id, AgentEvent.kind.in_(["text", "user_message", "tool_use"]))
            .order_by(AgentEvent.seq)
        ).all()
        for e in events:
            payload = json.loads(e.payload)
            if e.kind == "text" and not payload.get("parent_tool_use_id"):
                parts.append(f"## Claude\n{payload['text'].strip()}")
            elif e.kind == "user_message":
                parts.append(f"## User\n{payload['prompt'].strip() or '[pictures]'}")
            elif e.kind == "tool_use" and payload.get("name") in _EDIT_TOOLS:
                tool_input = payload.get("input") or {}
                path = tool_input.get("file_path") or tool_input.get("notebook_path")
                if path and path not in files:
                    files.append(path)
    if files:
        parts.append("## Files it wrote or edited\n" + "\n".join(f"- {f}" for f in files))
    return parts


def transcript(session: Session, chain: list[AgentRun]) -> str:
    return "\n\n".join(transcript_parts(session, chain))


@dataclass
class Conversation:
    runs: list[AgentRun]  # oldest first

    @property
    def id(self) -> int:
        return self.runs[0].id  # type: ignore[return-value]

    @property
    def summary(self) -> Optional[str]:
        """The newest summary; each covers the whole conversation up to its run."""
        for run in reversed(self.runs):
            if run.agent_summary or run.summary:
                return run.agent_summary or run.summary
        return None

    @property
    def task_id(self) -> Optional[int]:
        return next((r.task_id for r in reversed(self.runs) if r.task_id), None)


def conversations(session: Session, project_id: int) -> list[Conversation]:
    """The project's conversations (work runs only), newest activity first."""
    runs = session.exec(
        select(AgentRun).where(AgentRun.project_id == project_id, AgentRun.purpose == RunPurpose.work).order_by(AgentRun.id)
    ).all()
    by_id = {r.id: r for r in runs}
    groups: dict[int, list[AgentRun]] = {}
    for run in runs:
        root, seen = run, {run.id}
        while root.parent_run_id in by_id and root.parent_run_id not in seen:
            root = by_id[root.parent_run_id]
            seen.add(root.id)
        groups.setdefault(root.id, []).append(run)  # type: ignore[arg-type]
    return sorted((Conversation(g) for g in groups.values()), key=lambda c: -c.runs[-1].id)  # type: ignore[operator]


def find(session: Session, project_id: int, value: Any) -> AgentRun:
    """A run of one of the project's conversations, by any of its runs' ids. Raises LookupError."""
    try:
        run = session.get(AgentRun, int(value))
    except (TypeError, ValueError):
        run = None
    if run is None or run.project_id != project_id or run.purpose != RunPurpose.work:
        raise LookupError(f"Session {value} isn't one of this project's sessions. search_sessions finds them.")
    return run


# --------------------------------------------------------------------------- search


def _stem(word: str) -> str:
    for suffix in _SUFFIXES:
        if word.endswith(suffix) and len(word) - len(suffix) >= 3:
            return word[: -len(suffix)]
    return word


def terms(text: str) -> list[str]:
    """Search terms: task and doc refs (MER-42, MER-D3) whole, other words lightly stemmed."""
    found = [m.lower() for m in _REF.findall(text)]
    return found + [_stem(w) for w in doc_store.words(_REF.sub(" ", text))]


def _entry(c: Conversation, key: str, tasks: dict[int, Task]) -> dict[str, Any]:
    last = c.runs[-1]
    task = tasks.get(c.task_id) if c.task_id else None
    entry: dict[str, Any] = {
        "session": c.id,
        "date": (last.finished_at or last.created_at).date().isoformat(),
        **({"task": refs.task_ref(key, task.number)} if task else {}),
        "opening": title_of(c.runs[0]),
        "summary": c.summary,
    }
    if last.status != RunStatus.succeeded:
        entry["status"] = last.status.value
    if len(c.runs) > 1:
        entry["messages"] = len(c.runs)
    return entry


class _VectorCache:
    """Summary vectors by (model, text hash), kept in memory: there are only a few hundred, and they're short."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._data: dict[tuple[str, str], np.ndarray] = {}

    def vectors(self, embedder: Any, texts: list[str]) -> np.ndarray:
        keys = [(embedder.model, hashlib.sha1(t.encode("utf-8")).hexdigest()) for t in texts]
        with self._lock:
            missing = [i for i, k in enumerate(keys) if k not in self._data]
        if missing:
            new = embedder.embed_passages([texts[i] for i in missing])
            with self._lock:
                for i, vec in zip(missing, new):
                    self._data[keys[i]] = np.asarray(vec, dtype=np.float32)
        with self._lock:
            return np.vstack([self._data[k] for k in keys])

    def clear(self) -> None:
        with self._lock:
            self._data.clear()


_vectors = _VectorCache()


def _keyword_ranks(query: list[str], docs: list[list[str]]) -> list[int]:
    """Indexes of the docs that share a term with the query, best first (BM25)."""
    if not query or not docs:
        return []
    n = len(docs)
    avg = sum(len(d) for d in docs) / n or 1.0
    df: dict[str, int] = {}
    for d in docs:
        for t in set(d):
            df[t] = df.get(t, 0) + 1
    scores: dict[int, float] = {}
    for i, d in enumerate(docs):
        counts: dict[str, int] = {}
        for t in d:
            counts[t] = counts.get(t, 0) + 1
        score = 0.0
        for t in set(query):
            f = counts.get(t, 0)
            if f:
                idf = math.log(1 + (n - df[t] + 0.5) / (df[t] + 0.5))
                score += idf * f * 2.2 / (f + 1.2 * (0.25 + 0.75 * len(d) / avg))
        if score > 0:
            scores[i] = score
    best = max(scores.values(), default=0.0)
    return sorted((i for i in scores if scores[i] >= best * MIN_KEYWORD_SHARE), key=lambda i: -scores[i])


def _meaning_ranks(query: str, texts: list[str]) -> list[int]:
    from .embeddings import ready_embedder  # embeddings imports doc_store; keep this module light to import

    embedder = ready_embedder()
    if embedder is None or not texts or not query.strip():
        return []
    try:
        matrix = _vectors.vectors(embedder, texts)
        sims = matrix @ embedder.embed_query(query)
    except Exception:
        log.warning("Meaning search over sessions failed; using words only", exc_info=True)
        return []
    if len(sims) < SMALL_INDEX:
        cut = SMALL_INDEX_SIMILARITY
    else:
        cut = max(MIN_SIMILARITY, float(np.median(sims)) + MEANING_MARGIN)
    order = np.argsort(-sims)
    return [int(i) for i in order if sims[i] >= cut]


def search(
    session: Session,
    project_id: int,
    query: str = "",
    *,
    task: Any = None,
    limit: int = SEARCH_LIMIT,
    exclude_run: Optional[int] = None,
) -> list[dict[str, Any]]:
    """The project's conversations that best match `query`, newest first when there's no query.

    task: only conversations linked to this task (a ref like MER-12, or its number).
    exclude_run: leave out the conversation this run belongs to (the one asking).
    Raises LookupError for an unknown task.
    """
    limit = max(1, min(int(limit or SEARCH_LIMIT), MAX_SEARCH_LIMIT))
    key = refs.project_key(session, project_id)
    convs = [c for c in conversations(session, project_id) if not any(r.id == exclude_run for r in c.runs)]
    if task not in (None, ""):
        found = refs.get_task(session, project_id, task)
        if found is None:
            raise LookupError(f"Task {task} isn't in this project.")
        convs = [c for c in convs if any(r.task_id == found.id for r in c.runs)]
    task_ids = {c.task_id for c in convs if c.task_id}
    tasks = {t.id: t for t in session.exec(select(Task).where(Task.id.in_(list(task_ids)))).all()} if task_ids else {}
    if not query.strip():
        return [_entry(c, key, tasks) for c in convs[:limit]]

    def text_of(c: Conversation) -> str:
        t = tasks.get(c.task_id) if c.task_id else None
        task_line = f"{refs.task_ref(key, t.number)} {t.title}" if t else ""
        return "\n".join(x for x in (task_line, title_of(c.runs[0]), c.summary or "") if x)

    texts = [text_of(c) for c in convs]
    # The task's title counts twice: it names what the session was about better than anything else.
    docs = [terms(t) + (terms(t.split("\n", 1)[0]) if convs[i].task_id else []) for i, t in enumerate(texts)]
    fused: dict[int, float] = {}
    for ranks in (_keyword_ranks(terms(query), docs), _meaning_ranks(query, texts)):
        for rank, i in enumerate(ranks):
            fused[i] = fused.get(i, 0.0) + 1 / (RRF_K + rank + 1)
    best = sorted(fused, key=lambda i: (-fused[i], i))[:limit]  # ties: newest first
    return [_entry(convs[i], key, tasks) for i in best]


# --------------------------------------------------------------------------- reading


def _window(parts: list[str], query: str, limit: int) -> tuple[str, bool]:
    """The run of parts around the one that best matches `query`, at most `limit` chars; (text, matched)."""
    wanted = set(terms(query))
    part_terms = [set(terms(p)) for p in parts]
    df = {t: sum(1 for pt in part_terms if t in pt) for t in wanted}
    scores = [sum(math.log(1 + len(parts) / df[t]) for t in wanted & pt) for pt in part_terms]
    if not wanted or max(scores, default=0) <= 0:
        return "", False
    best = max(range(len(parts)), key=lambda i: (scores[i], i))  # ties: the later part, closer to the outcome
    part = parts[best]
    if len(part) > limit:  # one long message: cut around its first match
        lower = part.lower()
        hits = [lower.find(w) for w in doc_store.words(query) if lower.find(w) >= 0]
        at = max(0, min(hits, default=0) - limit // 3)
        text = part[at : at + limit]
        return ("[…]" if at else "") + text + ("[…]" if at + limit < len(part) else ""), True
    lo = hi = best
    size = len(part)
    while True:  # grow both ways, the later side first
        grew = False
        for side in ("after", "before"):
            i = hi + 1 if side == "after" else lo - 1
            if 0 <= i < len(parts) and size + len(parts[i]) + 2 <= limit:
                size += len(parts[i]) + 2
                hi, lo = (i, lo) if side == "after" else (hi, i)
                grew = True
        if not grew:
            break
    text = "\n\n".join(parts[lo : hi + 1])
    if lo > 0:
        text = f"[{lo} earlier message(s) cut]\n\n" + text
    if hi < len(parts) - 1:
        text += f"\n\n[{len(parts) - 1 - hi} later message(s) cut]"
    return text, True


def read(
    session: Session, project_id: int, value: Any, *, query: str = "", start: bool = False, limit: int = READ_CHARS
) -> str:
    """Part of a conversation's transcript, at most about `limit` characters. Raises LookupError."""
    chain = chain_of(session, find(session, project_id, value))
    parts = transcript_parts(session, chain)
    whole = "\n\n".join(parts)
    key = refs.project_key(session, project_id)
    task_id = next((r.task_id for r in reversed(chain) if r.task_id), None)
    task = session.get(Task, task_id) if task_id else None
    first, last = chain[0], chain[-1]
    when = first.created_at.date().isoformat()
    ended = (last.finished_at or last.created_at).date().isoformat()
    header = f"Session {first.id}" + (f" on {refs.task_ref(key, task.number)}" if task else "") + f", {when}"
    header += (f" to {ended}" if ended != when else "") + f", {len(chain)} message(s) from the user."
    if len(whole) <= limit:
        return f"{header}\n\n{whole}"
    note = ""
    if query.strip():
        text, matched = _window(parts, query, limit)
        if matched:
            return f"{header} Showing the part that best matches \"{query}\" ({len(text):,} of {len(whole):,} characters).\n\n{text}"
        note = f' Nothing matched "{query}".'
    if start:
        return f"{header}{note} Showing the start ({limit:,} of {len(whole):,} characters).\n\n{whole[:limit]}\n\n[the rest is cut]"
    return (
        f"{header}{note} Showing the end ({limit:,} of {len(whole):,} characters); pass query to find a part, or "
        f"start=true for the beginning.\n\n[the beginning is cut]\n\n{whole[-limit:]}"
    )
