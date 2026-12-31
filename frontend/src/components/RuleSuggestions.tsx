import { useCallback, useState, type FormEvent } from "react";
import { api } from "../api";
import { timeAgo, useLoader, usePolling } from "../hooks";
import { MAX_RULE_CHARS, RULE_LEVELS, levelLabel, shorten } from "../rules";
import type { Project, RuleLevel, RuleSuggestion, RuleSuggestionAccept } from "../types";
import { DocLinkContext, Markdown, type DocLinks } from "./Markdown";

// Suggestions come from the summary written a few seconds after a session finishes.
const POLL_MS = 20000;

/** The waiting suggestions noticed in a project, or (null) all of them, kept current. */
export function useRuleSuggestions(projectId: number | null) {
  const loader = useLoader(() => (projectId != null ? api.ruleSuggestions(projectId) : api.allRuleSuggestions()), [projectId]);
  usePolling(loader.reload, POLL_MS);
  return loader;
}

interface Props {
  /** null: every waiting suggestion, from any project (Settings). */
  project: Project | null;
  /** Project names, to say where a suggestion would apply when it isn't shown inside its project. */
  projectNames?: Map<number, string>;
  /** Outside a project (Settings): doc links for the project each suggestion was noticed in. */
  docLinksFor?: (projectId: number) => DocLinks | null;
  onOpenRun: (projectId: number, runId: number) => void;
  /** After an accept or dismiss, e.g. to reload the list or a tab's count. */
  onAnswered?: () => void;
  /** A link under the card, e.g. to everything Mercury remembers. */
  footer?: React.ReactNode;
}

/**
 * "Mercury noticed…" (MER-73): things the end-of-run summary picked up from how the user works. Each is one line
 * with Keep / No thanks; level, scope and wording are behind "More". Nothing is kept until the user says so, and
 * dismissed ones aren't suggested again. Shows nothing when there's nothing waiting.
 */
export function NoticedRules({ project, projectNames, docLinksFor, onOpenRun, onAnswered, footer }: Props) {
  const suggestions = useRuleSuggestions(project?.id ?? null);
  const [error, setError] = useState<string | null>(null);
  const reload = suggestions.reload;

  const answer = useCallback(
    async (fn: () => Promise<unknown>) => {
      try {
        await fn();
        setError(null);
      } catch (e) {
        setError(e instanceof Error ? e.message : String(e));
      } finally {
        await reload();
        onAnswered?.();
      }
    },
    [reload, onAnswered],
  );

  const list = suggestions.data ?? [];
  if (!list.length) return null;
  return (
    <div className="card noticed">
      <h3>
        Mercury noticed… <span className="badge live">{list.length}</span>
      </h3>
      <p className="faint noticed-intro">
        From your recent sessions. Keep what's right and agents will remember it from now on.
      </p>
      {error && <p className="error-text">{error}</p>}
      <ul className="noticed-list">
        {list.map((s) => {
          const item = (
            <Suggestion
              key={`${s.id}-${s.updated_at}`} // a later session can reword it
              s={s}
              here={project ? (project.scratch ? "Scratch" : "This project") : (projectNames?.get(s.project_id) ?? "Its project")}
              onOpenRun={onOpenRun}
              onAccept={(body) => answer(() => api.acceptRuleSuggestion(s.id, body))}
              onDismiss={() => answer(() => api.dismissRuleSuggestion(s.id))}
            />
          );
          // Inside a project its tabs' doc links apply already.
          return docLinksFor ? (
            <DocLinkContext.Provider key={`${s.id}-${s.updated_at}`} value={docLinksFor(s.project_id)}>
              {item}
            </DocLinkContext.Provider>
          ) : (
            item
          );
        })}
      </ul>
      {footer}
    </div>
  );
}

