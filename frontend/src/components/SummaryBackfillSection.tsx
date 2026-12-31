import { useEffect, useState } from "react";
import { api } from "../api";
import type { SummaryBackfill } from "../types";

/** In project settings: write the summaries older sessions lack, so agents can find them (MER-57).
 * Each one is a Haiku call on the user's plan, so it only runs when they click. */
export function SummaryBackfillSection({ projectId }: { projectId: number }) {
  const [status, setStatus] = useState<SummaryBackfill | null>(null);
  const [error, setError] = useState<string | null>(null);
  const running = !!status?.running;

  useEffect(() => {
    let live = true;
    const load = () =>
      api
        .summaryBackfill(projectId)
        .then((s) => live && setStatus(s))
        .catch(() => {});
    load();
    const id = running ? window.setInterval(load, 1500) : undefined;
    return () => {
      live = false;
      window.clearInterval(id);
    };
  }, [projectId, running]);

  async function act(call: (id: number) => Promise<SummaryBackfill>) {
    setError(null);
    try {
      setStatus(await call(projectId));
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
  }

  if (!status) return null;
  const n = status.missing;
  const sessions = (k: number) => `${k} session${k === 1 ? "" : "s"}`;
  return (
    <>
      <label>Past sessions</label>
      {running ? (
        <div className="row">
          <span className="faint" style={{ fontSize: 12 }}>
            Summarizing… {status.done + status.failed} of {status.total}
            {status.failed > 0 && ` (${status.failed} failed)`}
          </span>
          <button className="btn small" onClick={() => act(api.stopSummaryBackfill)}>
            Stop
          </button>
        </div>
      ) : n > 0 ? (
        <div className="row" style={{ alignItems: "center" }}>
          <span className="faint" style={{ fontSize: 12, flex: 1 }}>
            {sessions(n)} {n === 1 ? "has" : "have"} no summary yet, so agents can only find {n === 1 ? "it" : "them"} by
            title and first message.
          </span>
          <button
            className="btn small"
            onClick={() => act(api.startSummaryBackfill)}
            title="One Haiku call per session, from your Claude plan"
          >
            Summarize {sessions(n)}
          </button>
        </div>
      ) : (
        <p className="faint" style={{ fontSize: 12, margin: "4px 0 0" }}>
          Every session has a summary agents can search.
        </p>
      )}
      {!running && status.failed > 0 && (
        <p className="faint" style={{ fontSize: 12, margin: "4px 0 0" }}>
          {status.error ?? `${sessions(status.failed)} couldn't be summarized; try again later.`}
        </p>
      )}
      {error && <p className="error-text">{error}</p>}
    </>
  );
}
