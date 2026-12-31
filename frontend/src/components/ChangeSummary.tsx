import { useState } from "react";
import { api } from "../api";
import type { DiffLine } from "./Diff";
import { Markdown } from "./Markdown";

/** Summaries already written, by project, file, kind of diff and the diff itself, so reselecting a file doesn't spend again. */
const cache = new Map<string, string>();
const MAX_CACHED = 40;

function remember(key: string, summary: string) {
  cache.delete(key);
  cache.set(key, summary);
  while (cache.size > MAX_CACHED) cache.delete(cache.keys().next().value as string);
}

/** Diff rows back to unified-diff-ish text, for diffs Mercury builds itself (Claude's edits). */
export function diffText(lines: DiffLine[]): string {
  return lines
    .map((l) => {
      switch (l.type) {
        case "add":
          return `+${l.text}`;
        case "del":
          return `-${l.text}`;
        case "ctx":
          return ` ${l.text}`;
        case "hunk":
          return l.text.startsWith("@@") ? l.text : `@@ ${l.text} @@`;
        default:
          return l.text;
      }
    })
    .join("\n");
}

interface State {
  scope: string;
  loading?: boolean;
  error?: string;
  /** The last summary for this scope; it may be for an older version of the diff. */
  text?: string;
  closed?: boolean;
}

export type ChangeSummaryState = ReturnType<typeof useChangeSummary>;

/**
 * "Summarize" for the diff on screen. `diff` is the text shown (null while it loads); `source` says what kind
 * of diff it is, for Claude and to keep summaries of different views of the same file apart.
 */
export function useChangeSummary(projectId: number, path: string, diff: string | null, source: string) {
  const scope = `${projectId}\0${path}\0${source}`;
  const [state, setState] = useState<State | null>(null);
  const cur = state?.scope === scope ? state : null;
  const fresh = diff !== null ? cache.get(`${scope}\0${diff}`) : undefined;
  const text = fresh ?? cur?.text;
  const loading = !!cur?.loading;
  const canRun = !!diff?.trim();

  async function run() {
    if (!diff?.trim()) return;
    const d = diff;
    const sc = scope;
    setState({ scope: sc, loading: true, text: cur?.text });
    try {
      const r = await api.scmSummarizeChange(projectId, { path, diff: d, source });
      remember(`${sc}\0${d}`, r.summary);
      setState((s) => (s?.scope === sc ? { scope: sc, text: r.summary } : s));
    } catch (e) {
      const error = e instanceof Error ? e.message : String(e);
      setState((s) => (s?.scope === sc ? { ...s, loading: false, error } : s));
    }
  }

  return {
    text,
    loading,
    error: cur?.error,
    /** The summary is for an earlier version of the diff. */
    stale: !fresh && !!cur?.text,
    open: !cur?.closed && (loading || !!cur?.error || !!text),
    canRun,
    run,
    /** The button: show a summary already written for this diff, else write one. */
    press: () => (fresh && !cur?.error ? setState({ scope, text: cur?.text, closed: false }) : void run()),
    close: () => setState({ scope, text: cur?.text, closed: true }),
  };
}

export function SummarizeButton({ s }: { s: ChangeSummaryState }) {
  return (
    <button
      className="btn small ghost"
      onClick={s.press}
      disabled={s.loading || !s.canRun}
      title={s.canRun ? "Explain this change in plain words with Claude" : "No changes to summarize"}
    >
      {s.loading ? "Summarizing…" : "✨ Summarize"}
    </button>
  );
}

/** The summary, shown above the diff once the button has been pressed. */
export function ChangeSummaryBox({ s }: { s: ChangeSummaryState }) {
  if (!s.open) return null;
  return (
    <div className={`change-summary ${s.error ? "error" : ""}`}>
      <div className="change-summary-head">
        <b>✨ Summary</b>
        {s.stale && !s.loading && <span className="faint">· the file has changed since</span>}
        <span className="spacer" />
        {(s.stale || s.error) && !s.loading && s.canRun && (
          <button className="btn small ghost" onClick={() => void s.run()} title="Summarize the change as it is now">
            ⟳ {s.error ? "Retry" : "Update"}
          </button>
        )}
        <button className="btn small ghost" onClick={s.close} title="Hide the summary">
          ✕
        </button>
      </div>
      {s.error && <p className="error-text">{s.error}</p>}
      {s.loading && !s.text && <p className="faint">Reading the diff…</p>}
      {s.text && (
        <div className={s.loading ? "faint" : ""}>
          <Markdown>{s.text}</Markdown>
        </div>
      )}
    </div>
  );
}