function Suggestion({
  s,
  here,
  onOpenRun,
  onAccept,
  onDismiss,
}: {
  s: RuleSuggestion;
  /** The name for "only where it was noticed". */
  here: string;
  onOpenRun: (projectId: number, runId: number) => void;
  onAccept: (body: RuleSuggestionAccept) => Promise<void>;
  onDismiss: () => Promise<void>;
}) {
  const [more, setMore] = useState(false);
  const [text, setText] = useState(s.text);
  const [why, setWhy] = useState(s.why);
  const [level, setLevel] = useState<RuleLevel>(s.level);
  // A promote keeps the rule's scope unless changed here; the others start at the suggested one.
  const startEverywhere = s.kind === "add" ? s.everywhere : (s.rule?.project_id ?? null) === null;
  const [everywhere, setEverywhere] = useState(startEverywhere);
  const [busy, setBusy] = useState(false);

  async function accept(e?: FormEvent) {
    e?.preventDefault();
    if (!text.trim()) return;
    const body: RuleSuggestionAccept = {};
    if (text !== s.text) body.text = text;
    if (why !== s.why) body.why = why;
    if (level !== s.level) body.level = level;
    if (everywhere !== startEverywhere || s.kind === "add") body.everywhere = everywhere;
    setBusy(true);
    await onAccept(body);
    setBusy(false);
  }

  const lead =
    s.kind === "merge" ? (
      <div className="noticed-lead faint">
        Add to what Mercury remembers: <span className="noticed-old">{s.rule?.text}</span>
      </div>
    ) : s.kind === "promote" ? (
      <div className="noticed-lead faint">
        {s.level === "always"
          ? `You corrected this one. Make it ${levelLabel(s.level)}?`
          : `This keeps coming up. Move it from ${levelLabel(s.rule?.level ?? "leaning")} to ${levelLabel(s.level)}?`}
      </div>
    ) : null;

  const canReword = s.kind !== "promote";

  return (
    <li className="noticed-item">
      {lead}
      <div className="noticed-main">
        <div className="noticed-text">
          {/* With More open, the wording is in the boxes below. */}
          {!(more && canReword) && (
            <>
              <div className="rule-text">
                <Markdown inline>{text}</Markdown>
              </div>
              {why && (
                <div className="rule-why faint">
                  <Markdown inline>{`Why: ${why}`}</Markdown>
                </div>
              )}
            </>
          )}
        </div>
        <div className="noticed-buttons">
          <button className="btn small ghost" onClick={() => setMore(!more)} aria-expanded={more} title="Level, where it applies, wording">
            {more ? "Less" : "More"}
          </button>
          <button className="btn small ghost" disabled={busy} onClick={() => void onDismiss()} title="Don't suggest this again">
            No thanks
          </button>
          <button className="btn primary small" disabled={busy || !text.trim()} onClick={() => void accept()}>
            {s.kind === "add" ? "Keep" : s.kind === "merge" ? "Update it" : `Make it ${levelLabel(level)}`}
          </button>
        </div>
      </div>
      {more && (
        <div className="noticed-more">
          {canReword && (
            <form className="noticed-edit" onSubmit={accept}>
              <input value={text} maxLength={MAX_RULE_CHARS} onChange={(e) => setText(e.target.value)} aria-label="Wording" />
              <input value={why} maxLength={MAX_RULE_CHARS} placeholder="Why (optional)" onChange={(e) => setWhy(e.target.value)} aria-label="Why" />
            </form>
          )}
          <div className="noticed-foot">
            <select className="small" value={level} onChange={(e) => setLevel(e.target.value as RuleLevel)} aria-label="Level" title="Level">
              {RULE_LEVELS.map((l) => (
                <option key={l.value} value={l.value}>
                  {l.label}
                </option>
              ))}
            </select>
            <select
              className="small"
              value={everywhere ? "all" : "here"}
              onChange={(e) => setEverywhere(e.target.value === "all")}
              aria-label="Applies to"
              title="Applies to"
            >
              <option value="here">{here}</option>
              <option value="all">Every project</option>
            </select>
            <span className="rule-meta faint">
              {s.source_run_id != null && s.source_project_id != null ? (
                <>
                  Noticed in{" "}
                  <button className="link-btn" title="Open the session" onClick={() => onOpenRun(s.source_project_id!, s.source_run_id!)}>
                    {shorten(s.source_title || "a session", 60)}
                  </button>
                  {" · "}
                </>
              ) : (
                "Noticed "
              )}
              {timeAgo(s.created_at)}
              {s.sessions > 1 && <> · came up in {s.sessions} sessions</>}
            </span>
          </div>
        </div>
      )}
    </li>
  );
}
