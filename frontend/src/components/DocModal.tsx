import { useContext, useEffect, useMemo, useState, type ReactNode } from "react";
import { api } from "../api";
import { timeAgo, useLoader, usePolling } from "../hooks";
import { docRef } from "../refs";
import type { DocListItem, Project } from "../types";
import { DocLinkContext, Markdown, TaskLinkContext, withoutDoc, type DocLinks, type TaskLinks } from "./Markdown";
import { CommandsProvider } from "./RunnableCode";

/**
 * Makes doc refs (MER-D3) in any Markdown below it open the doc in a read-only pop-up (MER-37).
 * ProjectView wraps its tabs in it, so it covers transcripts, summaries, task modals and docs alike.
 */
export function DocLinksProvider({
  project,
  onOpenInDocs,
  children,
}: {
  project: Project;
  /** "Open in Docs": show the doc in the Docs tab, to edit it. */
  onOpenInDocs: (docId: number) => void;
  children: ReactNode;
}) {
  const docs = useLoader(() => api.docs(project.id), [project.id]);
  // Agents create docs mid-run; pick them up so their refs link before long.
  usePolling(docs.reload, 15000);
  const [openId, setOpenId] = useState<number | null>(null);

  const links = useMemo<DocLinks>(
    () => ({
      projectKey: project.key,
      byRef: docs.data ? new Map(docs.data.map((d) => [docRef(project.key, d), d])) : null,
      open: (d) => setOpenId(d.id),
    }),
    [docs.data, project.key],
  );

  return (
    <DocLinkContext.Provider value={links}>
      {children}
      {openId !== null && (
        <DocModal
          key={openId}
          docId={openId}
          projectKey={project.key}
          docs={docs.data ?? []}
          onOpen={setOpenId}
          onOpenInDocs={() => {
            setOpenId(null);
            onOpenInDocs(openId);
          }}
          onClose={() => setOpenId(null)}
        />
      )}
    </DocLinkContext.Provider>
  );
}

export function DocModal({
  docId,
  projectKey,
  docs,
  onOpen,
  onOpenInDocs,
  onClose,
}: {
  docId: number;
  projectKey: string;
  docs: DocListItem[];
  onOpen: (docId: number) => void;
  onOpenInDocs: () => void;
  onClose: () => void;
}) {
  const doc = useLoader(() => api.doc(docId), [docId]);
  // Refs to other docs switch the pop-up to them; its own ref isn't a link.
  const links = withoutDoc(useContext(DocLinkContext), docId);
  // Task refs open the task over the tab (MER-39), in place of this pop-up rather than stacked on it.
  const outerTasks = useContext(TaskLinkContext);
  const taskLinks = useMemo<TaskLinks | null>(
    () => outerTasks && { ...outerTasks, open: (t) => (onClose(), outerTasks.open(t)) },
    [outerTasks, onClose],
  );
  const d = doc.data;
  const replacement = d?.superseded_by ? docs.find((x) => x.id === d.superseded_by) : undefined;

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && onClose();
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  return (
    <div className="modal-backdrop doc-modal-backdrop" onMouseDown={(e) => e.target === e.currentTarget && onClose()}>
      <div className="modal doc-modal">
        <div className="row">
          {d && <span className="faint doc-ref">{docRef(projectKey, d)}</span>}
          <span className="spacer" />
          <button className="btn small" title="Show it in the Docs tab, to edit it" onClick={onOpenInDocs}>
            Open in Docs
          </button>
          <button className="btn ghost small" title="Close (Esc)" onClick={onClose}>
            ✕
          </button>
        </div>
        {doc.error ? (
          <p className="error-text">{doc.error}</p>
        ) : !d ? (
          <p className="faint">Loading…</p>
        ) : (
          <>
            <h2>{d.title || "Untitled"}</h2>
            <div className="row faint doc-modal-meta">
              {d.pinned && <span>📌 Pinned</span>}
              {d.kind === "rules" && <span className="badge">rules</span>}
              {d.status !== "current" && <span className={`badge doc-status ${d.status}`}>{d.status}</span>}
              {replacement && (
                <span>
                  Replaced by{" "}
                  <a href="#" className="task-ref" onClick={(e) => (e.preventDefault(), onOpen(replacement.id))}>
                    {docRef(projectKey, replacement)}
                  </a>
                </span>
              )}
              <span>
                Updated {timeAgo(d.updated_at)}
                {d.origin === "agent" ? " · written by an agent" : d.origin === "import" ? " · imported from Claude Code memory" : ""}
              </span>
            </div>
            <DocLinkContext.Provider value={links}>
            <TaskLinkContext.Provider value={taskLinks}>
              {d.body.trim() ? (
                <CommandsProvider projectId={d.project_id}>
                  <Markdown>{d.body}</Markdown>
                </CommandsProvider>
              ) : (
                <p className="faint">Empty doc.</p>
              )}
            </TaskLinkContext.Provider>
            </DocLinkContext.Provider>
          </>
        )}
      </div>
    </div>
  );
}
